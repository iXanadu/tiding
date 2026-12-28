import asyncio
import asyncio
import json
import logging
import re
from datetime import datetime, timezone
from pathlib import Path
from uuid import uuid4

import asyncpg
import bcrypt
import httpx
import pytest
import pytest_asyncio
from fastapi import FastAPI, HTTPException, Request

from server import db
from server.config import settings
from server.routers.session import _SAFE_FIELD, _log_client_refusal, router as session_router
from server.services import principal_service as ps
from server.services import memory_service, session_credentials, session_registry
from server.services.mail_signal import generate_key
from server.token_format import (
    PRINCIPAL_TOKEN_PREFIX,
    SESSION_TOKEN_PREFIX,
    contains_raw_token,
    generate_raw_token,
)

pytestmark = pytest.mark.asyncio


def bearer(token):
    return {"Authorization": f"Bearer {token}"}


def assert_refused(response, status, code):
    assert response.status_code == status, response.text
    assert response.json()["detail"]["code"] == code
    assert "raw_token" not in response.json()


@pytest_asyncio.fixture
async def harness(client, db_pool, monkeypatch):
    prefix = f"session-key-test-{uuid4().hex[:8]}"
    monkeypatch.setattr(settings, "require_auth", True)
    monkeypatch.setattr(settings, "session_keys", "on")
    monkeypatch.setattr(settings, "inbox_authz_mode", "off")
    monkeypatch.setattr(settings, "request_log_enabled", False)

    hashes = []

    async def hash_fixture(token):
        hashes.append(token)
        return bcrypt.hashpw(ps._bcrypt_input(token), bcrypt.gensalt(rounds=4)).decode()

    monkeypatch.setattr(ps, "_hash_token", hash_fixture)

    async def principal(suffix, **kwargs):
        kwargs.setdefault("read_namespaces", [settings.primary_namespace])
        kwargs.setdefault("write_namespaces", [settings.primary_namespace])
        return await ps.create_principal(name=f"{prefix}-{suffix}", type="agent", **kwargs)

    class Sessions:
        project = prefix
        hash_attempts = hashes
        create_principal = staticmethod(principal)

        async def post(self, route, token, **fields):
            body = {"session_key": "test-slot", "project": self.project, **fields}
            return await client.post(f"/session/{route}", headers=bearer(token), json=body)

        async def claim(self, token, **fields):
            return await self.post("claim", token, **{"session_nonce": "epoch-one", "provider": "test", **fields})

        async def death(self, token, seat, **fields):
            return await self.post("death", token, **{
                "seat": seat, "session_nonce": "epoch-one", "provider": "test",
                "died_at": datetime.now(timezone.utc).isoformat(), **fields,
            })

        async def who(self, token):
            return await client.get("/whoami", headers=bearer(token))

        async def row(self, token):
            return await db_pool.fetchrow(
                "SELECT * FROM principal_keys WHERE token_lookup = $1", ps._token_lookup(token),
            )

        async def audit(self, action):
            return [json.loads(row["detail"]) for row in await db_pool.fetch(
                """
                SELECT detail FROM audit_log WHERE action = $1 AND detail::jsonb->>'target' LIKE $2
                ORDER BY created_at
                """,
                "session_key." + action, self.project + "-%",
            )]

    yield Sessions()
    async with db_pool.acquire() as conn, conn.transaction():
        await conn.execute("DELETE FROM memories WHERE project LIKE $1", prefix + "%")
        await conn.execute(
            "DELETE FROM audit_log WHERE target_principal_id IN (SELECT id FROM principals WHERE name LIKE $1)",
            prefix + "%",
        )
        await conn.execute("DELETE FROM principals WHERE name LIKE $1", prefix + "%")


async def test_session_key_schema_idempotent_existing_machine(harness, db_pool):
    _, machine = await harness.create_principal("parent")
    async with db_pool.acquire() as conn, conn.transaction():
        await conn.execute(db._render_migrate_sql())
        await conn.execute(db._render_migrate_sql())
    row = await harness.row(machine)
    assert row["kind"] == "machine"
    for col in ("parent_key_id", "bound_project", "bound_session_key", "bound_seat",
                "bound_nonce", "claimed_at", "pending_expires_at", "deactivated_at"):
        assert row[col] is None


async def test_disabled_machine_claim_keeps_legacy_response_and_newest_nonce(harness, monkeypatch, db_pool):
    monkeypatch.setattr(settings, "session_keys", "off")
    principal, machine = await harness.create_principal("parent")
    monkeypatch.setattr(settings, "session_keys_scope", principal["name"])
    assert_refused(await harness.post("credentials", machine), 403, "session_keys_disabled")
    first = await harness.claim(machine)
    second = await harness.claim(machine, session_nonce="epoch-two")
    assert first.status_code == second.status_code == 200
    assert set(first.json()) == {
        "status", "seat", "is_new", "reclaimed_from", "warning", "renamed_from", "guidance", "refusal_code",
    }
    assert second.json()["seat"] == first.json()["seat"]
    assert await db_pool.fetchval(
        "SELECT metadata->>'session_nonce' FROM memories WHERE project = $1 AND scope = 'seat'",
        harness.project,
    ) == "epoch-two"
    assert await db_pool.fetchval(
        "SELECT count(*) FROM principal_keys WHERE principal_id = $1 AND kind = 'session'", principal["id"],
    ) == 0


async def test_scope_selects_machine_keys_and_excludes_legacy_claims_and_counters(
    harness, client, db_pool, monkeypatch,
):
    principal, machine = await harness.create_principal("parent")
    _, legacy = await ps.issue_key(principal, "legacy", None)
    _, admin = await harness.create_principal("admin", is_admin=True)
    name = principal["name"]
    monkeypatch.setattr(settings, "session_keys_scope", f" , {name.upper()}/DEFAULT , ")
    monkeypatch.setattr(settings, "inbox_authz_mode", "report")
    grant = await harness.claim(machine)
    assert grant.status_code == 200, grant.text
    child = grant.json()["raw_token"]
    assert (await harness.who(child)).json()["bound_seat"] == grant.json()["seat"]
    refresh = await harness.claim(machine)
    assert refresh.status_code == 200, refresh.text
    assert refresh.json()["seat"] == grant.json()["seat"]
    assert_refused(await harness.claim(legacy), 409, "session_key_occupancy_held")

    assert_refused(await harness.post("credentials", legacy, session_key="legacy"), 403, "session_keys_disabled")
    legacy_seats = []
    for _ in range(3):
        response = await harness.claim(legacy, session_key="legacy", session_nonce=None)
        assert response.status_code == 200, response.text
        assert "raw_token" not in response.json()
        legacy_seats.append(response.json()["seat"])
    assert len(set(legacy_seats)) == 1
    assert len(await harness.audit("mint")) == 1

    target = harness.project + "-recipient"
    try:
        for token in (legacy, machine):
            await _mail(client, "send", token, {"to": target, "body": "scope check"})
        report = await client.get("/admin/inbox-authz/report", headers=bearer(admin))
        assert report.status_code == 200, report.text
        assert report.json()["session_keys"] == {"enabled": True, "scope": [f"{name}/default"]}
        counts = [row for row in report.json()["counts_by_principal"]
                  if row["principal"] == name and row["reason"].startswith("session_")]
        assert counts == [
            {"endpoint": "/memory/send", "reason": "session_credential_missing",
             "principal": name, "count": 1},
            {"endpoint": "/session/claim", "reason": "session_credential_missing",
             "principal": name, "count": 1},
        ]
        health = await client.get("/health")
        assert health.status_code == 200 and name not in health.text
    finally:
        await db_pool.execute("DELETE FROM memories WHERE user_id = $1 AND scope = 'inbox'", target)

    monkeypatch.setattr(settings, "session_keys_scope", name)
    issued = await harness.post("credentials", legacy, session_key="legacy")
    assert issued.status_code == 200, issued.text
    pending = issued.json()["raw_token"]
    assert (await harness.row(pending))["parent_key_id"] == (await harness.row(legacy))["id"]
    assert (await harness.who(pending)).status_code == 200


@pytest.mark.parametrize("key_selector", ["", "/DEFAULT"], ids=["principal", "machine-key"])
async def test_session_scope_isolates_live_sibling_and_revokes_child(
    harness, client, db_pool, monkeypatch, key_selector,
):
    principal, machine = await harness.create_principal("parent")
    _, admin = await harness.create_principal("admin", is_admin=True)
    name = principal["name"]
    selector = f"{name.upper()}{key_selector}"
    scope = f"{selector}#test-slot, {selector}#LIVE-SIBLING, {selector}#extra"
    monkeypatch.setattr(settings, "session_keys", "off")
    monkeypatch.setattr(settings, "session_keys_scope", scope)
    monkeypatch.setattr(settings, "inbox_authz_mode", "report")
    sibling_fields = {"session_key": "live-sibling", "session_nonce": "sibling-epoch"}
    first = await harness.claim(machine, **sibling_fields)
    baseline = await harness.claim(machine, **sibling_fields)
    assert first.status_code == baseline.status_code == 200
    sibling_seat = first.json()["seat"]
    assert baseline.json()["seat"] == sibling_seat

    async def sibling_binding():
        return await db_pool.fetchrow(
            """
            SELECT id, metadata->>'session_key' AS slot, metadata->>'session_nonce' AS nonce,
                   metadata->>'session_credential_id' AS child
            FROM memories WHERE project = $1 AND scope = 'seat' AND key = $2
            """,
            harness.project, f"seat/{sibling_seat}",
        )

    before = await sibling_binding()
    assert before["slot"] == "live-sibling" and before["child"] is None
    monkeypatch.setattr(settings, "session_keys", "on")
    issued = await harness.post("credentials", machine)
    assert issued.status_code == 200, issued.text
    pending = issued.json()["raw_token"]
    assert (await harness.who(pending)).status_code == 200
    grant = await harness.claim(machine)
    assert grant.status_code == 200, grant.text
    child = grant.json()["raw_token"]
    assert grant.json()["seat"] != sibling_seat
    credential = (await ps.get_principal_by_token(child))["_credential"]
    child_refresh = await harness.claim(child)
    assert child_refresh.status_code == 200, child_refresh.text
    assert child_refresh.json()["seat"] == grant.json()["seat"]
    refresh = await harness.claim(machine)
    assert refresh.status_code == 200 and "raw_token" not in refresh.json()

    assert_refused(
        await harness.post("credentials", machine, session_key="live-sibling"),
        403, "session_keys_disabled",
    )
    for _ in range(5):
        sibling = await harness.claim(machine, **sibling_fields)
        assert sibling.status_code == 200, sibling.text
        assert sibling.json() == baseline.json()
    assert await sibling_binding() == before
    assert len(await harness.audit("mint")) == 2

    monkeypatch.setattr(settings, "session_keys_per_parent", 1)
    assert_refused(
        await harness.post("credentials", machine, session_key="extra"),
        429, "session_key_quota",
    )
    report = await client.get("/admin/inbox-authz/report", headers=bearer(admin))
    assert report.status_code == 200, report.text
    parent = name + key_selector.lower()
    assert report.json()["session_keys"] == {
        "enabled": True,
        "scope": [f"{parent}#LIVE-SIBLING", f"{parent}#extra", f"{parent}#test-slot"],
    }
    assert [
        row for row in report.json()["counts_by_principal"]
        if row["principal"] == name and row["reason"].startswith("session_")
    ] == [
        {"endpoint": "/session/claim", "reason": "session_credential_missing",
         "principal": name, "count": 1},
    ]
    sibling = await harness.claim(machine, session_key="live-sibling", session_nonce="sibling-restart")
    assert sibling.status_code == 200, sibling.text
    assert sibling.json()["seat"] == sibling_seat
    assert "raw_token" not in sibling.json()

    monkeypatch.setattr(settings, "session_keys_scope", f"{selector}#TEST-SLOT, {selector}#extra")
    assert (await harness.who(child)).status_code == 401
    assert not await ps.is_principal_credential_active(credential)
    assert (await harness.who(machine)).status_code == 200


async def test_removed_parent_scope_blocks_warm_children_and_preserves_deactivation(harness, monkeypatch):
    principal, machine = await harness.create_principal("parent")
    _, other = await ps.issue_key(principal, "other", None)
    monkeypatch.setattr(settings, "session_keys_scope", principal["name"])
    grant = (await harness.claim(machine)).json()
    child = grant["raw_token"]
    pending = (await harness.post("credentials", machine, session_key="pending")).json()["raw_token"]
    credential = (await ps.get_principal_by_token(child))["_credential"]
    assert (await harness.who(pending)).status_code == 200

    monkeypatch.setattr(settings, "session_keys_scope", f"{principal['name']}/other")
    assert (await harness.who(child)).status_code == 401
    assert (await harness.who(pending)).status_code == 401
    assert not await ps.is_principal_credential_active(credential)
    assert (await harness.who(machine)).status_code == 200
    monkeypatch.setattr(settings, "session_keys_per_principal", 1)
    issued = await harness.post("credentials", other, session_key="other")
    assert issued.status_code == 200, issued.text
    released = await harness.post("release", machine, session_nonce="epoch-one", seat=grant["seat"])
    assert released.status_code == 200 and released.json()["released"]
    assert not (await harness.row(child))["active"]

    monkeypatch.setattr(settings, "session_keys_scope", principal["name"])
    assert (await harness.who(child)).status_code == 401
    assert (await harness.who(pending)).status_code == 200


async def test_both_mint_paths_and_whoami_shapes(harness):
    principal, machine = await harness.create_principal("parent")
    machine_identity = (await harness.who(machine)).json()
    assert machine_identity["key_kind"] == "machine"
    assert machine_identity["inbox_address"] == principal["name"]
    assert machine_identity["key_name"] == "default"
    assert all(field not in machine_identity for field in
               ("bound_project", "bound_session_key", "bound_seat", "parent_key_name"))

    issued = await harness.post("credentials", machine)
    assert issued.status_code == 200, issued.text
    assert issued.headers["cache-control"] == "no-store"
    pending = issued.json()["raw_token"]
    assert contains_raw_token(pending)
    row = await harness.row(pending)
    assert row["principal_id"] == (await harness.row(machine))["principal_id"]
    assert row["parent_key_id"] == (await harness.row(machine))["id"]
    assert row["kind"] == "session"
    assert row["token_hash"] != pending and bcrypt.checkpw(ps._bcrypt_input(pending), row["token_hash"].encode())
    assert pending not in str(dict(row))
    identity = (await harness.who(pending)).json()
    assert identity["inbox_address"] is None and "bound_seat" not in identity
    assert identity["key_kind"] == "session"
    assert identity["bound_project"] == harness.project and identity["bound_session_key"] == "test-slot"

    assert_refused(await harness.claim(pending, project=harness.project + "-other"),
                   403, "session_key_binding_mismatch")
    assert_refused(await harness.claim(pending, session_key="other"), 403, "session_key_binding_mismatch")
    assert_refused(await harness.claim(pending, session_nonce=""), 422, "session_key_nonce_required")
    claim = await harness.claim(pending)
    assert claim.status_code == 200, claim.text
    seat = claim.json()["seat"]
    assert "raw_token" not in claim.json()
    assert_refused(await harness.claim(pending, session_nonce="wrong"), 403, "session_key_binding_mismatch")
    assert (await harness.claim(pending)).json()["seat"] == seat
    identity = (await harness.who(pending)).json()
    assert identity["bound_seat"] == identity["inbox_address"] == seat
    assert identity["parent_key_name"] == "default"
    assert identity["read_namespaces"] == machine_identity["read_namespaces"]
    assert identity["write_namespaces"] == machine_identity["write_namespaces"]

    combined = await harness.claim(machine, session_key="combined")
    assert combined.status_code == 200, combined.text
    assert combined.headers["cache-control"] == "no-store"
    child = combined.json()["raw_token"]
    row = await harness.row(child)
    assert row["claimed_at"] and row["bound_seat"] == combined.json()["seat"]
    assert row["bound_session_key"] == "combined" and row["bound_nonce"] == "epoch-one"
    assert "raw_token" not in (await harness.claim(child, session_key="combined")).json()

    for action in ("mint", "claim_bind"):
        events = await harness.audit(action)
        assert len(events) == 2
        assert {event["child_key_name"] for event in events} == {(await harness.row(pending))["name"], row["name"]}
        assert all(event["actor"] == event["target"] == principal["name"]
                   and event["parent_key_name"] == "default" and event["reason"] for event in events)


async def test_child_assignment_and_credential_ceiling(harness, client, monkeypatch):
    principal, machine = await harness.create_principal("parent")
    await ps.update_principal(principal["name"], is_key_admin=True)
    minted = await harness.post("credentials", machine, session_nonce="epoch-one")
    child = minted.json()["raw_token"]
    assert_refused(await harness.post("credentials", child, session_key="other"),
                   403, "session_key_child_ceiling")
    assert_refused(await harness.claim(child, session_key="other"), 403, "session_key_binding_mismatch")
    assert_refused(await harness.post("release", child, session_key="sibling"),
                   403, "session_key_child_ceiling")
    assert_refused(await harness.death(child, "sample-test-2"), 403, "session_key_child_ceiling")
    assigned = await harness.claim(child, assigned_by="launcher", preferred_seat="sample-test-2")
    assert assigned.status_code == 200, assigned.text
    row = await harness.row(child)
    assert assigned.json()["seat"] == row["bound_seat"] == "sample-test-2"
    assert row["claimed_at"] is not None
    root = f"/admin/principals/{principal['name']}"
    for method, route, body in (
        ("POST", "/keys", {"name": "other"}),
        ("POST", "/keys/other/rotate", None),
        ("DELETE", "/keys/other", None),
        ("POST", "/token", None),
    ):
        response = await client.request(method, root + route, headers=bearer(child), json=body)
        assert_refused(response, 403, "session_key_child_ceiling")
    monkeypatch.setattr(settings, "require_auth", False)
    response = await client.post("/admin/principals", headers=bearer(child), json={
        "name": "fixture-new-principal", "type": "agent",
    })
    assert_refused(response, 403, "session_key_child_ceiling")


@pytest.mark.parametrize("mismatch", [
    {"session_key": "other"},
    {"session_nonce": "epoch-two"},
    {"project": "other-project"},
    {},
], ids=["session-key", "nonce", "project", "unbound-nonce"])
async def test_child_assignment_requires_mint_binding(harness, mismatch):
    _, machine = await harness.create_principal("parent")
    nonce = "epoch-one" if mismatch else None
    minted = await harness.post("credentials", machine, session_nonce=nonce)
    child = minted.json()["raw_token"]
    assert_refused(await harness.claim(child, assigned_by="launcher",
                                      preferred_seat="sample-test-2", **mismatch),
                   403, "session_key_binding_mismatch")
    row = await harness.row(child)
    assert row["claimed_at"] is None and row["bound_seat"] is None


async def test_bound_child_assignment_refresh_cannot_move_seat(harness):
    _, machine = await harness.create_principal("parent")
    initial = await harness.claim(machine, assigned_by="launcher", preferred_seat="sample-test-2")
    assert initial.status_code == 200, initial.text
    child = initial.json()["raw_token"]
    assert_refused(await harness.claim(child, assigned_by="launcher", preferred_seat="sample-test-3"),
                   409, "session_key_reseat_forbidden")
    refreshed = await harness.claim(child, assigned_by="launcher", preferred_seat="sample-test-2")
    assert refreshed.status_code == 200, refreshed.text
    assert refreshed.json()["seat"] == (await harness.row(child))["bound_seat"] == "sample-test-2"


async def test_parent_relaunch_supersedes_dead_bound_assigned_seat(harness, client, db_pool, monkeypatch):
    """TOKEN-BIND-SUPERSEDE-1: a launcher slot key names the slot, not a launch.

    A dead bound row must not pin the next parent-key claim to that seat.
    """
    principal, machine = await harness.create_principal("parent")
    old_seat = f"{harness.project}-codex-2"
    new_seat = f"{harness.project}-codex-3"
    first = await harness.claim(machine, assigned_by="launcher", preferred_seat=old_seat)
    assert first.status_code == 200, first.text
    assert first.json()["seat"] == old_seat
    old_child = first.json()["raw_token"]
    await _park_mail(client, harness, old_seat)
    await db_pool.execute(
        """
        UPDATE memories SET last_used_at = now() - interval '11 minutes'
        WHERE project = $1 AND scope = 'seat'
        """,
        harness.project,
    )
    child_id = (await harness.row(old_child))["id"]
    events = []
    prelock = session_registry._prelock_occupancy_children
    lock_names = session_registry.lock_names
    claim_rows = session_registry._claim_rows

    async def record_prelock(conn, ids):
        assert child_id in ids
        await prelock(conn, ids)
        events.append("child")

    async def record_seat(conn, kind, names):
        if kind == "seat":
            events.append("seat")
        await lock_names(conn, kind, names)

    async def record_occupancy(conn, *args, **kwargs):
        if kwargs.get("lock"):
            events.append("occupancy")
        return await claim_rows(conn, *args, **kwargs)

    monkeypatch.setattr(session_registry, "_prelock_occupancy_children", record_prelock)
    monkeypatch.setattr(session_registry, "lock_names", record_seat)
    monkeypatch.setattr(session_registry, "_claim_rows", record_occupancy)
    launched = await harness.claim(
        machine, assigned_by="launcher", preferred_seat=new_seat, session_nonce="epoch-two",
    )
    assert launched.status_code == 200, launched.text
    assert events[:3] == ["child", "seat", "occupancy"]
    assert launched.json()["seat"] == new_seat
    assert await _slot_binding(db_pool, harness.project, old_seat) is None
    assert await _seat_row(db_pool, harness.project, old_seat)
    assert (await harness.who(old_child)).status_code == 401
    assert not (await harness.row(old_child))["active"]
    child = launched.json()["raw_token"]
    assert (await harness.who(child)).status_code == 200
    assert (await harness.row(child))["bound_seat"] == new_seat
    assert [event["reason"] for event in await harness.audit("deactivate")] == ["stale_takeover"]
    assert await db_pool.fetchval(
        "SELECT count(*) FROM principal_keys WHERE principal_id = $1 AND kind = 'session' AND active",
        principal["id"],
    ) == 1


async def test_concurrent_same_key_and_nonce_claims_share_one_projection(harness, db_pool):
    _, machine = await harness.create_principal("parent")
    seat = f"{harness.project}-test-2"
    responses = await asyncio.gather(*(
        harness.claim(machine, assigned_by="launcher", preferred_seat=seat)
        for _ in range(8)
    ))
    for response in responses:
        assert response.status_code == 200, response.text
        assert response.json()["seat"] == seat

    projections = await db_pool.fetch(
        """
        SELECT key, metadata->>'session_key' AS slot, metadata->>'session_nonce' AS nonce
        FROM memories WHERE scope = 'seat' AND project = $1
        """,
        harness.project,
    )
    assert [tuple(row) for row in projections] == [(f"seat/{seat}", "test-slot", "epoch-one")]


@pytest.mark.parametrize("assigned", [True, False], ids=["assigned", "allocator"])
async def test_cross_slot_takeover_prelocks_displaced_child(harness, db_pool, monkeypatch, assigned):
    _, machine = await harness.create_principal("parent")
    seat = f"{harness.project}-codex-2"
    first = await harness.claim(machine, assigned_by="launcher", preferred_seat=seat)
    assert first.status_code == 200, first.text
    child = first.json()["raw_token"]
    child_id = (await harness.row(child))["id"]
    await db_pool.execute(
        """
        UPDATE memories SET last_used_at = now() - interval '10 days'
        WHERE scope = 'seat' AND project = $1 AND key = $2
        """,
        harness.project, f"seat/{seat}",
    )
    events = []
    fetch = asyncpg.Connection.fetch
    fetchrow = asyncpg.Connection.fetchrow
    execute = asyncpg.Connection.execute

    async def record_fetch(conn, sql, *args, **kwargs):
        result = await fetch(conn, sql, *args, **kwargs)
        if "FROM principal_keys" in sql and "ORDER BY id FOR NO KEY UPDATE" in sql:
            assert child_id in args[0]
            assert any(row["id"] == child_id for row in result)
            events.append("child")
        return result

    async def record_execute(conn, sql, *args, **kwargs):
        if ("pg_advisory_xact_lock(" in sql or "pg_advisory_lock(" in sql) and (
            args == (f"inbox-authz:seat:{seat}",)
        ):
            events.append("seat")
        return await execute(conn, sql, *args, **kwargs)

    async def record_fetchrow(conn, sql, *args, **kwargs):
        if "UPDATE memories" in sql and "RETURNING key" in sql:
            events.append("occupancy")
        return await fetchrow(conn, sql, *args, **kwargs)

    monkeypatch.setattr(asyncpg.Connection, "fetch", record_fetch)
    monkeypatch.setattr(asyncpg.Connection, "execute", record_execute)
    monkeypatch.setattr(asyncpg.Connection, "fetchrow", record_fetchrow)
    successor = await harness.claim(
        machine, session_key="different-slot", session_nonce="epoch-two",
        assigned_by="launcher" if assigned else None, preferred_seat=seat,
    )
    assert successor.status_code == 200, successor.text
    assert successor.json()["seat"] == seat
    assert events == ["child", "seat", "occupancy"]
    assert not (await harness.row(child))["active"]
    assert (await harness.row(successor.json()["raw_token"]))["bound_session_key"] == "different-slot"


async def _age_slot(db_pool, project):
    await db_pool.execute(
        """
        UPDATE memories SET last_used_at = now() - interval '11 minutes'
        WHERE project = $1 AND scope = 'seat'
        """,
        project,
    )


async def test_live_bound_row_refuses_parent_reseat_on_new_nonce(harness):
    _, machine = await harness.create_principal("parent")
    old_seat = f"{harness.project}-codex-2"
    new_seat = f"{harness.project}-codex-3"
    first = await harness.claim(machine, assigned_by="launcher", preferred_seat=old_seat)
    assert first.status_code == 200, first.text
    old_child = first.json()["raw_token"]
    assert_refused(
        await harness.claim(
            machine, assigned_by="launcher", preferred_seat=new_seat, session_nonce="epoch-two",
        ),
        409, "session_key_occupancy_held",
    )
    assert (await harness.who(old_child)).status_code == 200
    assert (await harness.row(old_child))["active"]
    assert (await harness.row(old_child))["bound_seat"] == old_seat


async def test_bound_child_cannot_reseat_dead_slot(harness, db_pool):
    _, machine = await harness.create_principal("parent")
    old_seat = f"{harness.project}-codex-2"
    new_seat = f"{harness.project}-codex-3"
    first = await harness.claim(machine, assigned_by="launcher", preferred_seat=old_seat)
    assert first.status_code == 200, first.text
    child = first.json()["raw_token"]
    await _age_slot(db_pool, harness.project)
    assert_refused(
        await harness.claim(child, assigned_by="launcher", preferred_seat=new_seat),
        409, "session_key_reseat_forbidden",
    )
    assert (await harness.who(child)).status_code == 200
    assert (await harness.row(child))["bound_seat"] == old_seat


@pytest.mark.parametrize("principal_name", ["claude-code", "codex", "grok", "cursor"])
async def test_parent_relaunch_supersedes_dead_bound_seat_for_every_harness(
    harness, client, db_pool, principal_name,
):
    principal, machine = await harness.create_principal(principal_name)
    old_seat = f"{harness.project}-{principal_name}-2"
    new_seat = f"{harness.project}-{principal_name}-3"
    first = await harness.claim(machine, assigned_by="launcher", preferred_seat=old_seat)
    assert first.status_code == 200, first.text
    assert first.json()["seat"] == old_seat
    old_child = first.json()["raw_token"]
    await _park_mail(client, harness, old_seat)
    await _age_slot(db_pool, harness.project)
    launched = await harness.claim(
        machine, assigned_by="launcher", preferred_seat=new_seat, session_nonce="epoch-two",
    )
    assert launched.status_code == 200, launched.text
    assert launched.json()["seat"] == new_seat
    assert await _slot_binding(db_pool, harness.project, old_seat) is None
    assert await _seat_row(db_pool, harness.project, old_seat)
    assert (await harness.who(old_child)).status_code == 401
    assert not (await harness.row(old_child))["active"]
    assert (await harness.row(launched.json()["raw_token"]))["bound_seat"] == new_seat
    assert principal["name"].endswith(principal_name)


async def _park_mail(client, harness, seat):
    _, sender = await harness.create_principal("mailer")
    await _mail(client, "send", sender, {"to": seat, "body": "parked for the idle occupant"})


async def _slot_binding(db_pool, project, seat, session_key="test-slot"):
    return await db_pool.fetchrow(
        """
        SELECT key, metadata FROM memories
        WHERE project = $1 AND scope = 'seat' AND key = $2
          AND metadata->>'session_key' = $3
        """,
        project, f"seat/{seat}", session_key,
    )


async def test_parent_relaunch_supersedes_idle_assigned_seat_with_open_mail(
    harness, client, db_pool,
):
    principal, machine = await harness.create_principal("parent")
    old_seat = f"{harness.project}-codex-2"
    new_seat = f"{harness.project}-codex-3"
    first = await harness.claim(machine, assigned_by="launcher", preferred_seat=old_seat)
    assert first.status_code == 200, first.text
    old_child = first.json()["raw_token"]
    await _park_mail(client, harness, old_seat)
    await _age_slot(db_pool, harness.project)
    launched = await harness.claim(
        machine, assigned_by="launcher", preferred_seat=new_seat, session_nonce="epoch-two",
    )
    assert launched.status_code == 200, launched.text
    assert launched.json()["seat"] == new_seat
    assert await _slot_binding(db_pool, harness.project, old_seat) is None
    assert await _seat_row(db_pool, harness.project, old_seat)
    assert (await harness.who(old_child)).status_code == 401
    assert not (await harness.row(old_child))["active"]
    assert (await harness.row(launched.json()["raw_token"]))["bound_seat"] == new_seat
    assert [event["reason"] for event in await harness.audit("deactivate")] == ["stale_takeover"]
    assert await db_pool.fetchval(
        "SELECT count(*) FROM principal_keys WHERE principal_id = $1 AND kind = 'session' AND active",
        principal["id"],
    ) == 1


async def test_parent_runtime_relaunch_on_idle_bound_seat_still_refused(harness, db_pool):
    _, machine = await harness.create_principal("parent")
    old_seat = f"{harness.project}-codex-2"
    new_seat = f"{harness.project}-codex-3"
    first = await harness.claim(machine, runtime_seat=True, preferred_seat=old_seat)
    assert first.status_code == 200, first.text
    old_child = first.json()["raw_token"]
    await _age_slot(db_pool, harness.project)
    assert_refused(
        await harness.claim(
            machine, runtime_seat=True, preferred_seat=new_seat, session_nonce="epoch-two",
        ),
        409, "session_key_reseat_forbidden",
    )
    assert (await harness.who(old_child)).status_code == 200
    assert (await harness.row(old_child))["bound_seat"] == old_seat
    assert await _slot_binding(db_pool, harness.project, old_seat)


async def test_same_slot_destination_row_blocks_supersede(
    harness, db_pool, monkeypatch,
):
    """Destination already has a seat row — including a same-slot duplicate.

    Load-bearing: if the dest-exists check is removed, this claim returns 200
    and ``launched.json()["seat"] == new_seat`` would pass the old dest-merge
    path. The assertion that must stay is the 409.
    """
    monkeypatch.setattr(settings, "inbox_authz_mode", "report")
    _, machine = await harness.create_principal("parent")
    old_seat = f"{harness.project}-codex-2"
    new_seat = f"{harness.project}-codex-3"
    first = await harness.claim(machine, assigned_by="launcher", preferred_seat=old_seat)
    assert first.status_code == 200, first.text
    old_child = first.json()["raw_token"]
    await db_pool.execute(
        """
        INSERT INTO memories
            (namespace, key, value, scope, user_id, project,
             tags, tags_search, search_text, embedding, metadata)
        SELECT namespace, $1, $2, scope, user_id, project,
               tags, tags_search, $2, NULL, metadata
        FROM memories
        WHERE project = $3 AND scope = 'seat' AND key = $4
        """,
        f"seat/{new_seat}", new_seat, harness.project, f"seat/{old_seat}",
    )
    await _age_slot(db_pool, harness.project)
    assert_refused(
        await harness.claim(
            machine, assigned_by="launcher", preferred_seat=new_seat, session_nonce="epoch-two",
        ),
        409, "session_key_reseat_forbidden",
    )
    assert (await harness.who(old_child)).status_code == 200
    assert await _slot_binding(db_pool, harness.project, old_seat)


async def test_supersede_keeps_predecessor_nonce_past_history_cap(
    harness, db_pool, monkeypatch,
):
    monkeypatch.setattr(settings, "inbox_authz_mode", "report")
    _, machine = await harness.create_principal("parent")
    old_seat = f"{harness.project}-codex-2"
    extra = f"{harness.project}-codex-9"
    new_seat = f"{harness.project}-codex-3"
    first = await harness.claim(machine, assigned_by="launcher", preferred_seat=old_seat)
    assert first.status_code == 200, first.text
    history = [f"prior-{i}" for i in range(session_registry.MAX_SUPERSEDED_NONCES)]
    await db_pool.execute(
        """
        INSERT INTO memories
            (namespace, key, value, scope, user_id, project,
             tags, tags_search, search_text, embedding, metadata)
        SELECT namespace, $1, $2, scope, user_id, project,
               tags, tags_search, $2, NULL, metadata || jsonb_build_object(
                   'session_nonce', 'extra-epoch', 'superseded_nonces', $5::jsonb
               )
        FROM memories
        WHERE project = $3 AND scope = 'seat' AND key = $4
        """,
        f"seat/{extra}", extra, harness.project, f"seat/{old_seat}",
        json.dumps([f"extra-{nonce}" for nonce in history]),
    )
    await db_pool.execute(
        """
        UPDATE memories
        SET metadata = jsonb_set(metadata, '{superseded_nonces}', $1::jsonb)
        WHERE project = $2 AND scope = 'seat' AND key = $3
        """,
        json.dumps(history), harness.project, f"seat/{old_seat}",
    )
    await _age_slot(db_pool, harness.project)
    launched = await harness.claim(
        machine, assigned_by="launcher", preferred_seat=new_seat, session_nonce="epoch-two",
    )
    assert launched.status_code == 200, launched.text
    assert launched.json()["seat"] == new_seat
    granted = await _seat_row(db_pool, harness.project, new_seat)
    assert session_registry._md(granted)["superseded_nonces"] == history[1:] + ["epoch-one"]
    await _age_slot(db_pool, harness.project)
    assert_refused(
        await harness.claim(
            machine, assigned_by="launcher", preferred_seat=new_seat, session_nonce="epoch-one",
        ),
        409, "session_key_occupancy_held",
    )


@pytest.mark.parametrize("selective_rollout", [False, True], ids=["global", "launcher-scope"])
async def test_unassigned_allocation_serializes_with_supersede(
    harness, db_pool, monkeypatch, selective_rollout,
):
    from server.services import inbox_authz

    parent, machine = await harness.create_principal("parent")
    _, other = await harness.create_principal("other")
    monkeypatch.setattr(settings, "session_keys_scope", parent["name"] if selective_rollout else "")
    old_seat = f"{harness.project}-codex-2"
    new_seat = f"{harness.project}-codex-3"
    first = await harness.claim(machine, assigned_by="launcher", preferred_seat=old_seat)
    assert first.status_code == 200, first.text
    assert "raw_token" in first.json()
    await _age_slot(db_pool, harness.project)

    loop = asyncio.get_running_loop()
    allocator_pid = loop.create_future()
    supersede_pid = loop.create_future()
    release_allocator = asyncio.Event()
    lock_names = session_registry.lock_names
    allocator = None
    supersede = None

    async def observe_lock(conn, kind, names, **kwargs):
        watches_destination = kind == "seat" and new_seat in names
        allocator_lock = watches_destination and supersede is None
        if watches_destination and not allocator_lock and not supersede_pid.done():
            supersede_pid.set_result(conn.get_server_pid())
        await lock_names(conn, kind, names, **kwargs)
        if allocator_lock:
            assert conn.is_in_transaction()
            allocator_pid.set_result(conn.get_server_pid())
            await release_allocator.wait()

    monkeypatch.setattr(session_registry, "lock_names", observe_lock)
    monkeypatch.setattr(inbox_authz, "lock_names", observe_lock)
    allocator = asyncio.create_task(harness.claim(
        other, project=f"{harness.project}-other", session_key="other-slot", preferred_seat=new_seat,
    ))
    try:
        blocking_pid = await asyncio.wait_for(allocator_pid, timeout=3)
        supersede = asyncio.create_task(harness.claim(
            machine, assigned_by="launcher", preferred_seat=new_seat, session_nonce="epoch-two",
        ))
        waiting_pid = await asyncio.wait_for(supersede_pid, timeout=3)
        # Both pool connections are in use by the contenders.
        observer = await asyncpg.connect(
            host=settings.db_host, port=settings.db_port, user=settings.db_user,
            password=settings.db_password, database=settings.db_name,
        )
        try:
            async with asyncio.timeout(3):
                while not await observer.fetchval(
                    """
                    SELECT $1 = ANY(pg_blocking_pids($2)) AND EXISTS (
                        SELECT 1 FROM pg_locks
                        WHERE pid = $2 AND locktype = 'advisory' AND NOT granted
                    )
                    """,
                    blocking_pid, waiting_pid,
                ):
                    await asyncio.sleep(0.01)
        finally:
            await observer.close()
        release_allocator.set()
        ordinary = await asyncio.wait_for(allocator, timeout=3)
        assert ordinary.status_code == 200, ordinary.text
        assert ordinary.json()["seat"] == new_seat
        assert ("raw_token" in ordinary.json()) == (not selective_rollout)
        assert_refused(
            await asyncio.wait_for(supersede, timeout=3), 409, "session_key_reseat_forbidden",
        )
    finally:
        release_allocator.set()
        tasks = [task for task in (allocator, supersede) if task is not None]
        for task in tasks:
            if not task.done():
                task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)


async def test_supersede_preserves_in_budget_nonces_from_other_slot_rows(harness, db_pool):
    _, machine = await harness.create_principal("parent")
    old_seat = f"{harness.project}-codex-2"
    extra = f"{harness.project}-codex-9"
    new_seat = f"{harness.project}-codex-3"
    first = await harness.claim(machine, assigned_by="launcher", preferred_seat=old_seat)
    assert first.status_code == 200, first.text
    await db_pool.execute(
        """
        INSERT INTO memories (namespace, key, value, scope, user_id, project, metadata)
        SELECT namespace, $1, $2, scope, user_id, project,
               metadata || '{"session_nonce":"extra-epoch",
                             "superseded_nonces":["extra-prior","extra-prior","epoch-one"]}'::jsonb
        FROM memories
        WHERE project = $3 AND scope = 'seat' AND key = $4
        """,
        f"seat/{extra}", extra, harness.project, f"seat/{old_seat}",
    )
    await _age_slot(db_pool, harness.project)
    launched = await harness.claim(
        machine, assigned_by="launcher", preferred_seat=new_seat, session_nonce="epoch-two",
    )
    assert launched.status_code == 200, launched.text
    await _age_slot(db_pool, harness.project)
    for nonce in ("extra-epoch", "extra-prior"):
        assert_refused(
            await harness.claim(
                machine, assigned_by="launcher", preferred_seat=new_seat, session_nonce=nonce,
            ),
            409, "session_key_occupancy_held",
        )
    row = await _seat_row(db_pool, harness.project, new_seat)
    assert session_registry._md(row)["superseded_nonces"] == ["extra-prior", "extra-epoch", "epoch-one"]


async def test_runtime_occupied_target_does_not_fallback_onto_idle_bound_seat(
    harness, db_pool,
):
    _, machine = await harness.create_principal("parent")
    _, other = await harness.create_principal("other")
    old_seat = f"{harness.project}-codex-2"
    occupied = f"{harness.project}-codex-3"
    first = await harness.claim(machine, assigned_by="launcher", preferred_seat=old_seat)
    assert first.status_code == 200, first.text
    old_child = first.json()["raw_token"]
    held = await harness.claim(
        other, session_key="other-slot", assigned_by="launcher", preferred_seat=occupied,
    )
    assert held.status_code == 200, held.text
    await _age_slot(db_pool, harness.project)
    assert_refused(
        await harness.claim(
            machine, runtime_seat=True, preferred_seat=occupied, session_nonce="epoch-two",
        ),
        409, "session_key_reseat_forbidden",
    )
    assert (await harness.who(old_child)).status_code == 200
    assert (await harness.row(old_child))["bound_seat"] == old_seat
    assert await _slot_binding(db_pool, harness.project, old_seat)
    assert held.json()["seat"] == occupied


async def _seat_row(db_pool, project, seat):
    return await db_pool.fetchrow(
        "SELECT key, metadata FROM memories WHERE project = $1 AND scope = 'seat' AND key = $2",
        project, f"seat/{seat}",
    )


async def test_supersede_carries_displaced_nonce_so_predecessor_cannot_return(harness, db_pool):
    _, machine = await harness.create_principal("parent")
    seat_a = f"{harness.project}-codex-2"
    seat_b = f"{harness.project}-codex-3"
    first = await harness.claim(machine, assigned_by="launcher", preferred_seat=seat_a)
    assert first.status_code == 200, first.text
    await _age_slot(db_pool, harness.project)
    second = await harness.claim(
        machine, assigned_by="launcher", preferred_seat=seat_b, session_nonce="epoch-two",
    )
    assert second.status_code == 200, second.text
    await _age_slot(db_pool, harness.project)
    assert_refused(
        await harness.claim(
            machine, assigned_by="launcher", preferred_seat=seat_b, session_nonce="epoch-one",
        ),
        409, "session_key_occupancy_held",
    )


async def test_qualified_host_mail_parks_superseded_row(harness, db_pool):
    _, machine = await harness.create_principal("parent")
    old_seat = f"{harness.project}-codex-2"
    new_seat = f"{harness.project}-codex-3"
    first = await harness.claim(machine, assigned_by="launcher", preferred_seat=old_seat)
    assert first.status_code == 200, first.text
    await db_pool.execute(
        """
        INSERT INTO memories (namespace, key, value, scope, user_id, metadata)
        VALUES ($1, $2, 'qualified parked mail', 'inbox', $3,
                jsonb_build_object('status', 'open'))
        """,
        settings.primary_namespace, f"inbox/{uuid4()}", f"{old_seat}@host",
    )
    await _age_slot(db_pool, harness.project)
    launched = await harness.claim(
        machine, assigned_by="launcher", preferred_seat=new_seat, session_nonce="epoch-two",
    )
    assert launched.status_code == 200, launched.text
    assert launched.json()["seat"] == new_seat
    assert await _slot_binding(db_pool, harness.project, old_seat) is None
    # Keeping the superseded row out of ordinary move cleanup preserves qualified mail.
    assert await _seat_row(db_pool, harness.project, old_seat)


async def test_cross_project_holder_blocks_assigned_supersede(harness, db_pool):
    _, machine = await harness.create_principal("parent")
    _, other = await harness.create_principal("other")
    old_seat = f"{harness.project}-codex-2"
    new_seat = f"{harness.project}-codex-3"
    first = await harness.claim(machine, assigned_by="launcher", preferred_seat=old_seat)
    assert first.status_code == 200, first.text
    held = await harness.claim(
        other, project=f"{harness.project}-other", session_key="other-slot",
        assigned_by="launcher", preferred_seat=new_seat,
    )
    assert held.status_code == 200, held.text
    await _age_slot(db_pool, harness.project)
    assert_refused(
        await harness.claim(
            machine, assigned_by="launcher", preferred_seat=new_seat, session_nonce="epoch-two",
        ),
        409, "session_key_reseat_forbidden",
    )
    assert await _slot_binding(db_pool, harness.project, old_seat)


async def test_allocation_with_host_only_mail_still_takes_preferred(harness, db_pool):
    _, machine = await harness.create_principal("parent")
    seat = f"{harness.project}-test"
    await db_pool.execute(
        """
        INSERT INTO memories (namespace, key, value, scope, user_id, metadata)
        VALUES ($1, $2, 'host-only mail', 'inbox', $3, jsonb_build_object('status', 'open'))
        """,
        settings.primary_namespace, f"inbox/{uuid4()}", f"{seat}@host",
    )
    claimed = await harness.claim(machine)
    assert claimed.status_code == 200, claimed.text
    assert claimed.json()["seat"] == seat


async def test_null_key_destination_row_blocks_supersede(harness, db_pool):
    _, machine = await harness.create_principal("parent")
    old_seat = f"{harness.project}-codex-2"
    new_seat = f"{harness.project}-codex-3"
    first = await harness.claim(machine, assigned_by="launcher", preferred_seat=old_seat)
    assert first.status_code == 200, first.text
    await db_pool.execute(
        """
        INSERT INTO memories (namespace, key, value, scope, user_id, project, metadata)
        VALUES ($1, $2, $3, 'seat', 'global', $4, '{}'::jsonb)
        """,
        settings.primary_namespace, f"seat/{new_seat}", new_seat, harness.project,
    )
    await _age_slot(db_pool, harness.project)
    assert_refused(
        await harness.claim(
            machine, assigned_by="launcher", preferred_seat=new_seat, session_nonce="epoch-two",
        ),
        409, "session_key_reseat_forbidden",
    )


async def test_out_of_scope_machine_assignment_keeps_legacy_path(harness, monkeypatch):
    _, machine = await harness.create_principal("parent")
    monkeypatch.setattr(settings, "session_keys_scope", "unrelated-principal")
    claim = await harness.claim(machine, assigned_by="launcher", preferred_seat="sample-test-2",
                                session_nonce=None)
    assert claim.status_code == 200, claim.text
    assert claim.json()["seat"] == "sample-test-2"
    assert "raw_token" not in claim.json()
    assert not await harness.audit("mint")


async def test_admin_and_owner_relay_cannot_mint(harness, monkeypatch):
    owner, admin = await harness.create_principal("owner", is_admin=True)
    relay, relay_token = await harness.create_principal("relay")
    monkeypatch.setattr(settings, "owner_principal_name", owner["name"])
    monkeypatch.setattr(settings, "owner_relay_principals", relay["name"])
    for token in (admin, relay_token):
        assert_refused(await harness.post("credentials", token), 403, "session_key_privileged_principal")
        assert_refused(await harness.claim(token), 403, "session_key_privileged_principal")


async def test_live_bound_occupancy_resists_k_k2_and_q_and_losing_race(harness, db_pool):
    p, k = await harness.create_principal("parent")
    _, k2 = await ps.issue_key(p, "second", None)
    _, q = await harness.create_principal("different")
    pending = (await harness.post("credentials", q)).json()["raw_token"]
    same_parent_pending_race = asyncio.create_task(harness.claim(k))
    race = await asyncio.gather(same_parent_pending_race, harness.claim(k2, session_nonce="epoch-two"))
    assert sorted(r.status_code for r in race) == [200, 409]
    winner_index = next(i for i, response in enumerate(race) if response.status_code == 200)
    winner = race[winner_index].json()
    nonce = ("epoch-one", "epoch-two")[winner_index]
    for token in ((k2, k)[winner_index], q, pending):
        assert_refused(await harness.claim(token, session_nonce=nonce),
                       409, "session_key_occupancy_held")
    for token in (k, k2, q, pending):
        assert_refused(await harness.claim(token, session_nonce="epoch-three"),
                       409, "session_key_occupancy_held")
    for token in (k, k2, q):
        assert_refused(await harness.post("credentials", token), 409, "session_key_occupancy_held")
    assert (await harness.who(winner["raw_token"])).json()["bound_seat"] == winner["seat"]
    assert (await harness.row(pending))["claimed_at"] is None
    assert await db_pool.fetchval(
        "SELECT count(*) FROM memories WHERE project = $1 AND scope = 'seat'", harness.project,
    ) == 1


async def test_same_parent_claim_refreshes_without_minting(harness, db_pool):
    _, machine = await harness.create_principal("parent")
    first = await harness.claim(machine)
    assert first.status_code == 200, first.text
    grant = first.json()
    child = await harness.row(grant["raw_token"])

    hashes_before = len(harness.hash_attempts)
    refresh = await harness.claim(machine)
    assert refresh.status_code == 200, refresh.text
    assert refresh.json()["seat"] == grant["seat"]
    assert refresh.json()["is_new"] is False
    assert "raw_token" not in refresh.json()
    assert len(harness.hash_attempts) == hashes_before
    assert await harness.row(grant["raw_token"]) == child
    assert await db_pool.fetchval(
        "SELECT count(*) FROM principal_keys WHERE parent_key_id = $1", child["parent_key_id"],
    ) == 1
    assert (await harness.claim(grant["raw_token"])).status_code == 200


@pytest.mark.parametrize("launch", ["mint", "claim"])
async def test_stale_slot_restart_keeps_seat_and_one_child(harness, client, db_pool, monkeypatch, launch):
    principal, machine = await harness.create_principal("parent")
    first = (await harness.claim(machine)).json()
    old_child, seat = first["raw_token"], first["seat"]
    await db_pool.execute(
        """
        UPDATE memories SET last_used_at = now() - interval '11 minutes'
        WHERE project = $1 AND scope = 'seat'
        """,
        harness.project,
    )

    assert_refused(await harness.post("credentials", machine), 409, "session_key_occupancy_held")
    assert_refused(await harness.post("credentials", machine, session_nonce="epoch-one"),
                   409, "session_key_occupancy_held")
    _, other_key = await ps.issue_key(principal, "other", None)
    _, foreign = await harness.create_principal("different")
    for token in (other_key, foreign):
        assert_refused(await harness.post("credentials", token, session_nonce="epoch-two"),
                       409, "session_key_occupancy_held")
        assert_refused(await harness.claim(token, session_nonce="epoch-two"),
                       409, "session_key_occupancy_held")
    assert (await harness.who(old_child)).status_code == 200

    with monkeypatch.context() as exhausted:
        exhausted.setattr(settings, "session_key_mints_per_minute", 1)
        attempt = (harness.post("credentials", machine, session_nonce="epoch-two")
                   if launch == "mint" else harness.claim(machine, session_nonce="epoch-two"))
        assert_refused(await attempt, 429, "session_key_quota")
    assert (await harness.who(old_child)).status_code == 200
    assert not await harness.audit("deactivate")

    if launch == "mint":
        mint = await harness.post("credentials", machine, session_nonce="epoch-two")
        assert mint.status_code == 200, mint.text
        child = mint.json()["raw_token"]
        assert (await harness.who(old_child)).status_code == 401
        assert (await harness.row(child))["bound_nonce"] == "epoch-two"
        assert_refused(await harness.claim(child, session_nonce="wrong"),
                       403, "session_key_binding_mismatch")
        assert (await harness.row(child))["claimed_at"] is None
        assert_refused(await harness.claim(other_key, session_nonce="epoch-two"),
                       409, "session_key_occupancy_held")
        with monkeypatch.context() as scoped:
            scoped.setattr(settings, "session_keys_scope", f"{principal['name']}/default#test-slot")
            assert_refused(await harness.claim(other_key, session_nonce="epoch-two"),
                           409, "session_key_occupancy_held")
        assert (await harness.post("release", other_key, session_nonce="epoch-two")).json()["released"] is None
        assert not (await harness.death(machine, seat, session_nonce="epoch-one")).json()["created"]
        launched = await harness.claim(child, session_nonce="epoch-two")
    else:
        launched = await harness.claim(machine, session_nonce="epoch-two")
    assert launched.status_code == 200, launched.text
    assert launched.json()["seat"] == seat
    if launch == "claim":
        child = launched.json()["raw_token"]

    watcher_refresh = await harness.claim(child, session_nonce="epoch-two")
    assert watcher_refresh.status_code == 200, watcher_refresh.text
    assert watcher_refresh.json()["seat"] == seat
    watch = await client.post("/session/watch/claim", headers=bearer(child), json={
        "seat": seat, "nonce": "watch-fixture", "seat_nonce": "epoch-two",
        "listen_set": [seat], "project_dir": harness.project,
    })
    assert watch.status_code == 200, watch.text
    assert watch.json()["verdict"] == "granted"
    assert (await harness.who(old_child)).status_code == 401
    assert len(await harness.audit("mint")) == 2
    assert len(await harness.audit("claim_bind")) == 2
    assert [event["reason"] for event in await harness.audit("deactivate")] == ["stale_takeover"]
    assert (await harness.row(child))["bound_seat"] == seat
    assert await db_pool.fetchval(
        "SELECT count(*) FROM principal_keys WHERE principal_id = $1 AND kind = 'session' AND active",
        principal["id"],
    ) == 1


async def test_recent_presence_protects_slot_from_same_parent_restart(harness, db_pool):
    _, machine = await harness.create_principal("parent")
    first = (await harness.claim(machine)).json()
    await db_pool.execute(
        """
        UPDATE memories SET last_used_at = now() - interval '11 minutes'
        WHERE project = $1 AND scope = 'seat'
        """,
        harness.project,
    )
    await memory_service.presence_update(first["seat"], harness.project, "running", session_nonce="epoch-one")
    await db_pool.execute(
        """
        UPDATE memories SET last_used_at = last_used_at - interval '2 minutes'
        WHERE project = $1 AND scope = 'seat'
        """,
        harness.project,
    )

    assert_refused(await harness.post("credentials", machine, session_nonce="epoch-two"),
                   409, "session_key_occupancy_held")
    assert_refused(await harness.claim(machine, session_nonce="epoch-two"),
                   409, "session_key_occupancy_held")
    assert (await harness.who(first["raw_token"])).status_code == 200
    assert not await harness.audit("deactivate")


@pytest.mark.parametrize("launcher_minted", [False, True], ids=["bridge-mint", "launcher-mint"])
async def test_replay_mint_refresh_and_watch_claim(harness, client, db_pool, monkeypatch, tmp_path, launcher_minted):
    for name in (
        "ENGRAM_API_TOKEN",
        "ENGRAM_ASSIGNMENT_REFUSAL",
        "ENGRAM_BRIDGE_WATCHER",
        "ENGRAM_CHANNELS",
        "ENGRAM_IDENTITY",
        "ENGRAM_INBOX_IDENTITY",
        "ENGRAM_JOB",
        "ENGRAM_MODEL",
        "ENGRAM_PRESENCE_PROJECT",
        "ENGRAM_PROVIDER",
        "ENGRAM_SEATS_DIR",
        "ENGRAM_SEAT_ASSIGNED_BY",
        "ENGRAM_SEAT_NONCE",
        "ENGRAM_SESSION_KEY",
        "ENGRAM_SESSION_NONCE",
        "ENGRAM_STANDBY_API_URL",
        "ENGRAM_TOKEN",
        "ENGRAM_WAKE_BY_LAUNCHER",
        "ENGRAM_WATCHER_POLL_INTERVAL",
        "ENGRAM_WATCH_SESSION_BOUND",
        "ENGRAM_WATCH_SESSION_KEY",
        "MEMORY_API_TOKEN",
        "MEMORY_API_URL",
        "MEMORY_DEFAULT_SCOPE",
        "MEMORY_NAMESPACE",
        "MEMORY_READ_NAMESPACES",
    ):
        monkeypatch.delenv(name, raising=False)
        if name.startswith("ENGRAM_"):
            monkeypatch.delenv(name.replace("ENGRAM_", "TIDING_", 1), raising=False)

    pytest.importorskip("mcp.server.mcpserver", reason="requires the MCP bridge's test environment")
    bridge_source = Path(__file__).resolve().parents[1] / "integrations" / "claude-code" / "src"
    monkeypatch.syspath_prepend(str(bridge_source))

    principal, machine = await harness.create_principal("parent")
    monkeypatch.setattr(settings, "session_keys_scope", f"{principal['name']}/default")
    initial_token = machine
    assigned_seat = f"{harness.project}-codex-2"
    if launcher_minted:
        minted = await harness.post("credentials", machine, session_nonce="launcher-epoch")
        assert minted.status_code == 200, minted.text
        initial_token = minted.json()["raw_token"]
        monkeypatch.setenv("ENGRAM_SESSION_NONCE", "launcher-epoch")
        monkeypatch.setenv("ENGRAM_INBOX_IDENTITY", assigned_seat)
        monkeypatch.setenv("ENGRAM_SEAT_ASSIGNED_BY", "launcher")
        monkeypatch.setenv("ENGRAM_TOKEN", initial_token)
        monkeypatch.setenv("ENGRAM_API_TOKEN", initial_token)
        monkeypatch.setenv("ENGRAM_PROVIDER", "codex")
        monkeypatch.setenv("ENGRAM_WAKE_BY_LAUNCHER", "1")
    monkeypatch.setenv("MEMORY_API_URL", str(client.base_url))
    monkeypatch.setenv("MEMORY_API_TOKEN", initial_token)
    monkeypatch.setenv("ENGRAM_SESSION_KEY", "test-slot")
    monkeypatch.setenv("ENGRAM_SEATS_DIR", str(tmp_path / "seats"))

    from engram_mcp import identity, inbox_wait, server as bridge
    from engram_mcp.client import MemoryClient
    from engram_mcp.config import Settings as BridgeSettings

    (tmp_path / ".engram.cfg").write_text(f"project = {harness.project}\n")
    monkeypatch.setattr(identity, "_STARTUP_CWD", str(tmp_path))
    monkeypatch.setattr(identity, "_SESSION_SEAT", None)
    monkeypatch.setattr(identity, "ASSIGNMENT", identity.launch_assignment() if launcher_minted else None)
    monkeypatch.setattr(identity, "ASSIGNMENT_REFUSAL", None)
    monkeypatch.setattr(bridge, "_PRESENCE_DIR", str(tmp_path))
    monkeypatch.setattr(bridge, "_PRESENCE_PROJECT", harness.project)
    monkeypatch.setattr(bridge, "_EXIT_NOTICE", {})
    monkeypatch.setattr(bridge, "_SEAT_CLAIMED", False)
    monkeypatch.setattr(bridge, "_BOUND_WATCH_SESSION", False)
    monkeypatch.setattr(bridge, "_last_heartbeat", float("-inf"))
    monkeypatch.setattr(bridge, "_SESSION_NONCE", bridge.resolve_session_nonce())
    monkeypatch.setattr(inbox_wait, "_ACTIVE_CLAIM", None)
    bridge_settings = BridgeSettings()
    monkeypatch.setattr(inbox_wait, "settings", bridge_settings)
    monkeypatch.setattr(bridge, "settings", bridge_settings)
    monkeypatch.setenv("ENGRAM_SEAT_NONCE", bridge._SESSION_NONCE)

    calls = []
    tokens = []

    async def capture(request):
        response = await client._transport.handle_async_request(request)
        calls.append((request.url.path, request.headers["Authorization"], response.status_code))
        if request.url.path == "/session/claim" and response.is_success:
            await response.aread()
            if token := response.json().get("raw_token"):
                tokens.append(token)
        return response

    bridge_client = MemoryClient(bridge_settings.memory_api_url, bridge_settings.memory_api_token)
    bridge_client._client._transport = httpx.MockTransport(capture)
    async with bridge_client._client:
        monkeypatch.setattr(bridge, "_client", bridge_client)
        watchers = []

        def spawn(_):
            assert bridge._SEAT_CLAIMED
            assert bridge._BOUND_WATCH_SESSION is not launcher_minted
            monkeypatch.setenv("ENGRAM_WATCH_SESSION_KEY", "test-slot")
            monkeypatch.setenv("ENGRAM_WATCH_SESSION_BOUND", "1" if bridge._BOUND_WATCH_SESSION else "")
            watcher = inbox_wait._watcher_client()
            watcher._client._transport = httpx.MockTransport(capture)
            watchers.append(watcher)

        monkeypatch.setattr(bridge, "_ensure_watcher_supervisor", spawn)
        try:
            await bridge._heartbeat(str(tmp_path), activity=False)
            await bridge._claim_seat(str(tmp_path))
            assert calls[0] == ("/session/claim", f"Bearer {initial_token}", 200)
            watcher, = watchers
            seat = bridge._EXIT_NOTICE["seat"]
            state = inbox_wait._WatchClaimState(seat)
            assert await state.acquire(watcher, str(tmp_path), [seat, harness.project]) is None
            assert state.held
            await watcher.watch_beat(seat, state.nonce)
            await watcher.inbox_list([seat])
            await watcher.inbox_wait([seat], reader_identity=seat, timeout_seconds=0, watch_nonce=state.nonce,
                                     watch_renewed=lambda: None)
            await watcher.wake_poll([seat])
            await bridge_client.inbox_send(harness.project, "Fixture message", project_dir=str(tmp_path))
            await watcher.watch_release(seat, state.nonce)

            if launcher_minted:
                assert not tokens
                child = initial_token
                row = await harness.row(child)
                assert seat == row["bound_seat"] == assigned_seat
                assert row["bound_nonce"] == "launcher-epoch"
                inbox = await watcher.inbox_list([harness.project])
                message, = inbox["messages"]
                assert message["from_seat"] == assigned_seat
                assert message["from_nonce"] == "launcher-epoch"
            else:
                child, = tokens
            assert await db_pool.fetchval(
                "SELECT count(*) FROM principal_keys WHERE principal_id = $1 AND kind = 'session'",
                principal["id"],
            ) == 1
            assert [path for path, _, _ in calls if path in {
                "/session/claim", "/session/watch/claim",
            }] == ["/session/claim", "/session/claim", "/session/watch/claim"]
            assert all(auth == f"Bearer {child}" and status == 200 for _, auth, status in calls[1:])
        finally:
            for watcher in watchers:
                await watcher.close()
            await db_pool.execute(
                "DELETE FROM memories WHERE scope = 'inbox' AND user_id = $1", harness.project,
            )


async def test_lost_response_remint_replaces_pending_only(harness):
    _, machine = await harness.create_principal("parent")
    one = (await harness.post("credentials", machine)).json()["raw_token"]
    assert (await harness.who(one)).status_code == 200
    two = (await harness.post("credentials", machine)).json()["raw_token"]
    assert two != one
    assert (await harness.who(one)).status_code == 401
    assert (await harness.row(one))["deactivated_at"] is not None
    assert (await harness.who(two)).status_code == 200
    combined = await harness.claim(machine)
    assert combined.status_code == 200, combined.text
    three = combined.json()["raw_token"]
    assert three not in (one, two)
    assert (await harness.who(two)).status_code == 401
    assert (await harness.who(three)).status_code == 200
    assert [event["reason"] for event in await harness.audit("deactivate")] == [
        "pending_replaced", "pending_replaced",
    ]


async def test_failed_combined_bind_rolls_back_grant_and_pending_replacement(harness, db_pool, monkeypatch):
    _, machine = await harness.create_principal("parent")
    pending = (await harness.post("credentials", machine)).json()["raw_token"]
    bind = session_credentials.bind

    async def fail_after_bind(*args):
        await bind(*args)
        raise HTTPException(409, detail={"code": "fixture_bind_failure"})

    with monkeypatch.context() as injected_failure:
        injected_failure.setattr(session_credentials, "bind", fail_after_bind)
        assert_refused(await harness.claim(machine), 409, "fixture_bind_failure")

    assert (await harness.who(pending)).status_code == 200
    assert await db_pool.fetchval(
        "SELECT count(*) FROM memories WHERE project = $1 AND scope = 'seat'", harness.project,
    ) == 0
    assert len(await harness.audit("mint")) == 1
    assert not await harness.audit("claim_bind")
    assert not await harness.audit("deactivate")


@pytest.mark.parametrize("close", ["release", "death", "sweep", "displacement"])
async def test_lifecycle_revokes_warm_child_without_waiting_for_successor(harness, db_pool, close):
    _, machine = await harness.create_principal("parent")
    initial = (await harness.claim(machine)).json()
    child = initial["raw_token"]
    assert (await harness.who(child)).status_code == 200
    credential = (await ps.get_principal_by_token(child))["_credential"]
    assert await ps.is_principal_credential_active(credential)
    if close == "release":
        result = await harness.post("release", machine, session_nonce="epoch-one", evidence="observed")
        assert result.json()["released"] == initial["seat"]
    elif close == "death":
        assert (await harness.death(machine, initial["seat"])).json()["created"]
    else:
        await db_pool.execute(
            "UPDATE memories SET last_used_at = now() - interval '30 days' WHERE project = $1 AND scope = 'seat'",
            harness.project,
        )
        if close == "sweep":
            assert await session_registry.sweep_idle_seats() >= 1
        else:
            result = await harness.claim(machine, session_key="new-slot", preferred_seat=initial["seat"],
                                         session_nonce="epoch-two")
            assert result.status_code == 200, result.text
            assert result.json()["seat"] == initial["seat"]
    assert not await ps.is_principal_credential_active(credential)
    assert (await harness.who(child)).status_code == 401
    row = await harness.row(child)
    assert not row["active"] and row["deactivated_at"] is not None
    assert len(await harness.audit("deactivate")) == 1


@pytest.mark.parametrize("close", ["release", "death", "death-then-mint"])
async def test_r7_successor_and_stale_nonce_release_death_are_noops(harness, monkeypatch, close):
    p, machine = await harness.create_principal("parent")
    _, other_key = await ps.issue_key(p, "other", None)
    first = (await harness.claim(machine)).json()
    seat = first["seat"]
    assert (await harness.post("release", other_key, session_nonce="epoch-one")).json()["released"] is None
    assert not (await harness.death(other_key, seat)).json()["created"]
    assert (await harness.post("release", machine, seat="wrong", session_nonce="epoch-one")).json()["released"] is None
    assert (await harness.who(first["raw_token"])).status_code == 200
    if close == "release":
        assert (await harness.post("release", machine, session_nonce="epoch-one")).json()["released"] == seat
    else:
        assert (await harness.death(machine, seat)).json()["created"]
    assert (await harness.who(first["raw_token"])).status_code == 401
    claimant = machine
    if close == "death-then-mint":
        minted = await harness.post("credentials", machine, session_nonce="epoch-two")
        assert minted.status_code == 200, minted.text
        claimant = minted.json()["raw_token"]
    result = await harness.claim(claimant, session_nonce="epoch-two")
    assert result.status_code == 200, result.text
    successor = result.json()
    assert successor["seat"] == seat
    monkeypatch.setattr(settings, "inbox_authz_mode", "enforce")
    assert (await harness.post("release", machine, session_nonce="epoch-one")).json()["released"] is None
    assert not (await harness.death(machine, seat, session_nonce="epoch-one")).json()["created"]
    assert (await harness.who(successor.get("raw_token", claimant))).status_code == 200
    if close != "release":
        assert [event["seat"] for event in await harness.audit("takeover")] == [seat]


@pytest.mark.parametrize("change", ["revoke", "rotate", "principal_delete", "principal_patch"])
async def test_parent_cascade_and_principal_reactivate_keep_children_inactive(harness, change):
    p, machine = await harness.create_principal("parent")
    pending = (await harness.post("credentials", machine, session_key="pending")).json()["raw_token"]
    bound = (await harness.claim(machine)).json()["raw_token"]
    for child in (pending, bound):
        assert (await harness.who(child)).status_code == 200
    if change == "revoke":
        await ps.revoke_key(p, "default", None)
    elif change == "rotate":
        _, replacement = await ps.rotate_key(p, "default", None)
        assert (await harness.who(replacement)).status_code == 200
    elif change == "principal_delete":
        await ps.deactivate_principal(p["name"])
    else:
        await ps.update_principal(p["name"], active=False)
    assert (await harness.who(machine)).status_code == 401
    for child in (pending, bound):
        assert (await harness.who(child)).status_code == 401
        assert (await harness.row(child))["deactivated_at"] is not None
    if change.startswith("principal_"):
        await ps.update_principal(p["name"], active=True)
        assert (await harness.who(machine)).status_code == 200
        for child in (pending, bound):
            assert (await harness.who(child)).status_code == 401


async def test_credential_active_checks_occupancy_and_parent_even_without_cascade(harness, db_pool):
    _, machine = await harness.create_principal("parent")
    grant = (await harness.claim(machine)).json()
    child = grant["raw_token"]
    credential = (await ps.get_principal_by_token(child))["_credential"]
    parent = await harness.row(machine)
    await db_pool.execute("UPDATE principal_keys SET active = false WHERE id = $1", parent["id"])
    assert (await harness.row(child))["active"]
    assert not await ps.is_principal_credential_active(credential)
    assert (await harness.who(child)).status_code == 401
    await db_pool.execute("UPDATE principal_keys SET active = true WHERE id = $1", parent["id"])
    await db_pool.execute("ALTER TABLE memories DISABLE TRIGGER revoke_displaced_session_key")
    try:
        await db_pool.execute(
            """UPDATE memories SET metadata = metadata || '{"session_nonce":"wrong"}'::jsonb
               WHERE project = $1 AND scope = 'seat'""",
            harness.project,
        )
        assert (await harness.row(child))["active"]
        assert not await ps.is_principal_credential_active(credential)
        assert (await harness.who(child)).status_code == 401
    finally:
        await db_pool.execute("ALTER TABLE memories ENABLE TRIGGER revoke_displaced_session_key")


@pytest.mark.parametrize("boundary", ["rolling_minute", "parent_limit", "principal_limit"])
async def test_concurrent_distinct_keys_respect_default_quota_before_bcrypt(harness, db_pool, boundary):
    p, machine = await harness.create_principal("parent")
    parents = [await harness.row(machine)]
    contender = machine
    other = machine
    if boundary == "principal_limit":
        for index in range(5):
            other = contender
            _, contender = await ps.issue_key(p, f"parent-{index}", None)
            parents.append(await harness.row(contender))
    if boundary == "rolling_minute":
        for index in range(29):
            assert (await harness.post("credentials", machine, session_key=f"seed-{index}")).status_code == 200
    else:
        counts = [99] if boundary == "parent_limit" else [100, 100, 100, 100, 98, 1]
        for parent, count in zip(parents, counts, strict=True):
            await db_pool.execute(
                """
                INSERT INTO principal_keys
                    (principal_id, name, token_hash, kind, parent_key_id, bound_project,
                     bound_session_key, pending_expires_at)
                SELECT $1, 's-seed-' || gen_random_uuid()::text, 'fixture-hash', 'session',
                       $2, $3, 'seed-' || i, now() + interval '10 minutes'
                FROM generate_series(1, $4::int) i
                """,
                parent["principal_id"], parent["id"], harness.project, count,
            )
    # When testing the principal cap, the requests use different machine keys
    # and projects. Neither the per-parent cap nor the project lock suffices.
    start_count = len(harness.hash_attempts)
    results = await asyncio.gather(
        harness.claim(other, project=harness.project + "-one", session_key="one"),
        harness.post("credentials", contender, project=harness.project + "-two", session_key="two"),
    )
    assert sorted(result.status_code for result in results) == [200, 429], [r.text for r in results]
    loser = next(result for result in results if result.status_code == 429)
    assert_refused(loser, 429, "session_key_quota")
    assert len(harness.hash_attempts) == start_count + 1
    row, = await harness.audit("quota_refused")
    assert row["reason"] == boundary
    assert row["parent_key_name"] and row["child_key_name"] and row["actor"] == p["name"]
    if boundary == "rolling_minute":
        await db_pool.execute(
            """
            UPDATE audit_log SET created_at = now() - interval '61 seconds'
            WHERE id IN (
                SELECT id FROM audit_log
                WHERE action = 'session_key.mint' AND detail::jsonb->>'parent_key_id' = $1
                ORDER BY created_at LIMIT 1
            )
            """,
            str(parents[0]["id"]),
        )
        assert (await harness.post("credentials", machine, session_key="rolled")).status_code == 200
        _, replacement = await ps.rotate_key(p, "default", None)
        assert (await harness.post("credentials", replacement)).status_code == 200


async def test_pending_expiration_works_with_janitor_paused(harness, db_pool):
    _, machine = await harness.create_principal("parent")
    pending = (await harness.post("credentials", machine)).json()["raw_token"]
    assert (await harness.who(pending)).status_code == 200
    row = await harness.row(pending)
    assert 599 < (row["pending_expires_at"] - row["created_at"]).total_seconds() < 605
    await db_pool.execute("UPDATE principal_keys SET pending_expires_at = now() WHERE id = $1", row["id"])
    assert (await harness.who(pending)).status_code == 401
    assert (await harness.claim(pending)).status_code == 401
    assert (await harness.row(pending))["active"]


async def test_janitor_prunes_at_seven_days_preserves_audit_and_old_live_occupancy(harness, db_pool):
    p, machine = await harness.create_principal("parent")
    old = (await harness.post("credentials", machine)).json()["raw_token"]
    pending = (await harness.post("credentials", machine)).json()["raw_token"]
    live = (await harness.claim(machine, session_key="live")).json()["raw_token"]
    orphan = (await harness.claim(machine, session_key="orphan")).json()["raw_token"]
    await db_pool.execute(
        """
        UPDATE principal_keys SET pending_expires_at = now() - interval '10 days'
        WHERE principal_id = $1 AND kind = 'session'
        """,
        p["id"],
    )
    await db_pool.execute(
        """
        UPDATE principal_keys SET created_at = now() - interval '10 days',
                                  claimed_at = now() - interval '10 days'
        WHERE token_lookup = $1
        """,
        ps._token_lookup(live),
    )
    await db_pool.execute("ALTER TABLE memories DISABLE TRIGGER revoke_displaced_session_key")
    try:
        await db_pool.execute(
            "DELETE FROM memories WHERE project = $1 AND scope = 'seat' AND metadata->>'session_key' = 'orphan'",
            harness.project,
        )
    finally:
        await db_pool.execute("ALTER TABLE memories ENABLE TRIGGER revoke_displaced_session_key")
    await db_pool.execute(
        """
        UPDATE principal_keys SET deactivated_at = now() - interval '7 days 1 second'
        WHERE token_lookup = $1
        """,
        ps._token_lookup(old),
    )
    entry = await db_pool.fetchval(
        """INSERT INTO request_log (principal, auth_source, method, path, status, duration_ms)
           VALUES ($1, 'principal', 'GET', '/whoami', 200, 1) RETURNING id""", p["name"],
    )
    try:
        await session_credentials.janitor(batch_size=1)
        assert (await harness.row(old)) is None
        assert not (await harness.row(pending))["active"]
        assert not (await harness.row(orphan))["active"]
        assert (await harness.who(live)).status_code == 200
        assert len(await harness.audit("mint")) == 4
        assert len(await harness.audit("deactivate")) == 3
        assert await db_pool.fetchval("SELECT EXISTS (SELECT 1 FROM request_log WHERE id = $1)", entry)
    finally:
        await db_pool.execute("DELETE FROM request_log WHERE id = $1", entry)


async def test_legacy_adoption_preserves_live_seat_and_refuses_child_reseat(harness, monkeypatch):
    _, machine = await harness.create_principal("parent")
    with monkeypatch.context() as off:
        off.setattr(settings, "session_keys", "off")
        seat = (await harness.claim(machine)).json()["seat"]
    assert_refused(await harness.claim(machine, session_nonce="new"), 409, "session_key_occupancy_held")
    adopted = (await harness.claim(machine)).json()
    assert adopted["seat"] == seat
    assert (await harness.who(adopted["raw_token"])).json()["bound_seat"] == seat
    assert_refused(await harness.claim(adopted["raw_token"], runtime_seat=True, preferred_seat="other-seat"),
                   409, "session_key_reseat_forbidden")
    assert (await harness.claim(adopted["raw_token"])).json()["seat"] == seat


async def _mail(client, path, token, payload, **headers):
    response = await client.post(f"/memory/{path}", headers={**bearer(token), **headers}, json=payload)
    assert response.is_success, response.text
    return response.json()


@pytest.mark.parametrize(("endpoint", "revocation", "early"), [
    ("inbox/wait", "child", False),
    ("inbox/wait", "parent", True),
    ("wake/poll", "principal", False),
    ("wake/poll", "machine", False),
])
async def test_warm_held_delivery_rechecks_after_revocation(
    harness, client, db_pool, monkeypatch, endpoint, revocation, early,
):
    from server.routers import memory
    from server.services.watch_claim import mint_nonce, watch_claim, watch_release

    principal, parent = await harness.create_principal("parent")
    _, sender = await harness.create_principal("sender")
    claim = (await harness.claim(parent)).json()
    seat, child = claim["seat"], claim["raw_token"]
    token = parent if revocation == "machine" else child
    assert (await harness.who(token)).is_success
    assert ps._token_lookup(token) in ps._verified

    entered_hold = asyncio.Event()
    send_committed = asyncio.Event()

    async def wait_for_send(_generation, _interval):
        entered_hold.set()
        await send_committed.wait()

    monkeypatch.setattr(memory.inbox_notify, "wait_for_change", wait_for_send)
    headers = bearer(token)
    data = {"listen_set": [seat], "reader_identity": seat, "timeout_seconds": 5}
    if early:
        nonce = mint_nonce()
        await watch_claim(seat, nonce, "bridge", "/tmp/example", [seat],
                          seat_nonce="epoch-one")
        data["watch_nonce"] = nonce
        headers["X-Watch-Ack"] = "early"

    wait = asyncio.create_task(client.post(f"/memory/{endpoint}", headers=headers, json=data))
    try:
        await asyncio.wait_for(entered_hold.wait(), 4)
        if revocation == "child":
            assert (await harness.post("release", child, session_nonce="epoch-one")).json()["released"]
        elif revocation == "parent":
            # Deactivate the parent alone so the child check must inspect its parent.
            await db_pool.execute("UPDATE principal_keys SET active = false WHERE id = $1",
                                  (await harness.row(parent))["id"])
        elif revocation == "principal":
            await db_pool.execute("UPDATE principals SET active = false WHERE id = $1", principal["id"])
        else:
            await ps.revoke_key(principal, "default", None)

        if endpoint == "inbox/wait":
            await _mail(client, "send", sender, {"to": seat, "body": "arrived after revoke"})
        else:
            await _mail(client, "wake", sender, {"to": seat, "ref": "room/after-revoke"})
        send_committed.set()
        result = await asyncio.wait_for(wait, 4)
        if early:
            assert result.headers["X-Watch-Status"] == "renewed"
            assert result.json()["status_code"] == 401
        else:
            assert result.status_code == 401, result.text
        assert "messages" not in result.json() and "wakes" not in result.json()
    finally:
        if not wait.done():
            wait.cancel()
            await asyncio.gather(wait, return_exceptions=True)
        if early:
            await watch_release(seat, nonce)
        await db_pool.execute("DELETE FROM memories WHERE user_id = $1 AND scope IN ('inbox', 'wake')", seat)


async def test_session_sender_binding_ignores_spoofs_and_survives_every_read(
    harness, client, db_pool, monkeypatch,
):
    from datetime import timedelta

    principal, machine = await harness.create_principal("sender")
    _, reader = await harness.create_principal("reader")
    claim = (await harness.claim(machine)).json()
    child, seat = claim["raw_token"], claim["seat"]
    child_row = await harness.row(child)
    target = harness.project + "-mailbox"
    header = {"X-Engram-Project": "spoof-project", "X-Engram-Seat": "spoof-seat"}
    monkeypatch.setattr(settings, "request_log_enabled", True)
    expected = {
        "from_": seat, "from_seat": seat, "from_nonce": "epoch-one",
        "from_project": harness.project, "from_principal": principal["name"],
        "from_parent_key_id": str(child_row["parent_key_id"]),
        "from_child_key_id": str(child_row["id"]),
    }

    def assert_binding(event):
        assert {k: event[k] for k in expected} == expected

    since = (datetime.now(timezone.utc) - timedelta(seconds=1)).isoformat()
    try:
        sent = await _mail(client, "send", child, {
            "to": target, "body": "attested mail", "from_": "spoof-seat",
            "relayed_from": "claimed-author", "from_nonce": "forged-epoch",
        }, **header)
        assert sum("bound seat" in w for w in sent["recipient_warnings"]) == 1
        wake = await _mail(client, "wake", child, {
            "to": target, "ref": "room/attested", "from_": "spoof-seat",
        }, **header)
        assert len(wake["warnings"]) == 1

        query = {"listen_set": [target], "reader_identity": "reader", "since": since}
        exact = {"scope": "inbox", "key": sent["id"], "user_id": target,
                 "namespace": settings.primary_namespace}
        assert_binding((await _mail(client, "get", reader, exact))["memory"])
        listed = (await _mail(client, "inbox", reader, query))["messages"]
        assert len(listed) == 1
        assert listed[0]["relayed_from"] is None
        assert_binding(listed[0])
        waited = await _mail(client, "inbox/wait", reader, {**query, "timeout_seconds": 2})
        assert_binding(waited["messages"][0])
        assert_binding(waited["wakes"][0])
        assert_binding((await _mail(client, "wake/poll", reader, query))["wakes"][0])

        for key in (sent["id"], wake["ids"][0]):
            updated = await db_pool.fetchval("""
                UPDATE memories SET metadata = metadata || $2::jsonb
                WHERE key = $1 RETURNING metadata
                """, key, json.dumps({**{k: "forged" for k in expected if k != "from_"},
                                      "from": "forged", "status": "resolved"}))
            md = json.loads(updated)
            assert_binding({**md, "from_": md["from"]})
            assert md["status"] == "resolved"

        logs = await db_pool.fetch("""
            SELECT seat, project FROM request_log
            WHERE principal = $1 AND path IN ('/memory/send', '/memory/wake')
            """, principal["name"])
        assert [(row["seat"], row["project"]) for row in logs] == [(seat, harness.project)] * 2
    finally:
        await db_pool.execute("DELETE FROM memories WHERE user_id = $1 AND scope IN ('inbox', 'wake')", target)
        await db_pool.execute("DELETE FROM request_log WHERE principal = $1", principal["name"])


async def test_unclaimed_machine_legacy_and_relay_mail_has_no_attested_seat(
    harness, client, db_pool, monkeypatch,
):
    relay, relay_token = await harness.create_principal("relay")
    _, machine = await harness.create_principal("machine")
    pending = (await harness.post("credentials", machine)).json()["raw_token"]
    owner = harness.project + "-owner"
    monkeypatch.setattr(settings, "owner_principal_name", owner)
    monkeypatch.setattr(settings, "owner_relay_principals", relay["name"])
    monkeypatch.setattr(settings, "require_auth", False)
    monkeypatch.setattr(settings, "api_token", "test-legacy-key")
    try:
        for token, via in ((machine, "machine"), (pending, "pending"),
                           (relay_token, "relay"), ("test-legacy-key", "legacy")):
            payload = {"to": owner, "from_": via}
            mail = await _mail(client, "send", token, {**payload, "body": via})
            if via != "relay":
                await _mail(client, "wake", token, {**payload, "ref": "room/" + via})
            else:
                refused = await client.post("/memory/wake", headers=bearer(token),
                                            json={**payload, "ref": "room/relay"})
                assert refused.status_code == 403
            assert mail["id"]
        data = {"listen_set": [owner], "reader_identity": "different-reader"}
        inbox = (await _mail(client, "inbox", machine, data))["messages"]
        wakes = (await _mail(client, "wake/poll", machine, data))["wakes"]
        assert {row["from_"] for row in inbox} == {"machine", "pending", "relay", "legacy"}
        assert {row["from_"] for row in wakes} == {"machine", "pending", "legacy"}
        for row in inbox + wakes:
            assert {"from_seat", "from_nonce", "from_child_key_id", "from_parent_key_id"}.isdisjoint(row)
        assert next(row for row in inbox if row["from_"] == "relay")["relayed_from"] == owner
    finally:
        await db_pool.execute("DELETE FROM memories WHERE user_id = $1 AND scope IN ('inbox', 'wake')", owner)


async def test_session_report_counts_each_reason_without_changing_inbox_decisions(
    harness, client, db_pool, monkeypatch,
):
    principal, machine = await harness.create_principal("sender")
    _, admin = await harness.create_principal("admin", is_admin=True)
    one = (await harness.claim(machine, host="test-host")).json()
    two = (await harness.claim(machine, session_key="another-slot", session_nonce="epoch-two")).json()
    child, other_seat = one["raw_token"], two["seat"]
    target = harness.project + "-recipient"
    monkeypatch.setattr(settings, "inbox_authz_mode", "report")
    try:
        sent = await _mail(client, "send", machine, {"to": target, "body": "machine-authored"})
        foreign = await _mail(client, "inbox", child, {
            "listen_set": [other_seat], "reader_identity": other_seat,
        }, **{"X-Engram-Project": "other-project"})
        assert foreign["status"] == "ok"
        shared = await _mail(client, "inbox", child, {
            "listen_set": [harness.project, f"{harness.project}-test@test-host",
                           "machine:test-host"], "reader_identity": one["seat"] + "@test-host",
        })
        assert shared["status"] == "ok"
        found = await _mail(client, "get", child, {
            "scope": "inbox", "key": sent["id"], "user_id": target,
            "namespace": settings.primary_namespace,
        })
        assert found["status"] == "ok"
        assert_refused(await harness.post("credentials", child), 403, "session_key_child_ceiling")
        report = await client.get("/admin/inbox-authz/report", headers=bearer(admin))
        assert report.status_code == 200, report.text
        counts = {(row["endpoint"], row["reason"]): row["count"]
                  for row in report.json()["counts_by_principal"]
                  if row["principal"] == principal["name"] and row["reason"].startswith("session_")}
        assert counts == {
            ("/memory/send", "session_credential_missing"): 1,
            ("/memory/inbox", "session_project_mismatch"): 1,
            ("/memory/inbox", "session_seat_mismatch"): 1,
            ("/memory/get", "session_sender_mismatch"): 1,
            ("/session/credentials", "session_child_ceiling"): 1,
        }
    finally:
        await db_pool.execute("DELETE FROM memories WHERE user_id = $1 AND scope = 'inbox'", target)


def _session_refusal_lines(caplog):
    return [
        record.getMessage()
        for record in caplog.records
        if record.name == "server.routers.session"
        and record.levelno == logging.WARNING
        and record.getMessage().startswith("session refusal ")
    ]


def _assert_registry_site(text):
    match = re.search(r"session_registry\.py:(\d+)", text)
    assert match, text


def _assert_token_absent(text, token):
    for secret in {token, token.lower()}:
        assert secret not in text
        for i in range(len(secret) - 15):
            assert secret[i:i + 16] not in text


def _refusal_request(body):
    request = Request({
        "type": "http",
        "asgi": {"version": "3.0"},
        "http_version": "1.1",
        "method": "POST",
        "scheme": "http",
        "path": "/session/seats",
        "raw_path": b"/session/seats",
        "root_path": "",
        "query_string": b"",
        "headers": [(b"host", b"testserver")],
        "client": ("127.0.0.1", 50000),
        "server": ("testserver", 80),
        "state": {},
    })
    request._body = json.dumps(body).encode()
    request.state.principal = {"name": "probe"}
    return request


async def test_session_refusal_log_binding_mismatch(harness, caplog):
    principal, machine = await harness.create_principal("parent")
    child = (await harness.post("credentials", machine)).json()["raw_token"]
    child_key = (await harness.row(child))["name"]
    preferred = f"{harness.project}-codex-2"
    with caplog.at_level(logging.WARNING, logger="server.routers.session"):
        response = await harness.claim(
            child, session_key="other", preferred_seat=preferred,
        )
    assert_refused(response, 403, "session_key_binding_mismatch")
    lines = _session_refusal_lines(caplog)
    assert len(lines) == 1, lines
    text = lines[0]
    assert "POST /session/claim 403" in text
    assert "code=session_key_binding_mismatch" in text
    _assert_registry_site(text)
    assert f"principal={principal['name']}" in text
    assert f"principal_key={child_key}" in text
    assert 'session_key="other"' in text
    assert f'project="{harness.project}"' in text
    assert f'preferred_seat="{preferred}"' in text


async def test_session_refusal_log_occupancy_held(harness, caplog):
    principal, machine = await harness.create_principal("parent")
    first = await harness.claim(machine)
    assert first.status_code == 200, first.text
    preferred = f"{harness.project}-codex-2"
    with caplog.at_level(logging.WARNING, logger="server.routers.session"):
        response = await harness.claim(
            machine, session_nonce="epoch-two", preferred_seat=preferred,
        )
    assert_refused(response, 409, "session_key_occupancy_held")
    lines = _session_refusal_lines(caplog)
    assert len(lines) == 1, lines
    text = lines[0]
    assert "409" in text
    assert "code=session_key_occupancy_held" in text
    _assert_registry_site(text)
    assert f"principal={principal['name']}" in text
    assert "principal_key=default" in text
    assert 'session_key="test-slot"' in text
    assert f'project="{harness.project}"' in text
    assert f'preferred_seat="{preferred}"' in text


async def test_session_refusal_log_omits_token_bearer_and_nonce(harness, caplog):
    _, machine = await harness.create_principal("parent")
    nonce = "secret-nonce-should-never-log"
    child = (await harness.post("credentials", machine, session_nonce=nonce)).json()["raw_token"]
    with caplog.at_level(logging.WARNING, logger="server.routers.session"):
        response = await harness.claim(child, session_key="other", session_nonce=nonce)
    assert_refused(response, 403, "session_key_binding_mismatch")
    text = "\n".join(_session_refusal_lines(caplog))
    assert text
    assert child not in text
    assert "Bearer" not in text
    assert nonce not in text
    assert not contains_raw_token(text)


async def test_successful_session_calls_log_no_refusal(harness, caplog):
    _, machine = await harness.create_principal("parent")
    with caplog.at_level(logging.WARNING, logger="server.routers.session"):
        minted = await harness.post("credentials", machine)
        claimed = await harness.claim(minted.json()["raw_token"])
    assert minted.status_code == claimed.status_code == 200
    assert _session_refusal_lines(caplog) == []


async def test_session_refusal_response_body_unchanged(harness):
    _, machine = await harness.create_principal("parent")
    child = (await harness.post("credentials", machine)).json()["raw_token"]
    mismatch = await harness.claim(child, session_key="other")
    assert mismatch.status_code == 403
    assert mismatch.json() == {"detail": {"code": "session_key_binding_mismatch"}}
    granted = await harness.claim(machine, session_key="held-slot")
    assert granted.status_code == 200, granted.text
    held = await harness.claim(machine, session_key="held-slot", session_nonce="epoch-two")
    assert held.status_code == 409
    assert held.json() == {"detail": {"code": "session_key_occupancy_held"}}


async def test_session_refusal_log_redacts_raw_token_in_body_fields(harness, client, caplog):
    _, machine = await harness.create_principal("parent")
    token = (await harness.post("credentials", machine)).json()["raw_token"]
    with caplog.at_level(logging.WARNING, logger="server.routers.session"):
        refused = await harness.claim(machine, project=token)
    assert_refused(refused, 422, "raw_token_refused")
    text_422 = "\n".join(_session_refusal_lines(caplog))
    assert text_422
    assert token not in text_422
    assert "project=" not in text_422
    caplog.clear()

    _, denied = await harness.create_principal(
        "denied", read_namespaces=[], write_namespaces=[],
    )
    with caplog.at_level(logging.WARNING, logger="server.routers.session"):
        forbidden = await client.post(
            "/session/seats", headers=bearer(denied), json={"project": token},
        )
    assert forbidden.status_code == 403, forbidden.text
    text_403 = "\n".join(_session_refusal_lines(caplog))
    assert text_403
    assert token not in text_403
    assert "project=<omitted>" in text_403


async def test_session_refusal_log_escapes_newlines_as_one_line(harness, caplog, monkeypatch):
    monkeypatch.setattr(settings, "session_keys", "off")
    _, machine = await harness.create_principal("parent")
    project = f"{harness.project}\nsecond-line"
    with caplog.at_level(logging.WARNING, logger="server.routers.session"):
        response = await harness.post("credentials", machine, project=project)
    assert_refused(response, 403, "session_keys_disabled")
    lines = _session_refusal_lines(caplog)
    assert len(lines) == 1, lines
    text = lines[0]
    assert "\n" not in text
    assert "project=<omitted>" in text


async def test_session_refusal_log_does_not_read_uncached_body(monkeypatch):
    monkeypatch.setattr(settings, "require_auth", True)
    app = FastAPI()
    app.include_router(session_router)
    receive_calls = 0

    async def receive():
        nonlocal receive_calls
        receive_calls += 1
        return {"type": "http.disconnect"}

    status = None

    async def send(message):
        nonlocal status
        if message["type"] == "http.response.start":
            status = message["status"]

    scope = {
        "type": "http",
        "asgi": {"version": "3.0"},
        "http_version": "1.1",
        "method": "GET",
        "scheme": "http",
        "path": "/session/projects",
        "raw_path": b"/session/projects",
        "root_path": "",
        "query_string": b"",
        "headers": [(b"host", b"testserver")],
        "client": ("127.0.0.1", 50000),
        "server": ("testserver", 80),
        "state": {
            "principal": {
                "name": "probe",
                "read_namespaces": [],
                "write_namespaces": [],
                "is_admin": False,
            }
        },
    }
    caught = None
    try:
        await app(scope, receive, send)
    except Exception as exc:
        caught = exc
    assert caught is None
    assert status == 403
    assert receive_calls == 0


async def test_session_refusal_log_omits_token_in_non_string_body_fields(harness, client, caplog):
    _, machine = await harness.create_principal("parent")
    token = (await harness.post("credentials", machine)).json()["raw_token"]
    _, denied = await harness.create_principal(
        "denied", read_namespaces=[], write_namespaces=[],
    )
    assigned_by_values = (
        [token],
        {"nested": token},
        int.from_bytes(token.encode()[:8], "big"),
    )
    for assigned_by in assigned_by_values:
        caplog.clear()
        with caplog.at_level(logging.WARNING, logger="server.routers.session"):
            forbidden = await client.post(
                "/session/seats",
                headers=bearer(denied),
                json={"project": harness.project, "assigned_by": assigned_by},
            )
        assert forbidden.status_code == 403, forbidden.text
        lines = _session_refusal_lines(caplog)
        assert len(lines) == 1, lines
        text = lines[0]
        _assert_token_absent(text, token)
        assert "assigned_by=<omitted>" in text

    project_values = (
        [token],
        {"nested": token},
        int.from_bytes(token.encode()[8:16], "big"),
    )
    for project in project_values:
        caplog.clear()
        with caplog.at_level(logging.WARNING, logger="server.routers.session"):
            _log_client_refusal(
                _refusal_request({"project": project, "assigned_by": "ok"}),
                HTTPException(403, detail={"code": "session_key_binding_mismatch"}),
            )
        lines = _session_refusal_lines(caplog)
        assert len(lines) == 1, lines
        text = lines[0]
        _assert_token_absent(text, token)
        assert "project=<omitted>" in text


async def test_session_refusal_log_omits_token_in_string_detail(harness, caplog, monkeypatch):
    monkeypatch.setattr(settings, "lane_reservation_enabled", True)
    _, machine = await harness.create_principal("parent")
    token = (await harness.post("credentials", machine)).json()["raw_token"]
    project = f"x{token}x"
    with caplog.at_level(logging.WARNING, logger="server.routers.session"):
        response = await harness.death(
            machine, f"{project}-claude", project=project, provider="claude",
        )
    assert response.status_code == 422, response.text
    assert isinstance(response.json()["detail"], str)
    lines = _session_refusal_lines(caplog)
    assert len(lines) == 1, lines
    text = lines[0]
    assert "code=<omitted>" in text
    _assert_token_absent(text, token)


async def test_session_refusal_log_omits_long_principal_name(harness, client, caplog):
    long_name = f"{harness.project}-{'x' * 70}"
    assert len(long_name) > 64
    _, admin = await harness.create_principal("admin", is_admin=True)
    created = await client.post(
        "/admin/principals",
        headers=bearer(admin),
        json={
            "name": long_name,
            "type": "agent",
            "read_namespaces": [],
            "write_namespaces": [],
        },
    )
    assert created.status_code == 200, created.text
    token = created.json()["raw_token"]
    with caplog.at_level(logging.WARNING, logger="server.routers.session"):
        forbidden = await client.post(
            "/session/seats",
            headers=bearer(token),
            json={"project": harness.project},
        )
    assert forbidden.status_code == 403, forbidden.text
    lines = _session_refusal_lines(caplog)
    assert len(lines) == 1, lines
    text = lines[0]
    assert "principal=<omitted>" in text
    assert long_name not in text


async def test_session_refusal_log_omits_long_token_shaped_values(harness, client, caplog):
    _, machine = await harness.create_principal("parent")
    token = (await harness.post("credentials", machine)).json()["raw_token"]
    _, denied = await harness.create_principal(
        "denied", read_namespaces=[], write_namespaces=[],
    )
    long_shaped = token + ("a" * (121 - len(token)))
    straddling = ("n" * 95) + long_shaped
    assert len(long_shaped) > 120
    assert not contains_raw_token(long_shaped)
    assert not contains_raw_token(straddling)
    for project in (long_shaped, straddling):
        caplog.clear()
        with caplog.at_level(logging.WARNING, logger="server.routers.session"):
            forbidden = await client.post(
                "/session/seats",
                headers=bearer(denied),
                json={"project": project},
            )
        assert forbidden.status_code == 403, forbidden.text
        lines = _session_refusal_lines(caplog)
        assert len(lines) == 1, lines
        text = lines[0]
        _assert_token_absent(text, token)
        assert "project=<omitted>" in text


@pytest.mark.parametrize("kind", ["principal", "session", "signal"])
async def test_session_refusal_log_omits_generated_value_plus_allowed_char(
    harness, client, caplog, monkeypatch, kind,
):
    entropy = "a" * 42 + "c"
    monkeypatch.setattr("server.token_format.secrets.token_urlsafe", lambda n: entropy)
    generated = {
        "principal": lambda: generate_raw_token(PRINCIPAL_TOKEN_PREFIX),
        "session": lambda: generate_raw_token(SESSION_TOKEN_PREFIX),
        "signal": generate_key,
    }[kind]()
    value = generated + "a"
    assert _SAFE_FIELD.fullmatch(value)
    assert not contains_raw_token(value)
    _, denied = await harness.create_principal(
        "denied", read_namespaces=[], write_namespaces=[],
    )
    with caplog.at_level(logging.WARNING, logger="server.routers.session"):
        forbidden = await client.post(
            "/session/seats",
            headers=bearer(denied),
            json={"project": value},
        )
    assert forbidden.status_code == 403, forbidden.text
    lines = _session_refusal_lines(caplog)
    assert len(lines) == 1, lines
    text = lines[0]
    assert value not in text
    assert entropy not in text
    assert "project=<omitted>" in text


@pytest.mark.parametrize("assigned", [False, True])
async def test_claim_discovers_candidates_before_project_slot_and_key_locks(
    harness, monkeypatch, assigned,
):
    principal, machine = await harness.create_principal("lock-order")
    monkeypatch.setattr(settings, "session_keys_scope", principal["name"])
    preferred = f"{harness.project}-test-2"
    events = []
    discover = session_registry._discover_allocation
    lock_project = session_credentials.lock_project
    lock_names = session_registry.lock_names
    lock_principal = session_credentials.lock_principal

    async def record_discovery(conn, candidates, *args, **kwargs):
        assert not conn.is_in_transaction()
        result = await discover(conn, candidates, *args, **kwargs)
        events.append(("discovered", candidates))
        return result

    async def record_project(conn, project):
        events.append(("project", project))
        return await lock_project(conn, project)

    async def record_names(conn, kind, names):
        if kind == "session":
            events.append(("slot", tuple(names)))
        return await lock_names(conn, kind, names)

    async def record_key(conn, *args):
        events.append(("key", None))
        return await lock_principal(conn, *args)

    monkeypatch.setattr(session_registry, "_discover_allocation", record_discovery)
    monkeypatch.setattr(session_credentials, "lock_project", record_project)
    monkeypatch.setattr(session_registry, "lock_names", record_names)
    monkeypatch.setattr(session_credentials, "lock_principal", record_key)
    options = {"assigned_by": "launcher"} if assigned else {}
    result = await harness.claim(machine, preferred_seat=preferred, **options)
    assert result.status_code == 200, result.text
    assert result.json()["seat"] == preferred
    assert [event[0] for event in events] == ["discovered", "project", "slot", "key"]
    candidates = events[0][1]
    assert candidates[0] == preferred
    if assigned:
        assert candidates == (preferred,)
    else:
        assert f"{harness.project}-test-3" in candidates


async def test_claim_discovers_fallbacks_while_mint_holds_project_lock(harness, monkeypatch):
    principal, machine = await harness.create_principal("mint-race")
    monkeypatch.setattr(settings, "session_keys_scope", principal["name"])
    lock_project = session_credentials.lock_project
    discover = session_registry._discover_allocation
    mint_locked = asyncio.Event()
    discovery_done = asyncio.Event()
    release_mint = asyncio.Event()

    async def hold_mint_lock(conn, project):
        await lock_project(conn, project)
        if not mint_locked.is_set():
            mint_locked.set()
            await release_mint.wait()

    async def identify_discovery(conn, candidates, *args, **kwargs):
        snapshot = await discover(conn, candidates, *args, **kwargs)
        assert not conn.is_in_transaction()
        assert len(candidates) > 1
        discovery_done.set()
        return snapshot

    monkeypatch.setattr(session_credentials, "lock_project", hold_mint_lock)
    monkeypatch.setattr(session_registry, "_discover_allocation", identify_discovery)
    issuer = asyncio.create_task(harness.post("credentials", machine, session_nonce="launch"))
    claimant = None
    try:
        await asyncio.wait_for(mint_locked.wait(), timeout=3)
        claimant = asyncio.create_task(harness.claim(machine, session_nonce="launch"))
        await asyncio.wait_for(discovery_done.wait(), timeout=3)
        assert not claimant.done()
        release_mint.set()
        minted, claimed = await asyncio.wait_for(asyncio.gather(issuer, claimant), timeout=3)
        assert minted.status_code == claimed.status_code == 200, (minted.text, claimed.text)
        assert claimed.json()["seat"]
        assert claimed.json()["raw_token"] != minted.json()["raw_token"]
        stale = await harness.row(minted.json()["raw_token"])
        assert not stale["active"]
    finally:
        release_mint.set()
        for task in (issuer, claimant):
            if task is not None and not task.done():
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)


async def test_bound_refresh_does_not_read_fallback_inventory(harness, monkeypatch):
    principal, machine = await harness.create_principal("refresh-order")
    monkeypatch.setattr(settings, "session_keys_scope", principal["name"])
    first = await harness.claim(machine)
    assert first.status_code == 200, first.text
    calls = []
    discover = session_registry._discover_allocation

    async def observe_discovery(*args, **kwargs):
        calls.append(True)
        return await discover(*args, **kwargs)

    monkeypatch.setattr(session_registry, "_discover_allocation", observe_discovery)
    refreshed = await harness.claim(first.json()["raw_token"])
    assert refreshed.status_code == 200, refreshed.text
    assert refreshed.json()["seat"] == first.json()["seat"]
    assert not calls
