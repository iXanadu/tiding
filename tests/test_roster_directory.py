from datetime import datetime, timedelta, timezone

import pytest
import pytest_asyncio

from server.config import settings
from server.services.mail_signal import issue_signal, lookup_signal, revoke_signal
from server.services.memory_service import INBOX_NAMESPACE, INBOX_SCOPE
from server.services.principal_service import create_principal, get_principal

PREFIX = "directory-test-"
NAMES = ("hosted", "admin", "sender", "inactive", "seated", "old", "signal", "revoked")
ROLE = PREFIX + "role"


@pytest_asyncio.fixture
async def directory_data(db_pool, monkeypatch):
    monkeypatch.setattr(settings, "service_sender_principals", f" {PREFIX.upper()}SENDER ,")
    monkeypatch.setattr(settings, "inbox_authz_mode", "off")
    now = datetime.now(timezone.utc)
    newest = now - timedelta(days=1)
    older = now - timedelta(days=31)
    names = [PREFIX + name for name in NAMES]
    try:
        _, hosted_token = await create_principal(
            names[0], type="agent", read_namespaces=[INBOX_NAMESPACE],
            write_namespaces=[INBOX_NAMESPACE],
        )
        async with db_pool.acquire() as conn:
            await conn.executemany(
                "INSERT INTO principals (name, type, is_admin, active) VALUES ($1, 'agent', $2, $3)",
                [(PREFIX + name, name == "admin", name != "inactive") for name in NAMES[1:]],
            )
            await conn.execute(
                "INSERT INTO address_roles (role, holder) VALUES ($1, $2)", ROLE, names[0],
            )
            letters = [
                (name, older if name == PREFIX + "old" else newest)
                for name in names if name not in (PREFIX + "signal", PREFIX + "revoked")
            ] + [(ROLE, older), (ROLE, newest)]
            await conn.executemany(
                """
                INSERT INTO memories (namespace, scope, user_id, key, created_at, value)
                VALUES ($1, $2, $3, $3 || $4::timestamptz::text, $4, 'private text')
                """,
                [(INBOX_NAMESPACE, INBOX_SCOPE, name, stamp) for name, stamp in letters],
            )
            await conn.execute(
                """
                INSERT INTO memories (namespace, scope, user_id, project, key, value, metadata)
                VALUES ($1, 'seat', 'global', $2, $3, '', jsonb_build_object('claimant_principal', $4::text))
                """,
                INBOX_NAMESPACE, PREFIX + "project", "seat/" + PREFIX + "worker", PREFIX + "seated",
            )
        _, raw_signal = await issue_signal(PREFIX + "signal", PREFIX + "signal", None)
        polled = await lookup_signal(raw_signal)
        await issue_signal(PREFIX + "revoked", PREFIX + "revoked", None)
        await revoke_signal(PREFIX + "revoked")
        yield newest, polled["last_polled_at"], hosted_token
    finally:
        async with db_pool.acquire() as conn:
            await conn.execute("DELETE FROM mail_signal WHERE address LIKE $1", PREFIX + "%")
            await conn.execute("DELETE FROM address_roles WHERE role = $1", ROLE)
            await conn.execute("DELETE FROM memories WHERE user_id LIKE $1 OR project = $2",
                               PREFIX + "%", PREFIX + "project")
            await conn.execute("DELETE FROM seat_claimants WHERE project = $1", PREFIX + "project")
            await conn.execute("DELETE FROM principals WHERE name LIKE $1", PREFIX + "%")


@pytest.mark.parametrize("mode", ["off", "report"])
async def test_roster_directory_lists_roles_and_eligible_mailboxes(client, directory_data, monkeypatch, mode):
    newest, polled, _ = directory_data
    monkeypatch.setattr(settings, "inbox_authz_mode", mode)
    response = await client.post("/memory/roster", json={})
    assert response.status_code == 200
    directory = {row["address"]: row for row in response.json()["directory"]
                 if row["address"].startswith(PREFIX)}
    hosted = PREFIX + "hosted"
    signal = PREFIX + "signal"
    assert set(directory) == {ROLE, hosted, signal}
    for address, kind in [(ROLE, "role"), (hosted, "mailbox")]:
        assert directory[address] == {
            "address": address, "kind": kind, "holder": hosted,
            "last_mail_at": newest.isoformat().replace("+00:00", "Z"),
        }
    assert directory[signal] == {
        "address": signal, "kind": "mailbox", "holder": signal, "last_mail_at": None,
        "last_read_at": polled.isoformat().replace("+00:00", "Z"),
    }


async def test_roster_directory_requires_inbox_namespace_read(client, directory_data, monkeypatch):
    _, token = await create_principal(PREFIX + "no-inbox", type="agent", read_namespaces=["other"])
    monkeypatch.setattr(settings, "require_auth", True)
    response = await client.post("/memory/roster", json={}, headers={"Authorization": f"Bearer {token}"})
    assert response.status_code == 200
    assert response.json()["directory"] == []


@pytest.mark.parametrize("holds_mailbox", [False, True], ids=["ordinary-caller", "holder"])
async def test_roster_directory_respects_address_access_in_enforce_mode(
    client, directory_data, monkeypatch, holds_mailbox,
):
    newest, _, token = directory_data
    if not holds_mailbox:
        _, token = await create_principal(PREFIX + "reader", type="agent", read_namespaces=[INBOX_NAMESPACE])
    monkeypatch.setattr(settings, "require_auth", True)
    monkeypatch.setattr(settings, "inbox_authz_mode", "enforce")
    response = await client.post("/memory/roster", json={}, headers={"Authorization": f"Bearer {token}"})
    assert response.status_code == 200
    directory = {row["address"]: row for row in response.json()["directory"]
                 if row["address"].startswith(PREFIX)}
    hosted = PREFIX + "hosted"
    signal = PREFIX + "signal"
    last_mail = newest.isoformat().replace("+00:00", "Z") if holds_mailbox else None
    assert directory == {
        ROLE: {"address": ROLE, "kind": "role", "holder": hosted, "last_mail_at": last_mail},
        hosted: {"address": hosted, "kind": "mailbox", "holder": hosted, "last_mail_at": last_mail},
        signal: {"address": signal, "kind": "mailbox", "holder": signal, "last_mail_at": None},
    }


@pytest.mark.parametrize("filter_", [{"project": PREFIX + "project"}, {"channel": "#example"}])
async def test_roster_directory_is_omitted_for_scoped_requests(client, directory_data, filter_):
    response = await client.post("/memory/roster", json=filter_)
    assert response.status_code == 200
    assert "directory" not in response.json()


@pytest.mark.parametrize("mode", ["off", "report", "enforce"])
@pytest.mark.parametrize("session_keys", ["off", "on"])
async def test_claim_stamps_directory_principal(
    client, db_pool, directory_data, monkeypatch, mode, session_keys,
):
    _, _, token = directory_data
    monkeypatch.setattr(settings, "require_auth", True)
    monkeypatch.setattr(settings, "inbox_authz_mode", mode)
    monkeypatch.setattr(settings, "session_keys", session_keys)
    monkeypatch.setattr(settings, "session_keys_scope", "")
    hosted = PREFIX + "hosted"
    principal = await get_principal(hosted)
    headers = {"Authorization": f"Bearer {token}"}
    project = PREFIX + "project"
    body = {"project": project, "provider": "codex", "session_key": "test-slot",
            "session_nonce": "test-process", "preferred_seat": PREFIX + "chair"}

    async def listed_as_mailbox():
        response = await client.post("/memory/roster", json={}, headers=headers)
        assert response.status_code == 200, response.text
        return any(row["address"] == hosted and row["kind"] == "mailbox"
                   for row in response.json()["directory"])

    assert await listed_as_mailbox()
    for claim_fields in ({}, {}, {"preferred_seat": PREFIX + "new-chair", "runtime_seat": True}):
        claim = body | claim_fields
        response = await client.post("/session/claim", json=claim, headers=headers)
        if claim.get("runtime_seat") and session_keys == "on":
            assert response.status_code == 409, response.text
            assert response.json()["detail"]["code"] == "session_key_reseat_forbidden"
            continue
        assert response.status_code == 200, response.text
        seat = response.json()["seat"]
        assert seat == claim["preferred_seat"]
        assert not await listed_as_mailbox()
        assert await db_pool.fetchval(
            """SELECT metadata->>'claimant_principal_id' FROM memories
               WHERE scope = 'seat' AND project = $1 AND key = $2""",
            project, f"seat/{seat}",
        ) == principal["id"]
        if raw_token := response.json().get("raw_token"):
            headers = {"Authorization": f"Bearer {raw_token}"}
