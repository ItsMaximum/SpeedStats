"""Single writer for the crawl database. Producers enqueue rows; a background task flushes them in batches,
each flush being one transaction in FIFO order, so a game's checkpoint row can never land before its runs."""

from __future__ import annotations

import asyncio
import logging
import time
from collections import defaultdict
from datetime import UTC, datetime
from pathlib import Path

import duckdb
import pyarrow as pa

from scraper.score import sql_text

log = logging.getLogger("speedstats.writer")

FLUSH_ROWS = 20_000
FLUSH_SECONDS = 2.0
CHECKPOINT_SECONDS = 300.0

TS = pa.timestamp("us")
STR = pa.string()

# Arrow types for the rows each table receives; rows are inserted by column name (see raw_schema.sql).
SCHEMAS: dict[str, pa.Schema] = {
    "raw_series": pa.schema([("id", STR), ("name", STR), ("url", STR), ("seen_at", TS)]),
    "raw_game_list": pa.schema([("id", STR), ("name", STR), ("url", STR), ("seen_at", TS)]),
    "raw_game_series": pa.schema([("game_id", STR), ("series_id", STR), ("seen_at", TS)]),
    "raw_games": pa.schema(
        [
            ("id", STR),
            ("name", STR),
            ("url", STR),
            ("default_timer", pa.int8()),
            ("load_times", pa.bool_()),
            ("emulator", pa.int8()),
            ("valid_timers", pa.int32()),
            ("seen_at", TS),
        ]
    ),
    "raw_categories": pa.schema(
        [
            ("id", STR),
            ("game_id", STR),
            ("name", STR),
            ("time_direction", pa.int8()),
            ("archived", pa.bool_()),
            ("seen_at", TS),
        ]
    ),
    "raw_levels": pa.schema([("id", STR), ("game_id", STR), ("name", STR), ("archived", pa.bool_()), ("seen_at", TS)]),
    "raw_variables": pa.schema(
        [
            ("id", STR),
            ("game_id", STR),
            ("name", STR),
            ("is_subcategory", pa.bool_()),
            ("archived", pa.bool_()),
            ("position", pa.int32()),
            ("category_scope", pa.int32()),
            ("level_scope", pa.int32()),
            ("scope_category_id", STR),
            ("scope_level_id", STR),
            ("seen_at", TS),
        ]
    ),
    "raw_values": pa.schema(
        [("id", STR), ("variable_id", STR), ("game_id", STR), ("name", STR), ("archived", pa.bool_()), ("seen_at", TS)]
    ),
    "raw_platforms": pa.schema([("id", STR), ("name", STR), ("url", STR), ("seen_at", TS)]),
    "raw_areas": pa.schema(
        [
            ("id", STR),
            ("name", STR),
            ("full_name", STR),
            ("lb_name", STR),
            ("lb_flag", STR),
            ("parent_id", STR),
            ("seen_at", TS),
        ]
    ),
    "raw_colors": pa.schema([("id", STR), ("name", STR), ("dark", STR), ("light", STR), ("seen_at", TS)]),
    "raw_players": pa.schema(
        [
            ("id", STR),
            ("name", STR),
            ("url", STR),
            ("area_id", STR),
            ("color1_id", STR),
            ("color2_id", STR),
            ("color1", STR),
            ("color2", STR),
            ("is_guest", pa.bool_()),
            ("seen_at", TS),
        ]
    ),
    "raw_runs": pa.schema(
        [
            ("ord", pa.int64()),
            ("run_id", STR),
            ("game_id", STR),
            ("category_id", STR),
            ("level_id", STR),
            ("value_ids", pa.list_(STR)),
            ("player_ids", pa.list_(STR)),
            ("platform_id", STR),
            ("time", pa.float64()),
            ("time_with_loads", pa.float64()),
            ("igt", pa.float64()),
            ("date", pa.int64()),
            ("date_submitted", pa.int64()),
            ("date_verified", pa.int64()),
            ("emulated", pa.bool_()),
            ("lb_type", pa.int8()),
        ]
    ),
    "crawl_checkpoint": pa.schema(
        [("game_id", STR), ("status", STR), ("runs", pa.int32()), ("error", STR), ("finished_at", TS)]
    ),
}


def now() -> datetime:
    return datetime.now(UTC).replace(tzinfo=None)


class DbWriter:
    def __init__(self, path: Path, queue_size: int = 500):
        self.path = path
        self.con = duckdb.connect(str(path))
        self.con.execute(sql_text("raw_schema.sql"))
        self._queue: asyncio.Queue[tuple[str, list[dict]] | None] = asyncio.Queue(maxsize=queue_size)
        self._task: asyncio.Task | None = None
        self._ord = self.con.execute("SELECT coalesce(max(ord), -1) + 1 FROM raw_runs").fetchone()[0]
        self.rows_written: dict[str, int] = defaultdict(int)

    def next_ord(self) -> int:
        self._ord += 1
        return self._ord - 1

    # -- sync helpers (setup / bookkeeping outside the flush loop) ---------------------------------------------

    def get_meta(self, key: str) -> str | None:
        row = self.con.execute("SELECT value FROM crawl_meta WHERE key = ?", [key]).fetchone()
        return row[0] if row else None

    def set_meta(self, key: str, value: str) -> None:
        self.con.execute("INSERT OR REPLACE INTO crawl_meta VALUES (?, ?)", [key, value])

    # -- async producer API -----------------------------------------------------------------------------------

    def start(self) -> None:
        self._task = asyncio.create_task(self._run(), name="db-writer")

    async def put(self, table: str, rows: list[dict]) -> None:
        if rows:
            await self._queue.put((table, rows))

    async def drain(self) -> None:
        """Wait until everything queued so far is committed."""
        await self._queue.join()

    async def close(self) -> None:
        await self._queue.put(None)
        if self._task:
            await self._task
        self.con.execute("CHECKPOINT")
        self.con.close()

    # -- flush loop -------------------------------------------------------------------------------------------

    async def _run(self) -> None:
        pending: list[tuple[str, list[dict]]] = []
        pending_rows = 0
        last_flush = time.monotonic()
        last_checkpoint = last_flush
        stop = False
        while not stop:
            timeout = max(0.05, FLUSH_SECONDS - (time.monotonic() - last_flush))
            try:
                item = await asyncio.wait_for(self._queue.get(), timeout)
            except TimeoutError:
                item = "timeout"
            if item is None:
                stop = True
            elif item != "timeout":
                pending.append(item)
                pending_rows += len(item[1])
            if pending and (stop or pending_rows >= FLUSH_ROWS or time.monotonic() - last_flush >= FLUSH_SECONDS):
                batch, pending, n = pending, [], pending_rows
                pending_rows = 0
                await asyncio.to_thread(self._flush, batch)
                for _ in batch:
                    self._queue.task_done()
                last_flush = time.monotonic()
                if last_flush - last_checkpoint > CHECKPOINT_SECONDS:
                    await asyncio.to_thread(self.con.execute, "CHECKPOINT")
                    last_checkpoint = last_flush
                log.debug("flushed %d rows", n)
            if item is None or item == "timeout":
                continue
        # mark the sentinel done too
        self._queue.task_done()

    def _flush(self, batch: list[tuple[str, list[dict]]]) -> None:
        grouped: dict[str, list[dict]] = defaultdict(list)
        order: list[str] = []
        for table, rows in batch:
            if table not in grouped:
                order.append(table)
            grouped[table].extend(rows)
        self.con.execute("BEGIN")
        try:
            for table in order:
                rows = grouped[table]
                arrow = pa.Table.from_pylist(rows, schema=SCHEMAS[table])
                self.con.register("_batch", arrow)
                verb = "INSERT OR REPLACE" if table == "crawl_checkpoint" else "INSERT"
                self.con.execute(f"{verb} INTO {table} BY NAME SELECT * FROM _batch")
                self.con.unregister("_batch")
                self.rows_written[table] += len(rows)
            self.con.execute("COMMIT")
        except Exception:
            self.con.execute("ROLLBACK")
            raise
