import json
from types import SimpleNamespace
from uuid import uuid4

import pytest
import pytest_asyncio

from server.config import settings
from server.routers.principals import OWNER_REQUIRED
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
                "OR namespace IN ($2, $3)", pattern, old, new,
            )
            await conn.execute(
                "DELETE FROM audit_log WHERE principal_id IN "
                "(SELECT id FROM principals WHERE name LIKE $1)", pattern,
            )
            await conn.execute("DELETE FROM request_log WHERE principal LIKE $1", pattern)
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
        "principal_aliases": "alias LIKE $1",
        "principal_keys": "principal_id IN (SELECT id FROM principals WHERE name LIKE $1)",
        "memories": "namespace LIKE $1 OR user_id LIKE $1 OR key LIKE 'seat/' || $1",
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


EXPECTED_COUNTS = {
    "principals": 2, "principal_aliases": 1, "memories": 2, "live_seats": 1,
    "seat_claimants": 2, "mail_signal": 1, "address_roles": 2,
    "address_role_history": 3, "audit_log": 1,
}


async def test_dry_run_reports_counts_and_changes_nothing(client, db_pool, mailbox):
    await seed(client, db_pool, mailbox)
    before = await snapshot(db_pool, mailbox)
    response = await rename(client, mailbox, dry_run=True)
    assert response.status_code == 200, response.text
    assert response.json() == {
        "status": "ok", "dry_run": True, "old_name": mailbox.old, "new_name": mailbox.new,
        "counts": EXPECTED_COUNTS, "other_principals_with_namespace_grants": [mailbox.peer],
    }
    assert await snapshot(db_pool, mailbox) == before


async def test_failed_audit_rolls_back_every_table(client, db_pool, mailbox, monkeypatch):
    await seed(client, db_pool, mailbox)
    before = await snapshot(db_pool, mailbox)

    async def fail_audit(conn, *args):
        assert await conn.fetchval(
            "SELECT name FROM principals WHERE id = $1", mailbox.principals["old"]["id"],
        ) == mailbox.new
        raise RuntimeError("injected audit failure")

    monkeypatch.setattr(principal_rename, "write_audit", fail_audit)
    with pytest.raises(RuntimeError, match="injected audit failure"):
        await rename(client, mailbox)
    assert await snapshot(db_pool, mailbox) == before


@pytest.mark.parametrize("conflict", [
    "principal_name_conflict", "principal_alias_conflict",
    "address_role_conflict", "memory_namespace_conflict",
])
async def test_conflicts_are_typed_and_leave_state_unchanged(client, db_pool, mailbox, conflict):
    box = mailbox
    if conflict == "principal_name_conflict":
        await ps.create_principal(box.new, "human")
    elif conflict == "principal_alias_conflict":
        await ps.add_alias(box.peer, box.new.upper(), "test")
    elif conflict == "address_role_conflict":
        await address_roles.assign(box.new, box.peer)
    else:
        await db_pool.execute("""
            INSERT INTO memories (namespace, key, scope, user_id, value)
            SELECT name, 'collision', 'shared', $1, name
            FROM unnest(ARRAY[$1::text, $2]) AS name
        """, box.old, box.new)
    before = await snapshot(db_pool, box)
    for dry_run in (True, False):
        response = await rename(client, box, dry_run=dry_run)
        assert response.status_code == 409, response.text
        assert response.json() == {"detail": {"code": conflict}}
    assert await snapshot(db_pool, box) == before


async def test_admin_and_protected_name_checks(client, mailbox, monkeypatch):
    box = mailbox
    monkeypatch.setattr(settings, "require_auth", False)
    assert (await rename(client, box, caller=None)).status_code == 401
    assert (await rename(client, box, caller="peer")).status_code == 403
    monkeypatch.setattr(settings, "owner_principal_name", box.owner)
    monkeypatch.setattr(settings, "owner_relay_principals", f"{box.old},{box.new}")
    denied = await rename(client, box)
    assert denied.json() == {"detail": OWNER_REQUIRED}
    assert denied.status_code == 403
    monkeypatch.setattr(settings, "owner_relay_principals", box.new)
    denied = await rename(client, box, dry_run=True)
    assert denied.json() == {"detail": OWNER_REQUIRED}
    assert denied.status_code == 403
    monkeypatch.setattr(settings, "owner_relay_principals", box.old)
    denied = await rename(client, box)
    assert denied.json() == {"detail": OWNER_REQUIRED}
    assert denied.status_code == 403
    allowed = await rename(client, box, caller="owner")
    assert allowed.status_code == 200, allowed.text


async def send(client, box, sender, address):
    response = await client.post("/memory/send", headers=box.headers[sender], json={
        "from_": getattr(box, sender), "to": address, "body": "rename mail", "intent": "action",
    })
    assert response.status_code == 200, response.text
    return response.json()["id"]


async def inbox(client, box, current, addresses):
    response = await client.post("/memory/inbox", headers=box.headers["old"], json={
        "listen_set": addresses, "reader_identity": current,
    })
    assert response.status_code == 200, response.text
    return response.json()


async def test_rename_updates_tables_and_preserves_credentials_and_mail(
    client, db_pool, mailbox, monkeypatch,
):
    box = mailbox
    signal = await seed(client, db_pool, box)
    host = "@example-host"
    old_bare = await send(client, box, "peer", box.old)
    old_qualified = await send(client, box, "peer", box.old + host)
    sent = await send(client, box, "old", box.peer)
    before = await snapshot(db_pool, box)

    response = await rename(client, box, new=f" {box.new.upper()} ")
    assert response.status_code == 200, response.text
    assert response.json()["counts"] == EXPECTED_COUNTS
    after = await snapshot(db_pool, box)

    expected_principal = box.principals["old"]["id"]
    principal = next(row for row in after["principals"] if row["id"] == expected_principal)
    assert principal["name"] == box.new
    assert after["principal_keys"] == before["principal_keys"]
    for name in (box.new, box.peer):
        row = next(row for row in after["principals"] if row["name"] == name)
        assert row["read_namespaces"] == [INBOX_NAMESPACE, box.new]
        assert row["write_namespaces"] == [box.new]
    old_mail = {row["key"]: row for row in before["memories"] if row["scope"] == "inbox"}
    assert len(old_mail) == 3
    assert old_mail[sent]["metadata"]["from_principal"] == box.old
    assert {row["key"]: row for row in after["memories"] if row["scope"] == "inbox"} == old_mail
    memory = next(row for row in after["memories"] if row["key"] == "sample")
    assert memory["namespace"] == box.new
    seat = next(row for row in after["memories"] if row["scope"] == "seat")
    assert seat["metadata"] == {"claimant_principal": box.new, "host": "example-host"}
    assert {(row["claimant"], row["mail_blocked"], row["host"]) for row in after["seat_claimants"]} == {
        (box.new, True, "example-host"), (box.new, False, "example-host"),
    }
    assert len(after["mail_signal"]) == 1
    assert after["mail_signal"][0] == {
        **before["mail_signal"][0], "address": box.new, "principal": box.new,
    }
    assert [(row["role"], row["holder"]) for row in after["address_roles"]] == [(box.role, box.new)]
    assert {(row["role"], row["holder"]) for row in after["address_role_history"]
            if row["ended_at"] is None} == {(box.role, box.new)}
    alias, = after["principal_aliases"]
    assert (alias["alias"], alias["source"], alias["principal_id"]) == (box.old, "rename", expected_principal)
    audit, = [row for row in after["audit_log"] if row["action"] == "principal.rename"]
    assert audit["principal_id"] == box.principals["admin"]["id"]
    assert audit["target_principal_id"] == expected_principal
    assert json.loads(audit["detail"]) == {
        "by": box.admin, "old_name": box.old, "new_name": box.new, "counts": EXPECTED_COUNTS,
        "other_principals_with_namespace_grants": [box.peer],
    }

    whoami = await client.get("/whoami", headers=box.headers["old"])
    assert whoami.status_code == 200
    assert whoami.json()["name"] == box.new
    assert set(whoami.json()["listen_set"]) == {box.new, box.old, box.role}
    for caller in ("old", "peer"):
        read = await client.post("/memory/get", headers=box.headers[caller], json={
            "namespace": box.new, "key": "sample", "user_id": box.old, "scope": "shared",
        })
        assert read.status_code == 200, read.text
        assert read.json()["memory"]["value"] == "original memory"

    new_bare = await send(client, box, "peer", box.new)
    new_qualified = await send(client, box, "peer", box.new + host)
    still_old = await send(client, box, "peer", box.old)
    listing = await inbox(client, box, box.new, [box.new, box.new + host, box.peer])
    assert {row["id"] for row in listing["messages"]} == {
        old_bare, old_qualified, new_bare, new_qualified, still_old, sent,
    }
    with monkeypatch.context() as disabled:
        disabled.setattr(settings, "inbox_authz_mode", "off")
        listing = await inbox(client, box, box.new, [box.new, box.new + host])
        assert {row["id"] for row in listing["messages"]} == {
            old_bare, old_qualified, new_bare, new_qualified, still_old,
        }
    poll = await client.get(signal)
    assert poll.status_code == 200, poll.text
    assert poll.json()["pending"] == 5

    response = await client.request(
        "DELETE", f"/admin/principals/{box.new}/aliases", headers=box.headers["admin"],
        json={"alias": box.old, "source": "rename"},
    )
    assert response.status_code == 200, response.text
    await send(client, box, "peer", box.old + host)
    listing = await inbox(client, box, box.new, [box.new, box.new + host, box.old, box.old + host])
    assert set(listing["refused_addresses"]) == {box.old, box.old + host}
    assert {row["id"] for row in listing["messages"]} == {new_bare, new_qualified}
    assert (await client.get(signal)).json()["pending"] == 2


async def test_rename_round_trip_removes_the_consumed_alias(client, db_pool, mailbox):
    box = mailbox
    signal = await seed(client, db_pool, box)
    await address_roles.unassign(box.new)
    before = await snapshot(db_pool, box)
    old_mail = await send(client, box, "peer", box.old)
    assert (await rename(client, box)).status_code == 200
    await send(client, box, "peer", box.new)

    response = await rename(client, box, old=box.new, new=box.old, keep_alias=False)
    assert response.status_code == 200, response.text
    assert response.json()["counts"]["principal_aliases"] == 1
    after = await snapshot(db_pool, box)
    for table in ("principal_aliases", "principal_keys", "seat_claimants", "mail_signal"):
        assert after[table] == before[table]
    assert [row for row in after["memories"] if row["scope"] != "inbox"] == before["memories"]
    assert [(row["role"], row["holder"]) for row in after["address_roles"]] == [(box.role, box.old)]
    for row in after["principals"]:
        original = next(p for p in before["principals"] if p["id"] == row["id"])
        assert {k: v for k, v in row.items() if k != "updated_at"} == {
            k: v for k, v in original.items() if k != "updated_at"
        }
    assert [row["id"] for row in (await inbox(client, box, box.old, [box.old]))["messages"]] == [old_mail]
    assert (await client.get(signal)).json()["pending"] == 1
    whoami = await client.get("/whoami", headers=box.headers["old"])
    assert whoami.json()["name"] == box.old
