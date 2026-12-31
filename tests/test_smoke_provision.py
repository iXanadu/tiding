import asyncio
import inspect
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
                "/admin/smoke-principals", headers=self.holder_h, json=body,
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
            await conn.execute(
                "DELETE FROM address_roles WHERE role = ANY($1::text[]) "
                "OR holder = ANY($1::text[])",
                related,
            )
            await conn.execute(
                "DELETE FROM address_role_history WHERE role = ANY($1::text[]) "
                "OR holder = ANY($1::text[])",
                related,
            )
            await conn.execute(
                "DELETE FROM seat_homes WHERE seat = ANY($1::text[])", related,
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
        "/admin/smoke-principals",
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
        "/admin/smoke-principals",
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
        "/admin/smoke-principals",
        headers=bearer(child),
        json={"name": smoke_name(), "type": "agent"},
    )
    assert session_refused.status_code == 403

    monkeypatch.setattr(settings, "require_auth", False)
    open_refused = await client.post(
        "/admin/smoke-principals",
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
    path = "/admin/smoke-principals"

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
        {"read_namespaces": None},
        {"write_namespaces": None},
        {"read_namespaces": [None]},
        {"write_namespaces": [None]},
        {"read_namespaces": [settings.primary_namespace, None]},
        {"write_namespaces": [settings.primary_namespace, None]},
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
            "/admin/smoke-principals",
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
        f"/admin/smoke-principals/{lookalike}", headers=harness.holder_h,
    )
    assert missing.status_code == 404
    assert (await ps.get_principal(lookalike))["active"] is True
    assert (await ps.get_principal(lookalike))["smoke_created_by"] is None

    alias = smoke_name()
    await ps.add_alias(harness.admin["name"], alias, "test")
    aliased = await client.delete(
        f"/admin/smoke-principals/{alias}", headers=harness.holder_h,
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
        f"/admin/smoke-principals/{name}", headers=bearer(other_token),
    )
    assert retired.status_code == 200, retired.text
    assert retired.json()["active"] is False
    assert (await client.get("/whoami", headers=bearer(token))).status_code == 401
    again = await client.delete(
        f"/admin/smoke-principals/{name}", headers=harness.holder_h,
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
        f"/admin/smoke-principals/{partial}", headers=harness.holder_h,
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
        await conn.execute(
            "UPDATE principals SET smoke_expires_at = clock_timestamp() WHERE name = $1",
            second_name,
        )
        still_active = await conn.fetchval(
            "SELECT active FROM principals WHERE name = $1", second_name,
        )
        lookup = await conn.fetchval(
            "SELECT token_lookup FROM principal_keys "
            "WHERE principal_id = (SELECT id FROM principals WHERE name = $1) "
            "AND name = 'default'",
            second_name,
        )
    assert still_active is True
    assert lookup is None
    ps.reset_verified_cache()
    legacy_dead = await client.get("/whoami", headers=bearer(second_token))
    assert legacy_dead.status_code == 401
    async with db_pool.acquire() as conn:
        lookup_after = await conn.fetchval(
            "SELECT token_lookup FROM principal_keys "
            "WHERE principal_id = (SELECT id FROM principals WHERE name = $1) "
            "AND name = 'default'",
            second_name,
        )
    assert lookup_after is None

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
    extra = await harness.create_smoke()
    name = created.json()["principal"]["name"]
    extra_name = extra.json()["principal"]["name"]
    principal_id = created.json()["principal"]["id"]
    async with db_pool.acquire() as conn:
        await conn.execute(
            "UPDATE principals SET smoke_expires_at = clock_timestamp() "
            "WHERE name = ANY($1::text[])",
            [name, extra_name],
        )
    sweep = asyncio.create_task(ps.sweep_expired_smoke_principals())
    delete = asyncio.create_task(
        client.delete(f"/admin/smoke-principals/{name}", headers=harness.holder_h),
    )
    swept, deleted = await asyncio.gather(sweep, delete)
    assert deleted.status_code in (200, 404), deleted.text
    if deleted.status_code == 200:
        assert swept >= 1
    else:
        assert swept >= 1
    assert (await ps.get_principal(name))["active"] is False
    assert (await ps.get_principal(extra_name))["active"] is False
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
            "/admin/smoke-principals", headers=harness.holder_h, json={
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
    from server.routers import identity as identity_router

    source = inspect.getsource(identity_router.whoami)
    assert "WHOAMI_FIELDS" in source
    assert "for key in WHOAMI_FIELDS" in source
    assert "smoke_created_by" not in WHOAMI_FIELDS
    assert "smoke_expires_at" not in WHOAMI_FIELDS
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
        f"/admin/smoke-principals/{live_name}", headers=harness.holder_h,
    )
    assert retired.status_code == 200, retired.text
    for name in (missing, lookalike, alias, created_only, expires_only, live_name):
        response = await client.delete(
            f"/admin/smoke-principals/{name}", headers=harness.holder_h,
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
    existing = await ps.get_principal(name)
    created_here = False
    if existing is None:
        existing, _ = await ps.create_principal(
            name=name, type="agent",
            read_namespaces=[settings.primary_namespace],
            write_namespaces=[settings.primary_namespace],
        )
        created_here = True
        harness.names.append(name)
    marked = bool(existing.get("smoke_created_by") or existing.get("provision_smoke"))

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

    got = await client.get(f"/admin/principals/{name}", headers=harness.admin_h)
    assert got.status_code == 200, got.text
    assert got.json()["name"] == name

    alias = f"{harness.prefix}-smoke-alias"
    added = await client.post(
        f"/admin/principals/{name}/aliases",
        headers=harness.admin_h,
        json={"alias": alias, "source": "test"},
    )
    removed = await client.request(
        "DELETE", f"/admin/principals/{name}/aliases",
        headers=harness.admin_h,
        json={"alias": alias, "source": "test"},
    )
    if marked:
        assert added.status_code == 403
        assert removed.status_code == 403
        assert (await ps.get_principal(name))["active"] is True
        return

    assert added.status_code == 200, added.text
    aliases = await client.get(f"/admin/principals/{name}/aliases", headers=harness.admin_h)
    assert aliases.status_code == 200, aliases.text
    assert removed.status_code == 200, removed.text

    key_name = f"{harness.prefix}-sk"
    issued = await client.post(
        f"/admin/principals/{name}/keys",
        headers=harness.admin_h, json={"name": key_name},
    )
    assert issued.status_code == 200, issued.text
    rotated = await client.post(
        f"/admin/principals/{name}/keys/{key_name}/rotate",
        headers=harness.admin_h,
    )
    assert rotated.status_code == 200, rotated.text
    revoked = await client.delete(
        f"/admin/principals/{name}/keys/{key_name}",
        headers=harness.admin_h,
    )
    assert revoked.status_code == 200, revoked.text

    if created_here:
        patched = await client.patch(
            f"/admin/principals/{name}",
            headers=harness.admin_h,
            json={"read_namespaces": [settings.primary_namespace]},
        )
        assert patched.status_code == 200, patched.text
        tokened = await client.post(
            f"/admin/principals/{name}/token", headers=harness.admin_h,
        )
        assert tokened.status_code == 200, tokened.text
        person = await client.put(
            f"/admin/principals/{name}/person",
            headers=harness.admin_h, json={"person": None},
        )
        assert person.status_code in (200, 422), person.text
        deactivated = await client.delete(
            f"/admin/principals/{name}", headers=harness.admin_h,
        )
        assert deactivated.status_code == 200, deactivated.text
    else:
        leftover = await ps.get_principal(name)
        assert leftover is not None
        assert leftover["active"] is True
        assert leftover["name"] == name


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
            f"/admin/smoke-principals/{name}", headers=harness.holder_h,
        )
        assert retire.status_code == 403, retire.text
        assert (await ps.get_principal(name))["active"] is True
    finally:
        async with db_pool.acquire() as conn:
            await conn.execute(
                "ALTER TABLE principals ALTER COLUMN provision_smoke SET DEFAULT false"
            )
            assert await db_mod.smoke_columns_match(conn) is True


async def test_smoke_explicit_null_namespaces_are_422(client, harness):
    omitted = await harness.create_smoke()
    assert omitted.status_code == 201, omitted.text
    path = "/admin/smoke-principals"
    for field in ("read_namespaces", "write_namespaces"):
        for value in (None, [None], [settings.primary_namespace, None]):
            response = await client.post(path, headers=harness.holder_h, json={
                "name": smoke_name(), "type": "agent", field: value,
            })
            assert response.status_code == 422, (field, value, response.text)


async def test_smoke_repeat_exact_claim_every_inbox_and_key_mode(
    client, harness, monkeypatch,
):
    monkeypatch.setattr(settings, "session_keys_scope", "")
    created = await harness.create_smoke()
    assert created.status_code == 201, created.text
    _, _, binding, headers = _smoke_from(created)
    exact = {
        "project": binding["project"],
        "session_key": binding["session_key"],
        "preferred_seat": binding["seat"],
        "provider": "smoke",
    }
    for inbox_mode in INBOX_MODES:
        for keys in KEY_MODES:
            monkeypatch.setattr(settings, "inbox_authz_mode", inbox_mode)
            monkeypatch.setattr(settings, "session_keys", keys)
            nonce = uuid4().hex
            payload = {**exact, "session_nonce": nonce}
            first = await client.post("/session/claim", headers=headers, json=payload)
            assert first.status_code == 200, (inbox_mode, keys, first.text)
            first_body = first.json()
            assert first_body["seat"] == binding["seat"]
            repeat = await client.post("/session/claim", headers=headers, json=payload)
            assert repeat.status_code == 200, (inbox_mode, keys, repeat.text)
            assert repeat.json()["seat"] == first_body["seat"]
            released = await client.post("/session/release", headers=headers, json={
                "project": binding["project"],
                "session_key": binding["session_key"],
                "seat": binding["seat"],
                "session_nonce": nonce,
            })
            assert released.status_code == 200, (inbox_mode, keys, released.text)


async def test_smoke_exact_binding_claim_collision_watch_release(
    client, db_pool, harness, monkeypatch,
):
    from server.services import session_registry

    monkeypatch.setattr(settings, "session_keys", "on")
    monkeypatch.setattr(settings, "session_keys_scope", "")
    created = await harness.create_smoke()
    assert created.status_code == 201, created.text
    principal, _, binding, headers = _smoke_from(created)
    nonce = uuid4().hex
    exact = {
        "project": binding["project"],
        "session_key": binding["session_key"],
        "preferred_seat": binding["seat"],
        "session_nonce": nonce,
        "provider": "smoke",
    }
    omitted = await client.post("/session/claim", headers=headers, json={
        "project": binding["project"],
        "session_key": binding["session_key"],
        "session_nonce": nonce,
        "provider": "smoke",
    })
    _restricted(omitted)

    foreign_project = f"{harness.prefix}-other-proj"
    harness.names.append(foreign_project)
    async with db_pool.acquire() as conn:
        await conn.execute(
            """
            INSERT INTO memories (namespace, key, value, scope, user_id, project, metadata)
            VALUES ($1, $2, '', 'seat', 'global', $3, $4::jsonb)
            """,
            settings.primary_namespace, f"seat/{binding['seat']}", foreign_project,
            json.dumps({
                "session_key": "foreign-key",
                "session_nonce": uuid4().hex,
                "claimant_principal": harness.admin["name"],
            }),
        )
    collided = await client.post("/session/claim", headers=headers, json=exact)
    _restricted(collided, 409, "smoke_seat_collision")
    async with db_pool.acquire() as conn:
        await conn.execute(
            "DELETE FROM memories WHERE key = $1 AND scope = 'seat'",
            f"seat/{binding['seat']}",
        )
        await conn.execute(
            """
            INSERT INTO memories (namespace, key, value, scope, user_id, project, metadata)
            VALUES ($1, $2, '', 'seat', 'global', $3, $4::jsonb)
            """,
            settings.primary_namespace, f"seat/{binding['seat']}", binding["project"],
            json.dumps({
                "session_key": binding["session_key"],
                "session_nonce": nonce,
            }),
        )
    missing_claimant = await client.post("/session/claim", headers=headers, json=exact)
    _restricted(missing_claimant, 409, "smoke_seat_collision")
    async with db_pool.acquire() as conn:
        await conn.execute(
            "DELETE FROM memories WHERE key = $1 AND scope = 'seat'",
            f"seat/{binding['seat']}",
        )

    claimed = await client.post("/session/claim", headers=headers, json=exact)
    assert claimed.status_code == 200, claimed.text
    watch = await client.post("/session/watch/claim", headers=headers, json={
        "seat": binding["seat"],
        "nonce": uuid4().hex,
        "listen_set": [binding["seat"]],
        "seat_nonce": nonce,
    })
    assert watch.status_code == 200, watch.text
    assert watch.json()["verdict"] == "granted"
    async with db_pool.acquire() as conn:
        await conn.execute(
            "UPDATE memories SET project = $2 WHERE key = $1 AND scope = 'seat'",
            f"seat/{binding['seat']}", foreign_project,
        )
    moved = await client.post("/session/watch/claim", headers=headers, json={
        "seat": binding["seat"],
        "nonce": uuid4().hex,
        "listen_set": [binding["seat"]],
        "seat_nonce": nonce,
    })
    assert moved.status_code == 200, moved.text
    assert moved.json()["verdict"] == "unseated-refused"
    async with db_pool.acquire() as conn:
        await conn.execute(
            """
            UPDATE memories SET project = $2,
                metadata = jsonb_set(metadata::jsonb, '{session_key}', to_jsonb($3::text))
            WHERE key = $1 AND scope = 'seat'
            """,
            f"seat/{binding['seat']}", binding["project"], "other-session",
        )
    rekeyed = await client.post("/session/watch/claim", headers=headers, json={
        "seat": binding["seat"],
        "nonce": uuid4().hex,
        "listen_set": [binding["seat"]],
        "seat_nonce": nonce,
    })
    assert rekeyed.status_code == 200, rekeyed.text
    assert rekeyed.json()["verdict"] == "unseated-refused"
    async with db_pool.acquire() as conn:
        await conn.execute(
            """
            UPDATE memories SET metadata = jsonb_set(
                metadata::jsonb, '{session_key}', to_jsonb($2::text)
            )
            WHERE key = $1 AND scope = 'seat'
            """,
            f"seat/{binding['seat']}", binding["session_key"],
        )

    release_src = inspect.getsource(session_registry.seat_release)
    bound_at = release_src.find(
        "WHEN s.metadata->>'session_parent_key_id' IS NULL THEN NOT $9::bool"
    )
    extra_at = release_src.find("AND s.key = 'seat/' || $13")
    assert bound_at != -1 and extra_at != -1 and bound_at < extra_at
    assert "token_hash" in release_src
    assert "AND metadata->>'session_nonce' = $6" in release_src
    assert "AND metadata->>'claimant_principal' = $14" in release_src
    released = await client.post("/session/release", headers=headers, json={
        "project": binding["project"],
        "session_key": binding["session_key"],
        "seat": binding["seat"],
        "session_nonce": nonce,
    })
    assert released.status_code == 200, released.text
    assert released.json()["released"] == binding["seat"]


async def test_smoke_mutation_route_table_calls_gate(
    client, harness, monkeypatch,
):
    from server.main import app
    from server.routers import memory as memory_router
    from server.services import smoke_gate

    wait_src = inspect.getsource(memory_router._wait_hold_loop)
    assert "principal=policy.principal" in wait_src
    protocol_src = inspect.getsource(memory_router._check_protocol_write)
    assert "refuse_mutation" in protocol_src
    assert "policy.principal" in protocol_src

    created = await harness.create_smoke()
    assert created.status_code == 201, created.text
    principal, _, binding, headers = _smoke_from(created)
    nonce = uuid4().hex
    gated = []
    original = smoke_gate.refuse_mutation

    def wrapped(actor, mutation, **kwargs):
        gated.append(((actor or {}).get("name"), mutation))
        return original(actor, mutation, **kwargs)

    monkeypatch.setattr(smoke_gate, "refuse_mutation", wrapped)

    session_reads = {
        ("GET", "/session/role-capabilities"),
        ("GET", "/session/addresses"),
        ("GET", "/session/projects"),
        ("POST", "/session/seats"),
        ("GET", "/session/watch/status"),
    }
    must_gate = []
    for route in app.routes:
        methods = set(getattr(route, "methods", None) or ())
        path = getattr(route, "path", "")
        mutating = methods & {"POST", "PUT", "PATCH", "DELETE"}
        if not mutating:
            continue
        marker = path.lower()
        if not any(token in marker for token in (
            "/session/", "/presence", "/watch", "/death",
        )):
            continue
        for method in mutating:
            item = (method, path)
            if item in session_reads:
                continue
            must_gate.append(item)
    expected = {
        ("POST", "/session/credentials"),
        ("POST", "/session/claim"),
        ("POST", "/session/release"),
        ("POST", "/session/death"),
        ("POST", "/session/watch/claim"),
        ("POST", "/session/watch/beat"),
        ("POST", "/session/watch/release"),
        ("POST", "/memory/presence"),
    }
    assert expected <= set(must_gate), set(must_gate) - expected
    unexpected = set(must_gate) - expected
    assert not unexpected, unexpected

    payloads = {
        ("POST", "/session/credentials"): {
            "project": binding["project"], "session_key": binding["session_key"],
            "session_nonce": nonce,
        },
        ("POST", "/session/claim"): {
            "project": binding["project"], "session_key": binding["session_key"],
            "preferred_seat": binding["seat"], "session_nonce": nonce,
            "provider": "smoke",
        },
        ("POST", "/session/release"): {
            "project": binding["project"], "session_key": binding["session_key"],
            "seat": binding["seat"], "session_nonce": nonce,
        },
        ("POST", "/session/death"): {
            "session_key": binding["session_key"], "seat": binding["seat"],
            "lane": binding["project"] + "-smoke", "project": binding["project"],
            "provider": "smoke", "host": "testhost",
            "died_at": datetime.now(timezone.utc).isoformat(), "cause": "stop",
        },
        ("POST", "/session/watch/claim"): {
            "seat": binding["seat"], "nonce": "n" * 8,
            "listen_set": [binding["seat"]], "seat_nonce": nonce,
        },
        ("POST", "/session/watch/beat"): {
            "seat": binding["seat"], "nonce": "n" * 8,
        },
        ("POST", "/session/watch/release"): {
            "seat": binding["seat"], "nonce": "n" * 8,
        },
        ("POST", "/memory/presence"): {
            "identity": binding["seat"], "project": binding["project"],
            "state": "running", "provider": "smoke",
        },
    }
    for item in must_gate:
        before = len(gated)
        response = await client.request(
            item[0], item[1], headers=headers, json=payloads[item],
        )
        assert len(gated) > before, (item, response.status_code, response.text)
        assert gated[-1][0] == principal["name"], (item, gated[-1])

    for scope in ("death", "lane_cursor"):
        before = len(gated)
        response = await client.post("/memory/set", headers=headers, json={
            "namespace": settings.primary_namespace, "key": "k", "value": "v",
            "scope": scope, "user_id": principal["name"],
        })
        assert len(gated) > before, (scope, response.status_code, response.text)
        assert gated[-1][0] == principal["name"]
        forget = await client.post("/memory/forget", headers=headers, json={
            "namespace": settings.primary_namespace, "key": "k", "scope": scope,
            "user_id": principal["name"],
        })
        assert forget.status_code in (403, 400, 422), forget.text


async def test_smoke_alias_expansion_off_resolved_project_alias(
    client, db_pool, harness, monkeypatch,
):
    from server.services import project_alias
    from server.services.project_alias import expand_listen_set

    created = await harness.create_smoke()
    assert created.status_code == 201, created.text
    principal, _, binding, headers = _smoke_from(created)
    alias = f"{harness.prefix}-resolved"
    harness.names.append(alias)
    async with db_pool.acquire() as conn:
        await conn.execute(
            "INSERT INTO project_aliases (old_name, new_name) VALUES ($1, $2)",
            alias, principal["name"],
        )
    try:
        await project_alias.refresh(force=True)
        extra = await expand_listen_set([principal["name"]], principal)
        assert extra == []
        ordinary = await expand_listen_set([principal["name"]], harness.admin)
        assert alias in ordinary
        sent = await client.post("/memory/send", headers=harness.admin_h, json={
            "to": principal["name"], "body": "alias-mail", "subject": "alias",
        })
        assert sent.status_code == 200, sent.text
        msg_id = sent.json()["id"]
        async with db_pool.acquire() as conn:
            moved = await conn.execute(
                "UPDATE memories SET user_id = $1 WHERE key = $2",
                alias, msg_id,
            )
        assert moved.endswith("1")
        for inbox_mode in INBOX_MODES:
            monkeypatch.setattr(settings, "inbox_authz_mode", inbox_mode)
            who = await client.get("/whoami", headers=headers)
            assert who.status_code == 200, who.text
            assert alias not in who.json()["listen_set"]
            listed = await client.post("/memory/inbox", headers=headers, json={
                "listen_set": [principal["name"]],
                "reader_identity": principal["name"],
                "unread_only": False,
            })
            assert listed.status_code == 200, listed.text
            bodies = [row.get("body") for row in listed.json().get("messages", [])]
            assert "alias-mail" not in bodies
            control = await client.post("/memory/inbox", headers=harness.admin_h, json={
                "listen_set": [principal["name"]],
                "reader_identity": harness.admin["name"],
                "unread_only": False,
            })
            assert control.status_code == 200, control.text
            assert "alias-mail" in [
                row.get("body") for row in control.json().get("messages", [])
            ]
    finally:
        async with db_pool.acquire() as conn:
            await conn.execute(
                "DELETE FROM project_aliases WHERE old_name = $1", alias,
            )
        await project_alias.refresh(force=True)


async def test_reservation_serialized_with_project_root_and_seat_home(
    client, db_pool, harness, monkeypatch,
):
    root_name = smoke_name()
    home_name = smoke_name()
    home_project = f"{harness.prefix}-home-proj"
    harness.smokes.extend([root_name, home_name])
    harness.names.append(home_project)
    async with db_pool.acquire() as conn:
        await conn.execute(
            """
            INSERT INTO memories (namespace, key, value, scope, user_id, project)
            VALUES ($1, $2, '', 'project-root', 'global', $3)
            """,
            settings.primary_namespace, f"project/{root_name}", root_name,
        )
        await conn.execute(
            "INSERT INTO seat_homes (namespace, seat, project) VALUES ($1, $2, $3)",
            settings.primary_namespace, home_name, home_project,
        )
    rooted = await client.post("/admin/smoke-principals", headers=harness.holder_h, json={
        "name": root_name, "type": "agent",
        "read_namespaces": [settings.primary_namespace],
        "write_namespaces": [settings.primary_namespace],
    })
    assert rooted.status_code == 409, rooted.text
    homed = await client.post("/admin/smoke-principals", headers=harness.holder_h, json={
        "name": home_name, "type": "agent",
        "read_namespaces": [settings.primary_namespace],
        "write_namespaces": [settings.primary_namespace],
    })
    assert homed.status_code == 409, homed.text

    pids = set()
    original = ps.lock_address_spelling

    async def tracked(conn, canonical):
        pids.add(await conn.fetchval("SELECT pg_backend_pid()"))
        await original(conn, canonical)

    monkeypatch.setattr(ps, "lock_address_spelling", tracked)
    raced = smoke_name()
    harness.smokes.append(raced)

    async def create():
        return await client.post("/admin/smoke-principals", headers=harness.holder_h, json={
            "name": raced, "type": "agent",
            "read_namespaces": [settings.primary_namespace],
            "write_namespaces": [settings.primary_namespace],
        })

    async def assign():
        return await client.put(
            f"/admin/roles/{raced}", headers=harness.owner_h,
            json={"holder": harness.admin["name"]},
        )

    first, second = await asyncio.gather(create(), assign())
    statuses = sorted((first.status_code, second.status_code))
    assert statuses in ([200, 409], [201, 422]), (first.status_code, second.status_code, first.text, second.text)
    assert len(pids) >= 2
    async with db_pool.acquire() as conn:
        principal = await conn.fetchval(
            "SELECT 1 FROM principals WHERE name = $1 AND active", raced,
        )
        role = await conn.fetchval(
            "SELECT 1 FROM address_roles WHERE role = $1", raced,
        )
    assert bool(principal) + bool(role) == 1


async def test_release_smoke_uuid_binding_only_for_marked_writers(
    client, harness,
):
    import httpx
    from test_release_smoke import set_tokens

    names = [smoke_name(), smoke_name()]
    tokens = []
    writer = None
    for index, name in enumerate(names):
        principal, token = await ps.create_principal(
            name=name, type="agent",
            read_namespaces=[settings.primary_namespace],
            write_namespaces=[settings.primary_namespace] if index == 0 else [],
        )
        harness.smokes.append(name)
        tokens.append(token)
        if index == 0:
            writer = principal
    derived = f"release-smoke-{writer['id'].replace('-', '')}"
    async with httpx.AsyncClient(
        transport=client._transport, base_url=str(client.base_url),
    ) as sender:
        set_tokens(client, sender, tokens)
        try:
            smoke = release_smoke.Smoke(client, sender, settings.primary_namespace)
            started = smoke.project
            await smoke.prepare()
            assert smoke.project == started
            assert smoke.project != derived
            harness.names.extend([smoke.project, smoke.seat])
        finally:
            client.headers.pop("Authorization", None)


async def test_g5_foreign_state_unchanged_after_every_smoke_request(
    client, db_pool, harness, monkeypatch,
):
    monkeypatch.setattr(settings, "session_keys", "on")
    monkeypatch.setattr(settings, "session_keys_scope", "")
    foreign_project = f"{harness.prefix}-g5"
    foreign_seat = f"{foreign_project}-test-2"
    role = f"{harness.prefix}-g5-role"
    harness.names.extend([foreign_project, foreign_seat, role])
    nonce = uuid4().hex
    claimed = await client.post("/session/claim", headers=harness.holder_h, json={
        "project": foreign_project, "session_key": foreign_project,
        "session_nonce": nonce, "provider": "test",
        "preferred_seat": foreign_seat,
    })
    assert claimed.status_code == 200, claimed.text
    granted_seat = claimed.json()["seat"]
    seeded_presence = await client.post("/memory/presence", headers=harness.admin_h, json={
        "identity": harness.admin["name"], "project": foreign_project,
        "state": "running", "provider": "test", "session_nonce": uuid4().hex,
    })
    assert seeded_presence.status_code == 200, seeded_presence.text
    assigned = await client.put(
        f"/admin/roles/{role}", headers=harness.owner_h,
        json={"holder": harness.admin["name"]},
    )
    assert assigned.status_code == 200, assigned.text
    watch = await client.post("/session/watch/claim", headers=harness.holder_h, json={
        "seat": granted_seat, "nonce": uuid4().hex,
        "listen_set": [granted_seat], "seat_nonce": nonce,
    })
    assert watch.status_code == 200, watch.text
    created = await harness.create_smoke()
    assert created.status_code == 201, created.text
    principal, _, binding, headers = _smoke_from(created)
    own = {binding["project"], binding["seat"], principal["name"], str(principal["id"])}

    marks = [
        foreign_project, foreign_seat, granted_seat, role,
        harness.admin["name"], harness.holder["name"],
    ]
    async def snapshot():
        async with db_pool.acquire() as conn:
            rows = [
                tuple(r) for r in await conn.fetch(
                    """
                    SELECT key, scope, project, user_id, value, metadata::text
                    FROM memories
                    WHERE scope = ANY($1::text[])
                      AND (
                        project = ANY($2::text[])
                        OR user_id = ANY($2::text[])
                        OR key = ANY($3::text[])
                      )
                    ORDER BY scope, key, project, user_id
                    """,
                    ["presence", "death", "watch", "seat"],
                    marks,
                    [
                        f"presence/{harness.admin['name']}",
                        f"seat/{granted_seat}",
                        f"watch/{granted_seat}",
                    ],
                )
            ]
            roles = [
                tuple(r) for r in await conn.fetch(
                    "SELECT role, holder FROM address_roles WHERE role = $1",
                    role,
                )
            ]
            homes = [
                tuple(r) for r in await conn.fetch(
                    "SELECT seat, project FROM seat_homes WHERE seat = ANY($1::text[])",
                    [foreign_seat, granted_seat],
                )
            ]
        def foreign(items):
            return [item for item in items if not any(part in str(item) for part in own)]
        return foreign(rows), foreign(roles), foreign(homes)

    before = await snapshot()
    requests = [
        ("POST", "/session/credentials", {
            "project": binding["project"], "session_key": binding["session_key"],
            "session_nonce": uuid4().hex,
        }),
        ("POST", "/session/claim", {
            "project": foreign_project, "session_key": foreign_project,
            "preferred_seat": granted_seat, "session_nonce": uuid4().hex,
            "provider": "test",
        }),
        ("POST", "/session/release", {
            "project": foreign_project, "session_key": foreign_project,
            "seat": granted_seat, "session_nonce": nonce,
        }),
        ("POST", "/session/death", {
            "session_key": foreign_project, "seat": granted_seat,
            "lane": f"{foreign_project}-test", "project": foreign_project,
            "provider": "test", "host": "testhost",
            "died_at": datetime.now(timezone.utc).isoformat(), "cause": "stop",
        }),
        ("POST", "/session/watch/claim", {
            "seat": granted_seat, "nonce": uuid4().hex,
            "listen_set": [granted_seat], "seat_nonce": nonce,
        }),
        ("POST", "/session/watch/beat", {
            "seat": granted_seat, "nonce": uuid4().hex,
        }),
        ("POST", "/session/watch/release", {
            "seat": granted_seat, "nonce": uuid4().hex,
        }),
        ("POST", "/memory/presence", {
            "identity": harness.admin["name"], "project": foreign_project,
            "state": "done", "provider": "test",
        }),
        ("POST", "/memory/set", {
            "namespace": settings.primary_namespace, "key": "k", "value": "v",
            "scope": "death", "user_id": principal["name"],
        }),
        ("PUT", f"/admin/roles/{role}", {"holder": principal["name"]}),
        ("POST", "/session/claim", {
            "project": binding["project"], "session_key": binding["session_key"],
            "preferred_seat": binding["seat"], "session_nonce": uuid4().hex,
            "provider": "smoke",
        }),
        ("POST", "/memory/set", {
            "namespace": settings.primary_namespace,
            "key": f"{principal['name']}-ok", "value": "v",
            "scope": "user", "user_id": principal["name"],
        }),
    ]
    for inbox_mode in INBOX_MODES:
        monkeypatch.setattr(settings, "inbox_authz_mode", inbox_mode)
        for method, url, body in requests:
            await client.request(method, url, headers=headers, json=body)
        assert await snapshot() == before


async def test_g7_invariants_under_concurrent_create_delete_grant(
    client, db_pool, harness, monkeypatch,
):
    name = smoke_name()
    harness.smokes.append(name)
    body = {
        "name": name, "type": "agent",
        "read_namespaces": [settings.primary_namespace],
        "write_namespaces": [settings.primary_namespace],
    }
    first, second = await asyncio.gather(
        client.post("/admin/smoke-principals", headers=harness.holder_h, json=body),
        client.post("/admin/smoke-principals", headers=harness.holder_h, json=body),
    )
    statuses = sorted((first.status_code, second.status_code))
    assert statuses == [201, 409], (first.status_code, second.status_code, first.text, second.text)
    winner = first if first.status_code == 201 else second
    assert winner.json()["principal"]["smoke_created_by"] == harness.holder["id"]
    assert winner.json()["principal"]["is_admin"] is False
    async with db_pool.acquire() as conn:
        rows = await conn.fetch("SELECT id FROM principals WHERE name = $1 AND active", name)
        audits = await conn.fetch(
            "SELECT action FROM audit_log WHERE action = 'principal.smoke_create' "
            "AND detail::jsonb->>'target' = $1",
            name,
        )
    assert len(rows) == 1
    assert len(audits) == 1

    extra = await harness.create_smoke()
    extra_name = extra.json()["principal"]["name"]
    async with db_pool.acquire() as conn:
        await conn.execute(
            "UPDATE principals SET smoke_expires_at = clock_timestamp() WHERE name = $1",
            extra_name,
        )
    swept, deleted = await asyncio.gather(
        ps.sweep_expired_smoke_principals(),
        client.delete(f"/admin/smoke-principals/{extra_name}", headers=harness.holder_h),
    )
    assert deleted.status_code in (200, 404), deleted.text
    assert (await ps.get_principal(extra_name))["active"] is False
    async with db_pool.acquire() as conn:
        retirements = await conn.fetch(
            "SELECT action FROM audit_log WHERE action = 'principal.smoke_retire' "
            "AND detail::jsonb->>'target' = $1",
            extra_name,
        )
    assert len(retirements) == 1

    target, _ = await ps.create_principal(
        name=f"{harness.prefix}-g7-target", type="agent",
        read_namespaces=[settings.primary_namespace],
        write_namespaces=[settings.primary_namespace],
    )
    harness.names.append(target["name"])
    path = f"/admin/principals/{target['name']}"
    issued, granted = await asyncio.gather(
        client.post(f"{path}/keys", headers=harness.key_admin_h, json={"name": "race"}),
        client.patch(path, headers=harness.owner_h, json={"provision_smoke": True}),
    )
    assert issued.status_code in (200, 403), issued.text
    if issued.status_code == 200:
        assert granted.status_code == 409, granted.text
        assert (await ps.get_principal(target["name"]))["provision_smoke"] is False
    else:
        assert granted.status_code == 200, granted.text
        assert (await ps.get_principal(target["name"]))["provision_smoke"] is True

    refused = await client.post("/admin/smoke-principals", headers=harness.admin_h, json=body)
    assert refused.status_code == 403
    lookalike = smoke_name()
    await ps.create_principal(name=lookalike, type="agent")
    harness.smokes.append(lookalike)
    missing = await client.delete(
        f"/admin/smoke-principals/{lookalike}", headers=harness.holder_h,
    )
    assert missing.status_code == 404
    assert (await ps.get_principal(lookalike))["active"] is True


def test_smoke_slop_removed():
    assert not hasattr(ps, "_lock_alias_spelling")
    assert not hasattr(ps, "_smoke_name_conflicts")
    assert not hasattr(db_mod, "_add_column_specs")
    source = inspect.getsource(ps.get_principal_by_token)
    assert "AS smoke_live" not in source
    db_source = inspect.getsource(db_mod._startup_statement_is_noop_pinned)
    assert "SMOKE_COLUMN_SPECS.get" in db_source
    assert "_add_column_specs" not in db_source

