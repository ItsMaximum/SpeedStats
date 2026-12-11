import httpx

from scraper import v1_runs
from scraper.crawl import CrawlConfig, Crawler
from scraper.src_client import CrawlError
from scraper.v1_runs import V1Runs, map_player, map_run
from scraper.writer import DbWriter
from tests.test_crawler import make_client

USER = {
    "rel": "user",
    "id": "u1",
    "names": {"international": "Alice"},
    "weblink": "https://www.speedrun.com/users/Alice",
    "location": {"country": {"code": "us"}, "region": {"code": "us/co"}},
    "name-style": {"style": "gradient", "color-from": {"dark": "#111111"}, "color-to": {"dark": "#222222"}},
}


def run(i, category="c", level=None, players=(USER,), **extra):
    return {
        "id": f"r{i:05d}",
        "game": "g",
        "category": category,
        "level": level,
        "players": {"data": list(players)},
        "times": {"realtime_t": 10 + i, "realtime_noloads_t": 0, "ingame_t": 0},
        "values": {},
        "system": {"platform": "pc"},
        "date-time": "2026-04-18T05:03:31Z",
        "submitted": "2026-04-18T05:09:57Z",
        "status": {"status": "verified", "verify-date": "2026-04-19T00:00:00Z"},
        **extra,
    }


class FakeV1:
    """A v1 /runs endpoint over a list of runs: natural order, a window limit and category/level filters."""

    def __init__(self, runs, window=1000):
        self.runs, self.window, self.requests = runs, window, 0

    def handle(self, request):
        q = dict(request.url.params)
        assert q["orderby"] == "game" and q["status"] == "verified" and q["embed"] == "players"
        self.requests += 1
        offset, size = int(q["offset"]), int(q["max"])
        if offset + size > self.window:
            return httpx.Response(400, json={"status": 400, "message": "Invalid pagination values."})
        rows = [
            r
            for r in self.runs
            if r["game"] == q["game"]
            and ("category" not in q or r["category"] == q["category"])
            and ("level" not in q or r["level"] == q["level"])
        ]
        return httpx.Response(200, json={"data": rows[offset : offset + size], "pagination": {"size": size}})


def make_v1(runs, window=1000, monkeypatch=None):
    if monkeypatch:
        monkeypatch.setattr(v1_runs, "WINDOW", window)
    fake = FakeV1(runs, window)
    client, _ = make_client(fake.handle, [])
    return fake, client, V1Runs(client)


def test_run_mapping_uses_v2_time_semantics():
    row = map_run(run(1, times={"realtime_t": 100, "realtime_noloads_t": 90, "ingame_t": 80}))
    assert (row["time"], row["time_with_loads"], row["igt"]) == (90, 100, 80)
    row = map_run(run(1, times={"realtime_t": 100, "realtime_noloads_t": 0, "ingame_t": 0}))
    assert (row["time"], row["time_with_loads"], row["igt"]) == (100, None, None)
    row = map_run(run(1, times={"realtime_t": 0, "realtime_noloads_t": 0, "ingame_t": 55}))
    assert (row["time"], row["time_with_loads"], row["igt"]) == (None, None, 55)
    assert row["date"] == 1776488611 and row["date_submitted"] == 1776488997 and row["date_verified"] == 1776556800
    assert row["player_ids"] == ["u1"] and row["lb_type"] == 3 and row["level_id"] is None


def test_run_mapping_values_guests_and_playerless_runs():
    guest = {"rel": "guest", "name": "Pika"}
    row = map_run(run(1, players=(USER, guest), values={"var1": "val1", "var2": "val2"}))
    assert row["player_ids"] == ["u1", "guest:Pika"] and row["value_ids"] == ["val1", "val2"]
    assert map_run(run(2, players=())) is None  # a deleted or banned runner: v2's boards hide the run
    plain = {"rel": "user", "id": "u2"}
    unembedded = run(3)
    unembedded["players"] = [plain, guest]  # without embed=players
    assert map_run(unembedded)["player_ids"] == ["u2", "guest:Pika"]
    assert map_run(run(4, date="x", **{"date-time": None}))["date"] is None


def test_player_mapping():
    p = map_player(USER)
    assert (p["id"], p["name"], p["url"], p["area_id"], p["is_guest"]) == ("u1", "Alice", "Alice", "us/co", False)
    assert (p["color1"], p["color2"]) == ("#111111", "#222222")
    solid = {**USER, "name-style": {"style": "solid", "color": {"dark": "#333333"}}, "location": {}}
    assert map_player(solid)["color1"] == "#333333" and map_player(solid)["color2"] is None
    same = {**USER, "name-style": {"style": "gradient", "color-from": {"dark": "#444"}, "color-to": {"dark": "#444"}}}
    assert map_player(same)["color2"] is None  # v1 reports a solid colour as a gradient of one colour
    assert map_player({**USER, "location": {"country": {"code": "jp"}}})["area_id"] == "jp"
    g = map_player({"rel": "guest", "name": "Pika"})
    assert g["id"] == "guest:Pika" and g["is_guest"] is True and g["name"] == "Pika"
    for located in ("[gb/sct]N/A", "[aq]N/A", "[]N/A"):  # v1 prefixes the guest's location; v2 does not
        assert map_player({"rel": "guest", "name": located}) == {"id": "guest:N/A", "name": "N/A", "is_guest": True}
    assert map_player({"rel": "guest", "name": "[TAS] bot"})["name"] == "[TAS] bot"
    assert map_run(run(1, players=({"rel": "guest", "name": "[us/ca]Pika"},)))["player_ids"] == ["guest:Pika"]


async def test_small_game_is_paged_in_one_scope():
    fake, client, v1 = make_v1([run(i) for i in range(450)])
    got = await v1.fetch("g", 450, {})
    assert len(got.runs) == 450 and got.fallback == [] and got.requests == 3 and fake.requests == 3
    await client.aclose()


async def test_archived_category_makes_a_whole_game_fetch_partial():
    _, client, v1 = make_v1([run(i) for i in range(50)])
    data = {"categories": [{"id": "c"}, {"id": "gone", "archived": True}]}
    assert (await v1.fetch("g", 80, data)).partial  # runCount counts runs v1 cannot list
    assert not (await v1.fetch("g", 50, {"categories": [{"id": "c"}]})).partial
    await client.aclose()


async def test_a_game_with_exactly_one_full_window_is_split_not_trusted(monkeypatch):
    runs = [run(i, category="a") for i in range(600)] + [run(1000 + i, category="b") for i in range(400)]
    fake, client, v1 = make_v1(runs, window=1000, monkeypatch=monkeypatch)
    data = {"categories": [{"id": "a"}, {"id": "b"}]}
    got = await v1.fetch("g", 1000, data)
    assert len(got.runs) == 1000 and got.fallback == []
    await client.aclose()


async def test_big_game_is_split_by_category_then_level_then_left_to_v2(monkeypatch):
    runs = (
        [run(i, category="small") for i in range(30)]
        + [run(100 + i, category="il", level=f"l{i % 2}") for i in range(300)]
        + [run(1000 + i, category="huge") for i in range(1100)]  # more than the (test) window of 1000
        + [run(5000 + i, category="ilhuge", level="l0") for i in range(1100)]
        + [run(8000 + i, category="ilhuge", level="l1") for i in range(10)]
        + [run(9000 + i, category="il", level="old") for i in range(4)]  # runs of an archived level still count
    )
    fake, client, v1 = make_v1(runs, window=1000, monkeypatch=monkeypatch)
    data = {
        "categories": [
            {"id": "small"},
            {"id": "il", "isPerLevel": True},
            {"id": "huge"},
            {"id": "ilhuge", "isPerLevel": True},
            {"id": "gone", "archived": True},
        ],
        "levels": [{"id": "l0"}, {"id": "l1"}, {"id": "old", "archived": True}],
    }
    got = await v1.fetch("g", len(runs), data)
    assert sorted(got.fallback) == [("huge", None), ("ilhuge", "l0")]
    kept = {r["category"] for r in got.runs.values()}
    assert kept == {"small", "il", "ilhuge"} and len(got.runs) == 30 + 300 + 4 + 10
    assert got.partial  # the archived category could not be fetched
    await client.aclose()


def crawler_for(handler, tmp_path, **cfg):
    client, _ = make_client(handler, [])
    writer = DbWriter(tmp_path / "crawl.duckdb")
    writer.start()
    return Crawler(client, writer, CrawlConfig(**cfg)), writer, client


def server(v1_runs_list, run_count, *, v1_status=200, board_runs=None, window=10_000):
    fake = FakeV1(v1_runs_list, window)
    calls = {"v2_boards": 0}

    def handler(request):
        if "/api/v1/" in str(request.url):
            if v1_status != 200:
                return httpx.Response(v1_status, json={"status": v1_status})
            return fake.handle(request)
        endpoint = request.url.path.rsplit("/", 1)[-1]
        if endpoint == "GetGameData":
            game = {"id": "g", "name": "Game", "url": "game"}
            if run_count is not None:
                game["runCount"] = str(run_count)
            body = {"game": game, "categories": [{"id": "c", "name": "Any%"}], "platforms": []}
            return httpx.Response(200, json=body)
        assert endpoint == "GetGameLeaderboard2"
        calls["v2_boards"] += 1
        body = {"pagination": {"pages": "1"}, "runList": board_runs or [], "playerList": []}
        return httpx.Response(200, json=body)

    return handler, fake, calls


async def test_crawl_game_stores_v1_runs_players_and_checks_the_count(tmp_path):
    guest = {"rel": "guest", "name": "Pika"}
    runs = [run(i, players=(USER,)) for i in range(5)] + [run(5, players=(USER, guest)), run(6, players=())]
    handler, fake, calls = server(runs, run_count=7)
    crawler, writer, client = crawler_for(handler, tmp_path, excluded_categories={"skipped"})
    await crawler.crawl_game("g")
    await writer.drain()
    con = writer.con
    assert con.execute("SELECT count(*) FROM raw_runs WHERE lb_type = 3").fetchone() == (
        6,
    )  # the playerless one is out
    assert con.execute("SELECT id, is_guest, color1, area_id FROM raw_players ORDER BY id").fetchall() == [
        ("guest:Pika", True, None, None),
        ("u1", False, "#111111", "us/co"),
    ]
    assert con.execute("SELECT status, runs FROM crawl_checkpoint").fetchone() == ("done", 6)
    assert calls["v2_boards"] == 0
    await writer.close()
    await client.aclose()


async def test_a_game_without_runs_makes_no_v1_request(tmp_path):
    handler, fake, calls = server([], run_count=0)
    crawler, writer, client = crawler_for(handler, tmp_path)
    await crawler.crawl_game("g")
    await writer.drain()
    assert fake.requests == 0 and writer.con.execute("SELECT status FROM crawl_checkpoint").fetchone() == ("done",)
    await writer.close()
    await client.aclose()


async def test_v1_coming_up_short_is_fetched_again_then_falls_back_to_v2(tmp_path):
    board = [
        {"id": "b1", "gameId": "g", "categoryId": "c", "time": "9s", "playerIds": ["p"]},
    ]
    handler, fake, calls = server([run(i) for i in range(10)], run_count=50, board_runs=board)
    crawler, writer, client = crawler_for(handler, tmp_path)
    await crawler.crawl_game("g")
    await writer.drain()
    assert fake.requests == 2  # the first pass and one retry
    assert calls["v2_boards"] == 1
    assert writer.con.execute("SELECT run_id, lb_type FROM raw_runs").fetchall() == [("b1", 2)]
    await writer.close()
    await client.aclose()


async def test_small_drift_between_runcount_and_v1_is_tolerated(tmp_path):
    handler, fake, calls = server([run(i) for i in range(2000)], run_count=2001)  # one run verified since
    crawler, writer, client = crawler_for(handler, tmp_path)
    await crawler.crawl_game("g")
    await writer.drain()
    assert calls["v2_boards"] == 0 and writer.con.execute("SELECT count(*) FROM raw_runs").fetchone() == (2000,)
    await writer.close()
    await client.aclose()


async def test_a_game_v1_does_not_know_falls_back_to_v2(tmp_path):
    board = [{"id": "b1", "gameId": "g", "categoryId": "c", "time": "9s", "playerIds": ["p"]}]
    handler, fake, calls = server([], run_count=3, v1_status=404, board_runs=board)
    crawler, writer, client = crawler_for(handler, tmp_path)
    await crawler.crawl_game("g")
    await writer.drain()
    assert calls["v2_boards"] == 1 and writer.con.execute("SELECT status FROM crawl_checkpoint").fetchone() == ("done",)
    await writer.close()
    await client.aclose()


async def test_oversized_board_goes_through_v2_while_the_rest_stays_on_v1(tmp_path, monkeypatch):
    monkeypatch.setattr(v1_runs, "WINDOW", 1000)
    runs = [run(i, category="c") for i in range(1100)]
    board = [{"id": f"b{i}", "gameId": "g", "categoryId": "c", "time": "9s", "playerIds": ["p"]} for i in range(3)]
    handler, fake, calls = server(runs, run_count=1100, board_runs=board, window=1000)
    crawler, writer, client = crawler_for(handler, tmp_path)
    await crawler.crawl_game("g")
    await writer.drain()
    assert calls["v2_boards"] == 1
    assert writer.con.execute("SELECT lb_type, count(*) FROM raw_runs GROUP BY 1").fetchall() == [(2, 3)]
    await writer.close()
    await client.aclose()


def test_crawl_error_is_the_base_of_what_triggers_the_fallback():
    from scraper.src_client import ClientError, NotFound

    assert issubclass(NotFound, CrawlError) and issubclass(ClientError, CrawlError)
