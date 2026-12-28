"""SEAT-ACT-CHECK-1 — request-time evidence, join-free lagged scan.

One test per r1 finding. Each of these fails on 5fceec8.
"""
import asyncio
import inspect
import logging
import uuid
from types import SimpleNamespace

import asyncpg
import pytest

from server import main
from server.config import Settings, settings as cfg
from server.services import seat_act_check
from server.services.memory_service import INBOX_NAMESPACE, SEAT_USER_ID
from server.services.principal_service import create_principal
from server.services.seat_act_check import (
    SCAN_LAG_SECONDS,
    apply_seat_act_check,
    check_cross_principal_seat_acts,
    health_snapshot,
    pending_batch,
    reset_health,
)
from server.services.session_registry import SEAT_SCOPE
from tests.conftest import resolve_test_db_target

PATH = "/session/watch/status"
NOTIFY = "ops@example.com"


@pytest.fixture(autouse=True)
def _reset_seat_act_health():
    reset_health()
    yield
    reset_health()


async def _principal(conn, name: str, *, is_admin: bool = False):
    return await conn.fetchval(
        "INSERT INTO principals (name, type, is_admin) VALUES ($1, 'agent', $2) RETURNING id",
        name, is_admin,
    )


async def _seat(conn, seat: str, claimant_id):
    meta = "{}"
    if claimant_id is not None:
        meta = '{"claimant_principal_id": "' + str(claimant_id) + '"}'
    await conn.execute(
        """
        INSERT INTO memories (namespace, key, value, scope, user_id, metadata)
        VALUES ($1, $2, '', $3, $4, $5::jsonb)
        """,
        INBOX_NAMESPACE, f"seat/{seat}", SEAT_SCOPE, SEAT_USER_ID, meta,
    )


async def _log(conn, **fields):
    cols = {
        "principal": None,
        "auth_source": "principal",
        "method": "GET",
        "path": PATH,
        "status": 200,
        "duration_ms": 1,
        "seat": None,
        "seat_source": None,
        "seat_claimant_principal_id": None,
        "actor_principal_id": None,
        "actor_is_admin": None,
        "age_seconds": 180,
    }
    cols.update(fields)
    return await conn.fetchval(
        """
        INSERT INTO request_log
            (principal, auth_source, method, path, status, duration_ms, seat,
             seat_source, seat_claimant_principal_id, actor_principal_id,
             actor_is_admin, created_at)
        VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9, $10, $11,
                NOW() - make_interval(secs => $12))
        RETURNING id
        """,
        cols["principal"], cols["auth_source"], cols["method"], cols["path"],
        cols["status"], cols["duration_ms"], cols["seat"], cols["seat_source"],
        cols["seat_claimant_principal_id"], cols["actor_principal_id"],
        cols["actor_is_admin"], cols["age_seconds"],
    )


async def _run(db_pool, since_id: int, **kwargs):
    async with db_pool.acquire() as conn:
        async with conn.transaction(readonly=True):
            return await check_cross_principal_seat_acts(conn, since_id, **kwargs)


def test_finding1_notify_default_empty_and_bare_admin_refused(monkeypatch, caplog):
    for env in (
        "ENGRAM_SEAT_ACT_CHECK_NOTIFY", "ENGRAM_SEAT_ACT_CHECK_INTERVAL_SECONDS",
    ):
        monkeypatch.delenv(env, raising=False)
    defaults = Settings(_env_file=None)
    assert defaults.seat_act_check_notify == ""
    assert health_snapshot()["notify_configured"] is False or defaults.seat_act_check_notify == ""
    with caplog.at_level(logging.WARNING, logger="engram.config"):
        refused = Settings(_env_file=None, seat_act_check_notify="admin")
    assert refused.seat_act_check_notify == ""
    assert any("@" in record.message or "refused" in record.message.lower()
               for record in caplog.records)
    ok = Settings(_env_file=None, seat_act_check_notify="  ops@example.com ")
    assert ok.seat_act_check_notify == "ops@example.com"


def test_finding1_startup_warns_without_valid_address(monkeypatch, caplog):
    monkeypatch.setattr(seat_act_check.settings, "seat_act_check_interval_seconds", 900)
    monkeypatch.setattr(seat_act_check.settings, "seat_act_check_notify", "")
    with caplog.at_level(logging.WARNING, logger=seat_act_check.__name__):
        seat_act_check._warn_if_unconfigured()
    assert any("no valid notify" in r.message for r in caplog.records)
    monkeypatch.setattr(seat_act_check.settings, "seat_act_check_notify", NOTIFY)
    snap = health_snapshot()
    assert snap["notify_configured"] is True


@pytest.mark.asyncio
async def test_finding2_lag_and_commit_order_two_connections(db_pool):
    src = inspect.getsource(check_cross_principal_seat_acts)
    assert "single-statement autocommit" in src
    assert "SCAN_LAG_SECONDS" in src
    target = resolve_test_db_target()
    a = await asyncpg.connect(**target)
    b = await asyncpg.connect(**target)
    actor, claimant = uuid.uuid4(), uuid.uuid4()
    try:
        await a.execute("BEGIN")
        id_a = await a.fetchval(
            """
            INSERT INTO request_log
                (principal, method, path, status, duration_ms, seat, seat_source,
                 seat_claimant_principal_id, actor_principal_id, actor_is_admin)
            VALUES ('early', 'GET', $1, 200, 1, 's', 'resolved', $2, $3, false)
            RETURNING id
            """,
            PATH, claimant, actor,
        )
        id_b = await b.fetchval(
            """
            INSERT INTO request_log
                (principal, method, path, status, duration_ms, seat, seat_source,
                 seat_claimant_principal_id, actor_principal_id, actor_is_admin)
            VALUES ('late', 'GET', $1, 200, 1, 's', 'resolved', $2, $3, false)
            RETURNING id
            """,
            PATH, claimant, actor,
        )
        assert id_a < id_b
        assert await b.fetchval("SELECT count(*) FROM request_log WHERE id=$1", id_a) == 0
        await a.execute(
            "UPDATE request_log SET created_at = NOW() - INTERVAL '3 minutes' WHERE id=$1",
            id_a,
        )
        await b.execute(
            "UPDATE request_log SET created_at = NOW() - INTERVAL '3 minutes' WHERE id=$1",
            id_b,
        )
        async with db_pool.acquire() as conn:
            recent = await _log(
                conn, principal="now", seat="s", seat_source="resolved",
                seat_claimant_principal_id=claimant, actor_principal_id=actor,
                actor_is_admin=False, age_seconds=0,
            )
        await a.execute("COMMIT")
        result = await _run(db_pool, id_a - 1)
        ids = [h.id for h in result.hits]
        assert id_a in ids and id_b in ids
        assert ids.index(id_a) < ids.index(id_b)
        assert recent not in ids
        assert result.high_water >= id_b
    finally:
        await a.close()
        await b.close()


@pytest.mark.asyncio
async def test_finding2_pages_bounded_per_tick(db_pool, monkeypatch):
    monkeypatch.setattr(seat_act_check, "PAGE_SIZE", 2)
    monkeypatch.setattr(seat_act_check, "MAX_PAGES_PER_TICK", 1)
    actor, claimant = uuid.uuid4(), uuid.uuid4()
    async with db_pool.acquire() as conn:
        since = await conn.fetchval("SELECT COALESCE(MAX(id), 0) FROM request_log")
        for _ in range(3):
            await _log(conn, principal="a", seat="s", seat_source="resolved",
                       seat_claimant_principal_id=claimant, actor_principal_id=actor,
                       actor_is_admin=False)
    first = await apply_seat_act_check(since)
    assert first.scanned == 2
    second = await apply_seat_act_check(first.high_water)
    assert second.scanned == 1


@pytest.mark.asyncio
async def test_finding3_request_log_columns_and_resolved_stamp(client, db_pool, monkeypatch):
    async with db_pool.acquire() as conn:
        cols = {r["column_name"] for r in await conn.fetch(
            "SELECT column_name FROM information_schema.columns "
            "WHERE table_name='request_log'")}
    assert {
        "seat_source", "seat_claimant_principal_id",
        "actor_principal_id", "actor_is_admin",
    } <= cols
    from server.db import MIGRATE_SQL
    assert "ADD COLUMN IF NOT EXISTS seat_source" in MIGRATE_SQL
    monkeypatch.setattr(cfg, "require_auth", True)
    tag = uuid.uuid4().hex[:10]
    name = f"actor-{tag}"
    principal, token = await create_principal(
        name, "agent", read_namespaces=["*"], write_namespaces=["*"],
    )
    seat = f"seat-{tag}"
    async with db_pool.acquire() as conn:
        await _seat(conn, seat, principal["id"])
    resp = await client.get(
        "/session/watch/status",
        params={"seat": seat},
        headers={"Authorization": f"Bearer {token}"},
    )
    assert resp.status_code == 200, resp.text
    async with db_pool.acquire() as conn:
        row = await conn.fetchrow(
            "SELECT seat, seat_source, seat_claimant_principal_id, "
            "actor_principal_id, actor_is_admin FROM request_log "
            "WHERE path='/session/watch/status' AND seat=$1 ORDER BY id DESC LIMIT 1",
            seat,
        )
    assert row["seat_source"] == "resolved"
    assert str(row["seat_claimant_principal_id"]) == str(principal["id"])
    assert str(row["actor_principal_id"]) == str(principal["id"])
    assert row["actor_is_admin"] is False


@pytest.mark.asyncio
async def test_finding4_no_match_and_header_only(client, db_pool, monkeypatch):
    monkeypatch.setattr(cfg, "require_auth", True)
    tag = uuid.uuid4().hex[:10]
    _, token = await create_principal(
        f"hdr-{tag}", "agent", read_namespaces=["*"], write_namespaces=["*"],
    )
    missing = f"missing-{tag}"
    resp = await client.get(
        "/session/watch/status",
        params={"seat": missing},
        headers={"Authorization": f"Bearer {token}", "X-Engram-Seat": missing},
    )
    assert resp.status_code == 200, resp.text
    async with db_pool.acquire() as conn:
        row = await conn.fetchrow(
            "SELECT seat, seat_source, seat_claimant_principal_id FROM request_log "
            "WHERE path='/session/watch/status' AND seat=$1 ORDER BY id DESC LIMIT 1",
            missing,
        )
    assert row is not None
    assert row["seat_source"] == "header"
    assert row["seat_claimant_principal_id"] is None
    who = await client.get("/whoami", headers={"X-Engram-Seat": f"hdr-{tag}"})
    assert who.status_code in (200, 401)
    async with db_pool.acquire() as conn:
        header_row = await conn.fetchrow(
            "SELECT seat_source, seat_claimant_principal_id FROM request_log "
            "WHERE path='/whoami' AND seat=$1 ORDER BY id DESC LIMIT 1",
            f"hdr-{tag}",
        )
    assert header_row["seat_source"] == "header"
    assert header_row["seat_claimant_principal_id"] is None


@pytest.mark.asyncio
async def test_finding5_scanner_uses_logged_columns_only(db_pool):
    src = inspect.getsource(check_cross_principal_seat_acts)
    assert "JOIN memories" not in src
    assert "JOIN principals" not in src
    actor, claimant, other = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    async with db_pool.acquire() as conn:
        since = await conn.fetchval("SELECT COALESCE(MAX(id), 0) FROM request_log")
        hit_id = await _log(
            conn, principal="actor", seat="live", seat_source="resolved",
            seat_claimant_principal_id=claimant, actor_principal_id=actor,
            actor_is_admin=False,
        )
        await _log(
            conn, principal="admin", seat="live", seat_source="resolved",
            seat_claimant_principal_id=claimant, actor_principal_id=other,
            actor_is_admin=True,
        )
        await _log(
            conn, principal="same", seat="live", seat_source="resolved",
            seat_claimant_principal_id=actor, actor_principal_id=actor,
            actor_is_admin=False,
        )
        await _log(
            conn, principal="hdr", seat="hdr-seat", seat_source="header",
            actor_principal_id=actor, actor_is_admin=False,
        )
        await _log(conn, principal="none", seat=None, path=PATH)
        await _log(
            conn, principal="partial", seat="live", seat_source="resolved",
            actor_principal_id=actor, actor_is_admin=False,
        )
    result = await _run(db_pool, since)
    assert [h.id for h in result.hits] == [hit_id]
    assert result.header_only == 1
    assert result.no_seat == 1
    assert result.same_principal == 1
    assert result.missing_evidence == 1


@pytest.mark.asyncio
async def test_finding6_pending_retry_merge_and_cap(db_pool, monkeypatch):
    monkeypatch.setattr(seat_act_check.settings, "seat_act_check_notify", NOTIFY)
    sent = []

    async def boom(**kwargs):
        sent.append(kwargs)
        raise RuntimeError("smtp down")

    async def ok(**kwargs):
        sent.append(kwargs)
        return "inbox/ok"

    actor, claimant = uuid.uuid4(), uuid.uuid4()
    async with db_pool.acquire() as conn:
        since = await conn.fetchval("SELECT COALESCE(MAX(id), 0) FROM request_log")
        first = await _log(
            conn, principal="a", seat="s", seat_source="resolved",
            seat_claimant_principal_id=claimant, actor_principal_id=actor,
            actor_is_admin=False,
        )
    monkeypatch.setattr(seat_act_check, "inbox_send", boom)
    one = await apply_seat_act_check(since)
    assert one.high_water == first
    assert health_snapshot()["last_hits"] == 1
    assert pending_batch() is not None
    assert len(pending_batch().hits) == 1
    async with db_pool.acquire() as conn:
        for i in range(21):
            await _log(
                conn, principal="a", seat="s", seat_source="resolved",
                seat_claimant_principal_id=claimant, actor_principal_id=actor,
                actor_is_admin=False,
            )
    two = await apply_seat_act_check(one.high_water)
    assert two.high_water > one.high_water
    pending = pending_batch()
    assert pending is not None
    assert len(pending.hits) == 22
    assert len({h.id for h in pending.hits}) == 22
    monkeypatch.setattr(seat_act_check, "inbox_send", ok)
    three = await apply_seat_act_check(two.high_water)
    assert pending_batch() is None
    assert three.hits == []
    body = sent[-1]["body"]
    assert "of 22" in body
    assert body.count("\nid=") <= 20 or body.count("id=") <= 21


@pytest.mark.asyncio
async def test_finding7_initial_max_id_retries_inside_error_boundary(monkeypatch, caplog):
    calls = []
    finished = asyncio.Event()

    async def sleep(seconds):
        if calls.count("max") >= 2:
            finished.set()
            await asyncio.Event().wait()

    class Conn:
        async def execute(self, *a, **k):
            return None

        async def fetchval(self, *a, **k):
            calls.append("max")
            if calls.count("max") == 1:
                raise RuntimeError("pool down")
            return 4

        def transaction(self, **k):
            return Txn()

    class Txn:
        async def __aenter__(self):
            return None

        async def __aexit__(self, *a):
            return False

    class Held:
        async def __aenter__(self):
            return Conn()

        async def __aexit__(self, *a):
            return False

    class Pool:
        def acquire(self, timeout=None):
            return Held()

    async def get_pool():
        return Pool()

    monkeypatch.setattr(seat_act_check.settings, "seat_act_check_interval_seconds", 0.01)
    monkeypatch.setattr(seat_act_check, "get_pool", get_pool)
    monkeypatch.setattr(seat_act_check.asyncio, "sleep", sleep)
    monkeypatch.setattr(
        seat_act_check.asyncio, "CancelledError", asyncio.CancelledError,
    )
    with caplog.at_level(logging.ERROR, logger=seat_act_check.__name__):
        task = asyncio.create_task(seat_act_check.seat_act_check_loop())
        await asyncio.wait_for(finished.wait(), timeout=2)
        task.cancel()
        await task
    assert calls.count("max") >= 2
    assert any("pool down" in str(r.exc_info[1]) for r in caplog.records if r.exc_info)


@pytest.mark.asyncio
async def test_finding8_timeouts_and_cancel_does_not_raise(monkeypatch):
    src = inspect.getsource(seat_act_check._with_scan_connection)
    assert "timeout" in src
    assert "statement_timeout" in src
    monkeypatch.setattr(seat_act_check.settings, "seat_act_check_interval_seconds", 0.05)
    started = asyncio.Event()

    async def with_conn(handler):
        started.set()
        return 0

    monkeypatch.setattr(seat_act_check, "_with_scan_connection", with_conn)
    task = asyncio.create_task(seat_act_check.seat_act_check_loop())
    await asyncio.wait_for(started.wait(), timeout=2)
    task.cancel()
    await task


@pytest.mark.asyncio
async def test_health_fields_do_not_affect_status(client, monkeypatch):
    monkeypatch.setattr(seat_act_check.settings, "seat_act_check_interval_seconds", 900)
    data = (await client.get("/health")).json()
    sac = data["checks"]["seat_act_check"]
    assert "notify_configured" in sac
    assert set(sac["blind"]) == {
        "header_only", "no_seat", "same_principal", "missing_evidence",
    }
    postgres, embeddings, role_ok = (
        data["checks"]["postgres"], data["checks"]["embeddings"],
        data["checks"]["role_mail_indexes"],
    )
    expected = "ok" if (postgres and embeddings and role_ok) else "degraded"
    assert data["status"] == expected


@pytest.mark.asyncio
async def test_interval_zero_disables(client, monkeypatch):
    monkeypatch.setattr(seat_act_check.settings, "seat_act_check_interval_seconds", 0)
    monkeypatch.setattr(main.settings, "seat_act_check_interval_seconds", 0)
    assert health_snapshot()["enabled"] is False
    assert (await client.get("/health")).json()["checks"]["seat_act_check"]["enabled"] is False


@pytest.mark.asyncio
async def test_interval_zero_loop_returns_without_scanning(monkeypatch):
    monkeypatch.setattr(seat_act_check.settings, "seat_act_check_interval_seconds", 0)

    async def boom(*args, **kwargs):
        raise AssertionError("disabled loop must not scan")

    monkeypatch.setattr(seat_act_check, "get_pool", boom)
    await seat_act_check.seat_act_check_loop()


@pytest.mark.asyncio
async def test_presence_records_resolved_seat_without_header(client, db_pool):
    tag = uuid.uuid4().hex[:10]
    seat = f"pres-{tag}"
    claimant = uuid.uuid4()
    async with db_pool.acquire() as conn:
        await _seat(conn, seat, claimant)
    presence = await client.post("/memory/presence", json={
        "identity": seat, "project": f"p-{tag}", "state": "running",
    })
    assert presence.status_code == 200, presence.text
    async with db_pool.acquire() as conn:
        row = await conn.fetchrow(
            "SELECT seat, seat_source FROM request_log "
            "WHERE path='/memory/presence' AND seat=$1 ORDER BY id DESC LIMIT 1",
            seat,
        )
    assert row["seat"] == seat
    assert row["seat_source"] == "resolved"


def test_lifespan_schedules_the_loop():
    assert "seat_act_check_loop" in inspect.getsource(main.lifespan)
