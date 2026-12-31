import asyncio
import json
import os
import socket
import subprocess
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from string import Formatter
from uuid import uuid4

import bcrypt
import pytest
import pytest_asyncio
from fastapi import HTTPException
from fastapi.routing import APIRoute

from conftest import scratch_database
from scripts import release_smoke
from server import db as db_mod
from server.config import settings
from server.routers.principals import OWNER_REQUIRED
from server.services import principal_service as ps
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
            related = list(dict.fromkeys(targets + [
                f"{prefix}-expiry-project", f"{prefix}-expiry-project-smoke",
            ]))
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
                related, [f"{kind}/{name}" for name in related
                          for kind in ("seat", "project", "watch", "presence")],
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
        if "metadata" in extra:
            assert "extra_forbidden" in {error["type"] for error in response.json()["detail"]}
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


async def test_smoke_holder_can_retire_another_holders_expired_principal(client, db_pool, harness):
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
    child_name = smoke_name()
    harness.smokes.append(child_name)
    child_principal, child_machine = await ps.create_principal(
        name=child_name, type="agent",
        read_namespaces=[settings.primary_namespace],
        write_namespaces=[settings.primary_namespace],
    )
    project = f"{harness.prefix}-expiry-project"
    claimed = await client.post("/session/claim", headers=bearer(child_machine), json={
        "project": project,
        "session_key": project,
        "session_nonce": uuid4().hex,
        "provider": "smoke",
    })
    assert claimed.status_code == 200, claimed.text
    seat = claimed.json()["seat"]
    harness.names.append(seat)
    async with db_pool.acquire() as conn:
        await conn.execute(
            "UPDATE principals SET smoke_created_by = $1, "
            "smoke_expires_at = clock_timestamp() + interval '2 hours' WHERE name = $2",
            harness.holder["id"], child_name,
        )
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
            "listen_set": [seat],
            "reader_identity": seat,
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
        client.delete(f"/admin/principals/smoke/{name}", headers=harness.holder_h),
    )
    swept, deleted = await asyncio.gather(sweep, delete)
    assert deleted.status_code in (200, 404), deleted.text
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


async def test_smoke_preflight_migrate_idempotent(
    db_test_target, monkeypatch,
):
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
            drift = _run_db_cli(["--preflight"], db_test_target, name)
            assert drift.returncode == 1, drift.stdout + drift.stderr
        finally:
            if db_mod.pool is not None and db_mod.pool is not saved:
                await db_mod.close_pool()
            db_mod.pool = saved


@pytest.mark.parametrize("keys", ["off", "on"])
@pytest.mark.parametrize("failed", [False, True], ids=["partial", "failed"])
async def test_release_smoke_provisioned_pair_is_seat_free(
    client, db_pool, harness, monkeypatch, capsys, tmp_path, keys, failed,
):
    from server.main import app

    monkeypatch.setattr(settings, "session_keys", keys)
    monkeypatch.setattr(settings, "session_keys_scope", "")
    writer = await harness.create_smoke()
    sender = await harness.create_smoke(write_namespaces=[])
    assert writer.status_code == sender.status_code == 201
    tokens = [writer.json()["raw_token"], sender.json()["raw_token"]]
    names = [reply.json()["principal"]["name"] for reply in (writer, sender)]
    token_file = tmp_path / "credentials"
    token_file.touch(mode=0o600)
    token_file.write_text(json.dumps(dict(zip(("writer_token", "sender_token"), tokens))))
    if failed:
        async def fail_send_read(self):
            raise release_smoke.SmokeFailure("inbox_unavailable")

        monkeypatch.setattr(release_smoke.Smoke, "send_read", fail_send_read)

    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        monkeypatch.setattr("sys.argv", [
            "release_smoke.py", f"http://127.0.0.1:{listener.getsockname()[1]}",
            "--credentials", str(token_file), "--namespace", settings.primary_namespace,
            "--provisioned", "--across-restart",
        ])
        async with serve(app, listener, monkeypatch):
            code = await asyncio.to_thread(release_smoke.main)

    captured = capsys.readouterr()
    assert all(token not in captured.out + captured.err for token in tokens)
    lines = captured.out.splitlines()
    assert code == (1 if failed else 3), lines
    if not failed:
        sha = json.loads(lines[0])["sha"]
        assert lines.pop(-2) == (
            f"release smoke PARTIAL at {sha}: P3 PASS, P5 PASS, "
            "P1/P4/P8 NOT RUN (phase B, decision/smoke-provision-scope-r3-split-2026-12-30)"
        )
    rows = list(map(json.loads, lines))
    assert {row["path"]: row["status"] for row in rows[:-1]} == {
        "P3": "PASS", "P5": "FAIL" if failed else "PASS", "P4": "NOT RUN (phase B)",
        "P1": "NOT RUN (phase B)", "P8": "NOT RUN (phase B)", "cleanup": "PASS",
    }
    assert rows[-1] == {"exit_code": code, "result": "FAIL" if failed else "PARTIAL"}
    cleanup = rows[-2]
    if not failed:
        assert cleanup["p5_inbox_retired"] == 1
    assert cleanup["stored_memory"] == "ok"
    assert not await db_pool.fetchval(
        "SELECT 1 FROM memories WHERE key = $1 OR project = $1 OR "
        "(scope IN ('seat', 'presence', 'watch', 'project-root') AND user_id = ANY($2::text[]))",
        cleanup["run_id"], names,
    )

    for name, token in zip(names, tokens):
        retired = await client.delete(f"/admin/principals/smoke/{name}", headers=harness.holder_h)
        assert retired.status_code == 200, retired.text
        assert (await client.get("/whoami", headers=bearer(token))).status_code == 401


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

    await db_pool.execute("INSERT INTO seat_homes (namespace, seat, project) VALUES ($1, $2, $3)",
                          settings.primary_namespace, role, harness.prefix)
    ordinary = await client.put(
        f"/admin/roles/{role}", headers=harness.owner_h, json={"holder": harness.admin["name"]},
    )
    assert ordinary.status_code == 200, ordinary.text
    assert ordinary.json()["holder"] == harness.admin["name"]


@pytest.mark.parametrize("legacy", [False, True])
async def test_smoke_expiry_crosses_during_verification(client, db_pool, harness, monkeypatch, legacy):
    created = await harness.create_smoke()
    assert created.status_code == 201, created.text
    name = created.json()["principal"]["name"]
    token = created.json()["raw_token"]
    if legacy:
        await db_pool.execute(
            "UPDATE principal_keys SET token_lookup = NULL WHERE principal_id = $1",
            created.json()["principal"]["id"],
        )
    original = ps._check_password

    async def expire_during_check(raw, stored):
        valid = await original(raw, stored)
        if valid and raw == token:
            await db_pool.execute(
                "UPDATE principals SET smoke_expires_at = clock_timestamp() WHERE name = $1",
                name,
            )
        return valid

    ps.reset_verified_cache()
    monkeypatch.setattr(ps, "_check_password", expire_during_check)
    assert (await client.get("/whoami", headers=bearer(token))).status_code == 401
    assert (await ps.get_principal(name))["active"] is True


async def test_smoke_and_role_spelling_collision(client, db_pool, harness):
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


async def test_smoke_whoami_field_allowlist(client, harness):
    created = await harness.create_smoke()
    assert created.status_code == 201, created.text
    headers = bearer(created.json()["raw_token"])
    who = await client.get("/whoami", headers=headers)
    assert who.status_code == 200, who.text
    body = who.json()
    assert body["name"] == created.json()["principal"]["name"]
    assert "smoke_created_by" not in body
    assert "smoke_expires_at" not in body
    assert "bound_nonce" not in body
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
    assert existing["smoke_created_by"] is None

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
    assert added.status_code == 200, added.text
    aliases = await client.get(f"/admin/principals/{name}/aliases", headers=harness.admin_h)
    assert aliases.status_code == 200, aliases.text
    before_delete = await used()
    removed = await client.request(
        "DELETE", f"/admin/principals/{name}/aliases",
        headers=harness.admin_h,
        json={"alias": alias, "source": "test"},
    )
    assert removed.status_code == 200, removed.text
    assert await used() > before_delete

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


async def test_smoke_alias_expansion_off_resolved_project_alias(
    client, db_pool, harness, monkeypatch,
):
    from server.services import project_alias

    created = await harness.create_smoke()
    assert created.status_code == 201, created.text
    principal = created.json()["principal"]
    headers = bearer(created.json()["raw_token"])
    alias = f"{harness.prefix}-resolved"
    harness.names.append(alias)
    async with db_pool.acquire() as conn:
        await conn.execute(
            "INSERT INTO project_aliases (old_name, new_name) VALUES ($1, $2)",
            alias, principal["name"],
        )
    try:
        await project_alias.refresh(force=True)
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
        for inbox_mode in ("off", "report", "enforce"):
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


async def test_smoke_concurrent_create_commits_one_principal_and_audit(client, db_pool, harness):
    name = smoke_name()
    harness.smokes.append(name)
    body = {
        "name": name, "type": "agent",
        "read_namespaces": [settings.primary_namespace],
        "write_namespaces": [settings.primary_namespace],
    }
    first, second = await asyncio.gather(
        client.post("/admin/principals/smoke", headers=harness.holder_h, json=body),
        client.post("/admin/principals/smoke", headers=harness.holder_h, json=body),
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


async def test_smoke_protected_name_and_alias_refused_even_for_flagged_owner(
    client, db_pool, harness, monkeypatch,
):
    owner_name = smoke_name()
    owner, token = await ps.create_principal(name=owner_name, type="agent", is_admin=True)
    harness.names.append(owner_name)
    monkeypatch.setattr(settings, "owner_principal_name", owner_name)
    headers = bearer(token)
    grant = await client.patch(f"/admin/principals/{owner_name}", headers=headers,
                               json={"provision_smoke": True})
    assert grant.status_code == 200, grant.text
    alias = smoke_name()
    await ps.add_alias(owner["name"], alias, "test")
    before = await fingerprint(db_pool)
    path = "/admin/principals/smoke"
    for name in (owner_name, alias):
        create = await client.post(path, headers=headers, json={"name": name, "type": "agent"})
        assert create.status_code == 403, create.text
        retire = await client.delete(f"{path}/{name}", headers=headers)
        assert retire.status_code == 403, retire.text
    assert await fingerprint(db_pool) == before


async def test_smoke_sweep_skips_locked_rows(db_pool, harness):
    locked, free = [(await harness.create_smoke()).json()["principal"]["name"] for _ in range(2)]
    await db_pool.execute(
        "UPDATE principals SET smoke_expires_at = clock_timestamp() WHERE name = ANY($1::text[])",
        [locked, free],
    )
    async with db_pool.acquire() as conn, conn.transaction():
        await conn.fetchval("SELECT id FROM principals WHERE name = $1 FOR UPDATE", locked)
        async with asyncio.timeout(1):
            assert await ps.sweep_expired_smoke_principals() == 1
        assert await conn.fetchval("SELECT active FROM principals WHERE name = $1", locked)
        assert not await conn.fetchval("SELECT active FROM principals WHERE name = $1", free)
    assert await ps.sweep_expired_smoke_principals() == 1
    assert not (await ps.get_principal(locked))["active"]


async def mutation_state(db_pool):
    async with db_pool.acquire() as conn:
        state = [
            await conn.fetch(f"SELECT to_jsonb(t)::text AS row FROM {table} t ORDER BY 1")
            for table in (
                "memories", "seat_homes", "address_roles", "address_role_history",
                "project_aliases", "mail_signal", "audit_log", "principals", "principal_aliases",
                "role_mail_occupancies", "seat_claimants",
            )
        ]
        # Auth records key usage before FastAPI dispatches a request.
        state.append(await conn.fetch(
            "SELECT (to_jsonb(k) - 'last_used_at')::text FROM principal_keys k ORDER BY 1"
        ))
        return state


@pytest.mark.parametrize("mode,require_auth,keys", [
    ("off", False, "off"), ("report", True, "off"), ("enforce", True, "on"),
])
async def test_smoke_mutations_denied_by_default_without_row_changes(
    client, db_pool, harness, monkeypatch, mode, require_auth, keys,
):
    from server.main import app
    from server.routers import admin, memory, principals, session

    created = await harness.create_smoke()
    assert created.status_code == 201, created.text
    name = created.json()["principal"]["name"]
    headers = bearer(created.json()["raw_token"])
    addr = harness.admin["name"]
    nonce = uuid4().hex
    monkeypatch.setattr(settings, "inbox_authz_mode", mode)
    monkeypatch.setattr(settings, "require_auth", require_auth)
    monkeypatch.setattr(settings, "session_keys", "off")
    session_fields = {"project": addr, "session_key": addr, "session_nonce": nonce}
    seated = await client.post("/session/claim", headers=harness.admin_h, json={
        **session_fields, "provider": "smoke",
    })
    assert seated.status_code == 200, seated.text
    seat = seated.json()["seat"]
    harness.names.append(seat)
    watch = {"seat": seat, "nonce": nonce}
    claim = await client.post("/session/watch/claim", headers=harness.admin_h, json={
        **watch, "listen_set": [seat], "seat_nonce": nonce,
    })
    assert claim.status_code == 200 and claim.json()["verdict"] == "granted", claim.text
    monkeypatch.setattr(settings, "session_keys", keys)
    monkeypatch.setattr(settings, "session_keys_scope", "")

    presence = {"identity": seat, "project": addr, "state": "running"}
    wait = {"listen_set": [seat], "reader_identity": seat, "watch_nonce": nonce,
            "timeout_seconds": 0}
    data = {
        "/session/credentials": session_fields,
        "/session/claim": {**session_fields, "provider": "smoke"},
        "/session/release": {**session_fields, "evidence": "performed"},
        "/session/death": {**session_fields, "seat": addr, "provider": "smoke",
                           "died_at": datetime.now(timezone.utc).isoformat()},
        "/session/watch/claim": {**watch, "listen_set": [seat], "seat_nonce": nonce},
        "/session/watch/beat": watch,
        "/session/watch/release": watch,
        "/memory/presence": presence,
        "/admin/inbox-authz/seat-homes/{seat}": {"project": addr},
        "/admin/roles/{role}": {"holder": addr},
        "/admin/projects/relabel": {"sources": [addr], "target": name},
        "/admin/projects/relabel/reverse": {"source": addr, "target": name},
        "/admin/signal": {"address": addr, "principal": addr},
    }
    presence_routes = {route.endpoint for route in memory.presence_router.routes}
    tested = set()
    for route in app.routes:
        if not isinstance(route, APIRoute):
            continue
        if (route.endpoint.__module__ not in {admin.__name__, session.__name__, principals.__name__}
                and route.endpoint not in presence_routes):
            continue
        if route.path in {"/session/seats", "/admin/principals/smoke",
                          "/admin/principals/smoke/{name}"}:
            continue
        params = {field: addr for _, field, _, _ in Formatter().parse(route.path) if field}
        path = route.path.format(**params)
        for method in route.methods - {"GET", "HEAD", "OPTIONS"}:
            before = await mutation_state(db_pool)
            reply = await client.request(method, path, headers=headers, json=data.get(route.path, {}))
            assert reply.status_code == 403, (method, path, reply.text)
            assert reply.json()["detail"] == {"code": "smoke_session_restricted"}, (method, path)
            assert await mutation_state(db_pool) == before, (method, path)
            tested.add(route.path)
    assert data.keys() <= tested

    for path, body in [
        ("/memory/presence", {**presence, "watcher": True}),
        ("/memory/presence", {**presence, "farewell": True}),
        ("/memory/inbox/wait", wait),
        *[(f"/memory/{action}", {
            "namespace": settings.primary_namespace, "scope": scope,
            "key": f"{scope}/{addr}", "value": "fixture", "user_id": addr, "project": addr,
        }) for action in ("set", "forget")
           for scope in ("watch", "death", "lane_cursor", "project-root", "seat", "presence")],
    ]:
        before = await mutation_state(db_pool)
        reply = await client.post(path, headers={**headers, "X-Watch-Ack": "early"}, json=body)
        assert reply.status_code == 403, (path, reply.text)
        assert reply.json()["detail"] == {"code": "smoke_session_restricted"}
        assert await mutation_state(db_pool) == before, path

    renewed = await client.post("/memory/inbox/wait", json=wait,
                                headers={**harness.admin_h, "X-Watch-Ack": "early"})
    assert renewed.status_code == 200, renewed.text
    assert renewed.headers.get("X-Watch-Status") == "renewed", renewed.text


@pytest.mark.parametrize("router_name", ["session", "admin", "principals", "presence"])
async def test_smoke_new_mutation_inherits_router_deny(client, harness, monkeypatch, router_name):
    from fastapi import FastAPI
    from httpx import ASGITransport, AsyncClient

    from server.auth import PrincipalAuthMiddleware
    from server.routers import admin, memory, principals, session

    created = await harness.create_smoke()
    assert created.status_code == 201, created.text
    router = {
        "session": session.router, "admin": admin.router,
        "principals": principals.router, "presence": memory.presence_router,
    }[router_name]
    monkeypatch.setattr(router, "routes", router.routes.copy())

    @router.post("/_test/new-mutation")
    async def new_mutation():
        return {"ran": True}

    app = FastAPI()
    app.add_middleware(PrincipalAuthMiddleware)
    app.include_router(router)
    path = f"{router.prefix}/_test/new-mutation"
    async with AsyncClient(transport=ASGITransport(app=app), base_url=str(client.base_url)) as probe:
        denied = await probe.post(path, headers=bearer(created.json()["raw_token"]))
        allowed = await probe.post(path, headers=harness.admin_h)
    assert denied.status_code == 403, denied.text
    assert denied.json()["detail"] == {"code": "smoke_session_restricted"}
    assert allowed.status_code == 200, allowed.text
    assert allowed.json() == {"ran": True}


@pytest.mark.parametrize("operation", [
    "claim", "death_actor", "death_certifier", "release", "farewell", "change_home",
    "issue", "prepare_mint", "lock_principal", "mint_pending", "bind", "role_grant",
    "record_grant_actor", "record_grant_holder",
])
async def test_smoke_service_mutation_refuses_before_writes(
    db_pool, harness, monkeypatch, operation,
):
    from server.services import inbox_authz, memory_service, role_mail, seat_homes
    from server.services import session_credentials as credentials, session_registry as registry

    monkeypatch.setattr(settings, "session_keys", "off")
    monkeypatch.setattr(settings, "session_keys_scope", "")
    created = await harness.create_smoke()
    assert created.status_code == 201, created.text
    principal = await ps.get_principal_by_token(created.json()["raw_token"], record_usage=False)
    credential = principal["_credential"]
    namespace = settings.primary_namespace
    name = principal["name"]
    project = f"{name}-direct"
    nonce = uuid4().hex
    harness.names.append(project)
    grant = role_mail.RoleGrant("pm", principal, credential)

    if operation in {"release", "farewell", "bind"}:
        claimed = await registry.seat_claim(project, project, "smoke", session_nonce=nonce)
        seat = claimed["seat"]
        harness.names.append(seat)
        if operation == "farewell":
            await memory_service.presence_update(seat, project, "running", session_nonce=nonce)
        if operation == "bind":
            monkeypatch.setattr(settings, "session_keys", "on")
            holder = await ps.get_principal_by_token(harness.holder_token, record_usage=False)
            pending = await credentials.issue(holder["_credential"], holder, namespace, project, project)
            child = await db_pool.fetchrow(
                "SELECT k.*, parent.name AS parent_key_name FROM principal_keys k "
                "JOIN principal_keys parent ON parent.id = k.parent_key_id WHERE k.name = $1",
                pending["key_name"],
            )
            await db_pool.execute(
                "UPDATE principals SET smoke_created_by = $2, "
                "smoke_expires_at = clock_timestamp() + interval '1 hour' WHERE id = $1",
                holder["id"], harness.owner["id"],
            )
            principal = holder
            credential = holder["_credential"]

    stale = {key: value for key, value in principal.items()
             if key not in {"smoke_created_by", "smoke_expires_at"}}
    before = await mutation_state(db_pool)
    with pytest.raises(HTTPException) as refused:
        if operation == "claim":
            await registry.seat_claim(project, project, "smoke", principal=principal,
                                      credential=credential)
        elif operation == "role_grant":
            await registry.seat_claim(project, project, "smoke", role_grant=grant)
        elif operation in {"death_actor", "death_certifier"}:
            policy = inbox_authz.Decision(
                "/session/death", stale if operation == "death_actor" else harness.holder, "off",
            )
            certifier = harness.holder["name"] if operation == "death_actor" else stale
            await registry.death_certify(
                project, project, f"{project}-smoke", project, "smoke", "localhost",
                datetime.now(timezone.utc), "observed", True, certifier, authz=policy,
                credential=credential,
            )
        elif operation == "release":
            policy = inbox_authz.Decision("/session/release", stale, "off")
            await registry.seat_release(project, project, "performed", authz=policy)
        elif operation == "farewell":
            policy = inbox_authz.Decision("/memory/presence", principal, "off")
            await memory_service.presence_farewell(seat, project, authz=policy, session_nonce=nonce)
        elif operation == "change_home":
            await seat_homes.change_home(project, project, principal)
        elif operation == "issue":
            monkeypatch.setattr(settings, "session_keys", "on")
            stale = {**principal, "smoke_created_by": None, "smoke_expires_at": None}
            await credentials.issue(credential, stale, namespace, project, project)
        else:
            async with db_pool.acquire() as conn, conn.transaction():
                parent = await conn.fetchrow("SELECT * FROM principal_keys WHERE id = $1",
                                             credential.key_id)
                if operation == "prepare_mint":
                    await registry.prepare_session_mint(conn, parent, stale, project, project, nonce)
                elif operation in {"lock_principal", "mint_pending", "bind"}:
                    if operation == "lock_principal":
                        await credentials.lock_principal(conn, credential, stale, namespace)
                    elif operation == "mint_pending":
                        await credentials.mint_pending(conn, parent, stale, namespace, project, project)
                    else:
                        await credentials.bind(conn, child, stale, namespace, seat, nonce)
                else:
                    actor, holder = (stale, harness.holder) if operation == "record_grant_actor" else (
                        harness.holder, stale,
                    )
                    await role_mail.record_grant(
                        conn, role_mail.RoleGrant("pm", actor, credential), "test", holder,
                        parent, namespace, project, project, nonce,
                    )

    assert refused.value.status_code == 403
    assert refused.value.detail == {"code": "smoke_session_restricted"}
    assert await mutation_state(db_pool) == before


async def test_smoke_service_mint_refuses_expired_principal_without_sweep(
    db_pool, harness, monkeypatch,
):
    from server.services import cleanup_task, session_credentials

    monkeypatch.setattr(settings, "session_keys", "on")
    monkeypatch.setattr(settings, "session_keys_scope", "")
    monkeypatch.setattr(cleanup_task, "sweep_expired_smoke_principals",
                        lambda: asyncio.sleep(0, result=0))
    created = await harness.create_smoke()
    assert created.status_code == 201, created.text
    principal = await ps.get_principal_by_token(created.json()["raw_token"], record_usage=False)
    await db_pool.execute(
        "UPDATE principals SET smoke_expires_at = clock_timestamp() WHERE id = $1",
        principal["id"],
    )

    before = await mutation_state(db_pool)
    with pytest.raises(HTTPException) as refused:
        await session_credentials.issue(
            principal["_credential"], principal, settings.primary_namespace,
            principal["name"], principal["name"],
        )
    assert refused.value.status_code == 401
    assert (await ps.get_principal(principal["name"]))["active"]
    assert await mutation_state(db_pool) == before


@pytest.mark.parametrize("expiry_seconds", [0, 3600])
async def test_session_mint_rechecks_markers_at_insert(
    db_pool, harness, monkeypatch, expiry_seconds,
):
    from server.services import session_credentials, session_registry

    monkeypatch.setattr(settings, "session_keys", "on")
    monkeypatch.setattr(settings, "session_keys_scope", "")
    principal = await ps.get_principal_by_token(harness.holder_token, record_usage=False)
    prepare = session_registry.prepare_session_mint
    hash_token = ps._hash_token
    write_conn = None

    async def record_connection(conn, parent, principal, project, session_key, nonce):
        nonlocal write_conn
        write_conn = conn
        await prepare(conn, parent, principal, project, session_key, nonce)

    async def mark_before_insert(token):
        await write_conn.execute(
            "UPDATE principals SET smoke_created_by = $2, "
            "smoke_expires_at = clock_timestamp() + make_interval(secs => $3) WHERE id = $1",
            principal["id"], harness.owner["id"], expiry_seconds,
        )
        return await hash_token(token)

    monkeypatch.setattr(session_registry, "prepare_session_mint", record_connection)
    monkeypatch.setattr(ps, "_hash_token", mark_before_insert)
    before = await mutation_state(db_pool)
    with pytest.raises(HTTPException) as refused:
        await session_credentials.issue(
            principal["_credential"], principal, settings.primary_namespace,
            principal["name"], principal["name"],
        )
    assert refused.value.status_code == 401
    assert await mutation_state(db_pool) == before
