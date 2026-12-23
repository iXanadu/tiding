import asyncio
import json
from datetime import datetime, timezone
from uuid import uuid4

import bcrypt
import pytest
import pytest_asyncio
from fastapi import HTTPException

from server import db
from server.config import settings
from server.services import principal_service as ps
from server.services import session_credentials, session_registry
from server.token_format import contains_raw_token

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


async def test_child_cannot_mint_issue_rotate_delete_or_assign(harness, client, monkeypatch):
    principal, machine = await harness.create_principal("parent")
    await ps.update_principal(principal["name"], is_key_admin=True)
    minted = await harness.post("credentials", machine)
    child = minted.json()["raw_token"]
    assert_refused(await harness.post("credentials", child, session_key="other"),
                   403, "session_key_child_ceiling")
    assert_refused(await harness.claim(child, session_key="other"), 403, "session_key_binding_mismatch")
    assert_refused(await harness.claim(child, assigned_by="launcher", preferred_seat="sample-test-2"),
                   403, "session_key_child_ceiling")
    assert_refused(await harness.post("release", child, session_key="sibling"),
                   403, "session_key_child_ceiling")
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
    winner = next(r.json() for r in race if r.status_code == 200)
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


@pytest.mark.parametrize("close", ["release", "death"])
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
    result = await harness.claim(machine, session_nonce="epoch-two")
    assert result.status_code == 200, result.text
    successor = result.json()
    assert successor["seat"] == seat
    monkeypatch.setattr(settings, "inbox_authz_mode", "enforce")
    assert (await harness.post("release", machine, session_nonce="epoch-one")).json()["released"] is None
    assert not (await harness.death(machine, seat, session_nonce="epoch-one")).json()["created"]
    assert (await harness.who(successor["raw_token"])).status_code == 200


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
        for index in range(9):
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
