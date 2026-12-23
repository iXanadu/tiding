"""Bootstrap auto-seed tests."""

import pytest
from unittest.mock import patch, AsyncMock

from server.services import principal_service as ps


async def _cleanup_principal(name: str):
    pool = await ps.get_pool()
    async with pool.acquire() as conn:
        await conn.execute("DELETE FROM principals WHERE name = $1", name)


@pytest.mark.asyncio
async def test_bootstrap_creates_admin_when_enforced(db_pool):
    """When require_auth=true and no admins exist, _bootstrap_admin creates one."""
    try:
        with patch("server.main.settings") as mock_settings:
            mock_settings.require_auth = True
            mock_settings.api_token = "bootstrap-test-token"

            from server.main import _bootstrap_admin
            await _bootstrap_admin()

            principal = await ps.get_principal("_bootstrap")
            assert principal is not None
            assert principal["is_admin"] is True
            assert principal["type"] == "agent"

            # Verify the token works
            found = await ps.get_principal_by_token("bootstrap-test-token")
            assert found is not None
            assert found["name"] == "_bootstrap"
            assert found["key_name"] == "default"
    finally:
        await _cleanup_principal("_bootstrap")


@pytest.mark.asyncio
async def test_bootstrap_skips_when_admin_exists(db_pool):
    """When an admin already exists, _bootstrap_admin does nothing."""
    try:
        await ps.create_principal(
            name="existing-admin",
            type="agent",
            is_admin=True,
        )

        with patch("server.main.settings") as mock_settings:
            mock_settings.require_auth = True
            mock_settings.api_token = "should-not-be-used"

            from server.main import _bootstrap_admin
            await _bootstrap_admin()

            # _bootstrap should NOT have been created
            principal = await ps.get_principal("_bootstrap")
            assert principal is None
    finally:
        await _cleanup_principal("existing-admin")
        await _cleanup_principal("_bootstrap")


@pytest.mark.asyncio
async def test_bootstrap_idempotent(db_pool):
    """Running _bootstrap_admin twice doesn't error."""
    try:
        with patch("server.main.settings") as mock_settings:
            mock_settings.require_auth = True
            mock_settings.api_token = "idempotent-test-token"

            from server.main import _bootstrap_admin
            await _bootstrap_admin()
            # Run again — should catch UniqueViolation gracefully
            await _bootstrap_admin()

            principal = await ps.get_principal("_bootstrap")
            assert principal is not None
            assert principal["is_admin"] is True
    finally:
        await _cleanup_principal("_bootstrap")


@pytest.mark.asyncio
async def test_bootstrap_skips_when_not_enforced(db_pool):
    """When require_auth=false, _bootstrap_admin does nothing."""
    with patch("server.main.settings") as mock_settings:
        mock_settings.require_auth = False
        mock_settings.api_token = "some-token"

        from server.main import _bootstrap_admin
        await _bootstrap_admin()

        principal = await ps.get_principal("_bootstrap")
        assert principal is None


@pytest.mark.asyncio
async def test_bootstrap_skips_when_no_api_token(db_pool):
    """When no api_token is set, _bootstrap_admin does nothing."""
    with patch("server.main.settings") as mock_settings:
        mock_settings.require_auth = True
        mock_settings.api_token = ""

        from server.main import _bootstrap_admin
        await _bootstrap_admin()

        principal = await ps.get_principal("_bootstrap")
        assert principal is None


@pytest.mark.asyncio
async def test_retired_bootstrap_name_logs_recovery(db_pool, caplog):
    """BOOTSTRAP-COLLISION-1: a retired '_bootstrap' is not 'already there'."""
    try:
        await ps.create_principal(name="_bootstrap", type="agent", is_admin=False)
        with patch("server.main.settings") as mock_settings, \
                patch("server.services.principal_service.list_principals",
                      AsyncMock(return_value=[])):
            mock_settings.require_auth = True
            mock_settings.api_token = "collision-test-token"

            from server.main import _bootstrap_admin
            await _bootstrap_admin()

        assert (await ps.get_principal("_bootstrap"))["is_admin"] is False
        assert await ps.get_principal_by_token("collision-test-token") is None
        assert "UPDATE principals SET name = '_bootstrap-retired'" in caplog.text
    finally:
        await _cleanup_principal("_bootstrap")


@pytest.mark.asyncio
async def test_bootstrap_name_held_as_alias_logs_recovery(db_pool, caplog):
    try:
        await ps.create_principal(name="alias-holder", type="human")
        await ps.add_alias("alias-holder", "_bootstrap", "rename")
        with patch("server.main.settings") as mock_settings, \
                patch("server.services.principal_service.list_principals",
                      AsyncMock(return_value=[])):
            mock_settings.require_auth = True
            mock_settings.api_token = "bootstrap-alias-test-token"

            from server.main import _bootstrap_admin
            await _bootstrap_admin()

        assert await ps.get_principal("_bootstrap") is None
        assert (await ps.resolve_alias("_bootstrap"))["name"] == "alias-holder"
        assert "a principal alias reserves '_bootstrap'" in caplog.text
    finally:
        await _cleanup_principal("alias-holder")


@pytest.mark.asyncio
async def test_bootstrap_token_held_by_another_principal_logs_recovery(db_pool, caplog):
    """BOOTSTRAP-COLLISION-1: a clashing token fails closed without crashing startup."""
    try:
        await ps.create_principal(name="token-holder", type="agent", token="shared-test-token")
        with patch("server.main.settings") as mock_settings, \
                patch("server.services.principal_service.list_principals",
                      AsyncMock(return_value=[])):
            mock_settings.require_auth = True
            mock_settings.api_token = "shared-test-token"

            from server.main import _bootstrap_admin
            await _bootstrap_admin()

        assert await ps.get_principal("_bootstrap") is None
        assert (await ps.get_principal_by_token("shared-test-token"))["name"] == "token-holder"
        assert "set a new ENGRAM_API_TOKEN" in caplog.text
        assert "shared-test-token" not in caplog.text
    finally:
        await _cleanup_principal("_bootstrap")
        await _cleanup_principal("token-holder")
