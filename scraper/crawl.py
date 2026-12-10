"""The crawl: series list -> series games -> all games -> per game: data + every leaderboard page.

Everything is appended to the crawl database as it arrives (bounded memory); progress is checkpointed per game
so a crashed or cancelled crawl resumes where it stopped.
"""

from __future__ import annotations

import asyncio
import logging
import time
from dataclasses import dataclass, field
from typing import Any

from scraper.src_client import CrawlError, LeaderboardPage, NotFound, SrcClient, as_epoch, as_int, as_seconds
from scraper.v1_runs import V1Runs, map_player, map_run, player_key, run_players
from scraper.writer import DbWriter, now

log = logging.getLogger("speedstats.crawl")

STAGES = ["", "static", "series_listed", "series_games_listed", "games_listed", "games_crawled"]
LEADERBOARD_TYPE = 2  # recorded on raw_runs; 2 = GetGameLeaderboard2
# Series whose v2 GetGameList(seriesId) is incomplete (Harry Potter: 4 of 39 games); use the v1 API for these.
V1_SERIES = {"15ndxp7r"}


@dataclass
class CrawlConfig:
    excluded_games: set[str] = field(default_factory=set)
    excluded_categories: set[str] = field(default_factory=set)
    games_in_flight: int = 48
    only_series: str | None = None
    only_games: list[str] | None = None
    runs_source: str = "v1"  # "v1": runs through the v1 API; "v2": every board through GetGameLeaderboard2


@dataclass
class GameResult:
    categories: int = 0
    pages: int = 0
    runs: int = 0


def flag_of(area: dict[str, Any]) -> str:
    return area["lbFlagIcon"].removeprefix("/images/flags/").removesuffix(".png")


class Crawler:
    def __init__(self, client: SrcClient, writer: DbWriter, cfg: CrawlConfig):
        self.client = client
        self.writer = writer
        self.cfg = cfg
        self.game_sem = asyncio.Semaphore(cfg.games_in_flight)
        self.v1 = V1Runs(client)
        self.done = 0
        self.total = 0
        self.started = time.monotonic()

    # -- stage bookkeeping ---------------------------------------------------------------------------------------

    def stage_reached(self, stage: str) -> bool:
        current = self.writer.get_meta("stage") or ""
        return STAGES.index(current) >= STAGES.index(stage)

    async def finish_stage(self, stage: str) -> None:
        await self.writer.drain()
        self.writer.set_meta("stage", stage)
        log.info("stage complete: %s", stage)

    # -- stages --------------------------------------------------------------------------------------------------

    async def run(self) -> None:
        if not self.stage_reached("static"):
            await self.stage_static()
            await self.finish_stage("static")
        if self.cfg.only_games:
            game_ids = list(self.cfg.only_games)
        else:
            if not self.stage_reached("series_listed"):
                await self.stage_series()
                await self.finish_stage("series_listed")
            if not self.stage_reached("series_games_listed"):
                await self.stage_series_games()
                await self.finish_stage("series_games_listed")
            if not self.cfg.only_series and not self.stage_reached("games_listed"):
                await self.stage_all_games()
                await self.finish_stage("games_listed")
            game_ids = self.pending_games()
        await self.stage_games(game_ids)
        await self.finish_stage("games_crawled")

    async def stage_static(self) -> None:
        data = await self.client.get_static_data()
        seen = now()
        await self.writer.put(
            "raw_areas",
            [
                {
                    "id": a["id"],
                    "name": a["name"],
                    "full_name": a.get("fullName"),
                    "lb_name": a.get("lbName") or a["name"],
                    "lb_flag": flag_of(a),
                    "parent_id": a.get("parentId"),
                    "seen_at": seen,
                }
                for a in data["areas"]
            ],
        )
        await self.writer.put(
            "raw_colors",
            [
                {
                    "id": c["id"],
                    "name": c["name"],
                    "dark": c.get("darkColor"),
                    "light": c.get("lightColor"),
                    "seen_at": seen,
                }
                for c in data.get("colors", [])
            ],
        )
        log.info("static data: %d areas, %d colors", len(data["areas"]), len(data.get("colors", [])))

    async def stage_series(self) -> None:
        first = await self.client.get_series_list(1)
        pages = as_int(first["pagination"]["pages"])
        await self._put_series(first.get("seriesList", []))
        rest = await asyncio.gather(*(self.client.get_series_list(p) for p in range(2, pages + 1)))
        for page in rest:
            await self._put_series(page.get("seriesList", []))
        log.info("series list: %d pages", pages)

    async def _put_series(self, series: list[dict]) -> None:
        seen = now()
        await self.writer.put(
            "raw_series",
            [{"id": s["id"], "name": s["name"].strip(), "url": s.get("url"), "seen_at": seen} for s in series],
        )

    async def stage_series_games(self) -> None:
        await self.writer.drain()
        rows = self.writer.con.execute("SELECT DISTINCT id FROM raw_series").fetchall()
        series_ids = [r[0] for r in rows]
        if self.cfg.only_series:
            if self.cfg.only_series not in series_ids:
                raise CrawlError(f"series {self.cfg.only_series} not found in the series list")
            series_ids = [self.cfg.only_series]
        self.total = len(series_ids)
        self.done = 0
        await asyncio.gather(*(self._series_games(sid) for sid in series_ids))
        log.info("series games listed for %d series", len(series_ids))

    async def _series_games(self, series_id: str) -> None:
        async with self.game_sem:
            if series_id in V1_SERIES:
                await self._series_games_v1(series_id)
            else:
                page = 1
                while True:
                    data = await self.client.get_game_list(page, series_id)
                    await self._put_game_list(data.get("gameList", []), series_id)
                    if page >= as_int(data["pagination"]["pages"]):
                        break
                    page += 1
            self._progress("series")

    async def _series_games_v1(self, series_id: str) -> None:
        offset = 0
        while True:
            data = await self.client.get_series_games_v1(series_id, offset)
            games = [
                {"id": g["id"], "name": g["names"]["international"], "url": g.get("abbreviation")}
                for g in data.get("data", [])
            ]
            await self._put_game_list(games, series_id)
            size = data.get("pagination", {}).get("size", len(games))
            if not games or size < 200:
                break
            offset += size

    async def stage_all_games(self) -> None:
        first = await self.client.get_game_list(1)
        pages = as_int(first["pagination"]["pages"])
        await self._put_game_list(first.get("gameList", []))
        self.total, self.done = pages, 1

        async def fetch(p: int) -> None:
            async with self.game_sem:
                data = await self.client.get_game_list(p)
                await self._put_game_list(data.get("gameList", []))
                self._progress("game list pages")

        await asyncio.gather(*(fetch(p) for p in range(2, pages + 1)))
        log.info("game list: %d pages", pages)

    async def _put_game_list(self, games: list[dict], series_id: str | None = None) -> None:
        seen = now()
        await self.writer.put(
            "raw_game_list",
            [{"id": g["id"], "name": g["name"].strip(), "url": g.get("url"), "seen_at": seen} for g in games],
        )
        if series_id:
            await self.writer.put(
                "raw_game_series", [{"game_id": g["id"], "series_id": series_id, "seen_at": seen} for g in games]
            )

    def pending_games(self) -> list[str]:
        con = self.writer.con
        rows = con.execute(
            """
            SELECT DISTINCT id FROM raw_game_list
            WHERE id NOT IN (SELECT game_id FROM crawl_checkpoint WHERE status IN ('done', 'skipped'))
            ORDER BY id
            """
        ).fetchall()
        todo = [r[0] for r in rows if r[0] not in self.cfg.excluded_games]
        # partial data of unfinished games is re-fetched from scratch
        con.execute(
            "DELETE FROM raw_runs WHERE game_id NOT IN (SELECT game_id FROM crawl_checkpoint WHERE status = 'done')"
        )
        return todo

    async def stage_games(self, game_ids: list[str]) -> None:
        self.total, self.done = len(game_ids), 0
        self.started = time.monotonic()
        log.info("crawling %d games", len(game_ids))
        await asyncio.gather(*(self.crawl_game(gid) for gid in game_ids))
        await self.writer.drain()

        errored = [
            r[0]
            for r in self.writer.con.execute("SELECT game_id FROM crawl_checkpoint WHERE status = 'error'").fetchall()
        ]
        if errored:
            log.warning("retrying %d errored games", len(errored))
            self.writer.con.execute(
                "DELETE FROM raw_runs WHERE game_id IN (SELECT game_id FROM crawl_checkpoint WHERE status = 'error')"
            )
            self.total, self.done = len(errored), 0
            await asyncio.gather(*(self.crawl_game(gid) for gid in errored))
            await self.writer.drain()
        log.info("proxies: %s", self.client.pool.stats())

    # -- per game --------------------------------------------------------------------------------------------------

    async def crawl_game(self, game_id: str) -> None:
        async with self.game_sem:
            result = GameResult()
            try:
                data = await self.client.get_game_data(game_id)
            except NotFound:
                await self._checkpoint(game_id, "skipped", result, "not found")
                return
            except CrawlError as e:
                await self._checkpoint(game_id, "error", result, self.client.pool.redact(str(e)))
                return
            try:
                await self._put_game_data(game_id, data)
                result.categories = sum(
                    1
                    for c in data.get("categories", [])
                    if c["id"] not in self.cfg.excluded_categories and not c.get("archived")
                )
                if self.cfg.runs_source == "v1":
                    outcomes = await self._runs_from_v1(game_id, data)
                else:
                    outcomes = await self._v2_boards(game_id, data)
            except Exception as e:  # malformed payload etc.
                await self._checkpoint(game_id, "error", result, self.client.pool.redact(f"{type(e).__name__}: {e}"))
                return
            errors = [o for o in outcomes if isinstance(o, BaseException)]
            for o in outcomes:
                if isinstance(o, tuple):
                    result.pages += o[0]
                    result.runs += o[1]
            if errors:
                detail = self.client.pool.redact(f"{type(errors[0]).__name__}: {errors[0]}")
                await self._checkpoint(game_id, "error", result, detail)
            else:
                await self._checkpoint(game_id, "done", result)
            self._progress("games")

    async def _v2_boards(
        self, game_id: str, data: dict[str, Any], only: list[tuple[str, str | None]] | None = None
    ) -> list[tuple[int, int] | BaseException]:
        """The runs of every board (or just `only`) through GetGameLeaderboard2."""
        if only is None:
            # archived categories and levels have no leaderboard (400 "not a leaderboard of this game")
            categories = [c for c in data.get("categories", []) if not c.get("archived")]
            levels = [lv["id"] for lv in data.get("levels", []) if not lv.get("archived")]
            only = [(c["id"], lv) for c in categories for lv in (levels if c.get("isPerLevel") else [None])]
        boards = [(c, lv) for c, lv in only if c not in self.cfg.excluded_categories]
        return await asyncio.gather(*(self.crawl_category(game_id, c, lv) for c, lv in boards), return_exceptions=True)

    async def _runs_from_v1(self, game_id: str, data: dict[str, Any]) -> list[tuple[int, int] | BaseException]:
        """All verified runs of the game through v1; the game's v2 runCount checks that none were missed.

        Boards v1 cannot deliver (10,000+ runs in one category and level), and whole games it fails on or comes up
        short for, go through the v2 board endpoint instead."""
        count = data["game"].get("runCount")
        expected = None if count is None else as_int(count)
        if expected == 0:
            return []
        try:
            got = await self.v1.fetch(game_id, expected, data)
            if expected is not None and not got.fallback and not got.partial:
                tolerance = max(2, expected // 1000)  # runs verified or removed while the crawl was running
                if expected - len(got.runs) > tolerance:
                    log.info("game %s: v1 returned %d of %d runs, fetching again", game_id, len(got.runs), expected)
                    again = await self.v1.fetch(game_id, expected, data)
                    again.requests += got.requests
                    got = again if len(again.runs) >= len(got.runs) else got
                    if expected - len(got.runs) > tolerance:
                        raise CrawlError(f"v1 returned {len(got.runs)} of {expected} runs")
        except CrawlError as e:
            log.warning("game %s: runs through v2 instead (%s)", game_id, self.client.pool.redact(str(e)))
            return await self._v2_boards(game_id, data)

        players: dict[str, dict[str, Any]] = {}
        rows = []
        for run in got.runs.values():
            row = map_run(run)
            if row is None or row["category_id"] in self.cfg.excluded_categories:
                continue
            row.update(ord=self.writer.next_ord(), page=0)
            rows.append(row)
            for player in run_players(run):
                players.setdefault(player_key(player), player)
        seen = now()
        await self.writer.put("raw_players", [{**map_player(p), "seen_at": seen} for p in players.values()])
        await self.writer.put("raw_runs", rows)
        outcomes: list[tuple[int, int] | BaseException] = [(got.requests, len(rows))]
        if got.fallback:
            log.info("game %s: %d board(s) with 10,000+ runs through v2", game_id, len(got.fallback))
            outcomes += await self._v2_boards(game_id, data, got.fallback)
        return outcomes

    async def _put_game_data(self, game_id: str, data: dict[str, Any]) -> None:
        seen = now()
        game = data["game"]
        w = self.writer
        await w.put(
            "raw_games",
            [
                {
                    "id": game_id,
                    "name": game["name"].strip(),
                    "url": game.get("url"),
                    "default_timer": as_int(game.get("defaultTimer")),
                    "load_times": bool(game.get("loadTimes")),
                    "emulator": as_int(game.get("emulator")),
                    "valid_timers": sum(1 << int(t) for t in game.get("validTimers", [])) or None,
                    "seen_at": seen,
                }
            ],
        )
        await w.put(
            "raw_categories",
            [
                {
                    "id": c["id"],
                    "game_id": game_id,
                    "name": c["name"].strip(),
                    "time_direction": as_int(c.get("timeDirection")),
                    "archived": bool(c.get("archived")),
                    "seen_at": seen,
                }
                for c in data.get("categories", [])
            ],
        )
        await w.put(
            "raw_levels",
            [
                {
                    "id": lv["id"],
                    "game_id": game_id,
                    "name": lv["name"].strip(),
                    "seen_at": seen,
                    "archived": bool(lv.get("archived")),
                }
                for lv in data.get("levels", [])
            ],
        )
        await w.put(
            "raw_variables",
            [
                {
                    "id": v["id"],
                    "game_id": game_id,
                    "name": v["name"].strip(),
                    "is_subcategory": bool(v.get("isSubcategory")),
                    "archived": bool(v.get("archived")),
                    "seen_at": seen,
                    "position": as_int(v.get("position")),
                    "category_scope": as_int(v.get("categoryScope")),
                    "level_scope": as_int(v.get("levelScope")),
                    "scope_category_id": v.get("categoryId"),
                    "scope_level_id": v.get("levelId"),
                }
                for v in data.get("variables", [])
            ],
        )
        await w.put(
            "raw_values",
            [
                {
                    "id": v["id"],
                    "variable_id": v["variableId"],
                    "game_id": game_id,
                    "name": v["name"].strip(),
                    "archived": bool(v.get("archived")),
                    "seen_at": seen,
                }
                for v in data.get("values", [])
            ],
        )
        await w.put(
            "raw_platforms",
            [
                {"id": p["id"], "name": p["name"].strip(), "url": p.get("url"), "seen_at": seen}
                for p in data.get("platforms", [])
            ],
        )

    async def crawl_category(self, game_id: str, category_id: str, level_id: str | None = None) -> tuple[int, int]:
        lb_type = LEADERBOARD_TYPE
        first = await self.client.get_leaderboard(game_id, category_id, 1, level_id)
        runs = await self._put_page(first, lb_type, 1, level_id)
        rest = await asyncio.gather(
            *(self.client.get_leaderboard(game_id, category_id, p, level_id) for p in range(2, first.pages + 1))
        )
        for p, page in enumerate(rest, start=2):
            runs += await self._put_page(page, lb_type, p, level_id)
        return max(first.pages, 1), runs

    async def _put_page(self, page: LeaderboardPage, lb_type: int, page_no: int, level_id: str | None = None) -> int:
        seen = now()
        await self.writer.put(
            "raw_players",
            [
                {
                    "id": p["id"],
                    "name": p["name"].strip(),
                    "url": p.get("url"),
                    "area_id": p.get("areaId") or None,
                    "color1_id": p.get("color1Id"),
                    "color2_id": p.get("color2Id"),
                    "seen_at": seen,
                }
                for p in page.players
            ],
        )
        rows = [
            {
                "ord": self.writer.next_ord(),
                "run_id": r["id"],
                "game_id": r["gameId"],
                "category_id": r["categoryId"],
                "level_id": r.get("levelId") or level_id,
                "value_ids": r.get("valueIds") or [],
                "player_ids": r.get("playerIds") or [],
                "platform_id": r.get("platformId"),
                "time": as_seconds(r.get("time")),
                "time_with_loads": as_seconds(r.get("timeWithLoads")),
                "igt": as_seconds(r.get("igt")),
                "date": as_epoch(r.get("performedAt")),
                "date_submitted": as_epoch(r.get("submittedAt")),
                "lb_type": lb_type,
                "page": page_no,
            }
            for r in page.runs
        ]
        await self.writer.put("raw_runs", rows)
        return len(rows)

    async def _checkpoint(self, game_id: str, status: str, result: GameResult, error: str | None = None) -> None:
        if error:
            log.warning("game %s %s: %s", game_id, status, error)
        await self.writer.put(
            "crawl_checkpoint",
            [
                {
                    "game_id": game_id,
                    "status": status,
                    "categories": result.categories,
                    "pages": result.pages,
                    "runs": result.runs,
                    "error": error,
                    "finished_at": now(),
                }
            ],
        )

    def _progress(self, what: str) -> None:
        self.done += 1
        if self.done % 100 == 0 or self.done == self.total:
            elapsed = time.monotonic() - self.started
            rate = self.done / elapsed if elapsed else 0
            eta = (self.total - self.done) / rate if rate else 0
            log.info("%s: %d/%d (%.1f/s, eta %.0fs)", what, self.done, self.total, rate, eta)
