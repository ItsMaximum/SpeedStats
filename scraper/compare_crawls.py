"""Compare two crawl databases run by run, e.g. one made with --runs-source v1 and one with v2 of the same games:

    uv run python -m scraper.compare_crawls data/work/crawl-A.duckdb data/work/crawl-B.duckdb --out data/compare

Both are normalized the way scoring does, then every run (by id) is compared on what scoring uses: the board it is
on, the time that counts, its dates, platform and players, and the players' names, locations and colours. Mismatches
are written as CSV files to --out and summarized; the exit code is 1 if any run or player differs, except:

* subcategory order: the words of a board name may come in a different order, so boards are compared by the set of
  subcategory values (v1 lists them by variable position, v2 in an order with no rule we can reproduce);
* city level: v1 knows a player's country and region, not their city, so locations are compared to region level;
* runs submitted or verified after --cutoff (default: the start of the earlier crawl) are reported as drift.
"""

from __future__ import annotations

import argparse
import sys
import tempfile
from pathlib import Path

import duckdb

from scraper.score import configure, normalize

TIME_TOLERANCE = 1e-6


def prepare(crawl: Path, parquet_dir: Path, tag: str) -> tuple[Path, Path, Path, int]:
    """Normalize `crawl` and export the comparable tables as parquet; returns (runs, players, boards, started_at)."""
    con = duckdb.connect(str(crawl))
    configure(con, tmp=parquet_dir / f"tmp-{tag}")
    try:
        started = con.execute("SELECT value FROM crawl_meta WHERE key = 'started_at'").fetchone()
        normalize(con)
        con.execute(
            """
            CREATE OR REPLACE TEMP TABLE cmp_subs AS
            SELECT run_id, string_agg(value_id, ',' ORDER BY value_id) AS subs
            FROM (SELECT run_id, unnest(value_ids) AS value_id FROM runs_d) u
            JOIN subcat_values sv ON sv.id = u.value_id
            GROUP BY run_id;

            CREATE OR REPLACE TEMP TABLE cmp_sig AS
            SELECT u.run_id,
                   string_agg(CASE WHEN p.is_guest THEN 'G:' || p.name ELSE u.pid END, '|' ORDER BY u.pos) AS sig
            FROM (SELECT run_id, unnest(player_ids) AS pid, generate_subscripts(player_ids, 1) AS pos
                  FROM scored_input) u
            LEFT JOIN players_d p ON p.id = u.pid
            GROUP BY u.run_id;

            CREATE OR REPLACE TEMP TABLE cmp_runs AS
            SELECT s.run_id, s.game_id,
                   r.game_id || '/' || r.category_id || '/' || coalesce(r.level_id, '') || '/'
                       || coalesce(sub.subs, '') AS board,
                   s.leaderboard_name, s.is_reverse, s.is_level_run, s.missing_primary,
                   round(s.t, 6) AS t, s.date, s.date_submitted, s.platform_id,
                   sig.sig AS players, r.date_verified
            FROM scored_input s
            JOIN runs_d r USING (run_id)
            LEFT JOIN cmp_subs sub USING (run_id)
            LEFT JOIN cmp_sig sig USING (run_id);

            CREATE OR REPLACE TEMP TABLE cmp_players AS
            SELECT id, name, url,
                   nullif(
                       concat_ws('/', nullif(split_part(area_id, '/', 1), ''), nullif(split_part(area_id, '/', 2), '')),
                       ''
                   ) AS region,
                   country, flag, lower(color1) AS color1,
                   CASE WHEN lower(color2) = lower(color1) THEN NULL ELSE lower(color2) END AS color2
            FROM players_d
            WHERE NOT is_guest AND id IN (SELECT unnest(player_ids) FROM runs_d);

            CREATE OR REPLACE TEMP TABLE cmp_boards AS
            SELECT board, any_value(leaderboard_name) AS name, count(*) AS runs FROM cmp_runs GROUP BY board;
            """
        )
        paths_out = []
        for table in ("cmp_runs", "cmp_players", "cmp_boards"):
            target = parquet_dir / f"{tag}-{table}.parquet"
            con.execute(f"COPY {table} TO '{target.as_posix()}' (FORMAT PARQUET)")
            paths_out.append(target)
    finally:
        con.close()
    started_at = int(duckdb.sql(f"SELECT epoch(TIMESTAMP '{started[0]}')").fetchone()[0]) if started else 0
    return paths_out[0], paths_out[1], paths_out[2], started_at


def compare(a: tuple[Path, Path, Path], b: tuple[Path, Path, Path], cutoff: int, out: Path) -> int:
    out.mkdir(parents=True, exist_ok=True)
    con = duckdb.connect()
    con.execute(f"CREATE VIEW ra AS SELECT * FROM read_parquet('{a[0].as_posix()}')")
    con.execute(f"CREATE VIEW rb AS SELECT * FROM read_parquet('{b[0].as_posix()}')")
    con.execute(f"CREATE VIEW pa AS SELECT * FROM read_parquet('{a[1].as_posix()}')")
    con.execute(f"CREATE VIEW pb AS SELECT * FROM read_parquet('{b[1].as_posix()}')")
    con.execute(f"CREATE VIEW ba AS SELECT * FROM read_parquet('{a[2].as_posix()}')")
    con.execute(f"CREATE VIEW bb AS SELECT * FROM read_parquet('{b[2].as_posix()}')")
    failures = 0

    def report(title: str, query: str, hard: bool = True, file: str | None = None) -> None:
        nonlocal failures
        rows = con.execute(query).fetchall()
        cols = [d[0] for d in con.description]
        status = "ok" if not rows else ("DIFFERS" if hard else "info")
        print(f"{title}: {len(rows)} {status}")
        if rows:
            if hard:
                failures += 1
            for row in rows[:5]:
                print("    ", dict(zip(cols, row, strict=True)))
            if file:
                con.execute(f"COPY ({query}) TO '{(out / file).as_posix()}' (HEADER, DELIMITER ',')")

    n_a, n_b = (con.execute(f"SELECT count(*) FROM {v}").fetchone()[0] for v in ("ra", "rb"))
    n_both = con.execute("SELECT count(*) FROM ra JOIN rb USING (run_id)").fetchone()[0]
    print(f"runs: A {n_a:,}  B {n_b:,}  in both {n_both:,}  (cutoff {cutoff})")

    # a run submitted or verified after the cutoff may legitimately exist in only the newer crawl
    only_a = "SELECT ra.* FROM ra ANTI JOIN rb USING (run_id)"
    only_b = f"""SELECT rb.* FROM rb ANTI JOIN ra USING (run_id)
                 WHERE NOT (coalesce(rb.date_submitted, 0) > {cutoff} OR coalesce(rb.date_verified, 0) > {cutoff})"""
    drift_b = f"""SELECT rb.* FROM rb ANTI JOIN ra USING (run_id)
                  WHERE coalesce(rb.date_submitted, 0) > {cutoff} OR coalesce(rb.date_verified, 0) > {cutoff}"""
    report("runs only in A", only_a, file="runs_only_a.csv")
    report("runs only in B", only_b, file="runs_only_b.csv")
    report("runs only in B, submitted or verified since the cutoff", drift_b, hard=False)

    for title, column, differs in (
        ("board (game, category, level, subcategory values)", "board", "ra.board IS DISTINCT FROM rb.board"),
        ("is_reverse", "is_reverse", "ra.is_reverse IS DISTINCT FROM rb.is_reverse"),
        ("is_level_run", "is_level_run", "ra.is_level_run IS DISTINCT FROM rb.is_level_run"),
        ("missing_primary", "missing_primary", "ra.missing_primary IS DISTINCT FROM rb.missing_primary"),
        ("time", "t", f"abs(coalesce(ra.t, -1) - coalesce(rb.t, -1)) > {TIME_TOLERANCE}"),
        ("date", "date", "ra.date IS DISTINCT FROM rb.date"),
        ("date_submitted", "date_submitted", "ra.date_submitted IS DISTINCT FROM rb.date_submitted"),
        ("platform", "platform_id", "ra.platform_id IS DISTINCT FROM rb.platform_id"),
        ("players", "players", "ra.players IS DISTINCT FROM rb.players"),
    ):
        report(
            f"runs differing in {title}",
            f"""SELECT run_id, ra.{column} AS a, rb.{column} AS b, ra.leaderboard_name AS name_a,
                       rb.leaderboard_name AS name_b
                FROM ra JOIN rb USING (run_id) WHERE {differs}""",
            file=f"runs_diff_{column}.csv",
        )

    print()
    n_pa, n_pb = (con.execute(f"SELECT count(*) FROM {v}").fetchone()[0] for v in ("pa", "pb"))
    n_pboth = con.execute("SELECT count(*) FROM pa JOIN pb USING (id)").fetchone()[0]
    print(f"players (not guests): A {n_pa:,}  B {n_pb:,}  in both {n_pboth:,}")
    for column in ("name", "url", "region", "country", "flag", "color1", "color2"):
        report(
            f"players differing in {column}",
            f"SELECT id, pa.{column} AS a, pb.{column} AS b FROM pa JOIN pb USING (id) "
            f"WHERE pa.{column} IS DISTINCT FROM pb.{column}",
            file=f"players_diff_{column}.csv",
        )

    print()
    report(
        "boards only in A (by game, category, level and subcategory values)",
        "SELECT * FROM ba ANTI JOIN bb USING (board)",
        file="boards_only_a.csv",
    )
    report("boards only in B", "SELECT * FROM bb ANTI JOIN ba USING (board)", file="boards_only_b.csv")
    report(
        "boards with a different run count",
        "SELECT board, ba.name AS name_a, ba.runs AS runs_a, bb.runs AS runs_b FROM ba JOIN bb USING (board) "
        "WHERE ba.runs <> bb.runs",
        hard=False,
        file="boards_run_counts.csv",
    )
    print("\nPASS" if failures == 0 else f"\n{failures} difference group(s); CSV files are in {out}")
    return 1 if failures else 0


def run(crawl_a: Path, crawl_b: Path, out: Path, cutoff: int | None = None) -> int:
    """Compare two crawls; 0 when they agree, 1 when not. `cutoff` defaults to the start of the earlier crawl."""
    with tempfile.TemporaryDirectory() as tmp:
        work = Path(tmp)
        runs_a, players_a, boards_a, started_a = prepare(crawl_a, work, "a")
        runs_b, players_b, boards_b, started_b = prepare(crawl_b, work, "b")
        cutoff = cutoff if cutoff is not None else min((s for s in (started_a, started_b) if s), default=0)
        return compare((runs_a, players_a, boards_a), (runs_b, players_b, boards_b), cutoff, out)


def main() -> int:
    sys.stdout.reconfigure(encoding="utf-8")
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("crawl_a", type=Path)
    parser.add_argument("crawl_b", type=Path)
    parser.add_argument("--out", type=Path, default=Path("data/compare"))
    parser.add_argument("--cutoff", type=int, help="unix time; runs newer than this may exist in only one crawl")
    args = parser.parse_args()
    return run(args.crawl_a, args.crawl_b, args.out, args.cutoff)


if __name__ == "__main__":
    sys.exit(main())
