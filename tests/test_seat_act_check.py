"""SEAT-ACT-CHECK-1 — one harness-neutral decision for cross-principal seat acts."""
import asyncio
import logging
import uuid
from types import SimpleNamespace
import pytest

from server import main
from server.config import Settings
from server.services import seat_act_check
from server.services.memory_service import (
    INBOX_NAMESPACE,
    SEAT_USER_ID,
)
from server.services.seat_act_check import (
    apply_seat_act_check,
    check_cross_principal_seat_acts,
    health_snapshot,
    reset_health,
)
from server.services.session_registry import SEAT_SCOPE


NOTIFY = "seat-act-notify"
PATH = "/session/watch/status"


@pytest.fixture(autouse=True)
def _reset_seat_act_health():
    reset_health()
    yield
    reset_health()


async def _principal(conn, name: str, *, is_admin: bool = False):
    await conn.execute(
        "INSERT INTO principals (name, type, is_admin) VALUES ($1, 'agent', $2)",
        name, is_admin,
    )


async def _seat(conn, seat: str, claimant: str | None):
    meta = "{}"
    if claimant:
        meta = '{"claimant_principal": "' + claimant + '"}'
    await conn.execute(
        """
        INSERT INTO memories (namespace, key, value, scope, user_id, metadata)
        VALUES ($1, $2, '', $3, $4, $5::jsonb)
        """,
        INBOX_NAMESPACE, f"seat/{seat}", SEAT_SCOPE, SEAT_USER_ID, meta,
    )


async def _log(conn, principal: str | None, seat: str | None, path: str = PATH,
               status: int = 200):
    return await conn.fetchval(
        """
        INSERT INTO request_log
            (principal, auth_source, method, path, status, duration_ms, seat)
        VALUES ($1, 'principal', 'GET', $2, $3, 1, $4)
        RETURNING id
        """,
        principal, path, status, seat,
    )


async def _run(db_pool, since_id: int):
    async with db_pool.acquire() as conn:
        return await check_cross_principal_seat_acts(conn, since_id)


@pytest.mark.asyncio
async def test_hit_vs_claimant(db_pool):
    tag = uuid.uuid4().hex[:10]
    claimant, actor, seat = f"c-{tag}", f"a-{tag}", f"seat-{tag}"
    async with db_pool.acquire() as conn:
        await _principal(conn, claimant)
        await _principal(conn, actor)
        await _seat(conn, seat, claimant)
        since = await conn.fetchval("SELECT COALESCE(MAX(id), 0) FROM request_log")
        hit_id = await _log(conn, actor, seat)
    result = await _run(db_pool, since)
    assert result.scanned >= 1
    assert [h.id for h in result.hits] == [hit_id]
    assert result.hits[0].principal == actor
    assert result.hits[0].claimant == claimant
    assert result.hits[0].seat == seat
    assert result.hits[0].path == PATH
    assert result.hits[0].status == 200


@pytest.mark.asyncio
async def test_admin_principal_is_not_a_hit(db_pool):
    tag = uuid.uuid4().hex[:10]
    claimant, admin, seat = f"c-{tag}", f"adm-{tag}", f"seat-{tag}"
    async with db_pool.acquire() as conn:
        await _principal(conn, claimant)
        await _principal(conn, admin, is_admin=True)
        await _seat(conn, seat, claimant)
        since = await conn.fetchval("SELECT COALESCE(MAX(id), 0) FROM request_log")
        await _log(conn, admin, seat)
    result = await _run(db_pool, since)
    assert result.hits == []
    assert result.same_principal == 0


@pytest.mark.asyncio
async def test_same_principal_counts_as_blind(db_pool):
    tag = uuid.uuid4().hex[:10]
    principal, seat = f"p-{tag}", f"seat-{tag}"
    async with db_pool.acquire() as conn:
        await _principal(conn, principal)
        await _seat(conn, seat, principal)
        since = await conn.fetchval("SELECT COALESCE(MAX(id), 0) FROM request_log")
        await _log(conn, principal, seat)
    result = await _run(db_pool, since)
    assert result.hits == []
    assert result.same_principal == 1


@pytest.mark.asyncio
async def test_gone_seat_counts_as_seat_gone(db_pool):
    tag = uuid.uuid4().hex[:10]
    actor, seat = f"a-{tag}", f"gone-{tag}"
    async with db_pool.acquire() as conn:
        await _principal(conn, actor)
        since = await conn.fetchval("SELECT COALESCE(MAX(id), 0) FROM request_log")
        await _log(conn, actor, seat)
    result = await _run(db_pool, since)
    assert result.hits == []
    assert result.seat_gone == 1


@pytest.mark.asyncio
async def test_high_water_advances_without_double_report(db_pool):
    tag = uuid.uuid4().hex[:10]
    claimant, actor, seat = f"c-{tag}", f"a-{tag}", f"seat-{tag}"
    async with db_pool.acquire() as conn:
        await _principal(conn, claimant)
        await _principal(conn, actor)
        await _seat(conn, seat, claimant)
        since = await conn.fetchval("SELECT COALESCE(MAX(id), 0) FROM request_log")
        hit_id = await _log(conn, actor, seat)
    first = await _run(db_pool, since)
    assert [h.id for h in first.hits] == [hit_id]
    second = await _run(db_pool, first.high_water)
    assert second.hits == []
    assert second.scanned == 0
    assert second.high_water == first.high_water


@pytest.mark.asyncio
async def test_notify_once_per_batch(db_pool, monkeypatch):
    tag = uuid.uuid4().hex[:10]
    claimant, actor, seat = f"c-{tag}", f"a-{tag}", f"seat-{tag}"
    sent = []

    async def fake_send(**kwargs):
        sent.append(kwargs)
        return "inbox/fake"

    monkeypatch.setattr(seat_act_check, "inbox_send", fake_send)
    monkeypatch.setattr(seat_act_check.settings, "seat_act_check_notify", NOTIFY)
    async with db_pool.acquire() as conn:
        await _principal(conn, claimant)
        await _principal(conn, actor)
        await _seat(conn, seat, claimant)
        since = await conn.fetchval("SELECT COALESCE(MAX(id), 0) FROM request_log")
        await _log(conn, actor, seat)
        await _log(conn, actor, seat, path="/memory/presence")
    result = await apply_seat_act_check(since)
    assert len(result.hits) == 2
    assert len(sent) == 1
    assert sent[0]["to"] == NOTIFY
    assert sent[0]["intent"] == "action"
    assert sent[0]["subject"] == "SEAT-ACT-CHECK hit: 2 rows"
    assert "same_principal=" in sent[0]["body"]
    assert actor in sent[0]["body"]
    assert claimant in sent[0]["body"]


@pytest.mark.asyncio
async def test_health_fields_do_not_affect_status(client, db_pool, monkeypatch):
    monkeypatch.setattr(seat_act_check.settings, "seat_act_check_interval_seconds", 900)
    resp = await client.get("/health")
    assert resp.status_code == 200
    data = resp.json()
    sac = data["checks"]["seat_act_check"]
    assert set(sac) >= {
        "last_run_at", "last_hits", "total_hits", "interval_seconds", "blind",
    }
    assert set(sac["blind"]) == {"no_seat", "seat_gone", "same_principal"}
    postgres = data["checks"]["postgres"]
    embeddings = data["checks"]["embeddings"]
    role_ok = data["checks"]["role_mail_indexes"]
    expected = "ok" if (postgres and embeddings and role_ok) else "degraded"
    assert data["status"] == expected
    assert isinstance(data["checks"]["seat_act_check"], dict)


@pytest.mark.asyncio
async def test_interval_zero_disables(client, monkeypatch):
    monkeypatch.setattr(seat_act_check.settings, "seat_act_check_interval_seconds", 0)
    monkeypatch.setattr(main.settings, "seat_act_check_interval_seconds", 0)
    snap = health_snapshot()
    assert snap["enabled"] is False
    assert snap["interval_seconds"] == 0
    resp = await client.get("/health")
    assert resp.json()["checks"]["seat_act_check"]["enabled"] is False
    assert resp.json()["status"] in ("ok", "degraded")


def test_interval_zero_default_override(monkeypatch):
    monkeypatch.delenv("ENGRAM_SEAT_ACT_CHECK_INTERVAL_SECONDS", raising=False)
    monkeypatch.setenv("ENGRAM_SEAT_ACT_CHECK_INTERVAL_SECONDS", "0")
    configured = Settings(_env_file=None)
    assert configured.seat_act_check_interval_seconds == 0


@pytest.mark.asyncio
async def test_interval_zero_loop_returns_without_scanning(monkeypatch):
    monkeypatch.setattr(seat_act_check.settings, "seat_act_check_interval_seconds", 0)

    async def boom(*args, **kwargs):
        raise AssertionError("disabled loop must not scan")

    monkeypatch.setattr(seat_act_check, "get_pool", boom)
    monkeypatch.setattr(seat_act_check, "apply_seat_act_check", boom)
    await seat_act_check.seat_act_check_loop()


@pytest.mark.asyncio
async def test_resolved_seat_logged_without_header(client, db_pool):
    tag = uuid.uuid4().hex[:10]
    watch_seat = f"watch-{tag}"
    presence_seat = f"pres-{tag}"
    status = await client.get("/session/watch/status", params={"seat": watch_seat})
    assert status.status_code == 200, status.text
    presence = await client.post("/memory/presence", json={
        "identity": presence_seat, "project": f"p-{tag}", "state": "running",
    })
    assert presence.status_code == 200, presence.text
    async with db_pool.acquire() as conn:
        watch_row = await conn.fetchrow(
            "SELECT seat FROM request_log WHERE path = '/session/watch/status' "
            "AND seat = $1 ORDER BY id DESC LIMIT 1",
            watch_seat,
        )
        presence_row = await conn.fetchrow(
            "SELECT seat FROM request_log WHERE path = '/memory/presence' "
            "AND seat = $1 ORDER BY id DESC LIMIT 1",
            presence_seat,
        )
    assert watch_row is not None and watch_row["seat"] == watch_seat
    assert presence_row is not None and presence_row["seat"] == presence_seat


@pytest.mark.asyncio
async def test_loop_failure_is_logged_and_continues(monkeypatch, caplog):
    calls = []
    finished = asyncio.Event()

    async def sleep(seconds):
        calls.append(("sleep", seconds))
        if finished.is_set():
            await asyncio.Event().wait()

    async def apply(since_id):
        calls.append(("apply", since_id))
        n = sum(1 for c in calls if c[0] == "apply")
        if n == 1:
            raise RuntimeError("scan failed")
        finished.set()
        return SimpleNamespace(high_water=since_id + 1, hits=[])

    async def max_id(conn):
        return 7

    class FakeAcquire:
        async def __aenter__(self):
            return object()

        async def __aexit__(self, *args):
            return False

    class FakePool:
        def acquire(self):
            return FakeAcquire()

    async def pool():
        return FakePool()

    monkeypatch.setattr(seat_act_check.settings, "seat_act_check_interval_seconds", 1)
    monkeypatch.setattr(seat_act_check, "asyncio", SimpleNamespace(sleep=sleep, CancelledError=asyncio.CancelledError))
    monkeypatch.setattr(seat_act_check, "get_pool", pool)
    monkeypatch.setattr(seat_act_check, "max_request_log_id", max_id)
    monkeypatch.setattr(seat_act_check, "apply_seat_act_check", apply)
    with caplog.at_level(logging.ERROR, logger=seat_act_check.__name__):
        task = asyncio.create_task(seat_act_check.seat_act_check_loop())
        await asyncio.wait_for(finished.wait(), timeout=2)
        task.cancel()
        await task
    assert ("apply", 7) in calls
    assert any("scan failed" in str(r.exc_info[1]) for r in caplog.records if r.exc_info)
    assert sum(1 for c in calls if c[0] == "apply") == 2


def test_lifespan_schedules_the_loop():
    import inspect
    src = inspect.getsource(main.lifespan)
    assert "seat_act_check_loop" in src


def test_check_lives_in_one_service_module():
    import inspect
    src = inspect.getsource(seat_act_check.check_cross_principal_seat_acts)
    assert "claimant_principal" in src
    assert "is_admin" in src
    # Harness-neutral: never infer a provider from a seat name.
    assert "codex" not in src
    assert "claude" not in src
    assert "cursor" not in src
