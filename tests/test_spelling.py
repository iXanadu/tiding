"""Parity and read-only audit tests for PRINCIPAL-RENAME-2 phasing step 1."""

from __future__ import annotations

import json
import subprocess
import sys
import uuid
from pathlib import Path

import asyncpg
import pytest

from server.config import settings
from server.services.spelling import (
    ASCII_CLASS,
    AUDIT_CONSTANTS_SQL,
    AUDIT_FOLD_HOLDER,
    AUDIT_FOLD_RAW,
    AUDIT_SQL,
    GRAMMAR,
    LOWERCASE,
    NORMALIZE_SPELLING_BODY,
    NORMALIZE_SPELLING_SQL,
    UPPERCASE,
    WHITESPACE,
    WHITESPACE_SQL,
    InvalidAuditTimeout,
    audit_fold_values_sql,
    audit_invalid_sql,
    decode_spelling_input,
    fold_spelling,
    fold_sql,
    format_audit_text,
    grammar_mismatch_sql,
    normalize_spelling,
    reservation_key,
    run_audit,
    sql_string,
    sql_text_param,
    validate_timeouts,
)
from tests.spelling_fixture import (
    EXPECTED_COUNTS,
    FULLWIDTH_K,
    HOSTED_BLOCKED_HOST,
    HOSTED_BLOCKED_SEAT,
    ID_HOSTLESS,
    ID_K,
    KELVIN,
    LONG_S,
    install_fixture,
    parity_cases,
    snapshot_inventory,
)

REPO = Path(__file__).resolve().parents[1]


def test_one_constant_set_builds_sql():
    assert AUDIT_CONSTANTS_SQL in AUDIT_SQL
    assert WHITESPACE_SQL in AUDIT_CONSTANTS_SQL
    assert sql_string(UPPERCASE) in AUDIT_CONSTANTS_SQL
    assert sql_string(LOWERCASE) in AUDIT_CONSTANTS_SQL
    assert AUDIT_FOLD_RAW == fold_sql("raw")
    assert AUDIT_FOLD_HOLDER == fold_sql("raw_holder")
    assert AUDIT_FOLD_RAW in AUDIT_SQL
    assert AUDIT_FOLD_HOLDER in AUDIT_SQL
    assert audit_invalid_sql() in AUDIT_SQL
    assert grammar_mismatch_sql("f.full_key") in AUDIT_SQL
    assert GRAMMAR in AUDIT_SQL
    assert GRAMMAR in NORMALIZE_SPELLING_BODY
    assert ASCII_CLASS in NORMALIZE_SPELLING_BODY
    assert fold_sql(
        "value",
        ws=WHITESPACE_SQL,
        uppercase=sql_string(UPPERCASE),
        lowercase=sql_string(LOWERCASE),
    ) in NORMALIZE_SPELLING_BODY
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
    sql_cases = []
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
        sql_cases.append((sql_raw, full, fold_spelling(raw)))
    folded = await conn.fetch(audit_fold_values_sql(len(sql_cases)), *[item[0] for item in sql_cases])
    assert len(folded) == len(sql_cases)
    for got, (sql_raw, full, expected_fold) in zip(folded, sql_cases):
        assert got["raw"] == sql_raw
        assert got["full_key"] == expected_fold
        if expected_fold is None:
            continue
        if full is None:
            assert got["grammar_mismatch"] or not expected_fold.isascii()
        else:
            assert got["grammar_mismatch"] is False
    return ran


@pytest.mark.asyncio
async def test_parity_under_database_locales():
    cases = parity_cases()
    admin_dsn = _admin_dsn()
    created = []
    try:
        locales = await _required_locales(admin_dsn)
        admin = await asyncpg.connect(admin_dsn)
        try:
            for collate in locales:
                name = f"engram_test_splc_{uuid.uuid4().hex[:12]}"
                await admin.execute(
                    f'CREATE DATABASE "{name}" TEMPLATE template0 ENCODING UTF8 '
                    f"LC_COLLATE '{collate}' LC_CTYPE '{collate}'"
                )
                created.append(name)
        finally:
            await admin.close()
        assert len(created) >= 2
        for name in created:
            conn = await asyncpg.connect(_db_dsn(name))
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


def _admin_dsn() -> str:
    return (
        f"postgresql://{settings.db_user}"
        + (f":{settings.db_password}" if settings.db_password else "")
        + f"@{settings.db_host}:{settings.db_port}/postgres"
    )


def _db_dsn(name: str) -> str:
    return (
        f"postgresql://{settings.db_user}"
        + (f":{settings.db_password}" if settings.db_password else "")
        + f"@{settings.db_host}:{settings.db_port}/{name}"
    )


async def _required_locales(admin_dsn: str) -> list[str]:
    """Return C plus a UTF-8 locale, or fail the test."""
    utf8_candidates = ("en_US.UTF-8", "C.UTF-8", "en_US.utf8")
    chosen = []
    admin = await asyncpg.connect(admin_dsn)
    try:
        for collate in ("C", *utf8_candidates):
            name = f"engram_test_splcprobe_{uuid.uuid4().hex[:8]}"
            try:
                await admin.execute(
                    f'CREATE DATABASE "{name}" TEMPLATE template0 ENCODING UTF8 '
                    f"LC_COLLATE '{collate}' LC_CTYPE '{collate}'"
                )
            except asyncpg.PostgresError:
                continue
            await admin.execute(f'DROP DATABASE IF EXISTS "{name}"')
            if collate == "C":
                chosen.append(collate)
            elif any(token in collate.upper() for token in ("UTF-8", "UTF8")):
                chosen.append(collate)
            if "C" in chosen and any(c != "C" for c in chosen):
                break
    finally:
        await admin.close()
    utf8 = [name for name in chosen if name != "C"]
    if "C" not in chosen or not utf8:
        pytest.fail(
            "need two distinct database locales: C and a UTF-8 LC_COLLATE "
            f"(tried C, {', '.join(utf8_candidates)}; usable={chosen!r})"
        )
    return ["C", utf8[0]]


@pytest.mark.asyncio
async def test_legacy_casefold_rejected_signs():
    assert "k" == KELVIN.lower()
    assert normalize_spelling(KELVIN) is None
    assert normalize_spelling(FULLWIDTH_K) is None
    assert normalize_spelling(LONG_S) is None
    assert normalize_spelling(f"chair@host{KELVIN}.example.com") is None
    assert decode_spelling_input(b"\xff") is None
    assert decode_spelling_input(b"K") == "K"


def test_zero_timeout_is_refused():
    with pytest.raises(InvalidAuditTimeout, match="statement_timeout_ms"):
        validate_timeouts(0, 5000)
    with pytest.raises(InvalidAuditTimeout, match="lock_timeout_ms"):
        validate_timeouts(60000, 0)
    script = REPO / "scripts" / "spelling-audit.py"
    for flag in ("--statement-timeout-ms", "--lock-timeout-ms"):
        result = subprocess.run(
            [sys.executable, str(script), flag, "0"],
            cwd=REPO,
            capture_output=True,
            text=True,
            check=False,
        )
        assert result.returncode == 3, result.stderr


@pytest.mark.asyncio
async def test_audit_zero_timeout_refused_before_fetch(db_pool):
    async with db_pool.acquire() as conn:
        with pytest.raises(InvalidAuditTimeout):
            await run_audit(conn, statement_timeout_ms=0, lock_timeout_ms=5000)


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
        assert report["transaction"]["statement_timeout_ms"] > 0
        assert report["transaction"]["lock_timeout_ms"] > 0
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

        hosted = next(item for item in report["rows"] if item["spelling"] == HOSTED_BLOCKED_SEAT)
        assert hosted["host"] == HOSTED_BLOCKED_HOST
        assert hosted["blocked"] is True
        assert hosted["owner"] == str(ID_HOSTLESS)
        assert hosted["row_ref"].startswith("seat_claimants.key=")
        assert hosted["namespace"]
        assert hosted["project"]
        alias = next(item for item in report["rows"] if item["spelling"] == "Alice")
        assert alias["owning_principal"] == str(ID_K)
        assert alias["row_ref"].startswith("principal_aliases.id=")
        principal = next(item for item in report["rows"] if item["spelling"] == "k" and item["kind"] == "canonical")
        assert principal["row_ref"].startswith("principals.id=")
        assert principal["owner"] == str(ID_K)
        ghost = next(item for item in report["rows"] if item["spelling"] == "ghost-seat" and item["kind"] == "live-seat")
        assert ghost["owner"] == "unresolved"
        blocked = next(item for item in report["rows"] if item["spelling"] == "blocked-null" and item["kind"] == "live-seat")
        assert blocked["owner"] is None

        text = format_audit_text(report)
        dumped = json.dumps(report, default=str)
        for item in report["rows"]:
            assert item["spelling"] in text
            assert item["row_ref"] in text
        assert HOSTED_BLOCKED_SEAT in text
        assert HOSTED_BLOCKED_HOST in text
        assert f"host={HOSTED_BLOCKED_HOST}" in text
        assert "blocked=True" in text
        assert "Alice" in text
        assert "owning_principal=" in text
        assert "owner_id=" in text
        assert "row_ref=" in text
        assert "original memory" not in text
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
