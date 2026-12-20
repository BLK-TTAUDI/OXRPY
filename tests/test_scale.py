"""Tests for apps that follow many servers: the fair rate limiter, limits that follow what Oxford
reports, cached reads, and AsyncServerPool's stats, verify() and update_key()."""

import asyncio
import time

import httpx
import pytest

import oxrpy
from oxrpy import AsyncOxfordAPI, AsyncServerPool, AsyncTokenBucket, AuthenticationError, PoolStats
from test_client import TOP, client, make_response


# ---------------------------------------------------------------- the fair limiter

def test_waiters_are_served_in_order_with_own_requests_first():
    async def main():
        bucket = AsyncTokenBucket(50, 1)
        assert await bucket.acquire()  # uses the only token
        order = []

        async def take(label, priority):
            await bucket.acquire(priority=priority)
            order.append(label)

        tasks = [asyncio.create_task(take(f"poll{i}", 1)) for i in range(3)]
        await asyncio.sleep(0)
        tasks.append(asyncio.create_task(take("mine", 0)))  # arrives last, goes first
        await asyncio.gather(*tasks)
        assert order == ["mine", "poll0", "poll1", "poll2"]

    asyncio.run(main())


def test_a_timed_out_waiter_doesnt_hold_up_the_rest():
    async def main():
        bucket = AsyncTokenBucket(5, 1)
        assert await bucket.acquire()
        assert await bucket.acquire(timeout=0.01) is False
        assert bucket.waiting == 0
        assert await bucket.acquire(timeout=1)

    asyncio.run(main())


def test_no_jumping_the_queue():
    async def main():
        bucket = AsyncTokenBucket(20, 1)
        assert await bucket.acquire()
        waiter = asyncio.create_task(bucket.acquire())
        await asyncio.sleep(0)
        await asyncio.sleep(0.06)  # a token is back, but someone's queued for it
        assert await waiter
        assert bucket.try_acquire() is False

    asyncio.run(main())


def test_set_rate():
    bucket = AsyncTokenBucket(20, 40)
    bucket.set_rate(100, 200)
    assert (bucket.rate, bucket.capacity) == (100, 200)
    with pytest.raises(ValueError):
        bucket.set_rate(0)
    sync = oxrpy.TokenBucket(1, 2)
    sync.set_rate(3, 6)
    assert (sync.rate, sync.capacity) == (3, 6)


# ---------------------------------------------------------------- limits that follow Oxford

def fake(handler, **kw):
    return AsyncOxfordAPI("sk_test", client=httpx.AsyncClient(transport=httpx.MockTransport(handler)), **kw)


def test_app_key_follows_the_limit_oxford_reports():
    async def main():
        api = fake(lambda r: httpx.Response(200, json=TOP, headers={"X-RateLimit-Limit": "100"}),
                   app_key="oxa_" + "a" * 40)
        assert api._limiters["data"].rate == 20  # standard tier to start with
        await api.get_players()
        assert api._limiters["data"].rate == 100
        assert api._limiters["get"].rate == 100  # all GETs share one limit with an app key
        assert api._limiters["data"].capacity == 170  # 85% of Oxford's burst of 200

    asyncio.run(main())


def test_without_an_app_key_the_limits_stay_put():
    async def main():
        api = fake(lambda r: httpx.Response(200, json=TOP, headers={"X-RateLimit-Limit": "30"}))
        await api.get_players()
        assert api._limiters["data"].rate == 1

    asyncio.run(main())


# ---------------------------------------------------------------- cached reads

def test_max_age_answers_from_latest_without_a_request():
    async def main():
        calls = []

        def handler(request):
            calls.append(request)
            return httpx.Response(200, json=dict(TOP, Players=[{"Username": "a"}]))

        api = fake(handler, rate_limit="none")
        assert await api.get_players() == [{"Username": "a"}]
        assert await api.get_players(max_age=5) == [{"Username": "a"}]
        assert len(calls) == 1
        await api.get_players()  # no max_age: always fetches
        assert len(calls) == 2

    asyncio.run(main())


# ---------------------------------------------------------------- the pool

@pytest.fixture
def quick(monkeypatch):
    monkeypatch.setattr(oxrpy.follower._FollowerBase, "next_delay", lambda self, data=None, **kw: 0.01)
    monkeypatch.setattr(oxrpy.follower, "error_delay", lambda exc, n: 0.01)


def pool_from(handler, **kw):
    kw.setdefault("rate_limit", "none")
    return AsyncServerPool(client=httpx.AsyncClient(transport=httpx.MockTransport(handler)), **kw)


def entries(seq):
    return dict(TOP, Cursor=seq, Server={"Name": "RP", "CurrentPlayers": 3},
                KillLogs=[{"Seq": seq, "Type": "Kill"}])


def test_stats(quick):
    async def main():
        seqs = {}

        def handler(request):
            key = request.headers["server-key"]
            seqs[key] = seqs.get(key, 0) + 1
            return httpx.Response(200, json=entries(seqs[key]))

        pool = pool_from(handler)
        pool.add("a", "key-a")
        pool.add("b", "key-b")
        pool.on("Kill", lambda server, kill: None)
        runner = asyncio.create_task(pool.run_forever())
        await asyncio.sleep(0.3)
        stats = pool.stats
        pool.stop()
        await runner

        assert isinstance(stats, PoolStats)
        assert (stats.servers, stats.following, stats.failed) == (2, 2, 0)
        assert stats.read_limit is None  # rate_limit="none"
        assert stats.requests_per_second > 0
        assert 0 < stats.average_interval < 0.3
        assert stats.slowest_interval >= stats.average_interval
        a = stats.per_server["a"]
        assert a.polls >= 3 and a.online is True and a.players == 3 and a.failed is None

    asyncio.run(main())


def test_read_limit():
    pool = AsyncServerPool()
    assert pool.read_limit == 30  # the per-IP limit
    assert AsyncServerPool(app_key="oxa_" + "a" * 40).read_limit == 20
    assert AsyncServerPool(rate_limit="none").read_limit is None


def test_verify():
    async def main():
        def handler(request):
            if request.headers["server-key"] == "good":
                return httpx.Response(200, json=dict(TOP, Server={"Name": "Test RP", "OwnerId": 1}))
            return httpx.Response(403, json={"message": "Invalid server key"})

        pool = pool_from(handler)
        assert (await pool.verify("good"))["Name"] == "Test RP"
        with pytest.raises(AuthenticationError):
            await pool.verify("bad")
        assert len(pool) == 0  # verify doesn't add anything

    asyncio.run(main())


def test_update_key_brings_a_failed_server_back(quick):
    async def main():
        def handler(request):
            if request.headers["server-key"] == "old":
                return httpx.Response(403, json={"message": "Invalid server key"})
            return httpx.Response(200, json=entries(9))

        pool = pool_from(handler)
        pool.add("a", "old")
        errors = []
        pool.on("error", lambda server, exc: errors.append(server))
        pool.on("poll", lambda server, data: None)
        runner = asyncio.create_task(pool.run_forever())
        await asyncio.sleep(0.1)
        assert "a" in pool.failed and errors == ["a"]
        assert pool.stats.per_server["a"].failed is not None

        await pool.update_key("a", "new")
        await asyncio.sleep(0.1)
        stats = pool.stats.per_server["a"]
        pool.stop()
        await runner
        assert "a" not in pool.failed
        assert stats.failed is None and stats.polls >= 1

    asyncio.run(main())


def test_busy_pool_shares_the_limit_fairly(monkeypatch):
    """60 servers on a limit of 60 requests a second, each wanting a poll every 0.2s (300 a
    second): every server still gets its turn, about as often as the others."""
    monkeypatch.setattr(oxrpy.pool, "IP_REQUESTS_PER_SECOND", 60)
    monkeypatch.setattr(oxrpy.follower._FollowerBase, "next_delay", lambda self, data=None, **kw: 0.2)

    async def main():
        counts = {}

        def handler(request):
            key = request.headers["server-key"]
            counts[key] = counts.get(key, 0) + 1
            return httpx.Response(200, json=TOP)

        pool = pool_from(handler, rate_limit="auto")
        for i in range(60):
            pool.add(f"s{i}", f"key-{i}")
        pool.on("poll", lambda server, data: None)
        runner = asyncio.create_task(pool.run_forever())
        await asyncio.sleep(2.5)
        stats = pool.stats
        pool.stop()
        await runner

        polls = sorted(counts.values())
        assert len(polls) == 60
        assert sum(polls) <= 60 * 2.5 + 60 + 5  # within the per-IP limit (plus its starting burst)
        assert polls[-1] - polls[0] <= 1  # fair: nobody got far more turns than anyone else
        assert stats.waiting > 0  # more demand than limit, so requests queue

    asyncio.run(main())


def test_own_requests_go_ahead_of_a_busy_pool(monkeypatch):
    monkeypatch.setattr(oxrpy.pool, "IP_REQUESTS_PER_SECOND", 20)
    monkeypatch.setattr(oxrpy.follower._FollowerBase, "next_delay", lambda self, data=None, **kw: 0.05)

    async def main():
        pool = pool_from(lambda r: httpx.Response(200, json=dict(TOP, Players=[])), rate_limit="auto",
                         app_key="oxa_" + "a" * 40)  # one shared limit, as for a big bot
        for i in range(40):
            pool.add(f"s{i}", f"key-{i}")
        pool.on("poll", lambda server, data: None)
        runner = asyncio.create_task(pool.run_forever())
        await asyncio.sleep(0.5)  # the queue is full of polls by now
        started = time.monotonic()
        await pool["s7"].get_players()  # a Discord command's lookup, say
        waited = time.monotonic() - started
        pool.stop()
        await runner
        assert waited < 0.2  # one slot, not the 40 polls ahead of it

    asyncio.run(main())


def test_stops_promptly_even_with_polls_queued(monkeypatch):
    monkeypatch.setattr(oxrpy.pool, "IP_REQUESTS_PER_SECOND", 5)
    monkeypatch.setattr(oxrpy.follower._FollowerBase, "next_delay", lambda self, data=None, **kw: 0.01)

    async def main():
        pool = pool_from(lambda r: httpx.Response(200, json=TOP), rate_limit="auto")
        for i in range(100):
            pool.add(f"s{i}", f"key-{i}")
        pool.on("poll", lambda server, data: None)
        runner = asyncio.create_task(pool.run_forever())
        await asyncio.sleep(0.2)
        started = time.monotonic()
        pool.stop()
        await runner
        assert time.monotonic() - started < 0.5  # not 100 queued polls at 5 a second
        assert pool.stats.waiting == 0

    asyncio.run(main())


# ---------------------------------------------------------------- outages and the first poll

def test_pool_waits_out_an_api_outage_together(monkeypatch):
    """While Oxford's API is down, the pool holds every server back and sends one probe at a
    time, instead of every server retrying on its own. The first answer lets everyone go."""
    monkeypatch.setattr(oxrpy.pool._OutageGate, "MIN_DELAY", 0.2)
    monkeypatch.setattr(oxrpy.follower._FollowerBase, "next_delay", lambda self, data=None, **kw: 0.02)
    # The real waits after an error (2s, 4s...): servers are woken when the gate opens, not left asleep

    async def main():
        state = {"down": False, "failed": 0, "after": {}}

        def handler(request):
            if state["down"]:
                state["failed"] += 1
                return httpx.Response(502, json={"message": "Bad gateway"})
            key = request.headers["server-key"]
            state["after"][key] = state["after"].get(key, 0) + 1
            return httpx.Response(200, json=TOP)

        pool = pool_from(handler)
        for i in range(20):
            pool.add(f"s{i}", f"key-{i}")
        pool.on("poll", lambda server, data: None)
        runner = asyncio.create_task(pool.run_forever())
        await asyncio.sleep(0.2)
        state["down"] = True
        await asyncio.sleep(1.0)
        down_stats = pool.stats
        failed_while_down = state["failed"]
        state["down"], state["after"] = False, {}
        await asyncio.sleep(1.0)
        up_stats = pool.stats
        pool.stop()
        await runner

        assert down_stats.api_down is True
        # 20 servers retrying every 0.02s would be ~1,000 failures; held back, it's a few dozen
        assert failed_while_down < 60
        assert up_stats.api_down is False
        assert len(state["after"]) == 20  # every server came back
        assert not pool.failed

    asyncio.run(main())


def test_one_broken_server_doesnt_hold_the_others_back(monkeypatch):
    monkeypatch.setattr(oxrpy.follower._FollowerBase, "next_delay", lambda self, data=None, **kw: 0.02)
    monkeypatch.setattr(oxrpy.follower, "error_delay", lambda exc, n: 0.02)

    async def main():
        def handler(request):
            if request.headers["server-key"] == "key-0":
                return httpx.Response(500, json={"message": "Internal error"})
            return httpx.Response(200, json=TOP)

        pool = pool_from(handler)
        for i in range(10):
            pool.add(f"s{i}", f"key-{i}")
        pool.on("poll", lambda server, data: None)
        runner = asyncio.create_task(pool.run_forever())
        await asyncio.sleep(0.5)
        stats = pool.stats
        pool.stop()
        await runner
        assert stats.api_down is False
        assert stats.per_server["s1"].polls > 5

    asyncio.run(main())


def test_first_poll_only_fetches_the_newest_entry(monkeypatch):
    monkeypatch.setattr(oxrpy.follower._FollowerBase, "next_delay", lambda self, data=None, **kw: 0.01)

    async def main():
        calls = []
        replies = [
            dict(TOP, Cursor=9, KillLogs=[{"Seq": 9, "Type": "Kill"}]),             # newest only
            dict(TOP, Cursor=11, KillLogs=[{"Seq": 11, "Type": "Kill"}, {"Seq": 8, "Type": "Kill"}]),
        ]

        def handler(request):
            calls.append(dict(request.url.params))
            return httpx.Response(200, json=replies[min(len(calls), len(replies)) - 1])

        api = fake(handler, rate_limit="none")
        seen = []

        @api.on("Kill")
        def on_kill(kill):
            seen.append(kill["Seq"])
            api.stop()

        await asyncio.wait_for(api.run_forever(), 5)
        assert calls[0].get("Limit") == "1"
        assert "Limit" not in calls[1] and calls[1]["Since"] == "9"
        assert seen == [11]  # 8 was older than what the first poll saw, so it isn't news

    asyncio.run(main())


def test_resuming_from_a_saved_position_fetches_everything(tmp_path, monkeypatch):
    monkeypatch.setattr(oxrpy.follower._FollowerBase, "next_delay", lambda self, data=None, **kw: 0.01)
    path = tmp_path / "pos.json"
    oxrpy.FileState(path).save({"Cursor": 5, "Handled": {}})

    async def main():
        calls = []

        def handler(request):
            calls.append(dict(request.url.params))
            return httpx.Response(200, json=dict(TOP, Cursor=6, KillLogs=[{"Seq": 6, "Type": "Kill"}]))

        api = fake(handler, rate_limit="none")
        api.on("Kill", lambda kill: api.stop())
        await asyncio.wait_for(api.run_forever(save_to=path), 5)
        assert "Limit" not in calls[0] and calls[0]["Since"] == "5"

    asyncio.run(main())


# ---------------------------------------------------------------- slow handlers

def test_a_slow_handler_is_warned_about_and_shows_in_stats(monkeypatch, caplog):
    monkeypatch.setattr(oxrpy.events, "SLOW_HANDLER_SECONDS", 0.05)
    monkeypatch.setattr(oxrpy.follower._FollowerBase, "next_delay", lambda self, data=None, **kw: 0.01)

    async def main():
        seq = {"n": 0}

        def handler(request):
            seq["n"] += 1
            return httpx.Response(200, json=entries(seq["n"]))

        pool = pool_from(handler)
        pool.add("a", "key-a")

        @pool.on("Kill")
        async def slow_kill_feed(server, kill):
            await asyncio.sleep(0.1)

        runner = asyncio.create_task(pool.run_forever())
        await asyncio.sleep(0.5)
        stats = pool.stats.per_server["a"]
        pool.stop()
        await runner
        assert stats.handler_time is not None and stats.handler_time >= 0.1

    with caplog.at_level("WARNING", logger="oxrpy"):
        asyncio.run(main())
    slow = [r.getMessage() for r in caplog.records if "took" in r.getMessage()]
    assert slow and "slow_kill_feed" in slow[0] and "oxrpy.org/guide/events/#slow-handlers" in slow[0]


def test_quick_handlers_arent_warned_about(caplog):
    api, _ = client(make_response(body=dict(TOP, KillLogs=[{"Seq": 1, "Type": "Kill"}])))
    api.on("Kill", lambda kill: api.stop())
    with caplog.at_level("WARNING", logger="oxrpy"):
        api._safely(lambda kill: None, {})
    assert not [r for r in caplog.records if "took" in r.getMessage()]


def test_sync_client_warns_about_slow_handlers_too(monkeypatch, caplog):
    monkeypatch.setattr(oxrpy.events, "SLOW_HANDLER_SECONDS", 0.05)
    api, _ = client(make_response(body=TOP))

    def slow_handler(arg):
        time.sleep(0.1)

    with caplog.at_level("WARNING", logger="oxrpy"):
        api._safely(slow_handler, {})
    assert any("slow_handler" in r.getMessage() for r in caplog.records)


# ---------------------------------------------------------------- thousands of servers

def offline(seconds):
    return dict(TOP, Online=False, NextHeartbeat=None, LastHeartbeat=time.time() - seconds if seconds else None)


def test_servers_that_stay_offline_are_checked_less_often():
    api, _ = client()
    follower = oxrpy.LogFollower(api, adaptive=True)
    assert follower.next_delay(offline(60)) == 30
    assert follower.next_delay(offline(600)) == pytest.approx(60, abs=1)
    assert follower.next_delay(offline(86400)) == 120
    assert follower.next_delay(offline(None)) == 120  # never been online
    assert oxrpy.LogFollower(api, adaptive=True, max_offline=600).next_delay(offline(86400)) == 600
    assert oxrpy.LogFollower(api, adaptive=True, max_offline=30).next_delay(offline(86400)) == 30
    assert oxrpy.LogFollower(api).next_delay(offline(86400)) == 30  # only with adaptive


class CountingStore:
    def __init__(self):
        self.saves = []

    def load(self):
        return self.saves[-1] if self.saves else None

    def save(self, state):
        self.saves.append(state)


def test_position_is_only_saved_when_it_has_moved():
    quiet = dict(TOP, Cursor=5, Events=[])
    busy = dict(TOP, Cursor=6, Events=[{"Seq": 6, "Type": "X"}])
    api, _ = client(*(make_response(body=b) for b in (quiet, quiet, busy, busy)))
    store = CountingStore()
    follower = oxrpy.LogFollower(api, save_to=store)
    for _ in range(4):
        follower.poll()
        follower.save()
    assert [s["Cursor"] for s in store.saves] == [5, 6]

    api, _ = client(make_response(body=busy))
    resumed = oxrpy.LogFollower(api, save_to=store)
    resumed.poll()
    resumed.save()
    assert len(store.saves) == 2  # what it resumed from is already saved


def test_a_failed_save_is_tried_again():
    class Broken(CountingStore):
        def save(self, state):
            super().save(state)
            if len(self.saves) == 1:
                raise OSError("disk full")

    api, _ = client()
    store = Broken()
    follower = oxrpy.LogFollower(api, save_to=store)
    follower.cursor = 5
    follower.save()
    follower.save()
    follower.save()
    assert len(store.saves) == 2


def test_files_are_saved_off_the_event_loop(tmp_path, monkeypatch):
    import threading
    threads = []
    real = oxrpy.state.FileState.save
    monkeypatch.setattr(oxrpy.state.FileState, "save",
                        lambda self, state: (threads.append(threading.current_thread()), real(self, state))[1])
    monkeypatch.setattr(oxrpy.follower._FollowerBase, "next_delay", lambda self, data=None, **kw: 0)

    async def main():
        api = fake(lambda r: httpx.Response(200, json=dict(TOP, Cursor=5, Events=[])), rate_limit="none")
        polls = 0
        async for _ in api.follow("Events", save_to=tmp_path / "p.json"):
            polls += 1
            if polls == 4:
                break

    asyncio.run(main())
    assert len(threads) == 1 and threads[0] is not threading.main_thread()


def test_waiting_for_a_connection_doesnt_count_as_a_slow_answer():
    async def main():
        timeouts = []

        def handler(request):
            timeouts.append(request.extensions["timeout"])
            return httpx.Response(200, json=TOP)

        api = fake(handler, rate_limit="none")
        await api.follow("Events").poll()
        await api.get_server()
        assert timeouts[0] == {"connect": 10, "read": 10, "write": 10, "pool": None}
        assert timeouts[1]["pool"] == 10  # your own requests still give up

    asyncio.run(main())


def test_big_pools_spread_servers_over_several_clients(monkeypatch):
    monkeypatch.setattr(oxrpy.pool, "SERVERS_PER_CLIENT", 2)
    monkeypatch.setattr(oxrpy.pool, "MAX_CLIENTS", 3)

    async def main():
        async with AsyncServerPool(rate_limit="none") as pool:
            clients = [pool.add(str(i), f"k{i}").client for i in range(8)]
            assert clients[0] is clients[1] is pool.client  # small pools share one
            assert len({id(c) for c in clients}) == 3
            assert clients[6] is clients[7] is pool.client  # back to the first once all are made
            assert (await pool.update_key("3", "new")).client is clients[3]
            assert all(c._transport._pool._max_connections == 200 for c in clients)
        assert all(c.is_closed for c in clients)

    asyncio.run(main())


@pytest.mark.parametrize("paced", [False, True])
def test_only_unpaced_pools_limit_how_many_polls_run_at_once(monkeypatch, paced):
    monkeypatch.setattr(oxrpy.pool, "POLLS_OWN_CLIENT", 3)
    running = {"now": 0, "most": 0}

    async def handler(request):
        running["now"] += 1
        running["most"] = max(running["most"], running["now"])
        await asyncio.sleep(0.02)
        running["now"] -= 1
        return httpx.Response(200, json=TOP)

    async def main():
        shared = httpx.AsyncClient(transport=httpx.MockTransport(handler))
        async with AsyncServerPool(client=shared, rate_limit="auto" if paced else "none") as pool:
            apis = [pool.add(str(i), f"k{i}") for i in range(10)]
            assert len(await pool.each(lambda api: api.get_server_data("Events"))) == 10
            assert running["most"] == (10 if paced else 3)
            running["most"] = 0
            await asyncio.gather(*(api.get_server() for api in apis))
            assert running["most"] == 10  # your own requests never wait for a slot

    asyncio.run(main())


def test_polls_waiting_for_a_slot_notice_an_outage(monkeypatch):
    """Once Oxford is down, polls already queued for a slot are held back like any other."""
    monkeypatch.setattr(oxrpy.pool, "POLLS_OWN_CLIENT", 2)
    monkeypatch.setattr(oxrpy.pool, "OUTAGE_FAILURES", 3)
    calls = {"n": 0}

    async def handler(request):
        calls["n"] += 1
        await asyncio.sleep(0.01)
        return httpx.Response(500, json={})

    async def main():
        shared = httpx.AsyncClient(transport=httpx.MockTransport(handler))
        async with AsyncServerPool(client=shared, rate_limit="none") as pool:
            for i in range(40):
                pool.add(str(i), f"k{i}")
            pool.on("Kill")(lambda server, entry: None)
            task = asyncio.create_task(pool.run_forever())
            await asyncio.sleep(0.5)
            assert pool.stats.api_down  # seen long before half the servers have failed
            assert calls["n"] <= 6
            pool.stop()
            await task

    asyncio.run(main())


def test_offline_servers_dont_skew_the_average_interval(monkeypatch):
    monkeypatch.setattr(oxrpy.follower._FollowerBase, "next_delay",
                        lambda self, data=None, **kw: 0.01 if data["Online"] else 0.15)
    state = {"online": False}

    def handler(request):
        online = request.headers["server-key"] == "ka" or state["online"]
        return httpx.Response(200, json=dict(TOP, Online=online, Events=[]))

    async def main():
        pool = AsyncServerPool(rate_limit="none", client=httpx.AsyncClient(transport=httpx.MockTransport(handler)))
        pool.add("on", "ka")
        pool.add("off", "kb")
        pool.on("Events", lambda server, event: None)
        task = asyncio.create_task(pool.run_forever())
        await asyncio.sleep(0.5)
        stats = pool.stats
        assert stats.per_server["off"].interval > 0.12
        assert stats.slowest_interval == stats.per_server["on"].interval
        state["online"] = True
        await asyncio.sleep(0.4)
        assert pool.stats.per_server["off"].interval < 0.12  # starts afresh once it's back
        pool.stop()
        await task

    asyncio.run(main())


# ---------------------------------------------------------------- bursts and order

def test_bursts_stay_a_little_under_oxfords():
    api = oxrpy.OxfordAPI("sk_test")
    assert [api._limiters[k].capacity for k in ("data", "get", "command")] == [1.7, 12.75, 1]
    app = oxrpy.OxfordAPI("sk_test", app_key="oxa_" + "a" * 40)
    assert [app._limiters[k].capacity for k in ("data", "command")] == [34, 4.25]
    pool = AsyncServerPool(app_key="oxa_" + "a" * 40, client=object())
    assert pool._shared_limiters["data"].capacity == 34
    assert pool._ip_bucket.capacity == 25.5


def test_entries_past_the_cursor_wait_so_logs_stay_in_order():
    """One log had more new entries than fit, so Cursor stops at 12 and the rest come next time."""
    def kills(*seqs):
        return [{"Seq": s, "Type": "Kill"} for s in seqs]

    joins = [{"Seq": 14, "Type": "Join"}, {"Seq": 11, "Type": "Join"}]
    api, _ = client(
        make_response(body=dict(TOP, Cursor=9, KillLogs=kills(9), JoinLogs=[])),
        make_response(body=dict(TOP, Cursor=12, KillLogs=kills(12, 10), JoinLogs=joins)),
        make_response(body=dict(TOP, Cursor=15, KillLogs=kills(15, 13), JoinLogs=joins[:1])),
    )
    follower = api.follow("KillLogs", "JoinLogs")
    seen = []
    for _ in range(3):
        _, new = follower.poll()
        seen.append([entry["Seq"] for _, entry in oxrpy.events.ordered_entries(new)])
    assert seen == [[9], [10, 11, 12], [13, 14, 15]]


def test_entries_are_never_held_back_if_the_cursor_is_stuck():
    stuck = dict(TOP, Cursor=9, KillLogs=[{"Seq": 10, "Type": "Kill"}])
    api, _ = client(make_response(body=dict(TOP, Cursor=9, KillLogs=[])), make_response(body=stuck),
                    make_response(body=stuck))
    follower = api.follow("KillLogs")
    assert [len(follower.poll()[1]["KillLogs"]) for _ in range(3)] == [0, 1, 0]
