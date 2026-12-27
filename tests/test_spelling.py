"""Parity and read-only audit tests for PRINCIPAL-RENAME-2 phasing step 1."""

from __future__ import annotations

import json

import asyncpg
import pytest

from server.services.spelling import (
    AUDIT_SQL,
    NORMALIZE_SPELLING_SQL,
    fold_spelling,
    format_audit_text,
    normalize_spelling,
    reservation_key,
    run_audit,
)
from tests.spelling_fixture import (
    EXPECTED_COUNTS,
    FULLWIDTH_K,
    KELVIN,
    LONG_S,
    install_fixture,
    parity_cases,
    snapshot_inventory,
)


def _preflight_sql() -> str:
    from server.services.spelling import WHITESPACE_SQL
    return f"""
    SELECT translate(
        btrim($1, {WHITESPACE_SQL}),
        'ABCDEFGHIJKLMNOPQRSTUVWXYZ',
        'abcdefghijklmnopqrstuvwxyz'
    )
    """


@pytest.mark.asyncio
async def test_normalizer_not_installed_by_schema(db_pool):
    count = await db_pool.fetchval(
        "SELECT count(*) FROM pg_proc WHERE proname = 'normalize_spelling'"
    )
    assert count == 0


@pytest.mark.asyncio
async def test_python_sql_parity_on_fixture(db_pool):
    async with db_pool.acquire() as conn:
        transaction = conn.transaction()
        await transaction.start()
        try:
            await conn.execute(NORMALIZE_SPELLING_SQL)
            row = await conn.fetchrow(
                """
                SELECT provolatile, proisstrict, prosecdef
                FROM pg_proc WHERE proname = 'normalize_spelling'
                """
            )
            assert row["provolatile"] in ("i", b"i")
            assert row["proisstrict"] is True
            assert row["prosecdef"] is False
            for locale in ("C", "C.UTF-8", "en_US.UTF-8"):
                try:
                    await conn.execute("SELECT set_config('lc_messages', $1, true)", locale)
                except asyncpg.PostgresError:
                    continue
                await _assert_parity(conn)
        finally:
            await transaction.rollback()


async def _assert_parity(conn):
    preflight = _preflight_sql()
    for raw, full, bare in parity_cases():
        assert normalize_spelling(raw) == full
        assert reservation_key(raw) == bare
        if isinstance(raw, bytes) and raw == b"\xff":
            continue
        sql_full = await conn.fetchval("SELECT normalize_spelling($1)", raw)
        assert sql_full == full
        sql_bare = await conn.fetchval(
            "SELECT split_part(normalize_spelling($1), '@', 1)", raw
        )
        if full is None:
            assert sql_bare is None
        else:
            assert sql_bare == bare
        if isinstance(raw, (str, type(None))):
            sql_fold = await conn.fetchval(preflight, raw)
            assert sql_fold == fold_spelling(raw)


@pytest.mark.asyncio
async def test_legacy_casefold_rejected_signs():
    assert "k" == KELVIN.lower()
    assert normalize_spelling(KELVIN) is None
    assert normalize_spelling(FULLWIDTH_K) is None
    assert normalize_spelling(LONG_S) is None
    assert normalize_spelling(f"chair@host{KELVIN}.example.com") is None


@pytest.mark.asyncio
async def test_audit_fixture_counts_and_read_only(db_pool):
    async with db_pool.acquire() as conn:
        await install_fixture(conn)
        before = await snapshot_inventory(conn)
        report = await run_audit(conn)
        after = await snapshot_inventory(conn)

        assert before == after
        for key, expected in EXPECTED_COUNTS.items():
            assert report["counts"][key] == expected, report["counts"]
        assert report["transaction"]["isolation"] == "repeatable read"
        assert report["transaction"]["read_only"] is True
        assert report["families"]["multi_owner"][0]["bare"] == "k"
        spellings = {
            item["spelling"]
            for family in report["families"]["out_of_grammar"]
            for item in [family]
        }
        assert KELVIN in spellings
        assert FULLWIDTH_K in spellings
        assert LONG_S in spellings
        assert any(KELVIN in (item["spelling"] or "") for item in report["families"]["out_of_grammar"])

        text = format_audit_text(report)
        assert "blocked-null" in text
        assert "mixchair" in text
        flagged = {
            family["bare"]
            for key in ("multi_owner", "mixed_holders", "unresolved_holders", "null_holders")
            for family in report["families"][key]
        }
        assert "hostless-chair" not in flagged
        assert "k" in flagged
        json.dumps(report, default=str)
        assert "original memory" not in text
        for row in (await conn.fetch("SELECT value FROM memories")):
            if row["value"]:
                assert row["value"] not in text

        async with conn.transaction(isolation="repeatable_read", readonly=True):
            await conn.fetch(AUDIT_SQL)
            iso, read_only = await conn.fetchrow(
                "SELECT current_setting('transaction_isolation'), "
                "current_setting('transaction_read_only')"
            )
            assert iso == "repeatable read"
            assert read_only == "on"
            with pytest.raises(asyncpg.ReadOnlySQLTransactionError):
                await conn.execute(
                    "INSERT INTO principals (name, type) VALUES ('write-probe', 'agent')"
                )
