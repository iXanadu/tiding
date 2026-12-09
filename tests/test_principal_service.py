"""Tests for principal service: CRUD, tokens, passwords, aliases."""

from unittest.mock import AsyncMock

import pytest

from server.services import principal_service as ps


# --- Helpers ---

async def _cleanup_principal(name: str):
    """Delete principal by name (CASCADE removes aliases too)."""
    pool = await ps.get_pool()
    async with pool.acquire() as conn:
        await conn.execute("DELETE FROM principals WHERE name = $1", name)


# --- Hash helpers ---

@pytest.mark.asyncio
async def test_password_hash_roundtrip(db_pool):
    hashed = await ps._hash_password("secret123")
    assert await ps._check_password("secret123", hashed)
    assert not await ps._check_password("wrong", hashed)


@pytest.mark.asyncio
async def test_token_format_and_hash(db_pool):
    raw, hashed = await ps.generate_token()
    assert raw.startswith("engram_")
    assert len(raw) > 20
    import bcrypt
    assert bcrypt.checkpw(raw.encode(), hashed.encode())


# --- Principal CRUD ---

@pytest.mark.asyncio
async def test_create_agent_auto_token(db_pool):
    try:
        principal, raw_token = await ps.create_principal(
            name="test-agent-1", type="agent",
        )
        assert principal["name"] == "test-agent-1"
        assert principal["type"] == "agent"
        assert principal["has_token"] is True
        assert principal["active"] is True
        assert raw_token is not None
        assert raw_token.startswith("engram_")
    finally:
        await _cleanup_principal("test-agent-1")


@pytest.mark.asyncio
async def test_create_human_with_password(db_pool):
    try:
        principal, raw_token = await ps.create_principal(
            name="test-human-1", type="human", password="placeholder-pw-1",
        )
        assert principal["name"] == "test-human-1"
        assert principal["type"] == "human"
        assert principal["has_password"] is True
        assert principal["has_token"] is False
        assert raw_token is None
    finally:
        await _cleanup_principal("test-human-1")


@pytest.mark.asyncio
async def test_name_normalization(db_pool):
    try:
        principal, _ = await ps.create_principal(
            name="  TestUser  ", type="human",
        )
        assert principal["name"] == "testuser"
    finally:
        await _cleanup_principal("testuser")


@pytest.mark.asyncio
async def test_get_nonexistent(db_pool):
    result = await ps.get_principal("no-such-principal-xyz")
    assert result is None


@pytest.mark.asyncio
async def test_list_and_filter(db_pool):
    try:
        await ps.create_principal(name="test-list-agent", type="agent")
        await ps.create_principal(name="test-list-human", type="human")

        all_principals = await ps.list_principals()
        names = [p["name"] for p in all_principals]
        assert "test-list-agent" in names
        assert "test-list-human" in names

        agents_only = await ps.list_principals(type="agent")
        agent_names = [p["name"] for p in agents_only]
        assert "test-list-agent" in agent_names
        assert "test-list-human" not in agent_names

        humans_only = await ps.list_principals(type="human")
        human_names = [p["name"] for p in humans_only]
        assert "test-list-human" in human_names
        assert "test-list-agent" not in human_names
    finally:
        await _cleanup_principal("test-list-agent")
        await _cleanup_principal("test-list-human")


@pytest.mark.asyncio
async def test_update_principal(db_pool):
    try:
        await ps.create_principal(name="test-update", type="human")

        updated = await ps.update_principal(
            "test-update",
            is_admin=True,
            read_namespaces=["fleet", "beast"],
            write_namespaces=["human"],
        )
        assert updated["is_admin"] is True
        assert updated["read_namespaces"] == ["fleet", "beast"]
        assert updated["write_namespaces"] == ["human"]
    finally:
        await _cleanup_principal("test-update")


@pytest.mark.asyncio
async def test_deactivate_principal(db_pool):
    try:
        await ps.create_principal(name="test-deactivate", type="agent")

        result = await ps.deactivate_principal("test-deactivate")
        assert result is True

        principal = await ps.get_principal("test-deactivate")
        assert principal["active"] is False

        # second deactivate returns False (already inactive)
        result2 = await ps.deactivate_principal("test-deactivate")
        assert result2 is False
    finally:
        await _cleanup_principal("test-deactivate")


# --- Token auth ---

@pytest.mark.asyncio
async def test_lookup_by_token(db_pool):
    try:
        _, raw_token = await ps.create_principal(name="test-token-lookup", type="agent")
        found = await ps.get_principal_by_token(raw_token)
        assert found is not None
        assert found["name"] == "test-token-lookup"
    finally:
        await _cleanup_principal("test-token-lookup")


@pytest.mark.asyncio
async def test_deactivated_token_rejected(db_pool):
    try:
        _, raw_token = await ps.create_principal(name="test-token-inactive", type="agent")
        await ps.deactivate_principal("test-token-inactive")

        found = await ps.get_principal_by_token(raw_token)
        assert found is None
    finally:
        await _cleanup_principal("test-token-inactive")


# --- AUTH-BCRYPT-1: the bcrypt verdict is cached, the row is not ---

@pytest.fixture
def count_checkpw(monkeypatch):
    ps.reset_verified_cache()
    calls = {"n": 0}
    real = ps.bcrypt.checkpw

    def counting(*a):
        calls["n"] += 1
        return real(*a)

    monkeypatch.setattr(ps.bcrypt, "checkpw", counting)
    yield calls
    ps.reset_verified_cache()


@pytest.mark.asyncio
async def test_repeat_token_skips_bcrypt(db_pool, count_checkpw):
    try:
        _, raw_token = await ps.create_principal(name="test-token-cache", type="agent")
        for _ in range(3):
            assert (await ps.get_principal_by_token(raw_token))["name"] == "test-token-cache"
        assert count_checkpw["n"] == 1
    finally:
        await _cleanup_principal("test-token-cache")


@pytest.mark.asyncio
async def test_cached_token_dies_on_deactivate(db_pool, count_checkpw):
    try:
        _, raw_token = await ps.create_principal(name="test-token-cache-deact", type="agent")
        assert await ps.get_principal_by_token(raw_token) is not None
        await ps.deactivate_principal("test-token-cache-deact")
        assert await ps.get_principal_by_token(raw_token) is None
    finally:
        await _cleanup_principal("test-token-cache-deact")


@pytest.mark.asyncio
async def test_cached_token_dies_on_rotation(db_pool, count_checkpw):
    try:
        principal, old = await ps.create_principal(name="test-token-cache-rot", type="agent")
        assert await ps.get_principal_by_token(old) is not None
        _, new = await ps.rotate_key(principal, "default", None)
        assert await ps.get_principal_by_token(old) is None
        assert (await ps.get_principal_by_token(new))["name"] == "test-token-cache-rot"
    finally:
        await _cleanup_principal("test-token-cache-rot")


@pytest.mark.asyncio
async def test_cached_token_sees_permission_edits(db_pool, count_checkpw):
    try:
        _, raw_token = await ps.create_principal(name="test-token-cache-perm", type="agent")
        assert (await ps.get_principal_by_token(raw_token))["is_admin"] is False
        await ps.update_principal("test-token-cache-perm", is_admin=True)
        assert (await ps.get_principal_by_token(raw_token))["is_admin"] is True
    finally:
        await _cleanup_principal("test-token-cache-perm")


@pytest.mark.asyncio
async def test_same_hash_wrong_token_still_checked(db_pool, count_checkpw):
    """A cache entry is keyed by the token's own digest, so a different
    token can never ride another token's verdict."""
    try:
        _, raw_token = await ps.create_principal(name="test-token-cache-wrong", type="agent")
        assert await ps.get_principal_by_token(raw_token) is not None
        assert await ps.get_principal_by_token(raw_token + "x") is None
    finally:
        await _cleanup_principal("test-token-cache-wrong")


# --- Password auth ---

@pytest.mark.asyncio
async def test_verify_password(db_pool):
    try:
        await ps.create_principal(
            name="test-pw-verify", type="human", password="placeholder-pw-2",
        )
        result = await ps.verify_password("test-pw-verify", "placeholder-pw-2")
        assert result is not None
        assert result["name"] == "test-pw-verify"

        wrong = await ps.verify_password("test-pw-verify", "wrong-password")
        assert wrong is None
    finally:
        await _cleanup_principal("test-pw-verify")


# --- Aliases ---

@pytest.mark.asyncio
async def test_add_and_resolve_alias(db_pool):
    try:
        await ps.create_principal(name="test-alias-owner", type="human")
        alias_rec = await ps.add_alias("test-alias-owner", "some-uuid-123", "ha")
        assert alias_rec is not None
        assert alias_rec["alias"] == "some-uuid-123"
        assert alias_rec["source"] == "ha"

        resolved = await ps.resolve_alias("some-uuid-123", "ha")
        assert resolved is not None
        assert resolved["name"] == "test-alias-owner"
    finally:
        await _cleanup_principal("test-alias-owner")


@pytest.mark.asyncio
async def test_alias_nonexistent_principal(db_pool):
    result = await ps.add_alias("no-such-principal-xyz", "alias", "ha")
    assert result is None


@pytest.mark.asyncio
async def test_alias_not_found(db_pool):
    result = await ps.resolve_alias("no-such-alias-xyz", "ha")
    assert result is None


@pytest.mark.asyncio
async def test_multiple_aliases(db_pool):
    try:
        await ps.create_principal(name="test-multi-alias", type="human")
        await ps.add_alias("test-multi-alias", "uuid-1", "ha")
        await ps.add_alias("test-multi-alias", "user@email.com", "email")

        aliases = await ps.list_aliases("test-multi-alias")
        assert len(aliases) == 2

        r1 = await ps.resolve_alias("uuid-1", "ha")
        assert r1["name"] == "test-multi-alias"
        r2 = await ps.resolve_alias("user@email.com", "email")
        assert r2["name"] == "test-multi-alias"
    finally:
        await _cleanup_principal("test-multi-alias")


@pytest.mark.asyncio
async def test_remove_alias(db_pool):
    try:
        await ps.create_principal(name="test-rm-alias", type="human")
        await ps.add_alias("test-rm-alias", "to-remove", "ha")

        removed = await ps.remove_alias("to-remove", "ha")
        assert removed is True

        resolved = await ps.resolve_alias("to-remove", "ha")
        assert resolved is None

        # remove again returns False
        removed2 = await ps.remove_alias("to-remove", "ha")
        assert removed2 is False
    finally:
        await _cleanup_principal("test-rm-alias")


@pytest.mark.asyncio
async def test_alias_deactivated_rejected(db_pool):
    try:
        await ps.create_principal(name="test-alias-deact", type="human")
        await ps.add_alias("test-alias-deact", "deact-alias", "ha")
        await ps.deactivate_principal("test-alias-deact")

        resolved = await ps.resolve_alias("deact-alias", "ha")
        assert resolved is None
    finally:
        await _cleanup_principal("test-alias-deact")


@pytest.mark.asyncio
async def test_alias_reassignment(db_pool):
    try:
        await ps.create_principal(name="test-reassign-a", type="human")
        await ps.create_principal(name="test-reassign-b", type="human")

        await ps.add_alias("test-reassign-a", "shared-alias", "ha")
        resolved = await ps.resolve_alias("shared-alias", "ha")
        assert resolved["name"] == "test-reassign-a"

        # reassign to B
        await ps.add_alias("test-reassign-b", "shared-alias", "ha")
        resolved = await ps.resolve_alias("shared-alias", "ha")
        assert resolved["name"] == "test-reassign-b"
    finally:
        await _cleanup_principal("test-reassign-a")
        await _cleanup_principal("test-reassign-b")


# --- 2026-07-21 audit: indexed token lookup, 72-byte pre-hash, alias scoping ---

@pytest.mark.asyncio
async def test_token_lookup_populated_on_create(db_pool):
    try:
        _, raw_token = await ps.create_principal(name="tl-create", type="agent")
        pool = await ps.get_pool()
        async with pool.acquire() as conn:
            row = await conn.fetchrow(
                """
                SELECT k.token_lookup FROM principal_keys k JOIN principals p ON p.id = k.principal_id
                WHERE p.name = 'tl-create' AND k.name = 'default'
                """
            )
        assert row["token_lookup"] == ps._token_lookup(raw_token)
        # Indexed fast path resolves
        found = await ps.get_principal_by_token(raw_token)
        assert found and found["name"] == "tl-create"
    finally:
        await _cleanup_principal("tl-create")


@pytest.mark.asyncio
async def test_legacy_row_without_lookup_still_auths_and_backfills(db_pool):
    """Rows created before token_lookup existed: scan path matches, then
    backfills the lookup key so the next auth is indexed."""
    try:
        from server.db import _render_migrate_sql

        raw_token = "legacy-fixture-secret"
        hashed = await ps._hash_token(raw_token)
        pool = await ps.get_pool()
        async with pool.acquire() as conn:
            await conn.execute(
                "INSERT INTO principals (name, type, token_hash) VALUES ('tl-legacy', 'agent', $1)",
                hashed,
            )
            await conn.execute(_render_migrate_sql())
            legacy = await conn.fetchrow(
                "SELECT token_hash, token_lookup FROM principals WHERE name = 'tl-legacy'",
            )
        assert tuple(legacy) == (None, None)
        assert await ps.get_principal_by_token("legacy-fixture-unrecognized") is None
        found = await ps.get_principal_by_token(raw_token)
        assert found and found["name"] == "tl-legacy"
        async with pool.acquire() as conn:
            row = await conn.fetchrow(
                """
                SELECT k.token_lookup, k.token_hash, p.token_lookup AS legacy_lookup
                FROM principal_keys k JOIN principals p ON p.id = k.principal_id
                WHERE p.name = 'tl-legacy' AND k.name = 'default'
                """
            )
        assert row["token_lookup"] == ps._token_lookup(raw_token)
        assert row["token_hash"] == hashed
        assert row["legacy_lookup"] is None
    finally:
        await _cleanup_principal("tl-legacy")


@pytest.mark.asyncio
@pytest.mark.parametrize("inactive", ["principal", "key"])
async def test_inactive_legacy_credential_skips_bcrypt(db_pool, monkeypatch, inactive):
    from server.db import _render_migrate_sql

    name = "tl-legacy-inactive"
    raw_token, hashed = await ps.generate_token()
    try:
        async with db_pool.acquire() as conn:
            await conn.execute(
                "INSERT INTO principals (name, type, token_hash, active)"
                " VALUES ($1, 'agent', $2, $3)",
                name, hashed, inactive == "key",
            )
            await conn.execute(_render_migrate_sql())
            if inactive == "key":
                await conn.execute(
                    "UPDATE principal_keys SET active = FALSE "
                    "WHERE principal_id = (SELECT id FROM principals WHERE name = $1)",
                    name,
                )
            key = await conn.fetchrow(
                """
                SELECT p.active AS principal_active, k.active AS key_active, k.token_lookup
                FROM principal_keys k JOIN principals p ON p.id = k.principal_id
                WHERE p.name = $1 AND k.name = 'default'
                """,
                name,
            )
            assert tuple(key) == (inactive == "key", inactive == "principal", None)
        check_password = AsyncMock(wraps=ps._check_password)
        monkeypatch.setattr(ps, "_check_password", check_password)
        assert await ps.get_principal_by_token(raw_token) is None
        assert all(call.args[1] != hashed for call in check_password.await_args_list)
    finally:
        await _cleanup_principal(name)


@pytest.mark.asyncio
async def test_token_rotation_updates_lookup(db_pool):
    try:
        principal, previous = await ps.create_principal(name="tl-rotate", type="agent")
        updated, raw = await ps.rotate_key(principal, "default", None)
        assert updated["name"] == "default"
        assert raw != previous
        async with db_pool.acquire() as conn:
            lookup = await conn.fetchval(
                "SELECT token_lookup FROM principal_keys WHERE principal_id = $1", principal["id"],
            )
        assert lookup == ps._token_lookup(raw)
        found = await ps.get_principal_by_token(raw)
        assert found and found["name"] == "tl-rotate"
    finally:
        await _cleanup_principal("tl-rotate")


@pytest.mark.asyncio
async def test_unknown_token_is_indexed_miss(db_pool, count_checkpw):
    assert await ps.get_principal_by_token("engram_no-such-token") is None
    assert count_checkpw["n"] == 0


@pytest.mark.asyncio
async def test_long_password_not_silently_truncated(db_pool):
    """bcrypt truncates at 72 bytes; the pre-hash must keep bytes beyond 72
    significant."""
    base = "x" * 72
    hashed = await ps._hash_password(base + "AAAA")
    assert await ps._check_password(base + "AAAA", hashed)
    # Same first 72 bytes, different tail — must NOT verify
    assert not await ps._check_password(base + "BBBB", hashed)


@pytest.mark.asyncio
async def test_remove_alias_scoped_to_principal(db_pool):
    """Deleting through principal A's path must not remove B's alias."""
    try:
        await ps.create_principal(name="alias-owner", type="agent")
        await ps.create_principal(name="alias-other", type="agent")
        await ps.add_alias("alias-owner", "shared-nickname", "test-src")
        # Wrong principal in the path → nothing deleted
        assert not await ps.remove_alias(
            "shared-nickname", "test-src", principal_name="alias-other"
        )
        assert await ps.list_aliases("alias-owner")
        # Correct principal → deleted
        assert await ps.remove_alias(
            "shared-nickname", "test-src", principal_name="alias-owner"
        )
        assert not await ps.list_aliases("alias-owner")
    finally:
        await _cleanup_principal("alias-owner")
        await _cleanup_principal("alias-other")
