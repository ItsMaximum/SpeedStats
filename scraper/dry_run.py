"""A dry run of the v1 runs fetcher at full scale: nothing is published.

1. crawl every game through v1 (the new weekly path), the way the weekly job would;
2. crawl a sample of the games through v1 *and* through v2 right now, so that nothing but the API differs, and
   require that the two agree exactly (runs, players, and what the site serves);
3. compare the full v1 crawl with the crawl behind the live data. They are weeks apart, so this is informational:
   runs and players change in between. It shows coverage (no missing games or boards).
"""

from __future__ import annotations

import logging
import random
from pathlib import Path

import duckdb

from speedstats import paths

log = logging.getLogger("speedstats.dry_run")

BIG = 10_000


def pick_sample(crawl: Path, size: int, seed: int = 1, extra: list[str] | None = None) -> list[str]:
    """Game ids, stratified by size: a few of the games with 10,000+ runs (they take the splitting path and are the
    slowest to fetch through v2), then medium, small and empty games, and any `extra` ids."""
    con = duckdb.connect(str(crawl), read_only=True)
    try:
        rows = con.execute(
            "SELECT game_id, runs FROM crawl_checkpoint WHERE status = 'done' ORDER BY game_id"
        ).fetchall()
    finally:
        con.close()
    rng = random.Random(seed)
    strata = [
        ([g for g, n in rows if n >= BIG], 15),
        ([g for g, n in rows if 1_000 <= n < BIG], size // 5),
        ([g for g, n in rows if 100 <= n < 1_000], size * 2 // 5),
        ([g for g, n in rows if 0 < n < 100], size * 3 // 10),
        ([g for g, n in rows if n == 0], size // 20),
    ]
    sample: list[str] = []
    for ids, count in strata:
        sample += rng.sample(ids, min(count, len(ids)))
    return sorted(set(sample) | set(extra or []))


def live_crawl(data_dir: Path) -> Path | None:
    """The crawl file the live data was made from, if it is still on disk."""
    live = paths.read_current(data_dir)
    if live is None:
        return None
    path = paths.crawl_path(data_dir, live.stem.removeprefix("speedstats-"))
    return path if path.exists() else None
