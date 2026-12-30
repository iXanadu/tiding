"""Measure top-level PostgreSQL statements issued by inbox request paths."""

import json
from contextlib import contextmanager
from hashlib import sha256
from uuid import uuid4

import asyncpg
import pytest

from server.config import settings
from server.services import address_roles, inbox_authz, project_alias

# Counts include asyncpg transaction and pool-reset statements.
# Release and get use the presence and owner-label behavior from 80baaca.
# SEND-ADVISORY-STALE-1: claim/renew void predecessor farewell on presence
# (+1 UPDATE); send consults the seat claim row when composing the advisory
# (+1 SELECT).
BASELINE_SHA = "staleadv"
BASELINE_COUNTS = {
    "claim": 11, "renew": 7, "send": 16, "list": 7,
    "ack": 4, "resolve": 4, "archive": 7, "release": 8,
}
# SHA-256 of the exact off-mode SQL strings, including whitespace.
BASELINE_INBOX_QUERY_SHA256 = [
    "0e29ed386a41b5d0793a8fc5d6ab45ea67ecd613c9346ef5445e60b0af604976",  # list
    "74e1577255fe571ec2f82c3805e87b055ed512b354a51bb8a43f96bb92f2673e",  # wait forward-window mail
    "33d0be40219df3102813122b74f5f34ef95059240d3f1f7fa4730f2c5afa5c0f",  # wait forward-window wakes
    "79f861cb1548a996387a185c04aa7c788e91d5d2ddf3df578dfc73637f482663",  # unread count
    "f8181bbaf216aff56e4adad7604953696712ec09fc57512981c8295739ae2dcb",  # unread by sender
    "56e4192ea5ef94b04724e6e4ba79593898cb515fe6196dcad43e2d83d1ae63c6",  # get
    "66f8e43ea3b0bd54ce749b250e4a99a45f16b96ee5f5c669508ac8d2020156c9",  # stale sweep
]


@contextmanager
def record_statements(monkeypatch, *, exact=False):
    statements = []
    with monkeypatch.context() as patch:
        for method in ("execute", "fetch", "fetchrow", "fetchval"):
            original = getattr(asyncpg.Connection, method)

            async def counted(self, sql, *args, _original=original, **kwargs):
                statements.append(sql if exact else " ".join(sql.split()))
                return await _original(self, sql, *args, **kwargs)

            patch.setattr(asyncpg.Connection, method, counted)
        yield statements


async def assert_generic_plan_avoids_seq_scan(
    conn, sql, param_types, args, tables, *, required_indexes=(),
):
    """PREPARE the SELECT, force its generic plan, and reject Seq Scan on tables."""
    name = f"plan_{uuid4().hex}"
    await conn.execute(f"PREPARE {name} ({', '.join(param_types)}) AS {sql}")
    try:
        await conn.execute("SELECT set_config('plan_cache_mode', 'force_generic_plan', true)")
        quoted = await conn.fetchrow(
            "SELECT " + ", ".join(
                f"quote_nullable(${i}::{typ})" for i, typ in enumerate(param_types, start=1)
            ),
            *args,
        )
        literals = [
            f"NULL::{typ}" if value is None else f"{value}::{typ}"
            for value, typ in zip(quoted, param_types)
        ]
        explain = await conn.fetchval(
            f"EXPLAIN (FORMAT JSON) EXECUTE {name}({', '.join(literals)})",
        )
        pending = [json.loads(explain)[0]["Plan"]]
        seq_scans = []
        used_indexes = set()
        watched = set(tables)
        while pending:
            node = pending.pop()
            pending.extend(node.get("Plans") or [])
            if "Index Name" in node:
                used_indexes.add(node["Index Name"])
            if node.get("Node Type") == "Seq Scan" and node.get("Relation Name") in watched:
                seq_scans.append(node)
        assert not seq_scans, seq_scans
        missing = set(required_indexes) - used_indexes
        assert not missing, (missing, used_indexes)
    finally:
        await conn.execute(f"DEALLOCATE {name}")


@pytest.mark.asyncio
async def test_off_matches_base_request_statement_counts(client, db_pool, monkeypatch):
    monkeypatch.setattr(settings, "session_keys", "off")
    if hasattr(settings, "inbox_authz_mode"):
        monkeypatch.setattr(settings, "inbox_authz_mode", "off")
    project = f"sql-count-{uuid4().hex[:12]}"
    target = f"{project}-seat"
    counts = {}
    await project_alias.refresh(force=True)
    await address_roles.refresh(force=True)

    async def call(name, path, payload):
        with record_statements(monkeypatch) as statements:
            response = await client.post(path, json=payload)
        assert response.status_code == 200, response.text
        assert not any("pg_advisory_xact_lock(" in sql or "pg_advisory_lock(" in sql
                       for sql in statements)
        counts[name] = len(statements)
        return response.json()

    claim = {"session_key": f"{project}-key", "session_nonce": f"{project}-nonce",
             "project": project, "provider": "codex", "preferred_seat": target}
    try:
        assert (await call("claim", "/session/claim", claim))["seat"] == target
        assert (await call("renew", "/session/claim", claim))["seat"] == target
        message = (await call("send", "/memory/send", {
            "to": target, "body": "Statement count sample",
        }))["id"]
        await call("list", "/memory/inbox", {"listen_set": [target], "reader_identity": target,
                                             "mark_delivered": True})
        await call("ack", f"/memory/inbox/{message}/ack", {"reader_identity": target})
        await call("resolve", f"/memory/inbox/{message}/resolve", {"reader_identity": target})
        await call("archive", f"/memory/inbox/{message}/archive", {"reader_identity": target})
        await call("release", "/session/release", {
            name: claim[name] for name in ("project", "session_key", "session_nonce")
        })
        assert counts == BASELINE_COUNTS, BASELINE_SHA
    finally:
        await db_pool.execute("DELETE FROM memories WHERE project = $1 OR user_id = $2",
                              project, target)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("scope", "assigned_by"),
    [("", None), ("other-principal", None), ("", "launcher")],
)
async def test_keys_on_fresh_claim_advisory_lock_budget(
    client, db_pool, monkeypatch, scope, assigned_by,
):
    monkeypatch.setattr(settings, "inbox_authz_mode", "off")
    monkeypatch.setattr(settings, "session_keys", "on")
    monkeypatch.setattr(settings, "session_keys_scope", scope)
    project = f"sql-count-{uuid4().hex[:12]}"
    seat = f"{project}-codex-2"
    try:
        with record_statements(monkeypatch) as statements:
            response = await client.post("/session/claim", json={
                "session_key": "test-slot", "session_nonce": "test-nonce",
                "project": project, "provider": "codex", "preferred_seat": seat,
                "assigned_by": assigned_by,
            })
        assert response.status_code == 200, response.text
        assert response.json()["seat"] == seat
        # Each claim takes a project lock, a session lock, and one seat-name lock.
        locks = [sql for sql in statements if sql.startswith(
            ("SELECT pg_advisory_xact_lock(", "SELECT pg_advisory_lock(")
        )]
        assert len(locks) == 3
    finally:
        await db_pool.execute("DELETE FROM memories WHERE project = $1", project)


@pytest.mark.asyncio
async def test_candidate_lock_swap_uses_lock_names_ids(db_pool):
    async def lock_ids(conn):
        return await conn.fetch("""
            SELECT classid, objid, objsubid FROM pg_locks
            WHERE locktype = 'advisory' AND pid = pg_backend_pid() AND granted
        """)

    previous, seat = "previous-candidate", "next-candidate"
    async with db_pool.acquire() as conn:
        async with conn.transaction():
            await inbox_authz.lock_names(conn, "seat", [seat])
            expected = await lock_ids(conn)
            assert len(expected) == 1

        await inbox_authz.lock_seat_candidate(conn, previous, None)
        previous_ids = await lock_ids(conn)
        assert len(previous_ids) == 1
        assert previous_ids != expected
        await inbox_authz.lock_seat_candidate(conn, seat, previous)
        assert await lock_ids(conn) == expected


@pytest.mark.asyncio
async def test_keys_on_claim_sql_budget_with_multiple_skips(client, db_pool, monkeypatch):
    monkeypatch.setattr(settings, "inbox_authz_mode", "off")
    monkeypatch.setattr(settings, "session_keys", "on")
    monkeypatch.setattr(settings, "session_keys_scope", "")
    monkeypatch.setattr(settings, "lane_reservation_enabled", False)
    project = f"sql-skip-{uuid4().hex[:12]}"
    base = f"{project}-codex"
    # The preferred name also occurs in the ordinary ordinal sequence.
    preferred = f"{base}-2"
    claim = {"project": project, "provider": "codex"}

    await project_alias.refresh(force=True)
    await address_roles.refresh(force=True)
    try:
        response = await client.post("/session/claim", json={
            **claim, "session_key": "base-holder", "session_nonce": "base-holder",
        })
        assert response.is_success, response.text
        assert response.json()["seat"] == base
        response = await client.post("/memory/send", json={"to": preferred, "body": "Park this name"})
        assert response.is_success, response.text
        with record_statements(monkeypatch) as statements:
            response = await client.post("/session/claim", json={
                **claim, "session_key": "new-slot", "session_nonce": "new-nonce",
                "preferred_seat": preferred, "runtime_seat": True,
            })
        assert response.is_success, response.text
        assert response.json()["seat"] == f"{base}-3"
        assert "mail" in response.json()["warning"]
        assert len(statements) <= 21, statements
        assert not any(sql.startswith("SAVEPOINT") for sql in statements)
    finally:
        await db_pool.execute("DELETE FROM memories WHERE project = $1 OR user_id = $2",
                              project, preferred)
        await db_pool.execute("DELETE FROM seat_claimants WHERE project = $1", project)


@pytest.mark.asyncio
async def test_off_inbox_query_text_matches_base(client, db_pool, monkeypatch):
    from server.services import memory_service

    monkeypatch.setattr(settings, "inbox_authz_mode", "off")
    await project_alias.refresh(force=True)
    await address_roles.refresh(force=True)
    target = f"sql-text-{uuid4().hex[:12]}"
    payload = {"listen_set": [target], "reader_identity": target}
    with record_statements(monkeypatch, exact=True) as statements:
        for path, body in (
            ("/memory/inbox", payload),
            ("/memory/inbox/wait", dict(payload, timeout_seconds=0)),
        ):
            response = await client.post(path, json=body)
            assert response.status_code == 200, response.text
        await memory_service.inbox_unread_count([target], target)
        response = await client.post("/memory/inbox/unread-summary", json=payload)
        assert response.status_code == 200, response.text
        response = await client.post("/memory/get", json={
            "namespace": settings.primary_namespace, "scope": "inbox", "user_id": target,
            "key": f"inbox/{uuid4()}",
        })
        assert response.status_code == 200, response.text
        assert response.json()["status"] == "not_found"
        await memory_service.inbox_autoresolve_stale(batch_size=0)
    query_starts = (
        "SELECT key, value, user_id, metadata, created_at FROM (", "SELECT count(*)",
        "SELECT COALESCE(metadata->>'from'", "SELECT namespace, key, value, scope, user_id",
        "UPDATE memories SET metadata = COALESCE",
    )
    captured = [sql for sql in statements if " ".join(sql.split()).startswith(query_starts)]
    assert [sha256(sql.encode()).hexdigest() for sql in captured] == BASELINE_INBOX_QUERY_SHA256


@pytest.mark.asyncio
async def test_unrelated_seat_claims_and_message_updates_do_not_wait(client, db_pool, monkeypatch):
    import asyncio

    from server.services.inbox_authz import lock_names

    monkeypatch.setattr(settings, "inbox_authz_mode", "report")
    project = f"lock-scope-{uuid4().hex[:12]}"
    other = f"{project}-other"
    target = f"{project}-seat"
    try:
        async with db_pool.acquire() as conn, conn.transaction():
            await lock_names(conn, "seat", [other])
            response = await asyncio.wait_for(client.post("/session/claim", json={
                "session_key": f"{project}-session", "project": project,
                "provider": "codex", "preferred_seat": target,
            }), timeout=3)
            assert response.status_code == 200, response.text
            assert response.json()["seat"] == target
        first, second = [
            (await client.post("/memory/send", json={"to": target, "body": f"Sample {i}"})).json()["id"]
            for i in range(2)
        ]
        async with db_pool.acquire() as conn, conn.transaction():
            await conn.fetchval("SELECT id FROM memories WHERE key = $1 FOR UPDATE", first)
            response = await asyncio.wait_for(client.post(f"/memory/inbox/{second}/ack", json={
                "reader_identity": target,
            }), timeout=3)
            assert response.status_code == 200, response.text
    finally:
        await db_pool.execute("DELETE FROM memories WHERE project = $1 OR user_id = $2",
                              project, target)


@pytest.mark.asyncio
async def test_routine_seat_listing_only_counts_redactions(client, db_pool, monkeypatch, caplog):
    from collections import Counter, defaultdict, deque

    from server.services import inbox_authz, session_registry

    monkeypatch.setattr(settings, "inbox_authz_mode", "report")
    monkeypatch.setattr(inbox_authz, "_counts", Counter())
    monkeypatch.setattr(inbox_authz, "_recent",
                        defaultdict(lambda: deque(maxlen=inbox_authz.REPORT_LIMIT)))
    project = f"routine-list-{uuid4().hex[:12]}"
    try:
        await session_registry.seat_claim(project, project, "codex")
        for _ in range(1000):
            response = await client.post("/session/seats", json={"project": project})
            assert response.status_code == 200
        decision = inbox_authz.decision("/memory/inbox/resolve", {"name": "sample"})
        assert decision.refuse("inbox_party_required", "sample-id") is False
        report = inbox_authz.report_snapshot()
        assert [row["endpoint"] for row in report["recent"]] == ["/memory/inbox/resolve"]
        assert report["counts"] == [
            {"endpoint": "/memory/inbox/resolve", "reason": "inbox_party_required", "count": 1},
            {"endpoint": "/session/seats", "reason": "seat_credentials_private", "count": 1000},
        ]
        assert not any("seat_credentials_private" in record.getMessage()
                       for record in caplog.records)
    finally:
        await db_pool.execute("DELETE FROM memories WHERE project = $1", project)


@pytest.mark.asyncio
async def test_long_poll_authorizes_addresses_once_across_database_rounds(
    client, db_pool, monkeypatch,
):
    from server.services.principal_service import create_principal

    monkeypatch.setattr(settings, "require_auth", True)
    monkeypatch.setattr(settings, "inbox_authz_mode", "enforce")
    principal = f"poll-count-{uuid4().hex[:12]}"
    _, token = await create_principal(principal, "agent", read_namespaces=[
        settings.primary_namespace,
    ])
    try:
        assert (await client.get("/health")).status_code == 200
        with record_statements(monkeypatch) as statements:
            response = await client.post("/memory/inbox/wait",
                                         headers={"Authorization": f"Bearer {token}"},
                                         json={"listen_set": [principal, f"{principal}-unheld"],
                                               "timeout_seconds": 4.1})
        assert response.status_code == 200, response.text
        assert response.json()["status"] == "timeout"
        assert sum("FROM seat_claimants h" in sql for sql in statements) == 1
        # Count the reservation lookup, excluding the aliases loaded by token auth.
        assert sum(") names WHERE address = ANY(" in sql for sql in statements) == 1
        # Two listing passes: t=0 and the timeout edge. A connected waiter
        # no longer re-queries every 2 s (PERF-POLL-1). Each pass has a
        # per-address FETCH and a global FETCH.
        assert sum("FETCH FIRST $6 ROWS WITH TIES" in sql for sql in statements) == 2
    finally:
        await db_pool.execute("DELETE FROM principals WHERE name = $1", principal)


@pytest.mark.asyncio
async def test_held_addresses_probes_durable_seat_indexes(db_pool, monkeypatch):
    namespace = settings.primary_namespace
    name = "plan-reader"
    project = "plan-fixture"
    addresses = ["plan-live", "plan-parked"]
    policy = inbox_authz.Decision("plan-test", {"name": name}, "enforce")
    async with db_pool.acquire() as conn:
        txn = conn.transaction()
        await txn.start()
        try:
            await conn.execute(
                """
                INSERT INTO seat_claimants (namespace, seat, project, claimant)
                SELECT $1, 'plan-unrelated-' || n, $2, 'plan-other'
                FROM generate_series(1, 20000) AS n
                """,
                namespace, project,
            )
            await conn.execute(
                """
                INSERT INTO memories (namespace, key, value, scope, user_id, project, metadata)
                VALUES ($1, 'seat/plan-live', '', 'seat', 'plan-fixture', $2,
                        jsonb_build_object('claimant_principal', $3::text))
                """,
                namespace, project, name,
            )
            await conn.execute(
                """
                INSERT INTO seat_claimants (namespace, seat, project, claimant)
                VALUES ($1, 'plan-parked', $2, $3)
                """,
                namespace, project, name,
            )
            await conn.execute("ANALYZE seat_claimants")
            await conn.execute("ANALYZE memories")
            with record_statements(monkeypatch, exact=True) as statements:
                assert await inbox_authz.held_addresses(conn, policy, addresses) == set(addresses)
            [query] = [sql for sql in statements if "FROM seat_claimants h" in sql]
            args = (namespace, [f"seat/{address}" for address in addresses], name, addresses)
            await assert_generic_plan_avoids_seq_scan(
                conn, query, ("text", "text[]", "text", "text[]"), args, ("seat_claimants",),
            )
        finally:
            await txn.rollback()


@pytest.mark.asyncio
async def test_seat_candidate_root_recheck_uses_index(db_pool):
    from server.services.session_registry import (
        PRESENCE_SCOPE,
        SEAT_NAMESPACE,
        SEAT_USER_ID,
        _LOCKED_CANDIDATE_FACTS,
    )

    async with db_pool.acquire() as conn:
        txn = conn.transaction()
        await txn.start()
        try:
            await conn.execute("""
                INSERT INTO memories (namespace, key, value, scope, user_id, project)
                SELECT $1, 'project/plan-root-' || n, '', 'project-root', 'global', 'plan-root-' || n
                FROM generate_series(1, 20000) n
            """, SEAT_NAMESPACE)
            await conn.execute("ANALYZE memories")
            await assert_generic_plan_avoids_seq_scan(
                conn, _LOCKED_CANDIDATE_FACTS,
                ("text", "text", "text", "text", "text", "text", "text", "text", "boolean"),
                (
                    SEAT_NAMESPACE, "plan-probe", SEAT_USER_ID, "plan-root-1",
                    PRESENCE_SCOPE, settings.primary_namespace, "inbox", "open", True,
                ),
                (),
                required_indexes=("idx_memories_seat_project",),
            )
        finally:
            await txn.rollback()


@pytest.mark.asyncio
async def test_generic_plan_helper_fails_when_index_scans_disabled(db_pool):
    namespace = settings.primary_namespace
    async with db_pool.acquire() as conn:
        txn = conn.transaction()
        await txn.start()
        try:
            await conn.execute(
                """
                INSERT INTO seat_claimants (namespace, seat, project, claimant)
                SELECT $1, 'plan-unrelated-' || n, 'plan-fixture', 'plan-other'
                FROM generate_series(1, 20000) AS n
                """,
                namespace,
            )
            await conn.execute("ANALYZE seat_claimants")
            await conn.execute("SELECT set_config('enable_indexscan', 'off', true)")
            await conn.execute("SELECT set_config('enable_indexonlyscan', 'off', true)")
            await conn.execute("SELECT set_config('enable_bitmapscan', 'off', true)")
            with pytest.raises(AssertionError):
                await assert_generic_plan_avoids_seq_scan(
                    conn, inbox_authz.CURRENT_SEAT_ROUTES_SQL,
                    ("text", "text[]", "text", "text[]"),
                    (namespace, ["seat/plan-live"], "plan-reader", ["plan-live"]),
                    ("seat_claimants",),
                )
        finally:
            await txn.rollback()
