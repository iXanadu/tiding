"""PERF-POLL-1: held waits sleep on a coarse inbox-change signal.

The 2 s query loop is replaced by LISTEN/NOTIFY plus a slow safety re-check.
Existing wait/wake tests stay as they are; these pin the new timing and
the generation-counter contract (a signal mid-query must not be dropped).
"""
import asyncio
from datetime import datetime, timezone
from time import monotonic

import pytest

from server.routers import memory as memory_router
from server.services import inbox_notify
from server.shutdown import shutting_down


ADDR = "perfpoll-probe"


async def _cleanup(db_pool):
    async with db_pool.acquire() as conn:
        await conn.execute(
            "DELETE FROM memories WHERE scope IN ('inbox','wake') "
            "AND user_id LIKE 'perfpoll-%'")


@pytest.fixture(autouse=True)
async def _isolate(db_pool):
    shutting_down.clear()
    await inbox_notify.start_listener()
    await _cleanup(db_pool)
    yield
    shutting_down.clear()
    await _cleanup(db_pool)
    await inbox_notify.start_listener()


@pytest.mark.asyncio
async def test_send_wakes_held_wait_within_one_second(client, db_pool):
    started = monotonic()

    async def send_soon():
        await asyncio.sleep(0.15)
        r = await client.post("/memory/send", json={
            "to": ADDR, "body": "ping", "from_": "peer@elsewhere"})
        assert r.status_code == 200, r.text

    wait = client.post("/memory/inbox/wait", json={
        "listen_set": [ADDR], "reader_identity": f"{ADDR}@m",
        "timeout_seconds": 8,
        "since": datetime.now(timezone.utc).isoformat(),
    })
    r, _ = await asyncio.gather(wait, send_soon())
    elapsed = monotonic() - started
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["status"] == "ok"
    assert [m["body"] for m in body["messages"]] == ["ping"]
    assert elapsed < 1.0, f"held wait took {elapsed:.2f}s (2 s poll floor?)"


@pytest.mark.asyncio
async def test_wake_row_wakes_wake_poll_within_one_second(client, db_pool):
    started = monotonic()

    async def wake_soon():
        await asyncio.sleep(0.15)
        r = await client.post("/memory/wake", json={
            "to": ADDR, "ref": "huddle/perfpoll", "from_": "peer"})
        assert r.status_code == 200, r.text

    poll = client.post("/memory/wake/poll", json={
        "listen_set": [ADDR], "reader_identity": f"{ADDR}@m",
        "timeout_seconds": 8,
        "since": datetime.now(timezone.utc).isoformat(),
    })
    r, _ = await asyncio.gather(poll, wake_soon())
    elapsed = monotonic() - started
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["status"] == "ok"
    assert len(body["wakes"]) == 1
    assert body["wakes"][0]["ref"] == "huddle/perfpoll"
    assert elapsed < 1.0, f"wake/poll took {elapsed:.2f}s (2 s poll floor?)"


@pytest.mark.asyncio
async def test_signal_during_query_is_not_lost(client, db_pool, monkeypatch):
    """A NOTIFY that lands while the waiter is inside inbox_list must still
    cause a prompt re-check. Comparing generation before/after the query
    (not Event.clear()) is what makes that true."""
    entered, resume = asyncio.Event(), asyncio.Event()
    original = memory_router.inbox_list_page
    calls = {"n": 0}

    async def gated(*args, **kwargs):
        calls["n"] += 1
        if calls["n"] == 1:
            entered.set()
            await resume.wait()
            return await original(*args, **kwargs)
        return await original(*args, **kwargs)

    monkeypatch.setattr(memory_router, "inbox_list_page", gated)
    monkeypatch.setattr(inbox_notify, "SAFETY_INTERVAL_S", 30.0)

    wait = asyncio.create_task(client.post("/memory/inbox/wait", json={
        "listen_set": [ADDR], "reader_identity": f"{ADDR}@m",
        "timeout_seconds": 4,
        "since": datetime.now(timezone.utc).isoformat(),
    }))
    await asyncio.wait_for(entered.wait(), timeout=5)
    sent = await client.post("/memory/send", json={
        "to": ADDR, "body": "during-query", "from_": "peer@elsewhere"})
    assert sent.status_code == 200, sent.text
    resume.set()
    r = await asyncio.wait_for(wait, timeout=3)
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["status"] == "ok"
    assert [m["body"] for m in body["messages"]] == ["during-query"]
    assert calls["n"] >= 2


@pytest.mark.asyncio
async def test_listener_disconnect_falls_back_and_still_delivers(
        client, db_pool):
    await inbox_notify.stop_listener(reconnect=False)
    assert not inbox_notify.is_connected()

    async def send_soon():
        await asyncio.sleep(0.15)
        r = await client.post("/memory/send", json={
            "to": ADDR, "body": "via-fallback", "from_": "peer@elsewhere"})
        assert r.status_code == 200, r.text

    r, _ = await asyncio.gather(
        client.post("/memory/inbox/wait", json={
            "listen_set": [ADDR], "reader_identity": f"{ADDR}@m",
            "timeout_seconds": 6,
            "since": datetime.now(timezone.utc).isoformat(),
        }),
        send_soon(),
    )
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["status"] == "ok"
    assert [m["body"] for m in body["messages"]] == ["via-fallback"]


@pytest.mark.asyncio
async def test_idle_connected_waiter_queries_once_per_safety_interval(
        client, db_pool, monkeypatch):
    """With the listener up and nothing to deliver, do not query every 2 s."""
    assert inbox_notify.is_connected()
    counts = {"n": 0}
    original = memory_router.commit_watermark

    async def counted(*args, **kwargs):
        counts["n"] += 1
        return await original(*args, **kwargs)

    monkeypatch.setattr(memory_router, "commit_watermark", counted)
    r = await client.post("/memory/inbox/wait", json={
        "listen_set": [ADDR], "reader_identity": f"{ADDR}@m",
        "timeout_seconds": 5,
        "since": datetime.now(timezone.utc).isoformat(),
    })
    assert r.status_code == 200, r.text
    assert r.json()["status"] == "timeout"
    # Initial pass + one more when the timeout elapses. A 2 s loop would
    # issue ~4 watermark reads in 5 s.
    assert counts["n"] <= 2, f"idle waiter queried {counts['n']} times"


@pytest.mark.asyncio
async def test_shutdown_still_returns_promptly(client):
    async def raise_flag():
        await asyncio.sleep(0.2)
        shutting_down.set()

    asyncio.create_task(raise_flag())
    r = await asyncio.wait_for(
        client.post("/memory/inbox/wait", json={
            "listen_set": [ADDR], "timeout_seconds": 120,
        }),
        timeout=15,
    )
    assert r.status_code == 200
    body = r.json()
    assert body["status"] == "timeout"
    assert body["waited_seconds"] < 15
    assert "restarting" in body["guidance"].lower()
