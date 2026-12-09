import bcrypt
import pytest
import pytest_asyncio
from fastapi import HTTPException

from server.config import settings
from server.routers.principals import (
    OWNER_REQUIRED,
    _require_owner_for_protected_principal,
)
from server.services import principal_service as ps


PREFIX = "owner-protect-test-"
OWNER = PREFIX + "owner"
ALIAS = PREFIX + "alias"
ADMIN = PREFIX + "admin"
OTHER = PREFIX + "other"
SIGNAL = PREFIX + "signal"


@pytest_asyncio.fixture
async def admins(db_pool, monkeypatch):
    monkeypatch.setattr(settings, "require_auth", True)
    monkeypatch.setattr(settings, "owner_principal_name", OWNER)
    monkeypatch.setattr(settings, "owner_relay_principals", "")

    async def hash_token(token):
        return bcrypt.hashpw(ps._bcrypt_input(token), bcrypt.gensalt(rounds=4)).decode()

    monkeypatch.setattr(ps, "_hash_token", hash_token)
    try:
        _, owner_token = await ps.create_principal(name=OWNER, type="agent", is_admin=True)
        _, admin_token = await ps.create_principal(name=ADMIN, type="agent", is_admin=True)
        await ps.create_principal(name=OTHER, type="human")
        await ps.add_alias(OWNER, ALIAS, "test")
        yield (
            {"Authorization": f"Bearer {owner_token}"},
            {"Authorization": f"Bearer {admin_token}"},
        )
    finally:
        async with db_pool.acquire() as conn, conn.transaction():
            await conn.execute("DELETE FROM mail_signal WHERE address LIKE $1", PREFIX + "%")
            await conn.execute("DELETE FROM request_log WHERE principal LIKE $1", PREFIX + "%")
            await conn.execute(
                "DELETE FROM audit_log WHERE principal_id IN "
                "(SELECT id FROM principals WHERE name LIKE $1)",
                PREFIX + "%",
            )
            await conn.execute("DELETE FROM principals WHERE name LIKE $1", PREFIX + "%")


def assert_owner_required(response):
    assert response.status_code == 403
    assert response.json() == {"detail": OWNER_REQUIRED}


def test_protected_principal_check_normalizes_name_and_caller(monkeypatch):
    monkeypatch.setattr(settings, "owner_principal_name", OWNER)
    name = f" {OWNER.upper()} "
    with pytest.raises(HTTPException) as denied:
        _require_owner_for_protected_principal(name, {"name": ADMIN})
    assert (denied.value.status_code, denied.value.detail) == (403, OWNER_REQUIRED)
    _require_owner_for_protected_principal(name, {"name": f" {OWNER.upper()} "})


async def test_create_principal_reserves_protected_alias(client, admins):
    owner, admin = admins
    for name in (ALIAS, f" {ALIAS.title()} "):
        denied = await client.post(
            "/admin/principals", headers=admin, json={"name": name, "type": "human"},
        )
        assert_owner_required(denied)
    allowed = await client.post(
        "/admin/principals", headers=owner, json={"name": ALIAS, "type": "human"},
    )
    assert allowed.status_code == 200
    assert allowed.json()["principal"]["name"] == ALIAS
    ordinary = await client.post(
        "/admin/principals", headers=admin,
        json={"name": PREFIX + "new", "type": "human"},
    )
    assert ordinary.status_code == 200


@pytest.mark.parametrize("field", ["from_principal", "to_principal", "address", "principal"])
async def test_admin_mutations_check_each_protected_name(client, admins, field):
    owner, admin = admins
    await ps.create_principal(name=ALIAS, type="human")
    if field in ("from_principal", "to_principal"):
        path = "/admin/estate/transfer"
        body = {"from_principal": ADMIN, "to_principal": OTHER}
    else:
        path = "/admin/signal"
        body = {"address": SIGNAL, "principal": OTHER}

    targets = (OWNER, ALIAS, f" {OWNER.title()} ")
    if field == "address":
        targets = (OWNER, ALIAS, f" {ALIAS.title()}@node ")
    for index, target in enumerate(targets):
        payload = {**body, field: target}
        if field == "principal":
            payload["address"] = f"{SIGNAL}-{index}"
        denied = await client.post(path, headers=admin, json=payload)
        assert_owner_required(denied)
        allowed = await client.post(path, headers=owner, json=payload)
        assert allowed.status_code == 200, allowed.text

    ordinary = await client.post(path, headers=admin, json=body)
    assert ordinary.status_code == 200, ordinary.text


@pytest.mark.parametrize("address", [OWNER, ALIAS, f"{ALIAS.title()}@node"])
async def test_revoke_checks_protected_address(client, admins, address):
    owner, admin = admins
    issued = await client.post(
        "/admin/signal", headers=owner, json={"address": address, "principal": OTHER},
    )
    assert issued.status_code == 200
    path = f"/admin/signal/{address}"
    assert_owner_required(await client.delete(path, headers=admin))
    revoked = await client.delete(path, headers=owner)
    assert revoked.status_code == 200
    assert revoked.json()["revoked"] == 1


@pytest.mark.parametrize("principal", [OWNER, ALIAS])
async def test_signal_rotation_and_revoke_check_existing_principal(client, admins, principal):
    owner, admin = admins
    await ps.create_principal(name=ALIAS, type="human")
    path = "/admin/signal"
    issued = await client.post(
        path, headers=owner, json={"address": SIGNAL, "principal": principal},
    )
    assert issued.status_code == 200
    replacement = {"address": SIGNAL, "principal": OTHER}
    assert_owner_required(await client.post(path, headers=admin, json=replacement))
    revoke_path = f"{path}/{SIGNAL}"
    assert_owner_required(await client.delete(revoke_path, headers=admin))

    listing = await client.get(path, headers=admin)
    assert listing.status_code == 200
    assert [row["id"] for row in listing.json()["signals"] if row["address"] == SIGNAL] == [
        issued.json()["signal"]["id"],
    ]
    rotated = await client.post(path, headers=owner, json=replacement)
    assert rotated.status_code == 200
    assert rotated.json()["signal"]["principal"] == OTHER
    revoked = await client.delete(revoke_path, headers=owner)
    assert revoked.status_code == 200
    assert revoked.json()["revoked"] == 1

    assert (await client.post(path, headers=admin, json=replacement)).status_code == 200
    ordinary = await client.delete(revoke_path, headers=admin)
    assert ordinary.status_code == 200
    assert ordinary.json()["revoked"] == 1
