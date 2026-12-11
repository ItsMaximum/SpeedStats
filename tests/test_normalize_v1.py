"""How normalize.sql treats runs from the v1 API: the runs v2's boards leave out, and the v2 time slots."""

import duckdb
import pytest

from scraper.score import normalize

NOW = "TIMESTAMP '2026-12-01'"


@pytest.fixture
def con():
    con = duckdb.connect()
    con.execute("CREATE TABLE raw_meta (key VARCHAR, value VARCHAR)")  # created by the writer in real crawls
    from scraper.score import sql_text

    con.execute(sql_text("raw_schema.sql"))
    con.execute(
        f"INSERT INTO raw_categories (id, game_id, name, time_direction, seen_at) VALUES ('c', 'g', 'Any%', 0, {NOW})"
    )
    con.execute("INSERT INTO crawl_checkpoint (game_id, status) VALUES ('g', 'done')")
    con.execute(f"INSERT INTO raw_players (id, name, seen_at, is_guest) VALUES ('p', 'Alice', {NOW}, false)")
    return con


def game(con, default_timer=0, load_times=False, emulator=1, valid_timers=1):
    con.execute(
        "INSERT INTO raw_games (id, name, url, default_timer, seen_at, load_times, emulator, valid_timers) "
        f"VALUES ('g', 'Game', 'g', {default_timer}, {NOW}, {load_times}, {emulator}, {valid_timers})"
    )


def sql(value):
    return "NULL" if value is None else str(value)


def add_run(con, run_id, values=(), time=10.0, twl=None, igt=None, emulated=False):
    vals = "[" + ",".join(f"'{v}'" for v in values) + "]::VARCHAR[]"
    con.execute(
        "INSERT INTO raw_runs (ord, run_id, game_id, category_id, value_ids, player_ids, time, time_with_loads, igt, "
        f"lb_type, emulated) VALUES ({hash(run_id) % 10_000}, '{run_id}', 'g', 'c', {vals}, ['p'], "
        f"{sql(time)}, {sql(twl)}, {sql(igt)}, 3, {emulated})"
    )


def subcategory(con, variable="v", values=(("a", False), ("b", False)), archived=False, scope=-1):
    con.execute(
        "INSERT INTO raw_variables (id, game_id, name, is_subcategory, archived, seen_at, position, category_scope, "
        f"level_scope, scope_category_id) VALUES ('{variable}', 'g', 'Var', true, {archived}, {NOW}, 1, {scope}, -2, "
        f"{'NULL' if scope == -1 else chr(39) + 'c' + chr(39)})"
    )
    for value, value_archived in values:
        con.execute(
            "INSERT INTO raw_values (id, variable_id, game_id, name, seen_at, archived) "
            f"VALUES ('{value}', '{variable}', 'g', 'Value {value}', {NOW}, {value_archived})"
        )


def kept(con):
    normalize(con)
    return {r[0] for r in con.execute("SELECT run_id FROM runs_d").fetchall()}


def test_runs_without_a_live_value_of_a_subcategory_have_no_board(con):
    game(con)
    subcategory(con, values=(("a", False), ("old", True)))
    add_run(con, "ok", ["a"])
    add_run(con, "no_value")
    add_run(con, "archived_value", ["old"])
    assert kept(con) == {"ok"}


def test_archived_subcategory_variables_and_plain_variables_do_not_hide_runs(con):
    game(con)
    subcategory(con, "gone", values=(("x", True),), archived=True)
    con.execute(
        "INSERT INTO raw_variables (id, game_id, name, is_subcategory, archived, seen_at, category_scope, level_scope) "
        f"VALUES ('plain', 'g', 'P', false, false, {NOW}, -1, -2)"
    )
    con.execute(
        "INSERT INTO raw_values (id, variable_id, game_id, name, seen_at, archived) "
        f"VALUES ('q', 'plain', 'g', 'Q', {NOW}, true)"
    )
    add_run(con, "r1", ["x"])
    add_run(con, "r2", ["q"])
    add_run(con, "r3")
    assert kept(con) == {"r1", "r2", "r3"}


def test_variable_scope_limits_which_runs_need_a_value(con):
    game(con)
    subcategory(con, scope=1)  # only for category c
    con.execute(
        "INSERT INTO raw_categories (id, game_id, name, time_direction, seen_at) "
        f"VALUES ('other', 'g', 'Other', 0, {NOW})"
    )
    add_run(con, "in_c")
    add_run(con, "elsewhere")
    con.execute("UPDATE raw_runs SET category_id = 'other' WHERE run_id = 'elsewhere'")
    assert kept(con) == {"elsewhere"}


def test_crawls_without_scope_information_are_left_alone(con):
    game(con)
    con.execute(
        f"INSERT INTO raw_variables (id, game_id, name, is_subcategory, seen_at) VALUES ('v', 'g', 'V', true, {NOW})"
    )
    add_run(con, "r1")
    assert kept(con) == {"r1"}


def test_orphaned_runs_are_dropped(con):
    game(con, emulator=-1, valid_timers=1)
    add_run(con, "real")
    add_run(con, "emulated", emulated=True)
    add_run(con, "igt_only", time=None, igt=5.0)
    assert kept(con) == {"real"}


@pytest.mark.parametrize("emulator, shown", [(-1, False), (0, False), (1, True)])
def test_emulated_runs_follow_the_games_emulator_setting(con, emulator, shown):
    game(con, emulator=emulator)  # 0: v2's boards hide emulated runs unless asked (Mario Party 3)
    add_run(con, "real")
    add_run(con, "emulated", emulated=True)
    assert kept(con) == ({"real", "emulated"} if shown else {"real"})


def test_a_real_time_only_run_on_a_with_loads_game_is_the_with_loads_time(con):
    game(con, default_timer=1, load_times=True, valid_timers=3)
    add_run(con, "rta_only", time=100.0)
    add_run(con, "both", time=90.0, twl=100.0)
    normalize(con)
    assert con.execute("SELECT run_id, time, time_with_loads FROM runs_d ORDER BY run_id").fetchall() == [
        ("both", 90.0, 100.0),
        ("rta_only", None, 100.0),
    ]
    assert con.execute("SELECT run_id, missing_primary FROM scored_input ORDER BY run_id").fetchall() == [
        ("both", False),
        ("rta_only", False),
    ]


def test_v1_runs_are_ordered_like_a_v2_board_for_ties(con):
    game(con)
    for rid, t in (("slow", 20.0), ("fast", 10.0), ("mid", 15.0)):
        add_run(con, rid, time=t)
    con.execute("UPDATE raw_runs SET date = 100, date_submitted = 200")
    normalize(con)
    order = [r[0] for r in con.execute("SELECT run_id FROM scored_input ORDER BY ord").fetchall()]
    assert order == ["fast", "mid", "slow"]
