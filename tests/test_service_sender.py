import json
import logging
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest

from server.config import settings
from server.services.memory_service import INBOX_NAMESPACE
from server.services.principal_service import create_principal


pytestmark = pytest.mark.asyncio


@pytest.fixture
async def sender(client, db_pool, monkeypatch):
    name = f"svc-test-{uuid4().hex[:12]}"
    recipient = f"{name}-recipient"
    names = []

    async def make_principal(suffix="", *, is_admin=False, read=True):
        principal_name = name + suffix
        _, token = await create_principal(
            name=principal_name, type="agent", is_admin=is_admin,
            read_namespaces=[INBOX_NAMESPACE] if read else [],
            write_namespaces=[INBOX_NAMESPACE],
        )
        names.append(principal_name)
        return {"Authorization": f"Bearer {token}"}

    monkeypatch.setattr(settings, "owner_principal_name", "svc-test-owner")
    monkeypatch.setattr(settings, "owner_relay_principals", "")
    monkeypatch.setattr(settings, "service_sender_principals", f" , {name.upper()} , , ")
    try:
        yield name, recipient, make_principal
    finally:
        async with db_pool.acquire() as conn:
            await conn.execute("DELETE FROM principals WHERE name = ANY($1::text[])", names)
            await conn.execute("DELETE FROM memories WHERE user_id = $1", recipient)


@pytest.mark.parametrize("require_auth", [False, True], ids=["enrichment", "enforcement"])
async def test_service_sender_routes(client, sender, monkeypatch, require_auth):
    monkeypatch.setattr(settings, "require_auth", require_auth)
    name, recipient, make_principal = sender
    headers = await make_principal()
    for method, path, body in [
        ("POST", "/memory/send", {"to": recipient, "body": "Service notice"}),
        ("POST", "/memory/wake", {"to": recipient, "ref": "huddle/test"}),
        ("POST", "/session/seats", {"session_key": name}),
        ("GET", "/whoami", None),
        ("GET", "/health", None),
    ]:
        response = await client.request(method, path, headers=headers, json=body)
        assert response.is_success, (path, response.text)
        if path == "/health":
            assert name not in response.text
            assert "service_sender" not in response.text

    for method, path in [
        ("POST", "/memory/get"),
        ("POST", "/memory/set"),
        ("POST", "/memory/search"),
        ("POST", "/memory/inbox"),
        ("POST", f"/memory/inbox/{uuid4()}/ack"),
        ("POST", "/session/claim"),
        ("GET", "/admin/stats"),
        ("GET", "/memory/send"),
        ("POST", "/memory/send/"),
        ("POST", "/health"),
    ]:
        response = await client.request(method, path, headers=headers, follow_redirects=False)
        assert response.status_code == 403, (path, response.text)
        assert "service-sender" in response.json()["detail"]


async def test_service_sender_fences_admin_and_redacts_path(client, sender, caplog):
    name, _, make_principal = sender
    headers = await make_principal(is_admin=True)
    response = await client.post("/memory/signal/example-secret", headers=headers)
    assert response.status_code == 403
    assert "service-sender" in response.json()["detail"]
    warnings = [message for message in caplog.messages if "SERVICE-SENDER refused" in message]
    assert len(warnings) == 1
    assert name in warnings[0]
    assert "example-secret" not in warnings[0]


async def test_service_sender_leaves_unlisted_and_empty_config_unrestricted(client, sender, monkeypatch):
    _, _, make_principal = sender
    listed = await make_principal()
    unlisted = await make_principal("-peer")
    body = {"namespace": INBOX_NAMESPACE, "key": "svc-test-probe"}
    response = await client.post("/memory/get", headers=unlisted, json=body)
    assert response.is_success, response.text

    monkeypatch.setattr(settings, "service_sender_principals", "")
    response = await client.post("/memory/get", headers=listed, json=body)
    assert response.is_success, response.text


@pytest.mark.parametrize("require_auth", [False, True], ids=["enrichment", "enforcement"])
@pytest.mark.parametrize("sender_names", ["", " , ", "svc-test-sender"], ids=["empty", "blank", "configured"])
async def test_exempt_service_sender_lookup_failure(client, monkeypatch, caplog, require_auth, sender_names):
    monkeypatch.setattr(settings, "require_auth", require_auth)
    monkeypatch.setattr(settings, "service_sender_principals", sender_names)
    token = "example-bearer"
    lookup = AsyncMock(side_effect=RuntimeError(token))
    monkeypatch.setattr("server.auth.get_principal_by_token", lookup)

    response = await client.get("/static/dashboard.css", headers={"Authorization": f"Bearer {token}"})

    assert response.status_code == 200
    warnings = [record.getMessage() for record in caplog.records
                if record.name == "server.auth" and record.levelno == logging.WARNING]
    if settings.service_sender_names:
        lookup.assert_awaited_once_with(token, record_usage=False)
        assert len(warnings) == 1
        assert "SERVICE-SENDER lookup failed" in warnings[0]
        assert token not in warnings[0]
    else:
        lookup.assert_not_awaited()
        assert not warnings


async def test_exempt_service_sender_fence_does_not_update_unlisted_key(client, sender, db_pool):
    name, _, make_principal = sender
    listed = await make_principal()
    unlisted = await make_principal("-peer")

    response = await client.get("/static/dashboard.css", headers=listed)
    assert response.status_code == 403
    assert response.json()["detail"] == "Route forbidden by the service-sender rule."

    response = await client.get("/static/dashboard.css", headers=unlisted)
    assert response.status_code == 200
    async with db_pool.acquire() as conn:
        last_used = await conn.fetchval(
            """SELECT k.last_used_at FROM principal_keys k
               JOIN principals p ON p.id = k.principal_id
               WHERE p.name = $1 AND k.name = 'default'""",
            name + "-peer",
        )
    assert last_used is None


async def test_service_sender_intersects_owner_relay(client, sender, monkeypatch):
    name, recipient, make_principal = sender
    headers = await make_principal()
    monkeypatch.setattr(settings, "owner_relay_principals", name)

    for method, path, body in [
        ("POST", "/memory/send", {"to": recipient, "body": "Relay notice"}),
        ("GET", "/health", None),
    ]:
        response = await client.request(method, path, headers=headers, json=body)
        assert response.is_success, (path, response.text)

    for method, path, detail in [
        ("POST", "/memory/inbox", "service-sender"),
        ("POST", "/memory/roster", "service-sender"),
        ("POST", "/memory/wake", "relays the owner's mail"),
        ("POST", "/session/seats", "relays the owner's mail"),
        ("GET", "/whoami", "relays the owner's mail"),
    ]:
        response = await client.request(method, path, headers=headers)
        assert response.status_code == 403, (path, response.text)
        assert detail in response.json()["detail"]


async def test_service_sender_mail_keeps_namespace_and_authorship_checks(
    client, sender, db_pool, monkeypatch,
):
    name, recipient, make_principal = sender
    headers = await make_principal()
    missing_read = await make_principal("-write-only", read=False)
    monkeypatch.setattr(settings, "require_auth", True)
    monkeypatch.setattr(settings, "service_sender_principals", f"{name},{name}-write-only")
    body = {"to": recipient, "body": "Service notice", "from_": "Service label",
            "relayed_from": settings.owner_principal_name}

    response = await client.post("/memory/send", headers=missing_read, json=body)
    assert response.status_code == 403
    assert "service-sender" not in response.json()["detail"]

    response = await client.post("/memory/send", headers=headers, json=body)
    assert response.is_success, response.text
    assert any("relayed_from" in warning and "IGNORED" in warning
               for warning in response.json()["recipient_warnings"])
    async with db_pool.acquire() as conn:
        metadata = await conn.fetchval(
            "SELECT metadata FROM memories WHERE scope = 'inbox' AND key = $1",
            response.json()["id"],
        )
    if isinstance(metadata, str):
        metadata = json.loads(metadata)
    assert metadata["from"] == "Service label"
    assert metadata["from_principal"] == name
    assert metadata.get("relayed_from") is None
    assert not metadata.get("authority")
