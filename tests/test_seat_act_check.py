"""SEAT-ACT-CHECK-1 — operation-reported evidence, overlapping lagged scan.

One test per r2 finding. Probe SELECTs are forbidden.
"""
import asyncio
import contextlib
import inspect
import json
import logging
import uuid
from datetime import datetime, timedelta, timezone

import asyncpg
import pytest

from server import main
from server import db as dbmod
from server.config import Settings, settings as cfg
from server.services import seat_act_check
from server.services.memory_service import INBOX_NAMESPACE, SEAT_USER_ID
from server.services.principal_service import create_principal
from server.services.request_log import record_request
from server.services.seat_act_check import (
    SCAN_LAG_SECONDS,
    SCAN_OVERLAP_SECONDS,
    WATCH_AND_PRESENCE_PATHS,
    apply_seat_act_check,
    check_cross_principal_seat_acts,
    health_snapshot,
    next_batch,
    pending_batch,
    reset_health,
    seed_frontier,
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


async def _wipe_watch_log(db_pool):
    async with db_pool.acquire() as conn:
        await conn.execute(
            "DELETE FROM request_log WHERE path = ANY($1::text[])",
            list(WATCH_AND_PRESENCE_PATHS),
        )


async def _principal(conn, name: str, *, is_admin: bool = False):
    return await conn.fetchval(
        "INSERT INTO principals (name, type, is_admin) VALUES ($1, 'agent', $2) RETURNING id",
        name, is_admin,
    )


async def _seat(conn, seat: str, claimant_id, project: str = ""):
    meta = "{}"
    if claimant_id is not None:
        meta = '{"claimant_principal_id": "' + str(claimant_id) + '"}'
    await conn.execute(
        """
        INSERT INTO memories (namespace, key, value, scope, user_id, project, metadata)
        VALUES ($1, $2, '', $3, $4, $5, $6::jsonb)
        """,
        INBOX_NAMESPACE, f"seat/{seat}", SEAT_SCOPE, SEAT_USER_ID, project, meta,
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


async def _window(conn, **kwargs):
    now = datetime.now(timezone.utc)
    window_end = now - timedelta(seconds=SCAN_LAG_SECONDS)
    overlap_start = now - timedelta(hours=1)
    async with conn.transaction(readonly=True):
        return await check_cross_principal_seat_acts(
            conn, window_end=window_end, overlap_start=overlap_start,
            cursor_at=overlap_start, cursor_id=0, **kwargs,
        )


def _seed_past():
    seed_frontier(datetime.now(timezone.utc) - timedelta(hours=1))


def test_finding1_notify_default_empty_and_bare_admin_refused(monkeypatch, caplog):
    for env in (
        "ENGRAM_SEAT_ACT_CHECK_NOTIFY", "ENGRAM_SEAT_ACT_CHECK_INTERVAL_SECONDS",
    ):
        monkeypatch.delenv(env, raising=False)
    defaults = Settings(_env_file=None)
    assert defaults.seat_act_check_notify == ""
    with caplog.at_level(logging.WARNING, logger="engram.config"):
        refused = Settings(_env_file=None, seat_act_check_notify="admin")
    assert refused.seat_act_check_notify == ""
    ok = Settings(_env_file=None, seat_act_check_notify="  ops@example.com ")
    assert ok.seat_act_check_notify == "ops@example.com"


def test_no_probe_query_in_watch_or_presence():
    from server.routers import memory as memory_router
    from server.routers import session as session_router
    from server.services import memory_service, watch_claim
    for src in (
        inspect.getsource(memory_router.update_presence),
        inspect.getsource(session_router.watch_claim_endpoint),
        inspect.getsource(session_router.watch_status_endpoint),
        inspect.getsource(watch_claim.watch_claim),
        inspect.getsource(memory_service.presence_update),
        inspect.getsource(seat_act_check.check_cross_principal_seat_acts),
    ):
        assert "load_seat_act_evidence" not in src
        assert "stamp_seat_act_evidence" not in src
        assert "SELECT key, metadata->>'claimant_principal_id'" not in src


@pytest.mark.asyncio
async def test_finding2_overlap_counts_late_commit_once(db_pool):
    await _wipe_watch_log(db_pool)
    _seed_past()
    src = inspect.getsource(check_cross_principal_seat_acts)
    assert "SCAN_OVERLAP_SECONDS" in src
    rec = inspect.getsource(record_request)
    assert "SET LOCAL" not in rec
    assert "transaction()" not in rec
    assert dbmod.REQUEST_LOG_WRITER_SERVER_SETTINGS["statement_timeout"] == "5s"
    assert dbmod.REQUEST_LOG_WRITER_SERVER_SETTINGS[
        "idle_in_transaction_session_timeout"] == "5s"
    assert "max_size=1" in inspect.getsource(dbmod.init_pool)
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
        await a.execute(
            "UPDATE request_log SET created_at = NOW() - INTERVAL '3 minutes' WHERE id=$1",
            id_a,
        )
        await b.execute(
            "UPDATE request_log SET created_at = NOW() - INTERVAL '3 minutes' WHERE id=$1",
            id_b,
        )
        first = await apply_seat_act_check()
        assert id_b in [h.id for h in first.hits]
        assert id_a not in [h.id for h in first.hits]
        await a.execute("COMMIT")
        second = await apply_seat_act_check()
        assert [h.id for h in second.hits] == [id_a]
        third = await apply_seat_act_check()
        assert id_a not in [h.id for h in third.hits]
        assert id_b not in [h.id for h in third.hits]
        assert health_snapshot()["total_hits"] == 2
    finally:
        await a.close()
        await b.close()


@pytest.mark.asyncio
async def test_finding2_cursor_resumes_after_full_page_and_skips_prestart(
    db_pool, monkeypatch,
):
    await _wipe_watch_log(db_pool)
    start = datetime.now(timezone.utc)
    seed_frontier(start - timedelta(minutes=30))
    monkeypatch.setattr(seat_act_check, "PAGE_SIZE", 2)
    monkeypatch.setattr(seat_act_check, "MAX_PAGES_PER_TICK", 1)
    actor, claimant = uuid.uuid4(), uuid.uuid4()
    async with db_pool.acquire() as conn:
        pre = await _log(
            conn, principal="pre", seat="s", seat_source="resolved",
            seat_claimant_principal_id=claimant, actor_principal_id=actor,
            actor_is_admin=False, age_seconds=3600,
        )
        ids = [
            await _log(conn, principal="a", seat="s", seat_source="resolved",
                       seat_claimant_principal_id=claimant, actor_principal_id=actor,
                       actor_is_admin=False)
            for _ in range(3)
        ]
    first = await apply_seat_act_check()
    assert first.scanned == 2
    assert first.drained is False
    assert pre not in [h.id for h in first.hits]
    seat_act_check._clock_override = start + timedelta(seconds=30)
    second = await apply_seat_act_check()
    assert second.scanned == 1
    scanned = {h.id for h in first.hits} | {h.id for h in second.hits}
    assert scanned == set(ids)
    assert pre not in scanned


@pytest.mark.asyncio
async def test_finding3_operation_stamps_from_loaded_row(client, db_pool, monkeypatch):
    await _wipe_watch_log(db_pool)
    async with db_pool.acquire() as conn:
        cols = {r["column_name"] for r in await conn.fetch(
            "SELECT column_name FROM information_schema.columns "
            "WHERE table_name='request_log'")}
    assert {
        "seat_source", "seat_claimant_principal_id",
        "actor_principal_id", "actor_is_admin",
    } <= cols
    monkeypatch.setattr(cfg, "require_auth", True)
    tag = uuid.uuid4().hex[:10]
    name = f"actor-{tag}"
    principal, token = await create_principal(
        name, "agent", read_namespaces=["*"], write_namespaces=["*"],
    )
    seat = f"seat-{tag}"
    project = f"p-{tag}"
    async with db_pool.acquire() as conn:
        await _seat(conn, seat, principal["id"], project=project)
    resp = await client.post(
        "/memory/presence",
        json={"identity": seat, "project": project, "state": "running"},
        headers={"Authorization": f"Bearer {token}"},
    )
    assert resp.status_code == 200, resp.text
    async with db_pool.acquire() as conn:
        row = await conn.fetchrow(
            "SELECT seat, seat_source, seat_claimant_principal_id, "
            "actor_principal_id, actor_is_admin FROM request_log "
            "WHERE path='/memory/presence' AND seat=$1 ORDER BY id DESC LIMIT 1",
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
    await _wipe_watch_log(db_pool)
    _seed_past()
    src = inspect.getsource(check_cross_principal_seat_acts)
    assert "JOIN memories" not in src
    assert "JOIN principals" not in src
    actor, claimant, other = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    async with db_pool.acquire() as conn:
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
        result = await _window(conn)
    assert [h.id for h in result.hits] == [hit_id]
    assert result.header_only == 1
    assert result.no_seat == 1
    assert result.same_principal == 1
    assert result.missing_evidence == 1


@pytest.mark.asyncio
async def test_finding6_frozen_key_next_batch_and_cap(db_pool, monkeypatch):
    await _wipe_watch_log(db_pool)
    _seed_past()
    monkeypatch.setattr(seat_act_check.settings, "seat_act_check_notify", NOTIFY)
    sent = []

    async def boom(**kwargs):
        sent.append(kwargs)
        raise RuntimeError("smtp down")

    async def ok(**kwargs):
        sent.append(kwargs)
        return kwargs.get("message_id") or "inbox/ok"

    actor, claimant = uuid.uuid4(), uuid.uuid4()
    async with db_pool.acquire() as conn:
        first = await _log(
            conn, principal="a", seat="s", seat_source="resolved",
            seat_claimant_principal_id=claimant, actor_principal_id=actor,
            actor_is_admin=False,
        )
    monkeypatch.setattr(seat_act_check, "inbox_send", boom)
    one = await apply_seat_act_check()
    assert one.hit_count == 1
    pending = pending_batch()
    assert pending is not None
    assert pending.inbox_key and pending.inbox_key.startswith("inbox/seat-act-")
    key = pending.inbox_key
    assert pending.hit_count == 1
    async with db_pool.acquire() as conn:
        for _ in range(21):
            await _log(
                conn, principal="a", seat="s", seat_source="resolved",
                seat_claimant_principal_id=claimant, actor_principal_id=actor,
                actor_is_admin=False,
            )
    two = await apply_seat_act_check()
    assert pending_batch().inbox_key == key
    nxt = next_batch()
    assert nxt is not None
    assert nxt.hit_count == 21
    assert len(nxt.hits) == 20
    monkeypatch.setattr(seat_act_check, "inbox_send", ok)
    three = await apply_seat_act_check()
    assert any(call.get("message_id") == key for call in sent)
    later = [call.get("message_id") for call in sent if call.get("message_id") != key]
    assert pending_batch() is None or pending_batch().inbox_key != key
    body = sent[0]["body"]
    assert "of 1" in body or "hits=1" in body


@pytest.mark.asyncio
async def test_finding_migration_own_txn_lock_timeout(db_pool, monkeypatch):
    src = inspect.getsource(dbmod.ensure_request_log_evidence_columns)
    assert "lock_timeout = '2s'" in src
    assert "information_schema" in inspect.getsource(dbmod.request_log_column_names)
    assert "ADD COLUMN IF NOT EXISTS seat_source" not in dbmod.MIGRATE_SQL

    class Txn:
        async def __aenter__(self):
            return None

        async def __aexit__(self, *a):
            return False

    class Conn:
        async def execute(self, sql, *a):
            if "ALTER TABLE request_log ADD COLUMN" in sql:
                raise asyncpg.LockNotAvailableError()
            return None

        async def fetchval(self, *a, **k):
            return 0

        async def fetch(self, *a, **k):
            return []

        def transaction(self):
            return Txn()

    class Held:
        async def __aenter__(self):
            return Conn()

        async def __aexit__(self, *a):
            return False

    class Pool:
        def acquire(self, timeout=None):
            return Held()

    dbmod._request_log_evidence_columns = True
    ok = await dbmod.ensure_request_log_evidence_columns(Pool())
    assert ok is False
    assert dbmod.request_log_evidence_columns_ready() is False
    dbmod._request_log_evidence_columns = True
    snap = health_snapshot()
    assert "evidence_columns" in snap
    src_init = inspect.getsource(dbmod.init_pool)
    assert "strip_request_log_alters" in src_init
    assert "request_log_column_names" in src_init
    stripped = dbmod.strip_request_log_alters(dbmod.MIGRATE_SQL)
    assert "ALTER TABLE request_log ADD COLUMN" not in stripped
    idx_src = inspect.getsource(dbmod.ensure_request_log_indexes)
    assert "pg_class" in inspect.getsource(dbmod.request_log_index_names)
    assert "pg_index" in inspect.getsource(dbmod.request_log_index_names)
    assert "lock_timeout = '2s'" in idx_src
    assert "strip_request_log_indexes" in inspect.getsource(dbmod.init_pool)
    stripped_idx = dbmod.strip_request_log_indexes(dbmod.MIGRATE_SQL)
    assert "idx_request_log_machine" not in stripped_idx
    assert "idx_request_log_public" not in stripped_idx
    stripped_schema = dbmod.strip_request_log_indexes(dbmod.SCHEMA_SQL)
    for name in dbmod.REQUEST_LOG_INDEX_NAMES:
        assert f"CREATE INDEX IF NOT EXISTS {name}" not in stripped_schema
        assert f"CREATE INDEX IF NOT EXISTS {name}" not in stripped_idx
    assert "CREATE INDEX IF NOT EXISTS idx_request_log_created" not in dbmod.SCHEMA_SQL
    assert "CREATE INDEX IF NOT EXISTS idx_request_log_principal" not in dbmod.SCHEMA_SQL
    assert "CREATE INDEX IF NOT EXISTS idx_request_log_path" not in dbmod.SCHEMA_SQL
    assert "ADD COLUMN IF NOT EXISTS seat_source" in inspect.getsource(
        dbmod.ensure_request_log_evidence_columns
    )
    monkeypatch.setattr(dbmod, "_request_log_evidence_columns", False)
    await record_request(
        principal="legacy", auth_source="principal", method="GET",
        path="/whoami", status=200, duration_ms=1,
    )


@pytest.mark.asyncio
async def test_finding8_timeouts_deadline_and_cancel_does_not_raise(monkeypatch):
    src = inspect.getsource(seat_act_check._with_scan_connection)
    assert "timeout" in src
    assert "statement_timeout" in src
    assert "wait_for" in inspect.getsource(seat_act_check._try_notify)
    assert "NOTIFY_DEADLINE_SECONDS" in inspect.getsource(seat_act_check)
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
    assert "evidence_columns" in sac
    assert sac["farewell_blind"] is True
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
    await _wipe_watch_log(db_pool)
    tag = uuid.uuid4().hex[:10]
    seat = f"pres-{tag}"
    project = f"p-{tag}"
    claimant = uuid.uuid4()
    async with db_pool.acquire() as conn:
        await _seat(conn, seat, claimant, project=project)
    presence = await client.post("/memory/presence", json={
        "identity": seat, "project": project, "state": "running",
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


@pytest.mark.asyncio
async def test_r4_one_row_page_overlap_dedupes_once(db_pool, monkeypatch):
    await _wipe_watch_log(db_pool)
    _seed_past()
    monkeypatch.setattr(seat_act_check, "PAGE_SIZE", 1)
    actor, claimant = uuid.uuid4(), uuid.uuid4()
    async with db_pool.acquire() as conn:
        hit = await _log(
            conn, principal="a", seat="s", seat_source="resolved",
            seat_claimant_principal_id=claimant, actor_principal_id=actor,
            actor_is_admin=False, age_seconds=180,
        )
    result = await apply_seat_act_check()
    assert [h.id for h in result.hits] == [hit]
    again = await apply_seat_act_check()
    assert hit not in [h.id for h in again.hits]
    assert health_snapshot()["total_hits"] == 1


@pytest.mark.asyncio
async def test_r4_late_lower_id_at_cursor_timestamp(db_pool):
    await _wipe_watch_log(db_pool)
    _seed_past()
    actor, claimant = uuid.uuid4(), uuid.uuid4()
    ts = datetime.now(timezone.utc) - timedelta(seconds=180)
    target = resolve_test_db_target()
    early = await asyncpg.connect(**target)
    late = await asyncpg.connect(**target)
    try:
        await early.execute("BEGIN")
        low = await early.fetchval(
            """
            INSERT INTO request_log
                (principal, method, path, status, duration_ms, seat, seat_source,
                 seat_claimant_principal_id, actor_principal_id, actor_is_admin)
            VALUES ('lo', 'GET', $1, 200, 1, 's', 'resolved', $2, $3, false)
            RETURNING id
            """,
            PATH, claimant, actor,
        )
        high = await late.fetchval(
            """
            INSERT INTO request_log
                (principal, method, path, status, duration_ms, seat, seat_source,
                 seat_claimant_principal_id, actor_principal_id, actor_is_admin)
            VALUES ('hi', 'GET', $1, 200, 1, 's', 'resolved', $2, $3, false)
            RETURNING id
            """,
            PATH, claimant, actor,
        )
        assert low < high
        await late.execute("UPDATE request_log SET created_at = $1 WHERE id=$2", ts, high)
        await early.execute("UPDATE request_log SET created_at = $1 WHERE id=$2", ts, low)
        first = await apply_seat_act_check()
        assert [h.id for h in first.hits] == [high]
        await early.execute("COMMIT")
        second = await apply_seat_act_check()
        assert [h.id for h in second.hits] == [low]
    finally:
        await early.close()
        await late.close()


@pytest.mark.asyncio
async def test_r4_rollback_does_not_publish_evidence(db_pool, monkeypatch):
    from server.services.memory_service import presence_update
    published = []
    monkeypatch.setattr(
        "server.request_logging.report_observed_seat",
        lambda *a, **k: published.append((a, k)),
    )
    original = asyncpg.Connection.execute

    async def execute(self, query, *args, **kwargs):
        sql = query if isinstance(query, str) else ""
        if "SET value =" in sql and "metadata =" in sql:
            raise RuntimeError("commit-path boom")
        return await original(self, query, *args, **kwargs)

    monkeypatch.setattr(asyncpg.Connection, "execute", execute)
    tag = uuid.uuid4().hex[:10]
    seat = f"rb-{tag}"
    project = f"p-{tag}"
    async with db_pool.acquire() as conn:
        await _seat(conn, seat, uuid.uuid4(), project=project)
    with pytest.raises(RuntimeError, match="commit-path boom"):
        await presence_update(seat, project, "running", provider="codex")
    assert published == []


@pytest.mark.asyncio
async def test_r4_beat_release_join_nonce_or_blind(client, db_pool, monkeypatch):
    from server.services import watch_claim
    beat_src = inspect.getsource(watch_claim.watch_beat)
    rel_src = inspect.getsource(watch_claim.watch_release)
    assert "session_nonce" in beat_src and "seat_nonce" in beat_src
    assert "session_nonce" in rel_src and "seat_nonce" in rel_src
    status_src = inspect.getsource(watch_claim._holder_session_key)
    assert "session_nonce" in status_src


@pytest.mark.asyncio
async def test_r4_farewell_modes_missing_seat(client, db_pool, monkeypatch):
    from fastapi import HTTPException
    from server.services.inbox_authz import Decision
    from server.services.memory_service import presence_farewell, presence_update

    tag = uuid.uuid4().hex[:10]
    ident = f"fw-{tag}"
    project = f"p-{tag}"
    await presence_update(ident, project, "running", provider="codex",
                          session_nonce="n1")

    off = Decision(endpoint="/memory/presence/farewell", principal={"name": "x"},
                   mode="off")
    assert await presence_farewell(ident, project, authz=off, session_nonce="n1") is True

    tag2 = uuid.uuid4().hex[:10]
    ident2 = f"fw-{tag2}"
    await presence_update(ident2, project, "running", provider="codex",
                          session_nonce="n1")
    report = Decision(
        endpoint="/memory/presence/farewell",
        principal={"name": "reporter", "is_admin": False},
        mode="report",
    )
    assert await presence_farewell(ident2, project, authz=report, session_nonce="n1") is True

    tag3 = uuid.uuid4().hex[:10]
    ident3 = f"fw-{tag3}"
    await presence_update(ident3, project, "running", provider="codex",
                          session_nonce="n1")
    enforce = Decision(
        endpoint="/memory/presence/farewell",
        principal={"name": "enforcer", "is_admin": False},
        mode="enforce",
    )
    with pytest.raises(HTTPException) as exc:
        await presence_farewell(ident3, project, authz=enforce, session_nonce="n1")
    assert exc.value.status_code == 403
    async with db_pool.acquire() as conn:
        md = await conn.fetchval(
            "SELECT metadata FROM memories WHERE key=$1 AND scope='presence'",
            f"presence/{ident3}",
        )
    if isinstance(md, str):
        import json
        md = json.loads(md)
    assert not md.get("farewell_at"), md


def test_r7_farewell_sql_matches_c40e4f0_and_stamps_nothing():
    from server.services import memory_service
    src = inspect.getsource(memory_service.presence_farewell)
    assert "report_observed_seat" not in src
    assert "fetchval" not in src
    assert "effective_nonce" not in src
    assert "WITH seat AS" not in src


@pytest.mark.asyncio
async def test_r5_page2_timeout_drops_tick_retry_counts_page1_once(db_pool, monkeypatch):
    await _wipe_watch_log(db_pool)
    _seed_past()
    monkeypatch.setattr(seat_act_check, "PAGE_SIZE", 1)
    monkeypatch.setattr(seat_act_check, "MAX_PAGES_PER_TICK", 8)
    actor, claimant = uuid.uuid4(), uuid.uuid4()
    async with db_pool.acquire() as conn:
        page1 = await _log(
            conn, principal="a", seat="s", seat_source="resolved",
            seat_claimant_principal_id=claimant, actor_principal_id=actor,
            actor_is_admin=False, age_seconds=180,
        )
        await _log(
            conn, principal="b", seat="s", seat_source="resolved",
            seat_claimant_principal_id=claimant, actor_principal_id=actor,
            actor_is_admin=False, age_seconds=180,
        )
    pages = {"n": 0}
    real = seat_act_check._with_scan_connection

    async def once_then_timeout(handler):
        pages["n"] += 1
        if pages["n"] == 2:
            raise asyncio.TimeoutError()
        return await real(handler)

    monkeypatch.setattr(seat_act_check, "_with_scan_connection", once_then_timeout)
    with pytest.raises(asyncio.TimeoutError):
        await apply_seat_act_check()
    assert health_snapshot()["total_hits"] == 0
    assert seat_act_check._seen_ids == {}
    monkeypatch.setattr(seat_act_check, "_with_scan_connection", real)
    retry = await apply_seat_act_check()
    assert [h.id for h in retry.hits].count(page1) == 1
    assert page1 in [h.id for h in retry.hits]
    assert health_snapshot()["total_hits"] == 2


@pytest.mark.asyncio
async def test_r5_farewell_off_handoff_stamps_nothing(db_pool, monkeypatch):
    from server.services.inbox_authz import Decision
    from server.services.memory_service import presence_farewell, presence_update

    monkeypatch.setattr(cfg, "inbox_authz_mode", "off")
    tag = uuid.uuid4().hex[:10]
    ident = f"fw-{tag}"
    project = f"p-{tag}"
    first = uuid.uuid4()
    await presence_update(ident, project, "running", provider="codex",
                          session_nonce="n1")
    async with db_pool.acquire() as conn:
        await conn.execute(
            """
            INSERT INTO memories (namespace, key, value, scope, user_id, project, metadata)
            VALUES ($1, $2, '', $3, $4, $5, $6::jsonb)
            """,
            INBOX_NAMESPACE, f"seat/{ident}", SEAT_SCOPE, SEAT_USER_ID, project,
            '{"claimant_principal_id": "' + str(first) + '", "session_nonce": "n1"}',
        )
    published = []
    monkeypatch.setattr(
        "server.request_logging.report_observed_seat",
        lambda *a, **k: published.append((a, k)),
    )
    off = Decision(endpoint="/memory/presence/farewell", principal={"name": "x"},
                   mode="off")
    assert await presence_farewell(ident, project, authz=off, session_nonce="n1") is True
    assert published == []


@pytest.mark.asyncio
async def test_r5_indexes_present_startup_takes_no_request_log_lock(db_pool):
    async with db_pool.acquire() as conn:
        existing = await dbmod.request_log_index_names(conn)
    assert set(dbmod.REQUEST_LOG_INDEX_NAMES) <= existing
    target = resolve_test_db_target()
    locker = await asyncpg.connect(**target)
    try:
        await locker.execute("BEGIN")
        await locker.execute("LOCK TABLE request_log IN ACCESS EXCLUSIVE MODE")
        await asyncio.wait_for(dbmod.ensure_request_log_indexes(db_pool), timeout=2)
    finally:
        await locker.execute("ROLLBACK")
        await locker.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["off", "report", "enforce"])
async def test_r6_checking_handoff_after_row_lock_wait_not_old_claimant(
        db_pool, monkeypatch, mode):
    from server.services.inbox_authz import Decision
    from server.services.memory_service import presence_farewell, presence_update

    monkeypatch.setattr(cfg, "inbox_authz_mode", mode)
    tag = uuid.uuid4().hex[:10]
    ident = f"fw-{tag}"
    project = f"p-{tag}"
    owner = f"owner-{tag}"
    first, second = uuid.uuid4(), uuid.uuid4()
    await presence_update(ident, project, "running", provider="codex",
                          session_nonce="n1")
    async with db_pool.acquire() as conn:
        await conn.execute(
            """
            INSERT INTO memories (namespace, key, value, scope, user_id, project, metadata)
            VALUES ($1, $2, '', $3, $4, $5, $6::jsonb)
            """,
            INBOX_NAMESPACE, f"seat/{ident}", SEAT_SCOPE, SEAT_USER_ID, project,
            json.dumps({
                "claimant_principal_id": str(first),
                "claimant_principal": owner,
                "session_nonce": "n1",
            }),
        )
    published = []
    monkeypatch.setattr(
        "server.request_logging.report_observed_seat",
        lambda *a, **k: published.append((a, k)),
    )
    target = resolve_test_db_target()
    locker = await asyncpg.connect(**target)
    task = None
    try:
        await locker.execute("BEGIN")
        await locker.execute(
            "SELECT 1 FROM memories WHERE key = $1 AND scope = 'presence' FOR UPDATE",
            f"presence/{ident}",
        )
        authz = Decision(
            endpoint="/memory/presence/farewell",
            principal={"name": owner, "is_admin": False},
            mode=mode,
        )
        task = asyncio.create_task(
            presence_farewell(ident, project, authz=authz, session_nonce="n1"),
        )
        waited = False
        for _ in range(80):
            waiting = await db_pool.fetchval(
                """
                SELECT EXISTS (
                    SELECT 1 FROM pg_stat_activity
                    WHERE pid <> pg_backend_pid()
                      AND wait_event_type = 'Lock'
                      AND query ILIKE '%farewell_at%'
                )
                """
            )
            if waiting:
                waited = True
                break
            await asyncio.sleep(0.05)
        assert waited, "farewell UPDATE never entered a row-lock wait"
        await locker.execute(
            """
            UPDATE memories
            SET metadata = jsonb_set(
                    COALESCE(metadata, '{}'::jsonb),
                    '{claimant_principal_id}', to_jsonb($1::text), true)
            WHERE key = $2 AND scope = $3
            """,
            str(second), f"seat/{ident}", SEAT_SCOPE,
        )
        await locker.execute("COMMIT")
        assert await asyncio.wait_for(task, timeout=10) is True
    finally:
        if task is not None and not task.done():
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await task
        try:
            await locker.execute("ROLLBACK")
        except Exception:
            pass
        await locker.close()
    assert published == []
    async with db_pool.acquire() as conn:
        presence_md = await conn.fetchval(
            "SELECT metadata FROM memories WHERE key=$1 AND scope='presence'",
            f"presence/{ident}",
        )
        seat_md = await conn.fetchval(
            "SELECT metadata FROM memories WHERE key=$1 AND scope=$2",
            f"seat/{ident}", SEAT_SCOPE,
        )
    if isinstance(presence_md, str):
        presence_md = json.loads(presence_md)
    if isinstance(seat_md, str):
        seat_md = json.loads(seat_md)
    assert presence_md.get("farewell_at"), presence_md
    assert presence_md.get("farewell_nonce") == "n1", presence_md
    assert str(seat_md.get("claimant_principal_id")) == str(second)


# Byte-for-byte c40e4f0 presence_farewell: seat SELECT, presence SELECT,
# UPDATE. Checking modes wrap that in a transaction and an advisory lock.
C40E4F0_FAREWELL_CALLS = {"off": 4, "report": 7, "enforce": 7}


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["off", "report", "enforce"])
async def test_r7_farewell_sql_call_count_matches_c40e4f0(db_pool, monkeypatch, mode):
    from tests.test_inbox_authz_sql import record_statements
    from server.services.inbox_authz import Decision
    from server.services.memory_service import presence_farewell, presence_update

    monkeypatch.setattr(cfg, "inbox_authz_mode", mode)
    tag = uuid.uuid4().hex[:10]
    ident = f"fw-{tag}"
    project = f"p-{tag}"
    owner = f"owner-{tag}"
    await presence_update(ident, project, "running", provider="codex",
                          session_nonce="n1")
    async with db_pool.acquire() as conn:
        await conn.execute(
            """
            INSERT INTO memories (namespace, key, value, scope, user_id, project, metadata)
            VALUES ($1, $2, '', $3, $4, $5, $6::jsonb)
            """,
            INBOX_NAMESPACE, f"seat/{ident}", SEAT_SCOPE, SEAT_USER_ID, project,
            json.dumps({
                "claimant_principal_id": str(uuid.uuid4()),
                "claimant_principal": owner,
                "session_nonce": "n1",
            }),
        )
    authz = Decision(
        endpoint="/memory/presence/farewell",
        principal={"name": owner, "is_admin": False},
        mode=mode,
    )
    with record_statements(monkeypatch) as statements:
        assert await presence_farewell(
            ident, project, authz=authz, session_nonce="n1",
        ) is True
    assert len(statements) == C40E4F0_FAREWELL_CALLS[mode], statements
