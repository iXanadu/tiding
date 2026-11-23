"""Authenticated inbound authorization tests."""

from datetime import datetime, timezone
from uuid import uuid4

import pytest
import pytest_asyncio

from server.config import settings
from server.services import principal_service
from server.services.session_registry import seat_claim


@pytest_asyncio.fixture
async def secured_inbox(client, db_pool, monkeypatch):
    monkeypatch.setattr(settings, "require_auth", True)
    monkeypatch.setattr(settings, "inbox_authz_mode", "enforce")
    prefix = f"authz-{uuid4().hex[:10]}"
    namespace = settings.primary_namespace
    actors = {}
    for role in ("holder", "peer", "reader", "admin"):
        name = f"{prefix}-{role}"
        _, token = await principal_service.create_principal(
            name, "agent", is_admin=role == "admin",
            read_namespaces=[namespace],
            write_namespaces=[] if role == "reader" else [namespace],
        )
        actors[role] = {"Authorization": f"Bearer {token}"}
    try:
        yield client, prefix, actors
    finally:
        async with db_pool.acquire() as conn:
            await conn.execute("DELETE FROM principals WHERE name = ANY($1)", [
                f"{prefix}-{role}" for role in actors
            ])
            await conn.execute("DELETE FROM memories WHERE project = $1 OR user_id LIKE $2",
                               prefix, prefix + "%")
            await conn.execute("DELETE FROM seat_claimants WHERE project = $1", prefix)


def claim_data(project):
    return {"session_key": f"{project}-key", "session_nonce": f"{project}-nonce",
            "project": project, "provider": "codex", "host": f"{project}-host",
            "preferred_seat": f"{project}-seat"}


async def claim(client, headers, data):
    response = await client.post("/session/claim", headers=headers, json=data)
    assert response.status_code == 200, response.text
    return response.json()["seat"]


def assert_refusal(response, reason):
    assert response.status_code == 403, response.text
    assert response.json()["detail"] == {"code": reason}


@pytest.mark.asyncio
async def test_legacy_seat_attests_only_with_both_credentials(secured_inbox, db_pool, caplog):
    client, project, actors = secured_inbox
    data = claim_data(project)
    await seat_claim(**data)
    denied = await client.post("/session/claim", headers=actors["peer"],
                              json=dict(data, session_nonce="different-nonce"))
    assert_refusal(denied, "seat_claimant_required")
    with caplog.at_level("INFO", logger="server.services.session_registry"):
        seat = await claim(client, actors["holder"], data)
    assert "seat_claimant_recorded" in caplog.text
    assert seat in caplog.text
    assert await db_pool.fetchval(
        "SELECT claimant FROM seat_claimants WHERE project = $1 AND seat = $2",
        project, seat,
    ) == f"{project}-holder"


@pytest.mark.asyncio
async def test_seat_credentials_and_release_are_principal_scoped(secured_inbox, db_pool):
    client, project, actors = secured_inbox
    data = claim_data(project)
    seat = await claim(client, actors["holder"], data)
    listing = await client.post("/session/seats", headers=actors["peer"], json={"project": project})
    assert listing.status_code == 200, listing.text
    assert listing.json()["seats"][0]["session_key"] is None
    listing = await client.post("/session/seats", headers=actors["holder"], json={"project": project})
    assert listing.json()["seats"][0]["session_key"] == data["session_key"]
    release = {k: data[k] for k in ("project", "session_key", "session_nonce")}
    response = await client.post("/session/release", headers=actors["peer"], json=release)
    assert_refusal(response, "seat_claimant_required")
    response = await client.post("/session/release", headers=actors["holder"], json=release)
    assert response.json()["released"] == seat
    assert await db_pool.fetchval(
        "SELECT claimant FROM seat_claimants WHERE project = $1 AND seat = $2",
        project, seat,
    ) == f"{project}-holder"


@pytest.mark.asyncio
async def test_death_requires_write_holder_and_current_nonce(secured_inbox):
    client, project, actors = secured_inbox
    data = claim_data(project)
    seat = await claim(client, actors["holder"], data)
    cert = {k: data[k] for k in ("project", "provider", "session_key", "session_nonce")}
    cert.update(seat=seat, died_at=datetime.now(timezone.utc).isoformat())
    for role, reason in (("reader", "seat_write_required"), ("peer", "seat_claimant_required")):
        response = await client.post("/session/death", headers=actors[role], json=cert)
        assert_refusal(response, reason)
    for payload in ({k: v for k, v in cert.items() if k != "session_nonce"},
                    dict(cert, session_nonce="another-nonce")):
        response = await client.post("/session/death", headers=actors["admin"], json=payload)
        assert_refusal(response, "seat_occupant_mismatch")
    response = await client.post("/session/death", headers=actors["admin"], json=cert)
    assert response.status_code == 200, response.text
