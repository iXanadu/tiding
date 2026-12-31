import asyncio
import json
import os
import socket
import subprocess
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from uuid import uuid4

import bcrypt
import pytest
import pytest_asyncio

from conftest import scratch_database
from scripts import release_smoke
from server import db as db_mod
from server.config import settings
from server.db import (
    SCHEMA_SQL,
    classify_startup_statements,
    iter_startup_statements,
    split_sql_statements,
)
from server.models import WHOAMI_FIELDS
from server.routers.principals import OWNER_REQUIRED
from server.services import principal_service as ps
from server.standby import SCHEMA_COLUMNS
from test_release_smoke import serve

ROOT = Path(__file__).resolve().parents[1]


def bearer(token):
    return {"Authorization": f"Bearer {token}"}


def smoke_name():
    return f"release-smoke-{uuid4().hex}"


async def fingerprint(db_pool):
    async with db_pool.acquire() as conn:
        principals = await conn.fetch(
            "SELECT * FROM principals ORDER BY name, id"
        )
        keys = await conn.fetch(
            "SELECT principal_id, name, active, kind, last_used_at, token_lookup "
            "FROM principal_keys ORDER BY principal_id, name, id"
        )
        audits = await conn.fetch(
            "SELECT action, principal_id, target_principal_id, detail::text "
            "FROM audit_log ORDER BY created_at, id"
        )
        aliases = await conn.fetch(
            "SELECT principal_id, alias, source FROM principal_aliases "
            "ORDER BY principal_id, alias, source"
        )
    return (
        [tuple(r) for r in principals],
        [tuple(r) for r in keys],
        [tuple(r) for r in audits],
        [tuple(r) for r in aliases],
    )


def durable(fp):
    principals, keys, audits, aliases = fp
    return principals, [key[:4] + key[5:] for key in keys], audits, aliases


@pytest_asyncio.fixture
async def harness(client, db_pool, monkeypatch):
    prefix = f"sp1-{uuid4().hex[:8]}"
    owner_name = f"{prefix}-owner"
    monkeypatch.setattr(settings, "require_auth", True)
    monkeypatch.setattr(settings, "owner_principal_name", owner_name)
    monkeypatch.setattr(settings, "owner_relay_principals", "")
    monkeypatch.setattr(settings, "inbox_authz_mode", "enforce")
    monkeypatch.setattr(settings, "request_log_enabled", False)
    names = []
    smokes = []

    async def hash_token(token):
        return bcrypt.hashpw(ps._bcrypt_input(token), bcrypt.gensalt(rounds=4)).decode()

    monkeypatch.setattr(ps, "_hash_token", hash_token)

    async def make(suffix, **kwargs):
        kwargs.setdefault("read_namespaces", [settings.primary_namespace])
        kwargs.setdefault("write_namespaces", [settings.primary_namespace])
        principal, token = await ps.create_principal(
            name=f"{prefix}-{suffix}", type="agent", **kwargs,
        )
        names.append(principal["name"])
        return principal, token

    owner, owner_token = await make("owner", is_admin=True)
    admin, admin_token = await make("admin", is_admin=True)
    holder, holder_token = await make("holder")
    key_admin, key_admin_token = await make("keyadmin")
    await ps.update_principal(key_admin["name"], is_key_admin=True, actor=owner)
    granted = await client.patch(
        f"/admin/principals/{holder['name']}",
        headers=bearer(owner_token),
        json={"provision_smoke": True},
    )
    assert granted.status_code == 200, granted.text
    holder = granted.json()

    class Actors:
        def __init__(self):
            self.prefix = prefix
            self.owner = owner
            self.admin = admin
            self.holder = holder
            self.key_admin = key_admin
            self.owner_h = bearer(owner_token)
            self.admin_h = bearer(admin_token)
            self.holder_h = bearer(holder_token)
            self.key_admin_h = bearer(key_admin_token)
            self.owner_token = owner_token
            self.holder_token = holder_token
            self.names = names
            self.smokes = smokes

        async def create_smoke(self, **fields):
            body = {
                "name": smoke_name(),
                "type": "agent",
                "read_namespaces": [settings.primary_namespace],
                "write_namespaces": [settings.primary_namespace],
                **fields,
            }
            response = await client.post(
                "/admin/principals/smoke", headers=self.holder_h, json=body,
            )
            if response.status_code == 201:
                self.smokes.append(body["name"])
            return response

    actors = Actors()
    try:
        yield actors
    finally:
        targets = list(dict.fromkeys(names + smokes + actors.smokes))
        async with db_pool.acquire() as conn, conn.transaction():
            rows = await conn.fetch(
                "SELECT id, name FROM principals WHERE name = ANY($1::text[])",
                targets,
            )
            projects = [f"release-smoke-{row['id'].hex}" for row in rows]
            seats = [project + "-smoke-2" for project in projects]
            related = list(dict.fromkeys(targets + projects + seats))
            await conn.execute(
                "DELETE FROM audit_log WHERE principal_id IN "
                "(SELECT id FROM principals WHERE name = ANY($1::text[])) "
                "OR target_principal_id IN "
                "(SELECT id FROM principals WHERE name = ANY($1::text[]))",
                targets,
            )
            await conn.execute(
                "DELETE FROM memories WHERE project = ANY($1::text[]) "
                "OR user_id = ANY($1::text[]) OR key = ANY($2::text[])",
                related, [f"seat/{seat}" for seat in seats] + [f"project/{p}" for p in projects],
            )
            await conn.execute("DELETE FROM principals WHERE name = ANY($1::text[])", targets)


async def test_owner_only_smoke_grant_and_key_promotion_race(
    client, db_pool, harness, monkeypatch,
):
    target, _ = await ps.create_principal(
        name=f"{harness.prefix}-grant-target", type="agent",
        read_namespaces=[settings.primary_namespace],
        write_namespaces=[settings.primary_namespace],
    )
    harness.names.append(target["name"])
    path = f"/admin/principals/{target['name']}"

    before = await fingerprint(db_pool)
    denied = await client.patch(
        path, headers=harness.admin_h, json={"provision_smoke": True},
    )
    assert denied.status_code == 403
    assert denied.json()["detail"] == OWNER_REQUIRED
    assert durable(await fingerprint(db_pool)) == durable(before)

    monkeypatch.setattr(settings, "owner_principal_name", "")
    closed = await client.patch(
        path, headers=harness.owner_h, json={"provision_smoke": True},
    )
    assert closed.status_code == 403
    assert durable(await fingerprint(db_pool)) == durable(before)
    monkeypatch.setattr(settings, "owner_principal_name", harness.owner["name"])

    null = await client.patch(path, headers=harness.owner_h, json={"provision_smoke": None})
    assert null.status_code == 422
    coerced = await client.patch(path, headers=harness.owner_h, json={"provision_smoke": 1})
    assert coerced.status_code == 422
    created = await client.post("/admin/principals", headers=harness.owner_h, json={
        "name": f"{harness.prefix}-create-flag",
        "type": "agent",
        "provision_smoke": True,
    })
    assert created.status_code == 422
    assert await ps.get_principal(f"{harness.prefix}-create-flag") is None
    assert durable(await fingerprint(db_pool)) == durable(before)

    issued = await client.post(
        f"{path}/keys", headers=harness.key_admin_h, json={"name": "laptop"},
    )
    assert issued.status_code == 200, issued.text
    conflict = await client.patch(
        path, headers=harness.owner_h, json={"provision_smoke": True},
    )
    assert conflict.status_code == 409, conflict.text
    assert (await ps.get_principal(target["name"]))["provision_smoke"] is False

    revoked = await client.delete(f"{path}/keys/laptop", headers=harness.admin_h)
    assert revoked.status_code == 200

    generate = ps.generate_token
    entered, proceed = asyncio.Event(), asyncio.Event()

    async def held_generation():
        entered.set()
        await proceed.wait()
        return await generate()

    monkeypatch.setattr(ps, "generate_token", held_generation)
    issue = asyncio.create_task(
        client.post(f"{path}/keys", headers=harness.key_admin_h, json={"name": "race"}),
    )
    try:
        await asyncio.wait_for(entered.wait(), timeout=5)
        grant = asyncio.create_task(
            client.patch(path, headers=harness.owner_h, json={"provision_smoke": True}),
        )
        await asyncio.sleep(0.05)
        assert not grant.done()
    finally:
        proceed.set()
    issue_result, grant_result = await asyncio.gather(issue, grant)
    assert issue_result.status_code == 200, issue_result.text
    assert grant_result.status_code == 409, grant_result.text
    assert (await ps.get_principal(target["name"]))["provision_smoke"] is False

    await client.delete(f"{path}/keys/race", headers=harness.admin_h)
    granted = await client.patch(
        path, headers=harness.owner_h, json={"provision_smoke": True},
    )
    assert granted.status_code == 200, granted.text
    assert granted.json()["provision_smoke"] is True
    who = await client.get("/whoami", headers=harness.holder_h)
    assert who.status_code == 200
    assert who.json()["provision_smoke"] is True

    delegated = await client.post(
        f"{path}/keys", headers=harness.key_admin_h, json={"name": "after"},
    )
    assert delegated.status_code == 403
    listed = await client.get(f"{path}/keys", headers=harness.admin_h)
    assert listed.status_code == 200

    async with db_pool.acquire() as conn:
        audits = await conn.fetch(
            "SELECT action, detail::text FROM audit_log "
            "WHERE action = 'principal.provision_smoke' AND target_principal_id = $1",
            granted.json()["id"],
        )
    assert audits
    detail = json.loads(audits[-1]["detail"])
    assert detail["old"] is False and detail["new"] is True
    assert harness.owner_token not in detail["by"]
    assert issued.json()["raw_token"] not in str(audits)


async def test_smoke_machine_only_rechecks_revocation(client, db_pool, harness, monkeypatch):
    async with db_pool.acquire() as conn:
        used_before = await conn.fetchval(
            "SELECT last_used_at FROM principal_keys k "
            "JOIN principals p ON p.id = k.principal_id "
            "WHERE p.name = $1 AND k.name = 'default' AND k.active",
            harness.holder["name"],
        )

    created = await harness.create_smoke()
    assert created.status_code == 201, created.text
    assert created.headers.get("cache-control") == "no-store"

    async with db_pool.acquire() as conn:
        used_after = await conn.fetchval(
            "SELECT last_used_at FROM principal_keys k "
            "JOIN principals p ON p.id = k.principal_id "
            "WHERE p.name = $1 AND k.name = 'default' AND k.active",
            harness.holder["name"],
        )
    assert used_after == used_before

    original = ps._lock_smoke_holder
    entered, proceed = asyncio.Event(), asyncio.Event()

    async def held_lock(conn, actor, credential):
        row = await original(conn, actor, credential)
        entered.set()
        await proceed.wait()
        return row

    monkeypatch.setattr(ps, "_lock_smoke_holder", held_lock)
    pending = asyncio.create_task(harness.create_smoke())
    await asyncio.wait_for(entered.wait(), timeout=5)
    revoke = asyncio.create_task(client.patch(
        f"/admin/principals/{harness.holder['name']}",
        headers=harness.owner_h, json={"provision_smoke": False},
    ))
    await asyncio.sleep(0.05)
    assert not revoke.done()
    proceed.set()
    created_held, revoked = await asyncio.gather(pending, revoke)
    assert created_held.status_code == 201, created_held.text
    assert revoked.status_code == 200, revoked.text
    assert revoked.json()["provision_smoke"] is False

    monkeypatch.setattr(ps, "_lock_smoke_holder", original)
    refused = await harness.create_smoke()
    assert refused.status_code == 403
    restore = await client.patch(
        f"/admin/principals/{harness.holder['name']}",
        headers=harness.owner_h, json={"provision_smoke": True},
    )
    assert restore.status_code == 200

    named = await client.post(
        f"/admin/principals/{harness.holder['name']}/keys",
        headers=harness.admin_h, json={"name": "smokeop"},
    )
    assert named.status_code == 200, named.text
    named_token = named.json()["raw_token"]
    named_ok = await client.post(
        "/admin/principals/smoke",
        headers=bearer(named_token),
        json={"name": smoke_name(), "type": "agent"},
    )
    assert named_ok.status_code == 201, named_ok.text
    harness.smokes.append(named_ok.json()["principal"]["name"])
    await client.delete(
        f"/admin/principals/{harness.holder['name']}/keys/smokeop",
        headers=harness.admin_h,
    )
    missing_key = await client.post(
        "/admin/principals/smoke",
        headers=bearer(named_token),
        json={"name": smoke_name(), "type": "agent"},
    )
    assert missing_key.status_code == 401

    monkeypatch.setattr(settings, "session_keys", "on")
    monkeypatch.setattr(settings, "session_keys_scope", "")
    nonce = uuid4().hex
    claimed = await client.post("/session/claim", headers=harness.holder_h, json={
        "project": f"{harness.prefix}-sess",
        "session_key": f"{harness.prefix}-sess",
        "session_nonce": nonce,
        "provider": "test",
    })
    assert claimed.status_code == 200, claimed.text
    child = claimed.json()["raw_token"]
    assert child
    session_refused = await client.post(
        "/admin/principals/smoke",
        headers=bearer(child),
        json={"name": smoke_name(), "type": "agent"},
    )
    assert session_refused.status_code == 403

    monkeypatch.setattr(settings, "require_auth", False)
    open_refused = await client.post(
        "/admin/principals/smoke",
        headers=harness.holder_h,
        json={"name": smoke_name(), "type": "agent"},
    )
    assert open_refused.status_code == 403
    monkeypatch.setattr(settings, "require_auth", True)


async def test_smoke_refusal_matrix_no_mutation(client, db_pool, harness, monkeypatch):
    valid = {
        "name": smoke_name(),
        "type": "agent",
        "read_namespaces": [settings.primary_namespace],
        "write_namespaces": [settings.primary_namespace],
    }
    path = "/admin/principals/smoke"

    async def refused(method, url, *, status, headers=None, **kwargs):
        before = await fingerprint(db_pool)
        response = await client.request(method, url, headers=headers, **kwargs)
        assert response.status_code == status, (url, response.status_code, response.text)
        assert await fingerprint(db_pool) == before
        return response

    await refused("POST", path, status=401, json=valid)
    await refused("POST", path, status=401, headers=bearer("engram_not-a-token"), json=valid)
    await refused("POST", path, status=403, headers=harness.admin_h, json=valid)

    monkeypatch.setattr(settings, "require_auth", False)
    await refused("POST", path, status=403, headers=harness.holder_h, json=valid)
    monkeypatch.setattr(settings, "require_auth", True)

    protected = smoke_name()
    monkeypatch.setattr(settings, "owner_principal_name", protected)
    await refused(
        "POST", path, status=403, headers=harness.holder_h,
        json={**valid, "name": protected},
    )
    await refused(
        "DELETE", f"{path}/{protected}", status=403, headers=harness.holder_h,
    )
    monkeypatch.setattr(settings, "owner_principal_name", harness.owner["name"])

    await refused("POST", f"{path}?x=1", status=422, headers=harness.holder_h, json=valid)
    json_headers = {**harness.holder_h, "Content-Type": "application/json"}
    await refused(
        "POST", path, status=422, headers=json_headers,
        content=b"{not-json",
    )
    dup = '{"name": "%s", %s' % (valid["name"], json.dumps(valid)[1:])
    await refused(
        "POST", path, status=422, headers=json_headers, content=dup.encode(),
    )
    extras = [
        {"provision_smoke": True},
        {"password": "x"},
        {"token": "engram_x"},
        {"keys": []},
        {"aliases": ["a"]},
        {"person": "p"},
        {"active": True},
        {"metadata": {}},
        {"creator": harness.holder["id"]},
        {"ttl_seconds": 60},
        {"expires_at": "2099-01-01T00:00:00Z"},
        {"smoke_created_by": harness.holder["id"]},
        {"smoke_expires_at": "2099-01-01T00:00:00Z"},
        {"is_admin": True},
        {"is_key_admin": True},
        {"assign_roles": True},
        {"type": "human"},
        {"name": "not-a-smoke-name"},
        {"name": "release-smoke-" + "A" * 32},
        {"name": "release-smoke-" + "g" * 32},
        {"read_namespaces": ["*"]},
        {"read_namespaces": [settings.primary_namespace, settings.primary_namespace]},
        {"read_namespaces": [settings.primary_namespace, "other"]},
        {"write_namespaces": ["other"]},
        {"is_admin": 0},
        {"name": None},
        {"type": None},
    ]
    for extra in extras:
        before = await fingerprint(db_pool)
        response = await client.post(path, headers=harness.holder_h, json={**valid, **extra})
        assert response.status_code == 422, (extra, response.status_code, response.text)
        assert await fingerprint(db_pool) == before

    original_primary = settings.primary_namespace
    omitted = {"name": smoke_name(), "type": "agent"}
    monkeypatch.setattr(settings, "primary_namespace", "")
    await refused("POST", path, status=422, headers=harness.holder_h, json=valid)
    await refused("POST", path, status=422, headers=harness.holder_h, json=omitted)
    monkeypatch.setattr(settings, "primary_namespace", "*")
    await refused("POST", path, status=422, headers=harness.holder_h, json=valid)
    await refused("POST", path, status=422, headers=harness.holder_h, json=omitted)
    monkeypatch.setattr(settings, "primary_namespace", original_primary)

    lookalike = smoke_name()
    await ps.create_principal(name=lookalike, type="agent")
    harness.smokes.append(lookalike)
    await refused(
        "POST", path, status=409, headers=harness.holder_h,
        json={**valid, "name": lookalike},
    )
    await client.delete(f"/admin/principals/{lookalike}", headers=harness.admin_h)
    await refused(
        "POST", path, status=409, headers=harness.holder_h,
        json={**valid, "name": lookalike},
    )

    alias_name = smoke_name()
    await ps.add_alias(harness.admin["name"], alias_name, "test")
    await refused(
        "POST", path, status=409, headers=harness.holder_h,
        json={**valid, "name": alias_name},
    )
    project_alias_name = smoke_name()
    async with db_pool.acquire() as conn:
        await conn.execute(
            "INSERT INTO project_aliases (old_name, new_name) VALUES ($1, $2)",
            project_alias_name, f"{harness.prefix}-renamed",
        )
    await refused(
        "POST", path, status=409, headers=harness.holder_h,
        json={**valid, "name": project_alias_name},
    )
    async with db_pool.acquire() as conn:
        await conn.execute(
            "DELETE FROM project_aliases WHERE old_name = $1", project_alias_name,
        )

    await refused(
        "DELETE", f"{path}/{smoke_name()}", status=404, headers=harness.holder_h,
    )
    await refused(
        "DELETE", f"{path}/{lookalike}", status=404, headers=harness.holder_h,
    )
    await refused(
        "DELETE", f"{path}/not-a-smoke", status=422, headers=harness.holder_h,
    )
    await refused(
        "DELETE", f"{path}/{valid['name']}", status=422, headers=harness.holder_h,
        content=b"{}",
    )
    await refused(
        "DELETE", f"{path}/{valid['name']}", status=422, headers=harness.holder_h,
        content=b"   ",
    )
    await refused(
        "DELETE", f"{path}/{valid['name']}?x=1", status=422, headers=harness.holder_h,
    )

    marked = await harness.create_smoke()
    assert marked.status_code == 201
    name = marked.json()["principal"]["name"]
    human, _ = await ps.create_principal(
        name=f"{harness.prefix}-human", type="human", password="secret",
    )
    harness.names.append(human["name"])
    freeze_before = await fingerprint(db_pool)
    for method, url, body in (
        ("PATCH", f"/admin/principals/{name}", {"read_namespaces": ["fleet"]}),
        ("PATCH", f"/admin/principals/{name}", {"active": True}),
        ("PUT", f"/admin/principals/{name}/person", {"person": human["name"]}),
        ("POST", f"/admin/principals/{name}/keys", {"name": "extra"}),
        ("POST", f"/admin/principals/{name}/token", None),
        ("POST", f"/admin/principals/{name}/aliases",
         {"alias": f"{harness.prefix}-a", "source": "test"}),
    ):
        frozen = await client.request(
            method, url, headers=harness.admin_h, json=body,
        )
        assert frozen.status_code == 403, (url, frozen.text)
    shadowed = await client.post(
        f"/admin/principals/{harness.admin['name']}/aliases",
        headers=harness.admin_h, json={"alias": name, "source": "test"},
    )
    assert shadowed.status_code == 403
    assert durable(await fingerprint(db_pool)) == durable(freeze_before)


async def test_smoke_create_fixed_expiry_and_atomic_audit(client, db_pool, harness, monkeypatch):
    response = await harness.create_smoke()
    assert response.status_code == 201, response.text
    assert response.headers.get("cache-control") == "no-store"
    body = response.json()
    principal = body["principal"]
    raw = body["raw_token"]
    assert raw and raw.startswith("engram_")
    assert principal["type"] == "agent"
    assert principal["is_admin"] is False
    assert principal["is_key_admin"] is False
    assert principal["assign_roles"] is False
    assert principal["provision_smoke"] is False
    assert principal["smoke_created_by"] == harness.holder["id"]
    created_at = principal["created_at"]
    expires_at = principal["smoke_expires_at"]
    async with db_pool.acquire() as conn:
        row = await conn.fetchrow(
            "SELECT created_at, smoke_expires_at, smoke_created_by, provision_smoke "
            "FROM principals WHERE name = $1",
            principal["name"],
        )
        delta = await conn.fetchval(
            "SELECT smoke_expires_at - created_at FROM principals WHERE name = $1",
            principal["name"],
        )
        audits = await conn.fetch(
            "SELECT action, detail::text, principal_id FROM audit_log "
            "WHERE action = 'principal.smoke_create' AND target_principal_id = $1",
            principal["id"],
        )
    assert row["provision_smoke"] is False
    assert str(row["smoke_created_by"]) == harness.holder["id"]
    assert row["smoke_expires_at"] - row["created_at"] == timedelta(hours=2)
    assert delta == timedelta(hours=2)
    assert expires_at
    assert created_at
    assert len(audits) == 1
    detail = json.loads(audits[0]["detail"])
    assert detail["target"] == principal["name"]
    assert detail["target_id"] == principal["id"]
    assert detail["creator"] == harness.holder["id"]
    assert detail["reason"] == "provision"
    assert detail["by"] == harness.holder["name"]
    assert raw not in audits[0]["detail"]
    assert harness.holder_token not in audits[0]["detail"]

    boom_name = smoke_name()

    async def boom(*_a, **_k):
        raise RuntimeError("audit fail")

    monkeypatch.setattr(ps, "write_audit", boom)
    with pytest.raises(RuntimeError, match="audit fail"):
        await client.post(
            "/admin/principals/smoke",
            headers=harness.holder_h,
            json={"name": boom_name, "type": "agent"},
        )
    assert await ps.get_principal(boom_name) is None
    async with db_pool.acquire() as conn:
        leftover = await conn.fetchval(
            "SELECT count(*) FROM audit_log WHERE detail::jsonb->>'target' = $1",
            boom_name,
        )
    assert leftover == 0


async def test_smoke_retire_ignores_lookalikes_and_aliases(client, db_pool, harness):
    lookalike = smoke_name()
    await ps.create_principal(name=lookalike, type="agent")
    harness.smokes.append(lookalike)
    missing = await client.delete(
        f"/admin/principals/smoke/{lookalike}", headers=harness.holder_h,
    )
    assert missing.status_code == 404
    assert (await ps.get_principal(lookalike))["active"] is True
    assert (await ps.get_principal(lookalike))["smoke_created_by"] is None

    alias = smoke_name()
    await ps.add_alias(harness.admin["name"], alias, "test")
    aliased = await client.delete(
        f"/admin/principals/smoke/{alias}", headers=harness.holder_h,
    )
    assert aliased.status_code == 404
    assert (await ps.get_principal(harness.admin["name"]))["active"] is True

    created = await harness.create_smoke()
    name = created.json()["principal"]["name"]
    token = created.json()["raw_token"]
    other_holder, other_token = await ps.create_principal(
        name=f"{harness.prefix}-holder-2", type="agent",
        read_namespaces=[settings.primary_namespace],
        write_namespaces=[settings.primary_namespace],
    )
    harness.names.append(other_holder["name"])
    granted = await client.patch(
        f"/admin/principals/{other_holder['name']}",
        headers=harness.owner_h, json={"provision_smoke": True},
    )
    assert granted.status_code == 200

    async with db_pool.acquire() as conn:
        await conn.execute(
            "UPDATE principals SET smoke_expires_at = clock_timestamp() WHERE name = $1",
            name,
        )
    retired = await client.delete(
        f"/admin/principals/smoke/{name}", headers=bearer(other_token),
    )
    assert retired.status_code == 200, retired.text
    assert retired.json()["active"] is False
    assert (await client.get("/whoami", headers=bearer(token))).status_code == 401
    again = await client.delete(
        f"/admin/principals/smoke/{name}", headers=harness.holder_h,
    )
    assert again.status_code == 404

    partial = smoke_name()
    await ps.create_principal(name=partial, type="agent")
    harness.smokes.append(partial)
    async with db_pool.acquire() as conn:
        await conn.execute(
            "UPDATE principals SET smoke_created_by = $1 WHERE name = $2",
            harness.holder["id"], partial,
        )
    frozen = await client.delete(
        f"/admin/principals/smoke/{partial}", headers=harness.holder_h,
    )
    assert frozen.status_code == 404
    assert (await ps.get_principal(partial))["active"] is True


async def test_smoke_expiry_cached_legacy_child_wait_without_sweep(
    client, db_pool, harness, monkeypatch,
):
    from server.routers import memory as memory_router

    created = await harness.create_smoke()
    assert created.status_code == 201, created.text
    name = created.json()["principal"]["name"]
    token = created.json()["raw_token"]
    headers = bearer(token)
    who = await client.get("/whoami", headers=headers)
    assert who.status_code == 200
    assert who.json()["provision_smoke"] is False
    assert "smoke_expires_at" not in who.json()
    assert "smoke_created_by" not in who.json()

    async with db_pool.acquire() as conn:
        await conn.execute(
            "UPDATE principals SET smoke_expires_at = clock_timestamp() WHERE name = $1",
            name,
        )
        active = await conn.fetchval(
            "SELECT active FROM principals WHERE name = $1", name,
        )
    assert active is True
    cached = await client.get("/whoami", headers=headers)
    assert cached.status_code == 401

    second = await harness.create_smoke()
    assert second.status_code == 201
    second_name = second.json()["principal"]["name"]
    second_token = second.json()["raw_token"]
    async with db_pool.acquire() as conn:
        await conn.execute(
            "UPDATE principal_keys SET token_lookup = NULL "
            "WHERE principal_id = (SELECT id FROM principals WHERE name = $1)",
            second_name,
        )
    ps.reset_verified_cache()
    legacy_ok = await client.get("/whoami", headers=bearer(second_token))
    assert legacy_ok.status_code == 200
    async with db_pool.acquire() as conn:
        await conn.execute(
            "UPDATE principals SET smoke_expires_at = clock_timestamp() WHERE name = $1",
            second_name,
        )
        still_active = await conn.fetchval(
            "SELECT active FROM principals WHERE name = $1", second_name,
        )
    assert still_active is True
    legacy_dead = await client.get("/whoami", headers=bearer(second_token))
    assert legacy_dead.status_code == 401

    monkeypatch.setattr(settings, "session_keys", "on")
    monkeypatch.setattr(settings, "session_keys_scope", "")
    child_src = await harness.create_smoke()
    child_principal = child_src.json()["principal"]
    child_machine = child_src.json()["raw_token"]
    binding = ps.smoke_binding(child_principal)
    claimed = await client.post("/session/claim", headers=bearer(child_machine), json={
        "project": binding["project"],
        "session_key": binding["session_key"],
        "preferred_seat": binding["seat"],
        "session_nonce": uuid4().hex,
        "provider": "smoke",
    })
    assert claimed.status_code == 200, claimed.text
    child_token = claimed.json()["raw_token"]
    assert child_token
    child_ok = await client.get("/whoami", headers=bearer(child_token))
    assert child_ok.status_code == 200
    assert child_ok.json()["key_kind"] == "session"

    async def expire_after_page():
        async with db_pool.acquire() as conn:
            await conn.execute(
                "UPDATE principals SET smoke_expires_at = clock_timestamp() WHERE name = $1",
                child_principal["name"],
            )

    monkeypatch.setattr(memory_router, "after_wait_page", expire_after_page)
    waited = await client.post(
        "/memory/inbox/wait",
        headers=bearer(child_token),
        json={
            "listen_set": [binding["seat"]],
            "reader_identity": binding["seat"],
            "timeout_seconds": 0,
        },
    )
    assert waited.status_code == 401, waited.text
    async with db_pool.acquire() as conn:
        unswept = await conn.fetchrow(
            "SELECT active, smoke_expires_at FROM principals WHERE name = $1",
            child_principal["name"],
        )
    assert unswept["active"] is True
    assert unswept["smoke_expires_at"] is not None
    assert (await client.get("/whoami", headers=bearer(child_machine))).status_code == 401
    assert (await client.get("/whoami", headers=bearer(child_token))).status_code == 401


async def test_smoke_sweep_races_delete_once(client, db_pool, harness):
    created = await harness.create_smoke()
    name = created.json()["principal"]["name"]
    principal_id = created.json()["principal"]["id"]
    async with db_pool.acquire() as conn:
        await conn.execute(
            "UPDATE principals SET smoke_expires_at = clock_timestamp() WHERE name = $1",
            name,
        )
    sweep = asyncio.create_task(ps.sweep_expired_smoke_principals())
    delete = asyncio.create_task(
        client.delete(f"/admin/principals/smoke/{name}", headers=harness.holder_h),
    )
    swept, deleted = await asyncio.gather(sweep, delete)
    assert deleted.status_code in (200, 404), deleted.text
    if deleted.status_code == 200:
        assert swept == 0
    else:
        assert swept == 1
    assert (await ps.get_principal(name))["active"] is False
    async with db_pool.acquire() as conn:
        audits = await conn.fetch(
            "SELECT action, detail::text FROM audit_log "
            "WHERE action = 'principal.smoke_retire' AND target_principal_id = $1",
            principal_id,
        )
        keys = await conn.fetch(
            "SELECT active FROM principal_keys WHERE principal_id = $1",
            principal_id,
        )
    assert len(audits) == 1
    detail = json.loads(audits[0]["detail"])
    assert detail["target"] == name
    assert detail["reason"] in ("expired", "holder")
    assert all(not row["active"] for row in keys)
    assert harness.holder_token not in audits[0]["detail"]
    assert created.json()["raw_token"] not in audits[0]["detail"]


def _cli_env(db_test_target, name):
    return {
        **os.environ,
        "ENGRAM_DB_HOST": str(db_test_target["host"]),
        "ENGRAM_DB_PORT": str(db_test_target["port"]),
        "ENGRAM_DB_USER": str(db_test_target["user"]),
        "ENGRAM_DB_NAME": name,
        "ENGRAM_DB_PASSWORD": str(db_test_target.get("password") or ""),
    }


def _run_db_cli(args, db_test_target, name):
    return subprocess.run(
        [sys.executable, "-m", "server.db", *args],
        cwd=str(ROOT), env=_cli_env(db_test_target, name),
        capture_output=True, text=True, timeout=30,
    )


async def test_smoke_preflight_migrate_idempotent_and_standby(
    db_test_target, monkeypatch,
):
    adds = [
        stmt for stmt in split_sql_statements(SCHEMA_SQL)
        if "ADD COLUMN IF NOT EXISTS provision_smoke" in stmt
        or "ADD COLUMN IF NOT EXISTS smoke_created_by" in stmt
        or "ADD COLUMN IF NOT EXISTS smoke_expires_at" in stmt
    ]
    assert len(adds) == 3
    assert all(stmt.strip().startswith("ALTER TABLE principals ADD COLUMN IF NOT EXISTS") for stmt in adds)
    inventory = list(iter_startup_statements())
    for stmt in adds:
        assert stmt in inventory
    principals = SCHEMA_COLUMNS["principals"]
    assert "provision_smoke:boolean" in principals
    assert "smoke_created_by:uuid" in principals
    assert "smoke_expires_at:timestamptz" in principals

    async with scratch_database(db_test_target, prefix="engram_test_sp1") as (name, conn):
        saved = db_mod.pool
        db_mod.pool = None
        try:
            for field in ("host", "port", "user", "password"):
                monkeypatch.setattr(settings, f"db_{field}", db_test_target[field])
            monkeypatch.setattr(settings, "db_name", name)
            await db_mod.init_pool()
            await db_mod.close_pool()
            db_mod.pool = saved
            for col in ("provision_smoke", "smoke_created_by", "smoke_expires_at"):
                await conn.execute(f"ALTER TABLE principals DROP COLUMN IF EXISTS {col} CASCADE")
            pre = _run_db_cli(["--preflight"], db_test_target, name)
            assert pre.returncode == 1, pre.stdout + pre.stderr
            assert "needed" in pre.stdout
            dry = _run_db_cli(["--migrate", "--dry-run"], db_test_target, name)
            assert dry.returncode == 1, dry.stdout + dry.stderr
            assert "dry-run" in dry.stdout
            applied = _run_db_cli(["--migrate"], db_test_target, name)
            assert applied.returncode == 0, applied.stdout + applied.stderr
            again = _run_db_cli(["--preflight"], db_test_target, name)
            assert again.returncode == 0, again.stdout + again.stderr
            assert "all startup DDL current" in again.stdout
            repeat = _run_db_cli(["--migrate"], db_test_target, name)
            assert repeat.returncode == 0, repeat.stdout + repeat.stderr

            await conn.execute(
                "ALTER TABLE principals ALTER COLUMN provision_smoke DROP DEFAULT"
            )
            classified = await classify_startup_statements(conn)
            provision = [
                status for stmt, status in classified if "provision_smoke" in stmt
            ]
            assert provision == ["needed"]
        finally:
            if db_mod.pool is not None and db_mod.pool is not saved:
                await db_mod.close_pool()
            db_mod.pool = saved


async def test_smoke_claim_exact_no_alias_or_role(client, db_pool, harness, monkeypatch):
    monkeypatch.setattr(settings, "session_keys", "on")
    monkeypatch.setattr(settings, "session_keys_scope", "")
    created = await harness.create_smoke()
    principal = created.json()["principal"]
    token = created.json()["raw_token"]
    headers = bearer(token)
    binding = ps.smoke_binding(principal)
    nonce = uuid4().hex
    exact = {
        "project": binding["project"],
        "session_key": binding["session_key"],
        "preferred_seat": binding["seat"],
        "session_nonce": nonce,
        "provider": "smoke",
    }

    def refused(response, code=None, status=403):
        assert response.status_code == status, response.text
        if code:
            assert response.json()["detail"]["code"] == code

    mint = await client.post("/session/credentials", headers=headers, json={
        "project": binding["project"], "session_key": binding["session_key"],
        "session_nonce": nonce,
    })
    refused(mint, "smoke_session_restricted")

    for payload in (
        {**exact, "provider": "codex"},
        {**exact, "project": f"{harness.prefix}-other", "session_key": f"{harness.prefix}-other",
         "preferred_seat": f"{harness.prefix}-other-smoke-2"},
        {**exact, "preferred_seat": f"{binding['project']}-smoke-3"},
        {**exact, "runtime_seat": True},
        {**exact, "assigned_by": harness.holder["name"]},
        {**exact, "assigned_role": "worker", "holder_key_name": "child-1"},
    ):
        refused(await client.post("/session/claim", headers=headers, json=payload),
                "smoke_session_restricted")

    claimed = await client.post("/session/claim", headers=headers, json=exact)
    assert claimed.status_code == 200, claimed.text
    assert claimed.json()["seat"] == binding["seat"]
    child = claimed.json()["raw_token"]
    assert child

    occupied = await client.post("/session/claim", headers=headers, json={
        **exact, "session_nonce": uuid4().hex,
    })
    refused(occupied, "smoke_seat_collision", 409)

    watch = await client.post("/session/watch/claim", headers=headers, json={
        "seat": f"{harness.prefix}-foreign",
        "nonce": uuid4().hex,
        "listen_set": [f"{harness.prefix}-foreign"],
    })
    refused(watch, "smoke_session_restricted")

    assigner, assigner_token = await ps.create_principal(
        name=f"{harness.prefix}-assigner", type="agent",
        read_namespaces=[settings.primary_namespace],
        write_namespaces=[settings.primary_namespace],
    )
    harness.names.append(assigner["name"])
    await ps.update_principal(assigner["name"], assign_roles=True, actor=harness.owner)
    async with db_pool.acquire() as conn:
        child_name = await conn.fetchval(
            "SELECT name FROM principal_keys WHERE principal_id = $1 "
            "AND kind = 'session' AND active",
            principal["id"],
        )
    role = await client.post("/session/claim", headers=bearer(assigner_token), json={
        "project": binding["project"],
        "session_key": binding["session_key"],
        "preferred_seat": binding["seat"],
        "session_nonce": uuid4().hex,
        "provider": "smoke",
        "assigned_role": "worker",
        "holder_key_name": child_name,
    })
    assert role.status_code == 403, role.text
    assert role.json()["detail"]["code"] == "smoke_session_restricted"

    monkeypatch.setattr(settings, "inbox_authz_mode", "off")
    still = await client.post("/session/credentials", headers=headers, json={
        "project": binding["project"], "session_key": binding["session_key"],
        "session_nonce": nonce,
    })
    refused(still, "smoke_session_restricted")


@pytest.mark.parametrize("keys", ["off", "on"])
async def test_release_smoke_provision_pair_claim_wake_cleanup_keys_on_off(
    db_pool, harness, monkeypatch, capsys, tmp_path, keys,
):
    from server.main import app

    monkeypatch.setattr(settings, "session_keys", keys)
    monkeypatch.setattr(settings, "session_keys_scope", "")
    monkeypatch.setattr(settings, "inbox_authz_mode", "enforce")
    monkeypatch.setattr(settings, "require_auth", True)

    writer_resp = await harness.create_smoke()
    sender_resp = await harness.create_smoke()
    assert writer_resp.status_code == 201 and sender_resp.status_code == 201
    tokens = [writer_resp.json()["raw_token"], sender_resp.json()["raw_token"]]
    writer_id = writer_resp.json()["principal"]["id"]
    expected_project = f"release-smoke-{writer_id.replace('-', '')}"
    expected_seat = f"{expected_project}-smoke-2"

    token_file = tmp_path / "credentials"
    token_file.touch(mode=0o600)
    token_file.write_text(json.dumps({"writer_token": tokens[0], "sender_token": tokens[1]}))

    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        monkeypatch.setattr("sys.argv", [
            "release_smoke.py", f"http://127.0.0.1:{listener.getsockname()[1]}",
            "--credentials", str(token_file), "--namespace", settings.primary_namespace,
        ])
        async with serve(app, listener, monkeypatch):
            code = await asyncio.to_thread(release_smoke.main)

    captured = capsys.readouterr()
    assert all(token not in captured.out + captured.err for token in tokens)
    rows = list(map(json.loads, captured.out.splitlines()))
    failed = [row for row in rows if row.get("status") == "FAIL"]
    assert code == 0, json.dumps(failed or rows)
    assert [row["path"] for row in rows[:-1]] == ["P3", "P4", "P1", "cleanup"]
    assert rows[-1] == {"exit_code": 0}
    for row in rows[:-1]:
        assert row["status"] == "PASS"
    cleanup = next(row for row in rows if row.get("path") == "cleanup")
    assert rows[1]["seat"] == expected_seat
    assert cleanup["run_id"] == expected_project
    assert cleanup["seat_released"] == expected_seat
    assert await db_pool.fetchval(
        "SELECT count(*) FROM memories WHERE key=$1 OR key=$2 OR key=$3",
        expected_project, f"project/{expected_project}", f"seat/{expected_seat}",
    ) == 0


INBOX_MODES = ("off", "report", "enforce")
KEY_MODES = ("off", "on")
WHOAMI_PUBLIC = set(WHOAMI_FIELDS) | {"inbox_address", "listen_set", "display_name"}


def _smoke_from(created):
    body = created.json()
    principal = body["principal"]
    return principal, body["raw_token"], ps.smoke_binding(principal), bearer(body["raw_token"])


def _restricted(response, status=403, code="smoke_session_restricted"):
    assert response.status_code == status, response.text
    detail = response.json()["detail"]
    if isinstance(detail, dict):
        assert detail["code"] == code
    return response


async def test_smoke_presence_foreign_unchanged_every_inbox_mode(
    client, db_pool, harness, monkeypatch,
):
    identity = harness.admin["name"]
    project = f"{harness.prefix}-presence"
    harness.names.append(project)
    seeded = await client.post("/memory/presence", headers=harness.admin_h, json={
        "identity": identity, "project": project, "state": "running",
        "provider": "test", "session_nonce": uuid4().hex,
    })
    assert seeded.status_code == 200, seeded.text

    async def snapshot():
        async with db_pool.acquire() as conn:
            return await conn.fetchrow(
                "SELECT value, last_used_at, metadata FROM memories "
                "WHERE key = $1 AND scope = 'presence'",
                f"presence/{identity}",
            )

    created = await harness.create_smoke()
    assert created.status_code == 201, created.text
    _, _, _, headers = _smoke_from(created)
    before = await snapshot()
    assert before is not None
    for inbox_mode in INBOX_MODES:
        monkeypatch.setattr(settings, "inbox_authz_mode", inbox_mode)
        for payload in (
            {"identity": identity, "project": project, "state": "done", "provider": "test"},
            {"identity": identity, "project": project, "state": "running",
             "provider": "test", "watcher": True},
            {"identity": identity, "project": project, "state": "done",
             "provider": "test", "farewell": True},
        ):
            _restricted(await client.post("/memory/presence", headers=headers, json=payload))
            assert await snapshot() == before


async def test_smoke_cannot_certify_foreign_death_every_inbox_mode(
    client, db_pool, harness, monkeypatch,
):
    monkeypatch.setattr(settings, "session_keys", "on")
    monkeypatch.setattr(settings, "session_keys_scope", "")
    project = f"{harness.prefix}-death"
    harness.names.append(project)
    nonce = uuid4().hex
    claimed = await client.post("/session/claim", headers=harness.holder_h, json={
        "project": project, "session_key": project, "session_nonce": nonce,
        "provider": "test",
    })
    assert claimed.status_code == 200, claimed.text
    seat = claimed.json()["seat"]
    created = await harness.create_smoke()
    assert created.status_code == 201, created.text
    _, _, _, headers = _smoke_from(created)

    async def deaths():
        async with db_pool.acquire() as conn:
            return await conn.fetch(
                "SELECT key, metadata FROM memories WHERE scope = 'death' AND project = $1 "
                "ORDER BY key",
                project,
            )

    before = await deaths()
    died_at = (datetime.now(timezone.utc) - timedelta(seconds=30)).isoformat()
    for inbox_mode in INBOX_MODES:
        monkeypatch.setattr(settings, "inbox_authz_mode", inbox_mode)
        _restricted(await client.post("/session/death", headers=headers, json={
            "session_key": project, "seat": seat, "lane": f"{project}-test",
            "project": project, "provider": "test", "host": "testhost",
            "died_at": died_at, "cause": "stop",
        }))
        assert await deaths() == before


async def test_smoke_claim_release_require_nonce_and_claimant_every_mode(
    client, db_pool, harness, monkeypatch,
):
    monkeypatch.setattr(settings, "session_keys_scope", "")
    created = await harness.create_smoke()
    assert created.status_code == 201, created.text
    principal, _, binding, headers = _smoke_from(created)

    async def seat_row():
        async with db_pool.acquire() as conn:
            return await conn.fetchrow(
                "SELECT metadata FROM memories WHERE key = $1 AND scope = 'seat'",
                f"seat/{binding['seat']}",
            )

    for inbox_mode in INBOX_MODES:
        for keys in KEY_MODES:
            monkeypatch.setattr(settings, "inbox_authz_mode", inbox_mode)
            monkeypatch.setattr(settings, "session_keys", keys)
            exact = {
                "project": binding["project"],
                "session_key": binding["session_key"],
                "preferred_seat": binding["seat"],
                "provider": "smoke",
            }
            _restricted(
                await client.post("/session/claim", headers=headers, json=exact),
                422, "session_key_nonce_required",
            )
            nonce = uuid4().hex
            claimed = await client.post(
                "/session/claim", headers=headers, json={**exact, "session_nonce": nonce},
            )
            assert claimed.status_code == 200, (inbox_mode, keys, claimed.text)
            assert claimed.json()["seat"] == binding["seat"]
            occupied = await seat_row()
            assert occupied is not None
            meta = occupied["metadata"]
            if isinstance(meta, str):
                meta = json.loads(meta)
            assert meta["session_nonce"] == nonce
            assert meta["claimant_principal"] == principal["name"]

            _restricted(
                await client.post("/session/release", headers=headers, json={
                    "project": binding["project"],
                    "session_key": binding["session_key"],
                    "seat": binding["seat"],
                }),
                422, "session_key_nonce_required",
            )
            assert await seat_row() is not None

            async with db_pool.acquire() as conn:
                await conn.execute(
                    """
                    UPDATE memories SET metadata = jsonb_set(
                        metadata::jsonb, '{claimant_principal}', to_jsonb($2::text)
                    )
                    WHERE key = $1 AND scope = 'seat'
                    """,
                    f"seat/{binding['seat']}", f"{principal['name']}-other",
                )
            silent = await client.post("/session/release", headers=headers, json={
                "project": binding["project"],
                "session_key": binding["session_key"],
                "seat": binding["seat"],
                "session_nonce": nonce,
            })
            if inbox_mode == "enforce":
                _restricted(silent, 403, "seat_claimant_required")
            else:
                assert silent.status_code == 200, silent.text
                assert silent.json()["released"] is None
            assert await seat_row() is not None

            async with db_pool.acquire() as conn:
                await conn.execute(
                    """
                    UPDATE memories SET metadata = jsonb_set(
                        metadata::jsonb, '{claimant_principal}', to_jsonb($2::text)
                    )
                    WHERE key = $1 AND scope = 'seat'
                    """,
                    f"seat/{binding['seat']}", principal["name"],
                )
            released = await client.post("/session/release", headers=headers, json={
                "project": binding["project"],
                "session_key": binding["session_key"],
                "seat": binding["seat"],
                "session_nonce": nonce,
            })
            assert released.status_code == 200, released.text
            assert released.json()["released"] == binding["seat"]
            assert await seat_row() is None

    monkeypatch.setattr(settings, "inbox_authz_mode", "enforce")
    monkeypatch.setattr(settings, "session_keys", "on")
    nonce = uuid4().hex
    claimed = await client.post("/session/claim", headers=headers, json={
        "project": binding["project"],
        "session_key": binding["session_key"],
        "preferred_seat": binding["seat"],
        "provider": "smoke",
        "session_nonce": nonce,
    })
    assert claimed.status_code == 200, claimed.text
    watch = await client.post("/session/watch/claim", headers=headers, json={
        "seat": binding["seat"],
        "nonce": uuid4().hex,
        "listen_set": [binding["seat"]],
        "seat_nonce": nonce,
    })
    assert watch.status_code == 200, watch.text
    assert watch.json()["verdict"] == "granted"
    _restricted(await client.post("/session/watch/beat", headers=headers, json={
        "seat": binding["seat"], "nonce": uuid4().hex,
    }))
    _restricted(await client.post("/session/watch/release", headers=headers, json={
        "seat": binding["seat"], "nonce": uuid4().hex,
    }))


async def test_smoke_role_assignment_refused(client, db_pool, harness):
    created = await harness.create_smoke()
    assert created.status_code == 201, created.text
    name = created.json()["principal"]["name"]
    role = f"{harness.prefix}-role"
    harness.names.append(role)
    async with db_pool.acquire() as conn:
        before = await conn.fetch(
            "SELECT role, holder FROM address_roles ORDER BY role, holder"
        )
    refused = await client.put(
        f"/admin/roles/{role}", headers=harness.owner_h, json={"holder": name},
    )
    assert refused.status_code == 422, refused.text
    async with db_pool.acquire() as conn:
        after = await conn.fetch(
            "SELECT role, holder FROM address_roles ORDER BY role, holder"
        )
    assert after == before


async def test_smoke_expiry_crosses_during_verification_and_mint(
    client, db_pool, harness, monkeypatch,
):
    monkeypatch.setattr(settings, "session_keys", "on")
    monkeypatch.setattr(settings, "session_keys_scope", "")
    original_check = ps._check_password
    original_hash = ps._hash_token

    async def expire_soon(name, secs=0.05):
        async with db_pool.acquire() as conn:
            await conn.execute(
                "UPDATE principals SET smoke_expires_at = clock_timestamp() "
                "+ make_interval(secs => $2) WHERE name = $1",
                name, secs,
            )

    created = await harness.create_smoke()
    assert created.status_code == 201, created.text
    principal, _, _, headers = _smoke_from(created)
    await expire_soon(principal["name"])
    ps.reset_verified_cache()

    async def slow_check(raw, stored):
        await asyncio.sleep(0.1)
        return await original_check(raw, stored)

    monkeypatch.setattr(ps, "_check_password", slow_check)
    assert (await client.get("/whoami", headers=headers)).status_code == 401
    monkeypatch.setattr(ps, "_check_password", original_check)

    unused = await harness.create_smoke()
    assert unused.status_code == 201, unused.text
    unused_principal, unused_token, _, _ = _smoke_from(unused)
    await expire_soon(unused_principal["name"])
    ps.reset_verified_cache()
    monkeypatch.setattr(ps, "_check_password", slow_check)
    assert await ps.get_principal_by_token(unused_token, record_usage=False) is None
    monkeypatch.setattr(ps, "_check_password", original_check)

    mint_src = await harness.create_smoke()
    assert mint_src.status_code == 201, mint_src.text
    mint_principal, _, mint_binding, mint_headers = _smoke_from(mint_src)
    await expire_soon(mint_principal["name"], 0.2)

    async def slow_hash(raw):
        await asyncio.sleep(0.25)
        return await original_hash(raw)

    monkeypatch.setattr(ps, "_hash_token", slow_hash)
    claimed = await client.post("/session/claim", headers=mint_headers, json={
        "project": mint_binding["project"],
        "session_key": mint_binding["session_key"],
        "preferred_seat": mint_binding["seat"],
        "session_nonce": uuid4().hex,
        "provider": "smoke",
    })
    assert claimed.status_code == 401, claimed.text
    async with db_pool.acquire() as conn:
        children = await conn.fetchval(
            "SELECT count(*) FROM principal_keys WHERE principal_id = $1 AND kind = 'session'",
            mint_principal["id"],
        )
    assert children == 0
    monkeypatch.setattr(ps, "_hash_token", original_hash)


async def test_smoke_and_role_concurrent_spelling_one_owner(
    client, db_pool, harness, monkeypatch,
):
    original = ps.lock_address_spelling
    locked = []

    async def tracked(conn, canonical):
        await original(conn, canonical)
        locked.append(canonical)

    monkeypatch.setattr(ps, "lock_address_spelling", tracked)

    async def create(name):
        return await client.post(
            "/admin/principals/smoke", headers=harness.holder_h, json={
                "name": name, "type": "agent",
                "read_namespaces": [settings.primary_namespace],
                "write_namespaces": [settings.primary_namespace],
            },
        )

    async def assign(name):
        return await client.put(
            f"/admin/roles/{name}", headers=harness.owner_h,
            json={"holder": harness.admin["name"]},
        )

    async def owners(name):
        async with db_pool.acquire() as conn:
            principal = await conn.fetchval(
                "SELECT 1 FROM principals WHERE name = $1 AND active", name,
            )
            role = await conn.fetchval(
                "SELECT 1 FROM address_roles WHERE role = $1", name,
            )
        return bool(principal), bool(role)

    first = smoke_name()
    harness.smokes.append(first)
    smoke_first = await create(first)
    role_after = await assign(first)
    assert smoke_first.status_code == 201, smoke_first.text
    assert role_after.status_code == 422, role_after.text
    assert await owners(first) == (True, False)

    second = smoke_name()
    harness.smokes.append(second)
    role_first = await assign(second)
    smoke_after = await create(second)
    assert role_first.status_code == 200, role_first.text
    assert smoke_after.status_code == 409, smoke_after.text
    assert await owners(second) == (False, True)
    assert locked.count(first) >= 2
    assert locked.count(second) >= 2


async def test_smoke_whoami_field_allowlist(client, harness):
    created = await harness.create_smoke()
    assert created.status_code == 201, created.text
    _, token, _, headers = _smoke_from(created)
    who = await client.get("/whoami", headers=headers)
    assert who.status_code == 200, who.text
    body = who.json()
    assert set(body) <= WHOAMI_PUBLIC
    assert "smoke_created_by" not in body
    assert "smoke_expires_at" not in body
    create_principal = created.json()["principal"]
    assert "smoke_created_by" in create_principal
    assert "smoke_expires_at" in create_principal


async def test_smoke_ineligible_retirement_uniform_404(client, db_pool, harness):
    missing = smoke_name()
    lookalike = smoke_name()
    await ps.create_principal(name=lookalike, type="agent")
    harness.smokes.append(lookalike)
    alias = smoke_name()
    await ps.add_alias(harness.admin["name"], alias, "test")
    created_only = smoke_name()
    await ps.create_principal(name=created_only, type="agent")
    harness.smokes.append(created_only)
    expires_only = smoke_name()
    await ps.create_principal(name=expires_only, type="agent")
    harness.smokes.append(expires_only)
    async with db_pool.acquire() as conn:
        await conn.execute(
            "UPDATE principals SET smoke_created_by = $1 WHERE name = $2",
            harness.holder["id"], created_only,
        )
        await conn.execute(
            "UPDATE principals SET smoke_expires_at = clock_timestamp() + interval '1 hour' "
            "WHERE name = $1",
            expires_only,
        )
    live = await harness.create_smoke()
    assert live.status_code == 201, live.text
    live_name = live.json()["principal"]["name"]
    retired = await client.delete(
        f"/admin/principals/smoke/{live_name}", headers=harness.holder_h,
    )
    assert retired.status_code == 200, retired.text
    for name in (missing, lookalike, alias, created_only, expires_only, live_name):
        response = await client.delete(
            f"/admin/principals/smoke/{name}", headers=harness.holder_h,
        )
        assert response.status_code == 404, (name, response.text)
        assert response.json()["detail"] == "Principal not found."
    assert (await ps.get_principal(lookalike))["active"] is True
    assert (await ps.get_principal(created_only))["active"] is True
    assert (await ps.get_principal(expires_only))["active"] is True


async def test_ordinary_promotion_counts_session_keys(
    client, db_pool, harness, monkeypatch,
):
    monkeypatch.setattr(settings, "session_keys", "on")
    monkeypatch.setattr(settings, "session_keys_scope", "")
    target, token = await ps.create_principal(
        name=f"{harness.prefix}-promo", type="agent",
        read_namespaces=[settings.primary_namespace],
        write_namespaces=[settings.primary_namespace],
    )
    harness.names.append(target["name"])
    project = f"{harness.prefix}-promo-p"
    harness.names.append(project)
    claimed = await client.post("/session/claim", headers=bearer(token), json={
        "project": project, "session_key": project,
        "session_nonce": uuid4().hex, "provider": "test",
    })
    assert claimed.status_code == 200, claimed.text
    assert claimed.json().get("raw_token")
    path = f"/admin/principals/{target['name']}"
    for field in ("is_admin", "is_key_admin"):
        denied = await client.patch(path, headers=harness.owner_h, json={field: True})
        assert denied.status_code == 409, (field, denied.text)
        assert (await ps.get_principal(target["name"]))[field] is False
    granted = await client.patch(
        path, headers=harness.owner_h, json={"provision_smoke": True},
    )
    assert granted.status_code == 200, granted.text
    assert granted.json()["provision_smoke"] is True


async def test_ordinary_smoke_named_principal_records_usage(client, db_pool, harness):
    name = "smoke"
    async with db_pool.acquire() as conn:
        await conn.execute("DELETE FROM principals WHERE name = $1", name)
    principal, _ = await ps.create_principal(
        name=name, type="agent",
        read_namespaces=[settings.primary_namespace],
        write_namespaces=[settings.primary_namespace],
    )
    harness.names.append(principal["name"])

    async def used():
        async with db_pool.acquire() as conn:
            return await conn.fetchval(
                "SELECT last_used_at FROM principal_keys k "
                "JOIN principals p ON p.id = k.principal_id "
                "WHERE p.name = $1 AND k.name = 'default' AND k.active",
                harness.admin["name"],
            )

    before = await used()
    listed = await client.get(f"/admin/principals/{name}/keys", headers=harness.admin_h)
    assert listed.status_code == 200, listed.text
    after = await used()
    assert after is not None
    assert before is None or after > before


async def test_smoke_schema_drift_fails_closed(client, db_pool, harness):
    created = await harness.create_smoke()
    assert created.status_code == 201, created.text
    name = created.json()["principal"]["name"]
    token = created.json()["raw_token"]
    assert (await client.get("/whoami", headers=harness.admin_h)).status_code == 200
    assert (await client.get("/whoami", headers=harness.holder_h)).status_code == 200
    async with db_pool.acquire() as conn:
        await conn.execute(
            "ALTER TABLE principals ALTER COLUMN provision_smoke DROP DEFAULT"
        )
        assert await db_mod.smoke_columns_match(conn) is False
    try:
        assert (await client.get("/whoami", headers=harness.admin_h)).status_code == 200
        assert (await client.get("/whoami", headers=harness.holder_h)).status_code == 200
        marked = await client.get("/whoami", headers=bearer(token))
        assert marked.status_code == 401
        create = await harness.create_smoke()
        assert create.status_code == 403, create.text
        retire = await client.delete(
            f"/admin/principals/smoke/{name}", headers=harness.holder_h,
        )
        assert retire.status_code == 403, retire.text
        assert (await ps.get_principal(name))["active"] is True
    finally:
        async with db_pool.acquire() as conn:
            await conn.execute(
                "ALTER TABLE principals ALTER COLUMN provision_smoke SET DEFAULT false"
            )
            assert await db_mod.smoke_columns_match(conn) is True

