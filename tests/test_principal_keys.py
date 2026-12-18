import asyncio
import json
from uuid import uuid4

import asyncpg
import bcrypt
import pytest
import pytest_asyncio

from server import db
from server.config import settings
from server.services import principal_service as ps


def bearer(token):
    return {"Authorization": f"Bearer {token}"}


@pytest_asyncio.fixture
async def principals(db_pool, monkeypatch):
    prefix = f"key-test-{uuid4().hex[:8]}"
    monkeypatch.setattr(settings, "require_auth", True)
    monkeypatch.setattr(settings, "request_log_enabled", True)

    async def hash_fixture(token):
        return bcrypt.hashpw(ps._bcrypt_input(token), bcrypt.gensalt(rounds=4)).decode()

    monkeypatch.setattr(ps, "_hash_token", hash_fixture)

    async def create(suffix, **kwargs):
        return await ps.create_principal(name=f"{prefix}-{suffix}", type="agent", **kwargs)

    yield create
    async with db_pool.acquire() as conn, conn.transaction():
        await conn.execute(
            """
            DELETE FROM audit_log WHERE target_principal_id IN (
                SELECT id FROM principals WHERE name LIKE $1
            )
            """,
            prefix + "%",
        )
        await conn.execute("DELETE FROM request_log WHERE principal LIKE $1", prefix + "%")
        await conn.execute("DELETE FROM principals WHERE name LIKE $1", prefix + "%")


async def test_named_key_lifecycle(client, db_pool, principals, caplog):
    admin, admin_token = await principals("admin", is_admin=True)
    principal, default = await principals("agent", read_namespaces=["sample"])
    root = f"/admin/principals/{principal['name']}"
    admin_headers = bearer(admin_token)

    issued = await client.post(f"{root}/keys", headers=admin_headers, json={"name": "workstation"})
    assert issued.status_code == 200
    assert issued.headers["cache-control"] == "no-store"
    named = issued.json()["raw_token"]
    assert issued.json()["key"]["last_used_at"] is None
    assert (await client.post(f"{root}/keys", headers=admin_headers,
                              json={"name": "workstation"})).status_code == 409

    for key_name, raw in (("default", default), ("workstation", named)):
        response = await client.get("/whoami", headers={**bearer(raw), "x-engram-key": "client-label"})
        assert response.status_code == 200
        body = response.json()
        assert body["name"] == principal["name"] and body["key_name"] == key_name
        assert body["read_namespaces"] == ["sample"] and body["is_admin"] is False
        assert "keys" not in body

    listing = await client.get(f"{root}/keys", headers=admin_headers)
    assert listing.status_code == 200
    keys = listing.json()["keys"]
    assert [k["name"] for k in keys] == ["default", "workstation"]
    for key in keys:
        assert set(key) == {"name", "created_at", "last_used_at", "active"}
        assert key["last_used_at"] >= key["created_at"] and key["active"]

    await client.get("/whoami", headers=bearer(named))
    listing = (await client.get(f"{root}/keys", headers=admin_headers)).json()
    assert listing["keys"][1]["last_used_at"] > keys[1]["last_used_at"]

    rotated = await client.post(f"{root}/keys/workstation/rotate", headers=admin_headers)
    assert rotated.status_code == 200
    rotated_token = rotated.json()["raw_token"]
    assert (await client.get("/whoami", headers=bearer(named))).status_code == 401
    assert (await client.get("/whoami", headers=bearer(rotated_token))).status_code == 200

    regenerated = await client.post(f"{root}/token", headers=admin_headers)
    assert regenerated.status_code == 200
    replacement_default = regenerated.json()["raw_token"]
    assert (await client.get("/whoami", headers=bearer(default))).status_code == 401
    assert (await client.get("/whoami", headers=bearer(rotated_token))).status_code == 200

    revoked = await client.delete(f"{root}/keys/workstation", headers=admin_headers)
    assert revoked.status_code == 200 and revoked.json()["active"] is False
    assert (await client.delete(f"{root}/keys/workstation", headers=admin_headers)).status_code == 404
    assert (await client.post(f"{root}/keys/workstation/rotate", headers=admin_headers)).status_code == 404
    assert (await client.get("/whoami", headers=bearer(rotated_token))).status_code == 401
    assert (await client.get("/whoami", headers=bearer(replacement_default))).status_code == 200

    reissued = await client.post(f"{root}/keys", headers=admin_headers, json={"name": "workstation"})
    assert reissued.status_code == 200
    active_token = reissued.json()["raw_token"]
    keys = (await client.get(f"{root}/keys", headers=admin_headers)).json()["keys"]
    assert [(k["name"], k["active"]) for k in keys] == [
        ("default", True), ("workstation", False), ("workstation", True),
    ]
    assert (await client.get("/whoami", headers=bearer(rotated_token))).status_code == 401

    assert (await client.delete(root, headers=admin_headers)).status_code == 200
    for token in (replacement_default, active_token):
        assert (await client.get("/whoami", headers=bearer(token))).status_code == 401
    assert (await client.patch(root, headers=admin_headers, json={"active": True})).status_code == 200
    assert (await client.get("/whoami", headers=bearer(active_token))).status_code == 200
    assert (await client.get("/whoami", headers=bearer(rotated_token))).status_code == 401

    async with db_pool.acquire() as conn:
        audit = await conn.fetch(
            "SELECT action, detail::text FROM audit_log WHERE target_principal_id = $1",
            principal["id"],
        )
        request_rows = await conn.fetch(
            "SELECT principal_key FROM request_log WHERE principal = $1 AND path = '/whoami'",
            principal["name"],
        )
        verifiers = await conn.fetch(
            "SELECT token_lookup, token_hash FROM principal_keys WHERE principal_id = $1",
            principal["id"],
        )
    by_action = {}
    for row in audit:
        detail = json.loads(row["detail"])
        if "key_name" in detail:
            by_action.setdefault(row["action"], set()).add(detail["key_name"])
            assert detail["target"] == principal["name"]
            assert detail["by"] == admin["name"] and detail["actor_key"] == "default"
    assert by_action == {
        "principal.key_issue": {"workstation"}, "principal.key_rotate": {"workstation"},
        "principal.key_revoke": {"workstation"}, "principal.token_regenerate": {"default"},
        "principal.key_list": {"default", "workstation"},
    }
    assert {row["principal_key"] for row in request_rows} == {"default", "workstation"}
    observable = str(listing) + str(audit) + str(request_rows) + caplog.text
    for token in (default, named, rotated_token, replacement_default, active_token, admin_token):
        assert token not in observable
    for verifier in verifiers:
        assert verifier["token_lookup"] not in observable
        assert verifier["token_hash"] not in observable


async def test_key_admin_gate_scoping_and_input(client, principals):
    _, admin = await principals("admin", is_admin=True)
    agent, token = await principals("agent")
    other, _ = await principals("other")
    own_path = f"/admin/principals/{agent['name']}"
    other_path = f"/admin/principals/{other['name']}"
    admin_headers = bearer(admin)
    for method, suffix in (("GET", "/keys"), ("POST", "/keys"),
                           ("POST", "/keys/laptop/rotate"), ("DELETE", "/keys/laptop")):
        for root in (own_path, other_path):
            response = await client.request(method, root + suffix, headers=bearer(token),
                                            json={"name": "laptop"} if suffix == "/keys" else None)
            assert response.status_code == 403

    for name in ("Laptop", ".", "../laptop", "laptop/child", "é", "a" * 64, "", "default"):
        response = await client.post(f"{own_path}/keys", headers=admin_headers, json={"name": name})
        assert response.status_code == 422

    issued = await client.post(f"{own_path}/keys", headers=admin_headers, json={"name": "laptop"})
    assert issued.status_code == 200
    assert (await client.delete(f"{other_path}/keys/laptop", headers=admin_headers)).status_code == 404
    assert (await client.post(f"{other_path}/keys/laptop/rotate", headers=admin_headers)).status_code == 404
    assert (await client.post(f"{own_path}/keys/default/rotate", headers=admin_headers)).status_code == 422
    invalid = await client.patch(own_path, headers=admin_headers, json={"token": token, "active": False})
    assert invalid.status_code == 422 and token not in invalid.text
    assert (await client.get("/whoami", headers=bearer(token))).status_code == 200
    response = await client.get("/whoami", headers=bearer(issued.json()["raw_token"]))
    assert response.status_code == 200 and response.json()["name"] == agent["name"]


async def test_only_owner_changes_protected_keys_and_named_keys_keep_standing(
    client, db_pool, monkeypatch, principals,
):
    owner, owner_token = await principals("owner", is_admin=True)
    relay, _ = await principals("relay", is_admin=True, write_namespaces=["fleet"])
    _, admin_token = await principals("admin", is_admin=True)
    monkeypatch.setattr(settings, "owner_principal_name", owner["name"])
    monkeypatch.setattr(settings, "owner_relay_principals", relay["name"])
    for target in (owner, relay):
        root = f"/admin/principals/{target['name']}"
        issued = await client.post(f"{root}/keys", headers=bearer(owner_token), json={"name": "laptop"})
        assert issued.status_code == 200
        for method, suffix, body in (
            ("POST", "/keys", {"name": "extra"}), ("POST", "/token", None),
            ("POST", "/keys/laptop/rotate", None), ("DELETE", "/keys/laptop", None),
        ):
            response = await client.request(method, root + suffix, headers=bearer(admin_token), json=body)
            assert response.status_code == 403
        assert (await client.get(f"{root}/keys", headers=bearer(admin_token))).status_code == 200

        new = issued.json()["raw_token"]
        who = await client.get("/whoami", headers=bearer(new))
        if target is relay:
            assert who.status_code == 403
            continue
        assert who.status_code == 200 and who.json()["is_admin"] is True
        response = await client.post("/memory/send", headers=bearer(new), json={
            "to": owner["name"], "body": "fixture owner message",
        })
        assert response.status_code == 200
        try:
            inbox = await client.post("/memory/inbox", headers=bearer(new), json={
                "listen_set": [owner["name"]], "unread_only": False,
            })
            assert inbox.status_code == 200
            message = next(m for m in inbox.json()["messages"] if m["body"] == "fixture owner message")
            assert message["from_principal"] == owner["name"] and message["owner_message"] is True
        finally:
            async with db_pool.acquire() as conn:
                await conn.execute(
                    "DELETE FROM memories WHERE namespace = 'fleet' AND scope = 'inbox' AND user_id = $1",
                    owner["name"],
                )


async def test_concurrent_key_operations_conflict(client, monkeypatch, principals):
    _, admin = await principals("admin", is_admin=True)
    principal, _ = await principals("agent")
    root = f"/admin/principals/{principal['name']}/keys"
    headers = bearer(admin)
    assert (await client.post(root, headers=headers, json={"name": "laptop"})).status_code == 200

    generate = ps.generate_token
    entered, proceed = asyncio.Event(), asyncio.Event()

    async def held_generation():
        entered.set()
        await proceed.wait()
        return await generate()

    monkeypatch.setattr(ps, "generate_token", held_generation)
    first = asyncio.create_task(client.post(f"{root}/laptop/rotate", headers=headers))
    try:
        await asyncio.wait_for(entered.wait(), timeout=5)
        for method, path, body in (
            ("POST", f"{root}/laptop/rotate", None),
            ("DELETE", f"{root}/laptop", None),
            ("POST", root, {"name": "laptop"}),
        ):
            conflict = await asyncio.wait_for(client.request(method, path, headers=headers, json=body), timeout=5)
            assert conflict.status_code == 409
    finally:
        proceed.set()
        winner = await first
    assert winner.status_code == 200
    assert (await client.get("/whoami", headers=bearer(winner.json()["raw_token"]))).status_code == 200


async def test_duplicate_supplied_token_rolls_back_principal(client, principals):
    _, admin = await principals("admin", is_admin=True)
    original, token = await principals("original", token=f"external-{uuid4().hex}")
    clone_name = original["name"] + "-clone"
    response = await client.post("/admin/principals", headers=bearer(admin), json={
        "name": clone_name, "type": "agent", "token": token,
    })
    assert response.status_code == 409 and token not in response.text
    assert await ps.get_principal(clone_name) is None
    assert (await ps.get_principal_by_token(token))["name"] == original["name"]

    refused = await client.post("/admin/principals", headers=bearer(admin), json={
        "name": clone_name, "type": "agent", "token": admin,
    })
    assert refused.status_code == 422 and refused.json()["detail"]["code"] == "raw_token_refused"


async def test_non_owner_cannot_create_protected_relay_with_a_key(client, monkeypatch, principals):
    owner, _ = await principals("owner", is_admin=True)
    _, admin = await principals("admin", is_admin=True)
    relay = owner["name"] + "-relay"
    monkeypatch.setattr(settings, "owner_principal_name", owner["name"])
    monkeypatch.setattr(settings, "owner_relay_principals", relay)
    response = await client.post("/admin/principals", headers=bearer(admin), json={
        "name": relay, "type": "agent",
    })
    assert response.status_code == 403
    assert await ps.get_principal(relay) is None


@pytest.mark.parametrize("protect_relay", [False, True], ids=["owner", "relay"])
async def test_non_owner_cannot_create_tokenless_protected_principal(
    client, monkeypatch, principals, protect_relay,
):
    admin, token = await principals("admin", is_admin=True)
    owner_name = admin["name"] + "-owner"
    relay_name = admin["name"] + "-relay"
    monkeypatch.setattr(settings, "owner_principal_name", owner_name)
    monkeypatch.setattr(settings, "owner_relay_principals", relay_name)
    name = relay_name if protect_relay else owner_name

    response = await client.post("/admin/principals", headers=bearer(token), json={
        "name": name.upper(), "type": "human",
    })
    assert response.status_code == 403
    assert await ps.get_principal(name) is None


@pytest.mark.parametrize("protect_relay", [False, True], ids=["owner", "relay"])
async def test_non_owner_cannot_reactivate_protected_principal(
    client, monkeypatch, principals, protect_relay,
):
    owner, owner_token = await principals("owner", is_admin=True)
    relay, relay_token = await principals("relay")
    _, admin_token = await principals("admin", is_admin=True)
    monkeypatch.setattr(settings, "owner_principal_name", owner["name"])
    monkeypatch.setattr(settings, "owner_relay_principals", relay["name"])
    name = (relay if protect_relay else owner)["name"]
    path = f"/admin/principals/{name}"

    assert (await client.delete(path, headers=bearer(owner_token))).status_code == 200
    response = await client.patch(path, headers=bearer(admin_token), json={"active": True})
    assert response.status_code == 403
    assert (await ps.get_principal(name))["active"] is False
    assert await ps.get_principal_by_token(relay_token if protect_relay else owner_token) is None

    if protect_relay:
        response = await client.patch(path, headers=bearer(owner_token), json={"active": True})
        assert response.status_code == 200 and response.json()["active"] is True
        assert (await ps.get_principal_by_token(relay_token))["name"] == name


async def stored_principal_state(db_pool, name):
    async with db_pool.acquire() as conn:
        principal = await conn.fetchrow("SELECT * FROM principals WHERE name = $1", name)
        keys = await conn.fetch(
            "SELECT * FROM principal_keys WHERE principal_id = $1 ORDER BY id", principal["id"],
        )
        aliases = await conn.fetch(
            "SELECT * FROM principal_aliases WHERE principal_id = $1 ORDER BY id", principal["id"],
        )
    return principal, keys, aliases


@pytest_asyncio.fixture
async def protected_principals(monkeypatch, principals):
    owner, owner_token = await principals("owner", is_admin=True)
    relay, _ = await principals("relay", is_admin=True)
    _, admin_token = await principals("admin", is_admin=True)
    agent, _ = await principals("agent", is_admin=True)
    monkeypatch.setattr(settings, "owner_principal_name", owner["name"])
    monkeypatch.setattr(settings, "owner_relay_principals", relay["name"])
    return owner["name"], relay["name"], agent["name"], bearer(owner_token), bearer(admin_token)


@pytest.mark.parametrize(
    ("method", "suffix", "body"),
    [
        pytest.param("PATCH", "", {"active": True}, id="reactivate"),
        pytest.param("PATCH", "", {"active": False}, id="disable"),
        pytest.param("PATCH", "", {"is_admin": False}, id="admin"),
        pytest.param("PATCH", "", {"password": "placeholder-password"}, id="password"),
        pytest.param("PATCH", "", {"read_namespaces": ["sample"]}, id="read-grants"),
        pytest.param("PATCH", "", {"write_namespaces": ["sample"]}, id="write-grants"),
        pytest.param("DELETE", "", None, id="delete"),
        pytest.param("POST", "/token", None, id="default-token"),
        pytest.param("POST", "/keys", {"name": "phone"}, id="issue-key"),
        pytest.param("POST", "/keys/laptop/rotate", None, id="rotate-key"),
        pytest.param("DELETE", "/keys/laptop", None, id="revoke-key"),
        pytest.param("POST", "/aliases", None, id="add-alias"),
        pytest.param("DELETE", "/aliases", None, id="remove-alias"),
    ],
)
@pytest.mark.parametrize("target_kind", ["owner-alias", "relay-name"])
async def test_protected_principal_mutations(
    client, db_pool, protected_principals, target_kind, method, suffix, body,
):
    owner, relay, agent, owner_headers, admin_headers = protected_principals
    target = owner if target_kind == "owner-alias" else relay
    target_alias = f"{target}-nickname"
    await ps.add_alias(target, target_alias, "test")
    path_name = target_alias if target_kind == "owner-alias" else target
    root = "/admin/principals/"
    for name in (target, agent):
        if suffix.startswith("/keys/laptop"):
            await ps.issue_key(await ps.get_principal(name), "laptop", None)
        if method == "DELETE" and suffix == "/aliases":
            await ps.add_alias(name, f"{name}-extra", "test")
    target_body = {"alias": f"{target}-extra", "source": "test"} if suffix == "/aliases" else body
    control_body = {"alias": f"{agent}-extra", "source": "test"} if suffix == "/aliases" else body

    path = root + f"%20{path_name.upper()}%20" + suffix
    before = await stored_principal_state(db_pool, target)
    denied = await client.request(method, path, headers=admin_headers, json=target_body)
    assert await stored_principal_state(db_pool, target) == before
    assert denied.status_code == 403

    allowed = await client.request(method, path, headers=owner_headers, json=target_body)
    assert allowed.status_code == 200
    control = await client.request(method, root + agent + suffix, headers=admin_headers, json=control_body)
    assert control.status_code == 200


@pytest.mark.parametrize("target_kind", ["owner", "inactive-relay"])
@pytest.mark.parametrize("alias_kind", ["name", "existing-alias", "alias-variant"])
async def test_protected_alias_values(
    client, db_pool, protected_principals, target_kind, alias_kind,
):
    owner, relay, agent, owner_headers, admin_headers = protected_principals
    target = owner if target_kind == "owner" else relay
    if target_kind == "inactive-relay":
        await ps.deactivate_principal(relay)
    alias = f"{target}-nickname"
    await ps.add_alias(target, alias, "test")
    bodies = {
        "name": {"alias": f" {target.upper()} ", "source": "test"},
        "existing-alias": {"alias": alias, "source": "test"},
        "alias-variant": {"alias": f" {alias.upper()} ", "source": "other"},
    }
    path = f"/admin/principals/{agent}/aliases"
    protected_before = await stored_principal_state(db_pool, target)
    agent_before = await stored_principal_state(db_pool, agent)

    denied = await client.post(path, headers=admin_headers, json=bodies[alias_kind])
    assert await stored_principal_state(db_pool, target) == protected_before
    assert await stored_principal_state(db_pool, agent) == agent_before
    assert denied.status_code == 403

    allowed = await client.post(path, headers=owner_headers, json=bodies[alias_kind])
    assert allowed.status_code == 200
    assert allowed.json()["principal_id"] == str(agent_before[0]["id"])
    control = await client.post(path, headers=admin_headers, json={
        "alias": f"{agent}-nickname", "source": "test",
    })
    assert control.status_code == 200


async def test_protected_principals_in_open_mode(client, db_pool, monkeypatch, protected_principals):
    owner, _, agent, owner_headers, _ = protected_principals
    monkeypatch.setattr(settings, "require_auth", False)
    root = "/admin/principals"
    owner_path = f"{root}/{owner}"
    before = await stored_principal_state(db_pool, owner)
    create = await client.post(root, json={"name": owner, "type": "human"})
    patch = await client.patch(owner_path, json={"read_namespaces": ["sample"]})
    assert create.status_code == patch.status_code == 403
    assert create.json() == patch.json()
    assert await stored_principal_state(db_pool, owner) == before
    assert (await client.get(owner_path)).status_code == 200
    assert (await client.get(f"{owner_path}/keys")).status_code == 200
    body = {"read_namespaces": ["sample"]}
    assert (await client.patch(owner_path, headers=owner_headers, json=body)).status_code == 200
    assert (await client.patch(f"{root}/{agent}", json=body)).status_code == 200


async def test_principal_patch_cannot_rename_to_a_protected_name(client, monkeypatch, principals):
    admin, admin_token = await principals("admin", is_admin=True)
    name = admin["name"] + "-relay"
    monkeypatch.setattr(settings, "owner_principal_name", admin["name"] + "-owner")
    monkeypatch.setattr(settings, "owner_relay_principals", name)

    response = await client.patch(f"/admin/principals/{admin['name']}", headers=bearer(admin_token), json={
        "name": name, "active": False,
    })
    assert response.status_code == 422
    assert await ps.get_principal(name) is None
    assert (await ps.get_principal(admin["name"]))["active"] is True


@pytest.mark.parametrize("action", ["revoke", "rotate"])
async def test_migration_is_idempotent_and_cannot_restore_retired_default(client, db_pool, principals, action):
    _, admin = await principals("admin", is_admin=True)
    name = f"key-migrate-{uuid4().hex[:8]}"
    token = "fixture-migration-token"
    lookup = ps._token_lookup(token)
    hashed = await ps._hash_token(token)
    try:
        async with db_pool.acquire() as conn:
            principal_id = await conn.fetchval(
                "INSERT INTO principals (name, type, token_lookup, token_hash) "
                "VALUES ($1, 'agent', $2, $3) RETURNING id", name, lookup, hashed,
            )
            await conn.execute(db._render_migrate_sql())
            await conn.execute(db._render_migrate_sql())
            keys = await conn.fetch(
                "SELECT name, token_hash, token_lookup FROM principal_keys WHERE principal_id = $1",
                principal_id,
            )
            legacy = await conn.fetchrow(
                "SELECT token_hash, token_lookup FROM principals WHERE id = $1", principal_id,
            )
        assert [tuple(key) for key in keys] == [("default", hashed, lookup)]
        assert tuple(legacy) == (None, None)
        assert (await client.get("/whoami", headers=bearer(token))).status_code == 200
        principal_path = f"/admin/principals/{name}"
        if action == "revoke":
            result = await client.delete(f"{principal_path}/keys/default", headers=bearer(admin))
        else:
            result = await client.post(f"{principal_path}/token", headers=bearer(admin))
        assert result.status_code == 200
        async with db_pool.acquire() as conn:
            await conn.execute(
                "UPDATE principals SET token_hash = $2, token_lookup = $3 WHERE id = $1",
                principal_id, hashed, lookup,
            )
            await conn.execute(db._render_migrate_sql())
            assert await conn.fetchval("SELECT count(*) FROM principal_keys WHERE principal_id = $1", principal_id) == 1
            legacy = await conn.fetchrow(
                "SELECT token_hash, token_lookup FROM principals WHERE id = $1", principal_id,
            )
        assert tuple(legacy) == (None, None)
        assert (await client.get("/whoami", headers=bearer(token))).status_code == 401
        assert (await ps.get_principal(name))["has_token"] is (action == "rotate")
        if action == "rotate":
            replacement = await client.get("/whoami", headers=bearer(result.json()["raw_token"]))
            assert replacement.status_code == 200
    finally:
        async with db_pool.acquire() as conn:
            await conn.execute(
                "DELETE FROM audit_log WHERE target_principal_id = (SELECT id FROM principals WHERE name = $1)",
                name,
            )
            await conn.execute("DELETE FROM request_log WHERE principal = $1", name)
            await conn.execute("DELETE FROM principals WHERE name = $1", name)


async def test_legacy_migration_duplicate_lookup_refuses_atomically(db_pool):
    names = ("key-legacy-a", "key-legacy-b", "key-legacy-c")
    raw = "fixture-duplicated-secret"
    lookup = ps._token_lookup(raw)
    async with db_pool.acquire() as conn:
        tx = conn.transaction()
        await tx.start()
        try:
            await conn.execute(
                """
                INSERT INTO principals (name, type, token_lookup, token_hash)
                SELECT name, 'agent', CASE WHEN ord < 3 THEN $2 ELSE $3 END, 'fixture-verifier'
                FROM unnest($1::text[]) WITH ORDINALITY AS names(name, ord)
                """,
                names, lookup, ps._token_lookup("fixture-distinct"),
            )
            with pytest.raises(asyncpg.RaiseError) as error:
                async with conn.transaction():
                    await conn.execute(db._render_migrate_sql())
            message = str(error.value)
            assert all(name in message for name in names[:2])
            assert names[2] not in message and raw not in message and lookup not in message
            assert not await conn.fetchval(
                """
                SELECT EXISTS (
                    SELECT 1 FROM principal_keys k JOIN principals p ON p.id = k.principal_id
                    WHERE p.name = ANY($1::text[])
                )
                """,
                names,
            )
        finally:
            await tx.rollback()


@pytest.mark.parametrize("known_lookup", [False, True])
async def test_legacy_lookup_conflicts_fail_closed(db_pool, principals, known_lookup):
    names = ("key-legacy-null-a", "key-legacy-null-b")
    token = "legacy-fixture-shared-token"
    try:
        async with db_pool.acquire() as conn:
            await conn.executemany(
                "INSERT INTO principals (name, type, token_hash, token_lookup) VALUES ($1, 'agent', $2, $3)",
                [(names[0], await ps._hash_token(token), None),
                 (names[1], await ps._hash_token(token), ps._token_lookup(token) if known_lookup else None)],
            )
            await conn.execute(db._render_migrate_sql())
            if known_lookup:
                await conn.execute(
                    "UPDATE principal_keys SET active = FALSE "
                    "WHERE principal_id = (SELECT id FROM principals WHERE name = $1)",
                    names[1],
                )
        assert await ps.get_principal_by_token(token) is None
        async with db_pool.acquire() as conn:
            assert await conn.fetchval(
                """
                SELECT k.token_lookup FROM principal_keys k JOIN principals p ON p.id = k.principal_id
                WHERE p.name = $1
                """,
                names[0],
            ) is None
    finally:
        async with db_pool.acquire() as conn:
            await conn.execute("DELETE FROM principals WHERE name = ANY($1::text[])", names)


@pytest_asyncio.fixture
async def key_admin(client, principals):
    _, token = await principals("operator", is_admin=True)
    actor, raw = await principals("delegate")
    response = await client.patch(
        f"/admin/principals/{actor['name']}", headers=bearer(token), json={"is_key_admin": True},
    )
    assert response.status_code == 200
    assert (await client.get("/whoami", headers=bearer(raw))).json()["is_key_admin"] is True
    return actor, bearer(raw), bearer(token)


async def test_key_admin_grant(client, key_admin):
    actor, headers, admin = key_admin
    assert actor["is_key_admin"] is False
    path = f"/admin/principals/{actor['name']}"
    assert (await client.get(path, headers=admin)).json()["is_key_admin"] is True
    revoked = await client.patch(path, headers=admin, json={"is_key_admin": False})
    assert revoked.json()["is_key_admin"] is False
    assert (await client.get(path + "/keys", headers=headers)).status_code == 403


async def test_key_admin_ordinary_keys(client, db_pool, principals, key_admin):
    actor, headers, _ = key_admin
    target, _ = await principals("ordinary")
    path = f"/admin/principals/{target['name']}"
    assert (await client.post(path + "/keys", headers=headers, json={"name": "desk"})).status_code == 200
    listing = await client.get(path + "/keys", headers=headers)
    assert [k["name"] for k in listing.json()["keys"]] == ["default", "desk"]
    assert (await client.post(path + "/keys/desk/rotate", headers=headers)).status_code == 200
    assert (await client.delete(path + "/keys/desk", headers=headers)).status_code == 200
    assert (await client.post(path + "/token", headers=headers)).status_code == 200
    rows = await db_pool.fetch(
        "SELECT action, principal_id, detail::json->>'by' AS actor FROM audit_log WHERE target_principal_id = $1", target["id"],
    )
    assert {r["action"] for r in rows} == {
        "principal.key_issue", "principal.key_list", "principal.key_rotate",
        "principal.key_revoke", "principal.token_regenerate",
    }
    assert all(str(r["principal_id"]) == actor["id"] and r["actor"] == actor["name"] for r in rows)


@pytest.mark.parametrize("kind", ["admin", "peer", "self", "owner", "relay", "owner-alias", "relay-alias"])
async def test_key_admin_denied_targets(client, db_pool, principals, key_admin, monkeypatch, kind):
    actor, headers, admin = key_admin
    target = actor if kind == "self" else (await principals("target", is_admin=kind == "admin"))[0]
    name = target["name"]
    if kind == "peer":
        await client.patch(f"/admin/principals/{name}", headers=admin, json={"is_key_admin": True})
    if kind.startswith(("owner", "relay")):
        monkeypatch.setattr(settings, "owner_principal_name", name if kind.startswith("owner") else "owner")
        monkeypatch.setattr(settings, "owner_relay_principals", name if kind.startswith("relay") else "")
    if kind.endswith("-alias"):
        await ps.add_alias(name, name + "-alias", "test")
        name = f"%20{name.upper()}-ALIAS%20"
    await ps.issue_key(target, "desk", None)
    path = f"/admin/principals/{name}"
    before = await stored_principal_state(db_pool, target["name"])
    for method, suffix, body in [
        ("GET", "/keys", None), ("POST", "/keys", {"name": "phone"}),
        ("POST", "/keys/desk/rotate", None), ("DELETE", "/keys/desk", None), ("POST", "/token", None),
    ]:
        response = await client.request(method, path + suffix, headers=headers, json=body)
        assert response.status_code == 403
    after = await stored_principal_state(db_pool, target["name"])
    if kind != "self":
        assert before == after
        return

    # Authentication updates the caller's last_used_at even on a denied request.
    def state(snapshot):
        row, keys, aliases = snapshot
        return row, [{k: v for k, v in key.items() if k != "last_used_at"} for key in keys], aliases

    assert state(before) == state(after)


def other_admin_routes():
    from server.main import app

    allowed = {
        ("GET", "/admin/principals/{name}/keys"),
        ("POST", "/admin/principals/{name}/keys"),
        ("POST", "/admin/principals/{name}/keys/{key_name}/rotate"),
        ("DELETE", "/admin/principals/{name}/keys/{key_name}"),
        ("POST", "/admin/principals/{name}/token"),
    }
    for route in app.routes:
        if route.path.startswith("/admin/"):
            for method in route.methods:
                if (method, route.path) not in allowed:
                    yield method, route.path.format(**dict.fromkeys(route.param_convertors, "ordinary"))


@pytest.mark.parametrize(("method", "path"), other_admin_routes())
async def test_key_admin_other_routes(client, key_admin, method, path):
    _, headers, _ = key_admin
    response = await client.request(method, path, headers=headers, json={"is_key_admin": True})
    assert response.status_code == 403


@pytest.mark.parametrize("role", ["is_admin", "is_key_admin"])
async def test_promotion_refuses_delegated_keys(client, db_pool, principals, key_admin, role):
    actor, delegate, admin = key_admin
    target, _ = await principals("ordinary")
    path = f"/admin/principals/{target['name']}"
    for key in ("desk", "mobile"):
        issued = await client.post(path + "/keys", headers=delegate, json={"name": key})
        assert issued.status_code == 200
    granted = await client.patch(
        f"/admin/principals/{actor['name']}", headers=admin, json={"is_admin": True},
    )
    assert granted.status_code == 200
    before = await stored_principal_state(db_pool, target["name"])
    response = await client.patch(path, headers=admin, json={role: True, "read_namespaces": ["sample"]})
    after = await stored_principal_state(db_pool, target["name"])
    identity = await client.get("/whoami", headers=bearer(issued.json()["raw_token"]))
    assert identity.status_code == 200
    assert (response.status_code, identity.json()[role]) == (409, False)
    assert before == after
    detail = response.json()["detail"].lower()
    assert all(word in detail for word in ("desk", "mobile", "rotate", "revoke"))
    assert "default" not in detail


@pytest.mark.parametrize("remedy", ["rotate", "revoke"])
async def test_promotion_after_admin_remedy(client, principals, key_admin, remedy):
    _, delegate, admin = key_admin
    target, _ = await principals("ordinary")
    path = f"/admin/principals/{target['name']}"
    rotated = await client.post(path + "/token", headers=delegate)
    assert rotated.status_code == 200
    blocked = await client.patch(path, headers=admin, json={"is_admin": True})
    assert blocked.status_code == 409
    assert "default" in blocked.json()["detail"]
    if remedy == "rotate":
        result = await client.post(path + "/token", headers=admin)
    else:
        result = await client.delete(path + "/keys/default", headers=admin)
    assert result.status_code == 200
    promoted = await client.patch(path, headers=admin, json={"is_admin": True})
    assert promoted.status_code == 200
    assert promoted.json()["is_admin"] is True
    assert (await client.get("/whoami", headers=bearer(rotated.json()["raw_token"]))).status_code == 401
