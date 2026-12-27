"""Parity and read-only audit tests for PRINCIPAL-RENAME-2 phasing step 1."""

from __future__ import annotations

import json
import uuid

import asyncpg
import pytest

from server.config import settings
from server.services.spelling import (
    ASCII_CLASS,
    AUDIT_FOLD_HOLDER,
    AUDIT_FOLD_RAW,
    AUDIT_SQL,
    GRAMMAR,
    LOWERCASE,
    NORMALIZE_SPELLING_BODY,
    NORMALIZE_SPELLING_SQL,
    PREFLIGHT_FOLD_SQL,
    UPPERCASE,
    WHITESPACE,
    WHITESPACE_SQL,
    decode_spelling_input,
    fold_spelling,
    fold_sql,
    format_audit_text,
    normalize_spelling,
    reservation_key,
    run_audit,
    sql_text_param,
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


def test_one_constant_set_builds_sql():
    assert WHITESPACE_SQL in AUDIT_SQL
    assert f"'{UPPERCASE}' AS uppercase" in AUDIT_SQL
    assert f"'{LOWERCASE}' AS lowercase" in AUDIT_SQL
    assert AUDIT_FOLD_RAW in AUDIT_SQL
    assert AUDIT_FOLD_HOLDER in AUDIT_SQL
    assert GRAMMAR in AUDIT_SQL
    assert GRAMMAR in NORMALIZE_SPELLING_BODY
    assert ASCII_CLASS in NORMALIZE_SPELLING_BODY
    assert fold_sql("value") in NORMALIZE_SPELLING_BODY
    assert PREFLIGHT_FOLD_SQL == f"SELECT {fold_sql('$1')}"
    assert all(ch in WHITESPACE for ch in "\t\n\v\f\r \xa0")
    assert "\u200b" not in WHITESPACE
    assert "\ufeff" not in WHITESPACE


@pytest.mark.asyncio
async def test_normalizer_not_installed_by_schema(db_pool):
    count = await db_pool.fetchval(
        "SELECT count(*) FROM pg_proc WHERE proname = 'normalize_spelling'"
    )
    assert count == 0


@pytest.mark.asyncio
async def test_python_sql_parity_on_fixture(db_pool):
    cases = parity_cases()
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
            ran = await _assert_parity(conn, cases)
        finally:
            await transaction.rollback()
    assert ran == len(cases)
    assert ran > 80


async def _assert_parity(conn, cases) -> int:
    ran = 0
    for raw, full, bare in cases:
        ran += 1
        assert normalize_spelling(raw) == full
        assert reservation_key(raw) == bare
        if isinstance(raw, bytes) and decode_spelling_input(raw) is None:
            assert sql_text_param(raw) is None
            continue
        sql_raw = sql_text_param(raw)
        sql_full = await conn.fetchval("SELECT normalize_spelling($1)", sql_raw)
        assert sql_full == full
        sql_bare = await conn.fetchval(
            "SELECT split_part(normalize_spelling($1), '@', 1)", sql_raw
        )
        if full is None:
            assert sql_bare is None
        else:
            assert sql_bare == bare
        sql_fold = await conn.fetchval(PREFLIGHT_FOLD_SQL, sql_raw)
        assert sql_fold == fold_spelling(raw)
    return ran


@pytest.mark.asyncio
async def test_parity_under_database_locales():
    cases = parity_cases()
    admin_dsn = (
        f"postgresql://{settings.db_user}"
        + (f":{settings.db_password}" if settings.db_password else "")
        + f"@{settings.db_host}:{settings.db_port}/postgres"
    )
    collations = await _available_collations()
    created = []
    try:
        admin = await asyncpg.connect(admin_dsn)
        try:
            for collate in collations:
                name = f"engram_test_splc_{uuid.uuid4().hex[:12]}"
                await admin.execute(
                    f'CREATE DATABASE "{name}" TEMPLATE template0 ENCODING UTF8 '
                    f"LC_COLLATE '{collate}' LC_CTYPE '{collate}'"
                )
                created.append(name)
        finally:
            await admin.close()
        assert created, "need at least one CREATE DATABASE locale"
        for name in created:
            dsn = (
                f"postgresql://{settings.db_user}"
                + (f":{settings.db_password}" if settings.db_password else "")
                + f"@{settings.db_host}:{settings.db_port}/{name}"
            )
            conn = await asyncpg.connect(dsn)
            try:
                await conn.execute(NORMALIZE_SPELLING_SQL)
                ran = await _assert_parity(conn, cases)
                assert ran == len(cases)
            finally:
                await conn.close()
    finally:
        admin = await asyncpg.connect(admin_dsn)
        try:
            for name in created:
                await admin.execute(f'DROP DATABASE IF EXISTS "{name}"')
        finally:
            await admin.close()


async def _available_collations() -> list[str]:
    wanted = ("C", "en_US.UTF-8", "C.UTF-8", "en_US.utf8")
    found = []
    admin_dsn = (
        f"postgresql://{settings.db_user}"
        + (f":{settings.db_password}" if settings.db_password else "")
        + f"@{settings.db_host}:{settings.db_port}/postgres"
    )
    conn = await asyncpg.connect(admin_dsn)
    try:
        rows = await conn.fetch(
            "SELECT collname FROM pg_collation WHERE collname = ANY($1::text[])",
            list(wanted),
        )
        names = {row["collname"] for row in rows}
        for name in wanted:
            if name in names and name not in found:
                found.append(name)
        if "C" not in found:
            found.insert(0, "C")
    finally:
        await conn.close()
    return found[:2]


@pytest.mark.asyncio
async def test_legacy_casefold_rejected_signs():
    assert "k" == KELVIN.lower()
    assert normalize_spelling(KELVIN) is None
    assert normalize_spelling(FULLWIDTH_K) is None
    assert normalize_spelling(LONG_S) is None
    assert normalize_spelling(f"chair@host{KELVIN}.example.com") is None
    assert decode_spelling_input(b"\xff") is None
    assert decode_spelling_input(b"K") == "K"


@pytest.mark.asyncio
async def test_audit_fixture_counts_and_read_only(db_pool):
    async with db_pool.acquire() as conn:
        await install_fixture(conn)
        before = await snapshot_inventory(conn)
        report = await run_audit(conn, statement_timeout_ms=60000, lock_timeout_ms=5000)
        after = await snapshot_inventory(conn)

        assert before == after
        for key, expected in EXPECTED_COUNTS.items():
            assert report["counts"][key] == expected, report["counts"]
        assert report["transaction"]["isolation"] == "repeatable read"
        assert report["transaction"]["read_only"] is True
        assert report["transaction"]["statement_timeout"]
        assert report["transaction"]["lock_timeout"]
        assert report["families"]["multi_owner"][0]["bare"] == "k"
        assert report["families"]["null_holders"][0]["null_holders"] == 2
        duplicates = {item["spelling"] for item in report["normalized_duplicates"]}
        assert "Alice" in duplicates
        assert "alice" in duplicates
        hostless = {item["spelling"] for item in report["hostless_claimants"]}
        assert "hostless-chair" in hostless
        spellings = {item["spelling"] for item in report["out_of_grammar"]}
        assert KELVIN in spellings
        assert FULLWIDTH_K in spellings
        assert LONG_S in spellings

        text = format_audit_text(report)
        assert "blocked-null" in text
        assert "mixchair" in text
        assert "Alice" in text
        assert "alice" in text
        assert "hostless-chair" in text
        assert "null_holders=" in text
        assert "unresolved_holders=" in text
        assert "holder=" in text
        assert "host=" in text
        assert "blocked=" in text
        json.dumps(report, default=str)
        assert "original memory" not in text
        dumped = json.dumps(report, default=str)
        for row in (await conn.fetch("SELECT value FROM memories")):
            if row["value"]:
                assert row["value"] not in text
                assert row["value"] not in dumped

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
