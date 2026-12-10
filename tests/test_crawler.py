import asyncio
import json

import httpx
import pytest

from scraper.proxy_pool import ProxyPool
from scraper.src_client import API_URI, CrawlError, NotFound, SrcClient, encode_params
from scraper.writer import DbWriter


def make_client(handler, apps, per_proxy=1, max_attempts=6):
    pool = ProxyPool.build(apps, per_proxy)
    client = SrcClient(pool, max_attempts=max_attempts, timeout=5, transient_delay=0.01)
    client._client = httpx.AsyncClient(transport=httpx.MockTransport(handler), base_url="")
    return client, pool


def test_encode_params_matches_site_encoding():
    assert encode_params({"gameId": "j1llwz1g"}) == "eyJnYW1lSWQiOiJqMWxsd3oxZyJ9"
    assert "=" not in encode_params({"page": 2, "params": {"a": 1}})


async def test_rate_limited_proxy_is_skipped_and_request_succeeds_elsewhere():
    hits = []

    def handler(request: httpx.Request) -> httpx.Response:
        host = request.url.host
        hits.append(host)
        if host.startswith("bad"):
            return httpx.Response(429, headers={"Retry-After": "600"})
        return httpx.Response(200, json={"ok": True, "via": host})

    client, pool = make_client(handler, ["bad", "good"])
    out = await client.request("GetStaticData")
    assert out["ok"]
    assert "good.herokuapp.com" in hits[-1]
    bad = next(p for p in pool.proxies if p.app == "bad")
    assert bad.rate_limited == 1 and bad.available_at > 0
    # the rate-limited proxy is not used again while backing off
    for _ in range(3):
        await client.request("GetStaticData")
    assert all(h.startswith("good") for h in hits[hits.index("good.herokuapp.com") :])
    await client.aclose()


async def test_transient_errors_retry_then_give_up():
    calls = 0

    def handler(request):
        nonlocal calls
        calls += 1
        return httpx.Response(503)

    client, _ = make_client(handler, [], max_attempts=3)
    with pytest.raises(CrawlError):
        await client.request("GetGameData", {"gameId": "x"})
    assert calls == 3
    await client.aclose()


async def test_a_dropped_http2_connection_is_retried():
    import h2.exceptions

    calls = []

    def handler(request):
        calls.append(1)
        if len(calls) == 1:
            raise h2.exceptions.ProtocolError("Invalid input in state ConnectionState.CLOSED")
        return httpx.Response(200, json={"ok": True})

    client, _ = make_client(handler, [])
    assert await client.request("GetGameData", {"gameId": "g"}) == {"ok": True}
    assert len(calls) == 2
    await client.aclose()


async def test_404_is_not_retried():
    calls = 0

    def handler(request):
        nonlocal calls
        calls += 1
        return httpx.Response(404)

    client, _ = make_client(handler, [])
    with pytest.raises(NotFound):
        await client.get_game_data("nope")
    assert calls == 1
    await client.aclose()


async def test_leaderboard_request_and_page():
    sent = []

    def handler(request):
        assert request.url.path.endswith("GetGameLeaderboard2")
        sent.append(json.loads(__import__("base64").urlsafe_b64decode(request.url.params["_r"] + "==")))
        return httpx.Response(
            200, json={"playerList": [{"id": "p"}], "runList": [{"id": "r"}], "pagination": {"pages": "2"}}
        )

    client, _ = make_client(handler, [])
    page = await client.get_leaderboard("g", "c", 1)
    await client.get_leaderboard("g", "c", 3, "lv")
    assert page.pages == 2 and page.runs == [{"id": "r"}] and page.players == [{"id": "p"}]
    assert sent[0]["params"] == {"gameId": "g", "categoryId": "c", "obsolete": 1, "video": 0, "verified": 1}
    assert sent[1]["params"]["levelId"] == "lv" and sent[1]["page"] == 3
    await client.aclose()


async def test_direct_mode_url_and_proxy_url():
    seen = []

    def handler(request):
        seen.append(str(request.url))
        return httpx.Response(200, json={})

    client, _ = make_client(handler, [])
    await client.request("GetStaticData")
    assert seen[-1].startswith(API_URI + "GetStaticData?_r=")
    client, _ = make_client(handler, ["proxy-a"])
    await client.request("GetStaticData")
    assert seen[-1].startswith("https://proxy-a.herokuapp.com/" + API_URI + "GetStaticData")
    await client.aclose()


async def test_writer_commits_in_fifo_order_and_resumes_ord(tmp_path):
    path = tmp_path / "crawl.duckdb"
    writer = DbWriter(path)
    writer.start()
    ords = [writer.next_ord() for _ in range(3)]
    await writer.put(
        "raw_runs",
        [
            {
                "ord": o,
                "run_id": f"r{o}",
                "game_id": "g",
                "category_id": "c",
                "level_id": None,
                "value_ids": [],
                "player_ids": ["p"],
                "platform_id": None,
                "time": 1.0,
                "time_with_loads": None,
                "igt": None,
                "date": 0,
                "date_submitted": None,
                "lb_type": 1,
                "page": 1,
            }
            for o in ords
        ],
    )
    await writer.put(
        "crawl_checkpoint",
        [
            {
                "game_id": "g",
                "status": "done",
                "categories": 1,
                "pages": 1,
                "runs": 3,
                "error": None,
                "finished_at": __import__("datetime").datetime(2026, 1, 1),
            }
        ],
    )
    await writer.drain()
    assert writer.con.execute("SELECT COUNT(*) FROM raw_runs").fetchone()[0] == 3
    assert writer.con.execute("SELECT status FROM crawl_checkpoint").fetchone()[0] == "done"
    # replacing a checkpoint keeps one row per game
    await writer.put(
        "crawl_checkpoint",
        [
            {
                "game_id": "g",
                "status": "error",
                "categories": 0,
                "pages": 0,
                "runs": 0,
                "error": "boom",
                "finished_at": __import__("datetime").datetime(2026, 1, 2),
            }
        ],
    )
    await writer.drain()
    assert writer.con.execute("SELECT status FROM crawl_checkpoint").fetchall() == [("error",)]
    writer.set_meta("stage", "static")
    await writer.close()

    reopened = DbWriter(path)
    assert reopened.next_ord() == 3 and reopened.get_meta("stage") == "static"
    reopened.con.close()


async def test_burst_of_429s_is_one_event():
    pool = ProxyPool.build(["p"], per_proxy=4)
    p = pool.proxies[0]
    p.take(asyncio.get_running_loop().time())
    await pool.rate_limited(p)
    parked_until = p.available_at
    for _ in range(3):
        await pool.rate_limited(p)
    assert p.available_at == parked_until and p.rate_limited == 4


async def test_window_budget_parks_a_proxy_until_its_window_ends(monkeypatch):
    """500 per 20 min per IP, window anchored at the first request: after the budget is spent the proxy waits
    until window_start + window_seconds (+ margin), then gets a fresh budget."""
    import scraper.proxy_pool as pp

    monkeypatch.setattr(pp, "WINDOW_MARGIN", 0.0)
    pool = ProxyPool.build(["p"], per_proxy=8, window_requests=3, window_seconds=0.3)
    p = pool.proxies[0]
    t0 = asyncio.get_running_loop().time()
    for _ in range(3):
        await pool.release(await pool.acquire())
    assert p.window_used == 3 and p.windows == 1
    fourth = await pool.acquire()  # blocks until the 0.3 s window has passed
    waited = asyncio.get_running_loop().time() - t0
    assert fourth is p and waited >= 0.3 and p.windows == 2 and p.window_used == 1
    await pool.release(fourth)


async def test_429_waits_for_the_window_not_exponentially(monkeypatch):
    import scraper.proxy_pool as pp

    monkeypatch.setattr(pp, "WINDOW_MARGIN", 0.0)
    pool = ProxyPool.build(["p"], per_proxy=2, window_requests=500, window_seconds=100.0)
    p = pool.proxies[0]
    p.take(asyncio.get_running_loop().time())  # window starts now
    import time

    p.window_start = time.monotonic() - 40  # pretend 40 s of the window have passed
    await pool.rate_limited(p)
    await pool.rate_limited(p)  # a second 429 while parked changes nothing
    remaining = p.available_at - time.monotonic()
    assert 55 <= remaining <= 60.5  # the rest of the 100 s window, not 60 * 2**strikes
    assert p.window_used == 500 and p.rate_limited == 2


async def test_pool_waits_for_capacity():
    pool = ProxyPool.build([], per_proxy=1, direct_limit=1)
    p = await pool.acquire()
    waiter = asyncio.create_task(pool.acquire())
    await asyncio.sleep(0.05)
    assert not waiter.done()
    await pool.release(p)
    assert await asyncio.wait_for(waiter, 1) is p


async def test_proxy_names_never_appear_in_logs_or_errors(caplog, monkeypatch):
    import logging

    import scraper.proxy_pool as pp

    monkeypatch.setattr(pp, "WINDOW_MARGIN", 0.0)  # do not really wait out the window after the 429

    def handler(request):
        return httpx.Response(429)

    client, pool = make_client(handler, ["secret-app-name"], max_attempts=2)
    pool.proxies[0].window_seconds = 0.01
    with caplog.at_level(logging.DEBUG):
        with pytest.raises(CrawlError) as err:
            await client.request("GetStaticData")
    assert "secret-app-name" not in str(err.value)
    assert "secret-app-name" not in caplog.text and "proxy-1" in caplog.text
    assert "secret-app-name" not in pool.stats()
    assert pool.redact("ConnectError: https://secret-app-name.herokuapp.com/x") == "ConnectError: https://proxy-1/x"
    await client.aclose()


def test_v2_value_formats_are_converted():
    from scraper.src_client import as_epoch, as_int, as_seconds

    assert as_int("22") == 22 and as_int(3) == 3 and as_int(None) == 0
    assert as_seconds("198.030s") == 198.03 and as_seconds(12.5) == 12.5 and as_seconds(None) is None
    assert as_epoch("2026-04-18T05:03:31Z") == 1776488611 and as_epoch(1776488611) == 1776488611
    assert as_epoch(None) is None


async def test_crawls_a_game_in_the_current_v2_format(tmp_path):
    from scraper.crawl import CrawlConfig, Crawler

    boards: list[tuple] = []

    def handler(request):
        endpoint = request.url.path.rsplit("/", 1)[-1]
        params = json.loads(__import__("base64").urlsafe_b64decode(request.url.params["_r"] + "=="))
        if endpoint == "GetGameData":
            # proto3 JSON: 64-bit ints as strings, empty lists and default values (defaultTimer 0) omitted
            body = {
                "game": {"id": "g", "name": "Game", "url": "game"},
                "categories": [
                    {"id": "c", "name": "Any%", "position": "0", "numPlayers": "1"},
                    {"id": "il", "name": "Level", "isPerLevel": True},
                    {"id": "old", "name": "Old", "archived": True},
                ],
                "levels": [
                    {"id": "l1", "name": "One"},
                    {"id": "l2", "name": "Two"},
                    {"id": "l3", "name": "Gone", "archived": True},
                ],
                "platforms": [{"id": "pc", "name": "PC", "url": "pc", "year": "2000"}],
            }
        elif endpoint == "GetGameLeaderboard2":
            board, page = params["params"], params["page"]
            boards.append((board["categoryId"], board.get("levelId"), page))
            if board["categoryId"] == "il":
                if board.get("levelId") is None:
                    return httpx.Response(400, json={"error": "Bad Request"})
                body = {"pagination": {"pages": "1"}}
                if board["levelId"] == "l2":
                    body |= {
                        "runList": [{"id": "lr", "gameId": "g", "categoryId": "il", "levelId": "l2", "time": "5s"}]
                    }
                return httpx.Response(200, json=body)
            body = {"pagination": {"count": "2", "page": str(page), "pages": "2", "per": "100"}}
            if page == 1:
                body |= {
                    "runList": [
                        {
                            "id": "r1",
                            "gameId": "g",
                            "categoryId": "c",
                            "time": "61.500s",
                            "performedAt": "2026-04-18T05:03:31Z",
                            "submittedAt": "2026-04-18T05:09:57Z",
                            "place": "1",
                            "playerIds": ["p"],
                        }
                    ],
                    "playerList": [{"id": "p", "name": "Runner", "areaId": "us"}],
                }
        else:
            return httpx.Response(404)
        return httpx.Response(200, json=body)

    client, _ = make_client(handler, [])
    writer = DbWriter(tmp_path / "crawl.duckdb")
    writer.start()
    await Crawler(client, writer, CrawlConfig(runs_source="v2")).crawl_game("g")
    await writer.drain()
    con = writer.con
    assert sorted(boards, key=str) == sorted(
        [("c", None, 1), ("c", None, 2), ("il", "l1", 1), ("il", "l2", 1)], key=str
    )
    assert con.execute("SELECT default_timer FROM raw_games").fetchone() == (0,)
    assert con.execute(
        "SELECT run_id, level_id, time, date, date_submitted FROM raw_runs ORDER BY run_id"
    ).fetchall() == [
        ("lr", "l2", 5.0, None, None),
        ("r1", None, 61.5, 1776488611, 1776488997),
    ]
    assert con.execute("SELECT status, pages, runs FROM crawl_checkpoint").fetchone() == ("done", 4, 2)
    await writer.close()
    await client.aclose()


async def test_list_endpoints_send_the_required_order_type():
    def handler(request):
        params = json.loads(__import__("base64").urlsafe_b64decode(request.url.params["_r"] + "=="))
        assert params["orderType"] == 1
        return httpx.Response(200, json={"pagination": {"pages": "1"}})

    client, _ = make_client(handler, [])
    await client.get_series_list(1)
    await client.get_game_list(1, "s")
    await client.aclose()


async def test_list_budget_is_separate_from_the_main_budget(monkeypatch):
    from scraper import proxy_pool
    from scraper.proxy_pool import LIST, ProxyPool

    clock = [1000.0]
    monkeypatch.setattr(proxy_pool.time, "monotonic", lambda: clock[0])
    pool = ProxyPool.build([], 1, direct_limit=10, list_requests=2, list_seconds=60)
    proxy = pool.proxies[0]
    for _ in range(2):
        await pool.release(await pool.acquire(LIST))
    assert not proxy.ready(clock[0], LIST) and proxy.ready(clock[0])  # lists wait, games and leaderboards do not
    clock[0] += 62
    assert proxy.ready(clock[0], LIST)


async def test_list_429_pauses_only_list_requests(monkeypatch):
    from scraper import proxy_pool
    from scraper.proxy_pool import LIST, ProxyPool

    clock = [1000.0]
    monkeypatch.setattr(proxy_pool.time, "monotonic", lambda: clock[0])
    pool = ProxyPool.build([], 1, direct_limit=10)
    proxy = pool.proxies[0]
    await pool.rate_limited(proxy, 43.0, LIST)
    assert not proxy.ready(clock[0], LIST) and proxy.ready(clock[0])
    clock[0] += 45
    assert proxy.ready(clock[0], LIST)


async def test_v1_budget_is_separate_from_the_v2_budget(monkeypatch):
    from scraper import proxy_pool
    from scraper.proxy_pool import V1, ProxyPool

    clock = [1000.0]
    monkeypatch.setattr(proxy_pool.time, "monotonic", lambda: clock[0])
    pool = ProxyPool.build([], 1, direct_limit=10, window_requests=3, v1_requests=2, v1_seconds=60)
    proxy = pool.proxies[0]
    for _ in range(2):
        await pool.release(await pool.acquire(V1))
    assert not proxy.ready(clock[0], V1) and proxy.ready(clock[0])  # v1 spent, v2 untouched
    assert proxy.window_used == 0
    for _ in range(3):
        await pool.release(await pool.acquire())
    assert not proxy.ready(clock[0]) and not proxy.ready(clock[0], V1)
    clock[0] += 62
    assert proxy.ready(clock[0], V1) and not proxy.ready(clock[0])  # v1 window is much shorter


async def test_v1_420_pauses_only_v1_requests(monkeypatch):
    from scraper import proxy_pool
    from scraper.proxy_pool import V1, ProxyPool

    clock = [1000.0]
    monkeypatch.setattr(proxy_pool.time, "monotonic", lambda: clock[0])
    pool = ProxyPool.build([], 1, direct_limit=10)
    proxy = pool.proxies[0]
    await pool.rate_limited(proxy, None, V1)
    assert not proxy.ready(clock[0], V1) and proxy.ready(clock[0])
    clock[0] += 310
    assert proxy.ready(clock[0], V1)


async def test_v1_request_retries_after_420_on_another_proxy():
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.host.startswith("bad"):
            return httpx.Response(420)
        return httpx.Response(200, json={"data": [], "pagination": {"size": 0}})

    client, pool = make_client(handler, ["bad", "good"])
    out = await client.request_v1("runs", {"game": "g"})
    assert out["data"] == []
    bad = next(p for p in pool.proxies if p.app == "bad")
    assert bad.rate_limited == 1 and bad.v1_blocked_until > 0
    await client.aclose()


def test_fresh_crawl_removes_stale_crawls_but_keeps_the_live_one(tmp_path):
    from scraper.__main__ import _remove_stale_crawls
    from speedstats import paths

    for version in ("20261122T061841Z", "20261129T061940Z", "20261206T061902Z"):
        paths.crawl_path(tmp_path, version).write_bytes(b"x")
    paths.work_dir(tmp_path).joinpath("crawl-20261206T061902Z.duckdb.wal").write_bytes(b"x")
    live = paths.published_path(tmp_path, "20261122T061841Z")
    live.write_bytes(b"x")
    paths.write_current(tmp_path, live)

    _remove_stale_crawls(tmp_path)
    assert sorted(p.name for p in paths.work_dir(tmp_path).iterdir()) == ["crawl-20261122T061841Z.duckdb"]


def test_fresh_crawl_without_live_data_removes_every_old_crawl(tmp_path):
    from scraper.__main__ import _remove_stale_crawls
    from speedstats import paths

    paths.crawl_path(tmp_path, "20261129T061940Z").write_bytes(b"x")
    _remove_stale_crawls(tmp_path)
    assert list(paths.work_dir(tmp_path).glob("crawl-*")) == []


def test_dry_run_crawls_are_never_resumed_or_scored_by_default(tmp_path):
    from scraper.__main__ import _latest_crawl
    from speedstats import paths

    paths.crawl_path(tmp_path, "20261206T061902Z").write_bytes(b"x")
    paths.crawl_path(tmp_path, "20261213T061902Z-dryrun-sample-v2").write_bytes(b"x")
    assert _latest_crawl(tmp_path).name == "crawl-20261206T061902Z.duckdb"
