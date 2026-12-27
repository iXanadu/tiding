import json
from types import SimpleNamespace
from uuid import uuid4

import pytest
import pytest_asyncio

from server.config import settings
from server.services import address_roles, mail_signal, principal_rename
from server.services import principal_service as ps
from server.services.memory_service import INBOX_NAMESPACE


@pytest_asyncio.fixture
async def mailbox(db_pool, monkeypatch):
    monkeypatch.setattr(settings, "require_auth", True)
    monkeypatch.setattr(settings, "inbox_authz_mode", "enforce")
    monkeypatch.setattr(settings, "owner_principal_name", "")
    monkeypatch.setattr(mail_signal, "MIN_POLL_INTERVAL_S", 0)
    prefix = f"rename-{uuid4().hex[:8]}-"
    names = {label: prefix + label for label in ("old", "new", "owner", "admin", "peer", "role")}
    old, new = names["old"], names["new"]
    headers = {}
    principals = {}
    try:
        for label in ("old", "owner", "admin", "peer"):
            grants = [INBOX_NAMESPACE]
            writes = []
            if label in ("old", "peer"):
                grants.append(old)
                writes.append(old)
            principal, token = await ps.create_principal(
                names[label], "agent", is_admin=label in ("owner", "admin"),
                read_namespaces=grants, write_namespaces=writes,
            )
            headers[label] = {"Authorization": f"Bearer {token}"}
            principals[label] = principal
        yield SimpleNamespace(**names, prefix=prefix, headers=headers, principals=principals)
    finally:
        pattern = prefix + "%"
        async with db_pool.acquire() as conn, conn.transaction():
            await conn.execute("DELETE FROM address_role_history WHERE role LIKE $1", pattern)
            await conn.execute("DELETE FROM address_roles WHERE role LIKE $1", pattern)
            await conn.execute("DELETE FROM mail_signal WHERE address LIKE $1", pattern)
            await conn.execute("DELETE FROM seat_claimants WHERE seat LIKE $1", pattern)
            await conn.execute(
                "DELETE FROM memories WHERE user_id LIKE $1 OR key LIKE 'seat/' || $1 "
                "OR project LIKE $1 OR namespace IN ($2, $3)", pattern, old, new,
            )
            await conn.execute(
                "DELETE FROM audit_log WHERE principal_id IN "
                "(SELECT id FROM principals WHERE name LIKE $1)", pattern,
            )
            await conn.execute("DELETE FROM request_log WHERE principal LIKE $1", pattern)
            await conn.execute("DELETE FROM lesson_reads WHERE principal LIKE $1", pattern)
            await conn.execute("DELETE FROM principals WHERE name LIKE $1", pattern)
        address_roles.invalidate_cache()


async def rename(client, box, *, old=None, new=None, caller="admin", **options):
    return await client.post(
        f"/admin/principals/{old or box.old}/rename", headers=box.headers.get(caller),
        json={"new_name": new or box.new, "dry_run": False, **options},
    )


async def seed(client, pool, box):
    await pool.execute("""
        INSERT INTO memories (namespace, key, scope, user_id, value)
        VALUES ($1, 'sample', 'shared', $1, 'original memory')
    """, box.old)
    await pool.execute("""
        INSERT INTO memories (namespace, key, scope, project, value, metadata)
        VALUES ($1, 'seat/' || $2, 'seat', $2, '', jsonb_build_object(
            'claimant_principal', $3::text, 'host', 'example-host'))
    """, INBOX_NAMESPACE, box.prefix + "active-seat", box.old)
    await pool.execute("""
        INSERT INTO seat_claimants (namespace, seat, project, claimant, host, mail_blocked)
        VALUES ($1, $2, $2, $3, 'example-host', true)
    """, INBOX_NAMESPACE, box.prefix + "past-seat", box.old)
    await address_roles.assign(box.new, box.old)
    await address_roles.assign(box.role, box.old)
    response = await client.post("/admin/signal", headers=box.headers["admin"], json={"address": box.old})
    assert response.status_code == 200, response.text
    return response.json()["path"]


async def snapshot(pool, box):
    filters = {
        "principals": "name LIKE $1",
        "principal_aliases": "lower(alias) LIKE $1",
        "principal_keys": "principal_id IN (SELECT id FROM principals WHERE name LIKE $1)",
        "memories": "namespace LIKE $1 OR user_id LIKE $1 OR key LIKE 'seat/' || $1 OR project LIKE $1",
        "seat_claimants": "seat LIKE $1",
        "mail_signal": "address LIKE $1",
        "address_roles": "role LIKE $1",
        "address_role_history": "role LIKE $1",
        "audit_log": "principal_id IN (SELECT id FROM principals WHERE name LIKE $1)",
    }
    result = {}
    for table, predicate in filters.items():
        record = "to_jsonb(t)"
        if table == "principal_keys":
            record += " - 'last_used_at'"
        result[table] = [
            json.loads(row["data"]) for row in await pool.fetch(
                f"SELECT ({record})::text AS data FROM {table} t WHERE {predicate} ORDER BY data",
                box.prefix + "%",
            )
        ]
    return result


@pytest.mark.parametrize("dry_run", [True, False])
@pytest.mark.parametrize("keep_alias", [True, False])
async def test_rename_refuses_before_invoking_service(
    client, db_pool, mailbox, monkeypatch, dry_run, keep_alias,
):
    await seed(client, db_pool, mailbox)
    before = await snapshot(db_pool, mailbox)

    async def unexpected(*args, **kwargs):
        pytest.fail("disabled rename endpoint called the service")

    monkeypatch.setattr(principal_rename, "rename", unexpected)
    response = await rename(client, mailbox, dry_run=dry_run, keep_alias=keep_alias)
    assert response.status_code == 409
    assert response.json() == {"detail": {"code": "rename_unavailable"}}
    assert await snapshot(db_pool, mailbox) == before


async def test_rename_still_requires_an_admin(client, mailbox, monkeypatch):
    monkeypatch.setattr(settings, "require_auth", False)
    assert (await rename(client, mailbox, caller=None)).status_code == 401
    assert (await rename(client, mailbox, caller="peer")).status_code == 403


@pytest.mark.parametrize("dry_run", [True, False])
async def test_service_refuses_rename_before_authorizing(dry_run):
    async def unexpected(*args, **kwargs):
        pytest.fail("disabled rename service called the authorizer")

    with pytest.raises(principal_rename.Conflict, match="^rename_unavailable$"):
        await principal_rename.rename(
            "old", "new", dry_run=dry_run, keep_alias=True,
            actor={"is_admin": True}, authorize=unexpected,
        )


async def send(client, box, sender, address):
    response = await client.post("/memory/send", headers=box.headers[sender], json={
        "from_": getattr(box, sender), "to": address, "body": "rename mail", "intent": "action",
    })
    assert response.status_code == 200, response.text
    return response.json()["id"]


@pytest.mark.parametrize("source", ["rename", "legacy"])
async def test_alias_reserves_spelling_against_principal_creation_and_other_aliases(
    client, db_pool, mailbox, monkeypatch, source,
):
    box = mailbox
    caller = "admin"
    alias = box.prefix + "previous"
    await ps.add_alias(box.old, alias, source)
    before = await snapshot(db_pool, box)
    requests = [
        ("/admin/principals", {"name": alias.upper(), "type": "human"}),
        (f"/admin/principals/{box.peer}/aliases", {"alias": alias, "source": source}),
        (f"/admin/principals/{box.peer}/aliases", {"alias": alias.upper(), "source": "other"}),
    ]
    for path, payload in requests:
        response = await client.post(path, headers=box.headers[caller], json=payload)
        assert response.status_code == 409, response.text
        assert response.json() == {"detail": {"code": "principal_alias_conflict"}}
        assert await snapshot(db_pool, box) == before


async def test_legacy_listen_alias_still_reads_current_mail(client, mailbox):
    box = mailbox
    alias = box.prefix + "legacy"
    await ps.add_alias(box.old, alias.upper(), "legacy")
    host = "@example-host"
    message_id = await send(client, box, "admin", box.old + host)

    response = await client.post("/memory/inbox", headers=box.headers["old"], json={
        "listen_set": [alias + host], "reader_identity": box.old,
    })

    assert response.status_code == 200, response.text
    assert {row["id"] for row in response.json()["messages"]} == {message_id}
