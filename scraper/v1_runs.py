"""Runs of a game through the v1 API: `/runs?game=...&embed=players`, 200 runs and their players per request.

Measured facts this relies on (2026-12-09):
* `orderby=game` is constant within a game, so rows come back in the table's natural order, which is the same for
  every page size and offset. Any other sort key (`submitted`, `date`, `verify-date`) has ties whose order changes
  between requests, which duplicates some runs and loses others at page boundaries.
* v1 rejects `offset + max` above 10,000, and the natural order cannot be reversed to read from the other end. A
  scope with 10,000 runs or more is therefore split with filters: by category, then by level. A (category, level)
  that is still too big is left to the v2 board endpoint.
* A game's v2 `runCount` is usually the number of verified runs v1 lists for the whole game, which the crawler uses
  to check that nothing was missed. It also counts runs v1 cannot list: runs in archived categories (the category
  filter refuses them with 404, and the whole-game list has only some of them), and on some games runs that no board
  shows at all (v2's boards come up as short as v1). A shortfall on a game with an archived category is accepted.
* v1 lists runs whose players were deleted or banned (empty player list); v2's boards hide them, so we do too.
* v1 prefixes a guest's name with the guest's location ("[gb/sct]N/A", "[]N/A" without one); v2 does not.
"""

from __future__ import annotations

import asyncio
import logging
import re
from dataclasses import dataclass, field
from typing import Any

from scraper.src_client import SrcClient, as_epoch

log = logging.getLogger("speedstats.v1")

PAGE = 200
WINDOW = 10_000
LB_TYPE_V1 = 3


@dataclass
class GameRuns:
    runs: dict[str, dict[str, Any]] = field(default_factory=dict)  # v1 run id -> run, first seen wins
    fallback: list[tuple[str, str | None]] = field(default_factory=list)  # (category, level) boards for the v2 endpoint
    requests: int = 0
    partial: bool = False  # archived categories are unlistable in v1, so fewer runs than runCount is normal

    def add(self, runs: list[dict[str, Any]]) -> None:
        for run in runs:
            self.runs.setdefault(run["id"], run)


class V1Runs:
    def __init__(self, client: SrcClient):
        self.client = client

    async def _page(self, game_id: str, scope: dict[str, str], out: GameRuns) -> tuple[list[dict[str, Any]], bool]:
        """Every run of a scope in natural order; the flag is True when the 10,000 run window ran out first."""
        runs: list[dict[str, Any]] = []
        for offset in range(0, WINDOW, PAGE):
            params = {
                "game": game_id,
                "status": "verified",
                "orderby": "game",
                "embed": "players",
                "max": PAGE,
                "offset": offset,
                **scope,
            }
            data = (await self.client.request_v1("runs", params))["data"]
            out.requests += 1
            runs += data
            if len(data) < PAGE:
                return runs, False
        return runs, True

    async def fetch(self, game_id: str, run_count: int | None, data: dict[str, Any]) -> GameRuns:
        """All verified runs of the game. `data` is its v2 GetGameData, used to split a game with 10,000+ runs."""
        out = GameRuns()
        categories = [c for c in data.get("categories", []) if not c.get("archived")]
        out.partial = len(categories) < len(data.get("categories", []))
        if run_count is None or run_count <= WINDOW:
            runs, walled = await self._page(game_id, {}, out)
            if not walled:
                out.add(runs)
                return out
            log.info("game %s: 10,000+ runs, splitting by category", game_id)
        levels = [lv["id"] for lv in data.get("levels", [])]  # archived levels still answer, with their runs

        async def level(category_id: str, level_id: str) -> None:
            runs, walled = await self._page(game_id, {"category": category_id, "level": level_id}, out)
            if walled:
                out.fallback.append((category_id, level_id))
            else:
                out.add(runs)

        async def category(c: dict[str, Any]) -> None:
            runs, walled = await self._page(game_id, {"category": c["id"]}, out)
            if not walled:
                out.add(runs)
            elif c.get("isPerLevel") and levels:
                await asyncio.gather(*(level(c["id"], lv) for lv in levels))
            else:
                out.fallback.append((c["id"], None))

        await asyncio.gather(*(category(c) for c in categories))
        return out


GUEST_LOCATION = re.compile(r"^\[(?:[a-z]{2}(?:/[a-z0-9]+)?)?\]")


def guest_name(player: dict[str, Any]) -> str:
    return GUEST_LOCATION.sub("", player["name"]).strip()


def player_key(player: dict[str, Any]) -> str:
    """Users have an id; guests only a name, which also identifies them (they never earn points)."""
    return f"guest:{guest_name(player)}" if player.get("rel") == "guest" else player["id"]


def run_players(run: dict[str, Any]) -> list[dict[str, Any]]:
    players = run.get("players") or []
    return players["data"] if isinstance(players, dict) else players


def map_run(run: dict[str, Any]) -> dict[str, Any] | None:
    """A v1 run as a raw_runs row (without ord and page), with v2's meaning for the three times.

    v2's `time` is the load-removed time when there is one, otherwise the real-time time; `timeWithLoads` is the
    real-time time only when a load-removed time exists; v1 reports 0 for a time that is absent."""
    players = run_players(run)
    if not players:
        return None
    times = run.get("times") or {}
    noloads = times.get("realtime_noloads_t") or 0
    real = times.get("realtime_t") or 0
    ingame = times.get("ingame_t") or 0
    return {
        "run_id": run["id"],
        "game_id": run["game"],
        "category_id": run["category"],
        "level_id": run.get("level"),
        "value_ids": list((run.get("values") or {}).values()),
        "player_ids": [player_key(p) for p in players],
        "platform_id": (run.get("system") or {}).get("platform"),
        "time": noloads if noloads > 0 else (real if real > 0 else None),
        "time_with_loads": real if noloads > 0 and real > 0 else None,
        "igt": ingame if ingame > 0 else None,
        "date": as_epoch(run.get("date-time")),
        "date_submitted": as_epoch(run.get("submitted")),
        "date_verified": as_epoch((run.get("status") or {}).get("verify-date")),
        "emulated": bool((run.get("system") or {}).get("emulated")),
        "lb_type": LB_TYPE_V1,
    }


def map_player(player: dict[str, Any]) -> dict[str, Any]:
    """A v1 player as a raw_players row. Location is country or region only; names colours are dark-mode hex."""
    if player.get("rel") == "guest":
        return {"id": player_key(player), "name": guest_name(player), "is_guest": True}
    location = player.get("location") or {}
    area = (location.get("region") or location.get("country") or {}).get("code")
    style = player.get("name-style") or {}
    if style.get("style") == "gradient":
        first = (style.get("color-from") or {}).get("dark")
        second = (style.get("color-to") or {}).get("dark")
        second = None if second == first else second
    else:
        first, second = (style.get("color") or {}).get("dark"), None
    names = player.get("names") or {}
    weblink = player.get("weblink") or ""
    return {
        "id": player["id"],
        "name": (names.get("international") or next(iter(names.values()), None) or player["id"]).strip(),
        "url": weblink.rstrip("/").rsplit("/", 1)[-1] or None,
        "area_id": area,
        "is_guest": False,
        "color1": first,
        "color2": second,
    }
