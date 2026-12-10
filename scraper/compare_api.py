"""Score two crawl databases and compare what the site serves from them, query by query:

    uv run python -m scraper.compare_api data/work/crawl-A.duckdb data/work/crawl-B.duckdb --out data/compare

Both crawls are scored into temporary published databases, then the same battery of API queries (all seven request
types; series, game, platform, player and location filters; exclusions; suggestions) is run against each through the
FastAPI app. The exit code is 1 if any response differs, except that the words of a leaderboard name may come in a
different order (subcategory order differs between v1 and v2) and rows that tie on points may be ordered by that name.
"""

from __future__ import annotations

import argparse
import json
import re
import sys
import tempfile
from pathlib import Path
from urllib.parse import urlencode

import duckdb
from fastapi.testclient import TestClient

from api import main
from scraper.score import score_crawl
from speedstats import paths
from speedstats.config import settings

WORDS = re.compile(r", | - ")


def build(crawl: Path, root: Path, tag: str) -> Path:
    data_dir = root / tag
    data_dir.mkdir(parents=True)
    score_crawl(crawl, data_dir, excluded_players=settings.excluded_players, set_current=True)
    return data_dir


def probes(data_dir: Path) -> dict[str, list[str]]:
    """Slugs and codes to build queries from, taken from one of the databases."""
    con = duckdb.connect(str(paths.read_current(data_dir)), read_only=True)
    try:
        by_runs = "SELECT g.slug FROM games g JOIN runs r ON r.game_id = g.id GROUP BY g.slug"

        def column(sql: str) -> list[str]:
            return [r[0] for r in con.execute(sql).fetchall() if r[0] and "," not in r[0]]

        return {
            "games": column(f"{by_runs} ORDER BY count(*) DESC, 1 LIMIT 8"),
            "small_games": column(f"{by_runs} ORDER BY count(*), 1 LIMIT 3"),
            "series": column(
                "SELECT s.slug FROM series s JOIN game_series gs ON gs.series_id = s.id GROUP BY s.slug "
                "ORDER BY count(*) DESC, 1 LIMIT 3"
            ),
            "platforms": column(
                "SELECT p.slug FROM platforms p JOIN runs r ON r.platform_id = p.id GROUP BY p.slug "
                "ORDER BY count(*) DESC, 1 LIMIT 4"
            ),
            "players": column(
                "SELECT p.slug FROM player_ranks r JOIN players p ON p.id = r.player_id ORDER BY r.rank LIMIT 6"
            )
            + column(
                "SELECT p.slug FROM player_ranks r JOIN players p ON p.id = r.player_id "
                "WHERE r.rank IN (40, 400, 4000) ORDER BY r.rank"
            ),
            "countries": column(
                "SELECT country FROM players WHERE country IS NOT NULL GROUP BY 1 ORDER BY count(*) DESC, 1 LIMIT 4"
            ),
            "states": column(
                "SELECT area_id FROM players WHERE area_id LIKE 'us/%' AND area_id NOT LIKE 'us/%/%' "
                "GROUP BY 1 ORDER BY count(*) DESC, 1 LIMIT 2"
            ),
        }
    finally:
        con.close()


def battery(p: dict[str, list[str]]) -> dict[str, str]:
    queries: dict[str, str] = {}

    def add(name: str, **params: str) -> None:
        queries[name] = "/api/query?" + urlencode(params, safe=",!/")

    for rt in ("pr", "runs", "records", "leaderboards", "games", "series", "dates"):
        add(f"all/{rt}", r=rt, m="300")
    for g in p["games"] + p["small_games"]:
        for rt in ("pr", "records", "leaderboards", "dates"):
            add(f"game {g}/{rt}", r=rt, g=g, m="300")
    for g in p["games"][:3]:
        add(f"game {g}/runs by top players", r="runs", g=g, u=",".join(p["players"][:2]), m="300")
    for s in p["series"]:
        for rt in ("pr", "games", "series"):
            add(f"series {s}/{rt}", r=rt, s=s, m="300")
    for pf in p["platforms"]:
        add(f"platform {pf}/pr", r="pr", p=pf, m="300")
        add(f"platform {pf}/leaderboards", r="leaderboards", p=pf, m="300")
    for u in p["players"]:
        add(f"player {u}/runs", r="runs", u=u, m="500")
        add(f"player {u}/pr", r="pr", u=u)
    if len(p["players"]) >= 3:
        add("players/runs", r="runs", u=",".join(p["players"][:3]), m="500")
        add("players/pr", r="pr", u=",".join(p["players"][:3]))
    for c in p["countries"]:
        add(f"country {c}/pr", r="pr", l=c, m="300")
        add(f"country {c}/runs", r="runs", l=c, m="300")
    for st in p["states"]:
        add(f"state {st}/pr", r="pr", l=st, m="300")
    add("continent EU/pr", r="pr", l="EU", m="300")
    add("continent NA exclude us/pr", r="pr", l="NA,!us", m="300")
    if len(p["games"]) >= 2:
        a, b = p["games"][:2]
        add("two games/pr", r="pr", g=f"{a},{b}", m="300")
        add("exclusion/pr", r="pr", g=a, p=f"!{p['platforms'][0]}" if p["platforms"] else "", m="300")
        add("game minus game/games", r="games", s=p["series"][0] if p["series"] else "", g=f"!{b}", m="300")
        if p["countries"]:
            add("game in country/pr", r="pr", g=a, l=p["countries"][0], m="300")
            add("game excluding country/pr", r="pr", g=a, l=f"!{p['countries'][0]}", m="300")
    for box, key in (("games", "games"), ("series", "series"), ("platforms", "platforms"), ("players", "players")):
        for slug in p[key][:2]:
            queries[f"suggest {box} {slug[:3]}"] = "/api/suggest?" + urlencode({"box": box, "q": slug[:3]})
    queries["suggest locations eu"] = "/api/suggest?" + urlencode({"box": "locations", "q": "eu"})
    return queries


def fetch(data_dir: Path, queries: dict[str, str]) -> dict[str, dict]:
    main.holder.data_dir = data_dir
    out: dict[str, dict] = {}
    with TestClient(main.app) as client:
        for name, url in queries.items():
            r = client.get(url)
            out[name] = {"status": r.status_code, "body": r.json() if r.status_code == 200 else r.text}
    return out


def words(cell):
    return tuple(sorted(WORDS.split(cell))) if isinstance(cell, str) else cell


def differences(a: dict, b: dict) -> list[str]:
    """What differs between two responses, ignoring the order of the words of a leaderboard name."""
    if a["status"] != b["status"]:
        return [f"status {a['status']} vs {b['status']}"]
    if a["status"] != 200:
        return [] if a["body"] == b["body"] else ["error text differs"]
    x, y = a["body"], b["body"]
    if "items" in x:  # a suggestion list
        return [] if x["items"] == y["items"] else [f"suggestions {x['items'][:3]} vs {y['items'][:3]}"]
    found = []
    for key in ("request_type", "columns", "truncated", "warnings"):
        if x[key] != y[key]:
            found.append(f"{key}: {x[key]} vs {y[key]}")
    if words(x["title"]) != words(y["title"]):
        found.append(f"title: {x['title']!r} vs {y['title']!r}")
    cols = x["columns"]
    if "Leaderboard" in cols:
        keep = [i for i, c in enumerate(cols) if c != "Rank"]
        norm = lambda rows: sorted((tuple(words(r[i]) for i in keep) for r in rows), key=repr)  # noqa: E731
        if norm(x["rows"]) != norm(y["rows"]):
            only_a = [r for r in norm(x["rows"]) if r not in norm(y["rows"])][:2]
            only_b = [r for r in norm(y["rows"]) if r not in norm(x["rows"])][:2]
            found.append(f"rows differ: {len(x['rows'])} vs {len(y['rows'])}; only A {only_a}; only B {only_b}")
    elif x["rows"] != y["rows"]:
        first = next((i for i, (p, q) in enumerate(zip(x["rows"], y["rows"], strict=False)) if p != q), None)
        found.append(
            f"rows differ: {len(x['rows'])} vs {len(y['rows'])}, first at {first}: "
            f"{x['rows'][first] if first is not None else None} vs {y['rows'][first] if first is not None else None}"
        )
    return found


def run(crawl_a: Path, crawl_b: Path, out: Path) -> int:
    """Compare what the site serves from two crawls; 0 when identical, 1 when not."""
    out.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        dir_a, dir_b = build(crawl_a, root, "a"), build(crawl_b, root, "b")
        queries = battery(probes(dir_a))
        res_a, res_b = fetch(dir_a, queries), fetch(dir_b, queries)
    failures = {name: d for name in queries if (d := differences(res_a[name], res_b[name]))}
    empty = [n for n, r in res_a.items() if r["status"] == 200 and "rows" in r["body"] and not r["body"]["rows"]]
    print(f"{len(queries)} queries, {len(queries) - len(failures)} identical, {len(failures)} differ")
    print(f"  ({len(empty)} of them returned no rows{': ' + ', '.join(empty[:5]) if empty else ''})")
    for name, found in failures.items():
        print(f"  {name}: {found[0][:300]}")
    (out / "api_differences.json").write_text(json.dumps(failures, indent=1, default=str), encoding="utf-8")
    return 1 if failures else 0


def main_cli() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("crawl_a", type=Path)
    parser.add_argument("crawl_b", type=Path)
    parser.add_argument("--out", type=Path, default=Path("data/compare"))
    args = parser.parse_args()
    return run(args.crawl_a, args.crawl_b, args.out)


if __name__ == "__main__":
    sys.exit(main_cli())
