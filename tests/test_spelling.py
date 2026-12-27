"""Parity and read-only audit tests for PRINCIPAL-RENAME-2 phasing step 1."""

from __future__ import annotations

import json
import re
import subprocess
import sys
import uuid
from pathlib import Path
from urllib.parse import urlparse

import asyncpg
import asyncpg.connection
import pytest

from server.config import settings
from server.models import MAX_ADDR, PRINCIPAL_NAME_RE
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
    source_policy_violation,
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
    ID_KELVIN,
    KELVIN,
    LINE_SEP_ALIAS,
    LONG_S,
    MALFORMED_SEAT_KEY,
    NEL_ALIAS,
    NEWLINE_ALIAS,
    PARA_SEP_ALIAS,
    PLUS_CANONICAL,
    install_fixture,
    parity_cases,
    snapshot_inventory,
)

REPO = Path(__file__).resolve().parents[1]
_GRAMMAR_RE = re.compile(GRAMMAR)


def _guarded_endpoint():
    return settings.db_host, int(settings.db_port)


def _connect_host_port(args, kwargs):
    host = kwargs.get("host")
    port = kwargs.get("port")
    dsn = args[0] if args else kwargs.get("dsn")
    if isinstance(dsn, str):
        parsed = urlparse(dsn)
        if host is None:
            host = parsed.hostname
        if port is None:
            port = parsed.port
            if port is None and parsed.query:
                query = dict(
                    item.split("=", 1) for item in parsed.query.split("&") if "=" in item
                )
                if "port" in query:
                    port = int(query["port"])
    if port is None:
        return host, None
    return host, int(port)


def _connection_host_port(conn):
    addr = getattr(conn, "_addr", None)
    if isinstance(addr, tuple) and len(addr) >= 2:
        return addr[0], int(addr[1])
    params = getattr(conn, "_params", None)
    host = getattr(params, "host", None)
    port = getattr(params, "port", None)
    return host, int(port) if port is not None else None


def _patch_locale_intercept(monkeypatch, seen, expected_host, expected_port):
    original_connect = asyncpg.connect
    orig_execute = asyncpg.connection.Connection.execute

    async def intercept_connect(*args, **kwargs):
        host, port = _connect_host_port(args, kwargs)
        assert host == expected_host, (host, args, kwargs)
        assert port == expected_port, (port, args, kwargs)
        seen.append(("connect", host, port, kwargs.get("database")))
        return await original_connect(*args, **kwargs)

    async def intercept_execute(self, query, *qargs, **qkwargs):
        host, port = _connection_host_port(self)
        assert host == expected_host, (host, self)
        assert port == expected_port, (port, self)
        text = query if isinstance(query, str) else str(query)
        kind = "execute"
        if "CREATE DATABASE" in text:
            kind = "create_database"
        elif "DROP DATABASE" in text:
            kind = "drop_database"
        seen.append((kind, host, port, text[:120]))
        return await orig_execute(self, query, *qargs, **qkwargs)

    monkeypatch.setattr(asyncpg, "connect", intercept_connect)
    monkeypatch.setattr(asyncpg.connection.Connection, "execute", intercept_execute)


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


def _expected_invalid(folded: str | None, kind: str):
    if folded is None:
        return None
    grammar_bad = _GRAMMAR_RE.fullmatch(folded) is None
    source_bad = kind in ("canonical", "role") and "@" in folded
    return grammar_bad or source_bad


async def _assert_parity(conn, cases) -> int:
    ran = 0
    sql_raws = []
    sql_kinds = []
    expected = []
    for raw, full, bare in cases:
        ran += 1
        assert normalize_spelling(raw) == full
        assert reservation_key(raw) == bare
        if isinstance(raw, bytes) and decode_spelling_input(raw) is None:
            assert sql_text_param(raw) is None
            sql_raws.append(None)
            sql_kinds.append("alias")
            expected.append((None, None, None))
            continue
        sql_raw = sql_text_param(raw)
        kind = "alias"
        sql_full = await conn.fetchval("SELECT normalize_spelling($1)", sql_raw)
        assert sql_full == full
        sql_bare = await conn.fetchval(
            "SELECT split_part(normalize_spelling($1), '@', 1)", sql_raw
        )
        if full is None:
            assert sql_bare is None
        else:
            assert sql_bare == bare
        sql_raws.append(sql_raw)
        sql_kinds.append(kind)
        expected.append((sql_raw, fold_spelling(raw), _expected_invalid(fold_spelling(raw), kind)))
    sql_raws.append("k@host.example.com")
    sql_kinds.append("canonical")
    expected.append((
        "k@host.example.com",
        "k@host.example.com",
        _expected_invalid("k@host.example.com", "canonical"),
    ))
    sql_raws.append("k@host.example.com")
    sql_kinds.append("alias")
    expected.append((
        "k@host.example.com",
        "k@host.example.com",
        _expected_invalid("k@host.example.com", "alias"),
    ))
    assert _expected_invalid("k@host.example.com", "canonical") is True
    assert _expected_invalid("k@host.example.com", "alias") is False
    folded = await conn.fetch(
        audit_fold_values_sql(len(sql_raws)),
        *sql_raws,
        *sql_kinds,
    )
    assert len(folded) == len(expected)
    for got, (sql_raw, expected_fold, expected_invalid) in zip(folded, expected):
        assert got["raw"] == sql_raw
        assert got["full_key"] == expected_fold
        assert got["invalid"] is expected_invalid
    return ran


@pytest.mark.asyncio
async def test_parity_under_database_locales(db_pool, monkeypatch):
    expected_host, expected_port = _guarded_endpoint()
    seen = []
    _patch_locale_intercept(monkeypatch, seen, expected_host, expected_port)
    cases = parity_cases()
    created = []
    try:
        locales = await _required_locales()
        admin = await asyncpg.connect(
            database="postgres",
            host=expected_host,
            port=expected_port,
            user=settings.db_user,
            password=settings.db_password or "",
        )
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
            conn = await asyncpg.connect(
                database=name,
                host=expected_host,
                port=expected_port,
                user=settings.db_user,
                password=settings.db_password or "",
            )
            try:
                await conn.execute(NORMALIZE_SPELLING_SQL)
                ran = await _assert_parity(conn, cases)
                assert ran == len(cases)
            finally:
                await conn.close()
    finally:
        admin = await asyncpg.connect(
            database="postgres",
            host=expected_host,
            port=expected_port,
            user=settings.db_user,
            password=settings.db_password or "",
        )
        try:
            for name in created:
                await admin.execute(f'DROP DATABASE IF EXISTS "{name}"')
        finally:
            await admin.close()
    kinds = {item[0] for item in seen}
    assert "connect" in kinds
    assert "create_database" in kinds
    assert "drop_database" in kinds
    for item in seen:
        assert item[1] == expected_host
        assert item[2] == expected_port


async def _required_locales() -> list[str]:
    """Return C plus a UTF-8 locale, or fail the test."""
    utf8_candidates = ("en_US.UTF-8", "C.UTF-8", "en_US.utf8")
    chosen = []
    host, port = _guarded_endpoint()
    admin = await asyncpg.connect(
        database="postgres",
        host=host,
        port=port,
        user=settings.db_user,
        password=settings.db_password or "",
    )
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
        assert "CHAIR" in duplicates
        assert "chair" in duplicates
        chair_rows = [
            item for item in report["rows"]
            if item["kind"] in ("live-seat", "durable-seat")
            and item["full_key"] == "chair"
        ]
        assert {item["spelling"] for item in chair_rows} == {"CHAIR", "chair"}
        assert all(item["duplicate_seat_route"] for item in chair_rows)
        mix = [
            item for item in report["rows"]
            if item["spelling"] == "mixchair" and item["kind"] in ("live-seat", "durable-seat")
        ]
        assert {item["kind"] for item in mix} == {"live-seat", "durable-seat"}
        assert {item["owner"] for item in mix} == {str(ID_HOSTLESS), "unresolved"}
        assert all(item["seat_precedence"] for item in mix)
        assert report["counts"]["seat_precedence_rows"] == 2
        plus = next(item for item in report["rows"] if item["spelling"] == PLUS_CANONICAL)
        assert plus["invalid"] is False
        assert plus["source_policy_violation"] is True
        assert PRINCIPAL_NAME_RE.fullmatch(PLUS_CANONICAL) is None
        assert source_policy_violation("canonical", "a" * (MAX_ADDR + 1)) is True
        assert source_policy_violation("canonical", "ok-name") is False
        hostless = {item["spelling"] for item in report["hostless_claimants"]}
        assert "hostless-chair" in hostless
        spellings = {item["spelling"] for item in report["out_of_grammar"]}
        assert KELVIN in spellings
        assert FULLWIDTH_K in spellings
        assert LONG_S in spellings
        assert NEWLINE_ALIAS in spellings
        assert NEL_ALIAS in spellings
        assert LINE_SEP_ALIAS in spellings
        assert PARA_SEP_ALIAS in spellings
        malformed = {item["spelling"] for item in report["malformed_seats"]}
        assert MALFORMED_SEAT_KEY in malformed
        assert MALFORMED_SEAT_KEY not in {
            family["bare"] for family in report["families"]["null_holders"]
        }

        hosted = next(item for item in report["rows"] if item["spelling"] == HOSTED_BLOCKED_SEAT)
        assert hosted["host"] == HOSTED_BLOCKED_HOST
        assert hosted["blocked"] is True
        assert hosted["owner"] == str(ID_HOSTLESS)
        assert json.loads(hosted["row_ref"]) == [
            hosted["namespace"], hosted["project"], HOSTED_BLOCKED_SEAT,
        ]
        kelvin_row = next(item for item in report["rows"] if item["spelling"] == KELVIN)
        assert kelvin_row["invalid"] is True
        assert kelvin_row["owner"] == str(ID_KELVIN)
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
            encoded_ref = json.dumps(str(item["row_ref"]))
            assert encoded_ref in text
            line = next(ln for ln in text.splitlines() if encoded_ref in ln)
            assert "\t" not in line or "\\t" in json.dumps(line)
            assert line.count(" kind=") + (1 if line.strip().startswith("kind=") else 0) >= 1
        assert '\\n' in text
        assert "\\u0085" in text
        assert "\\u2028" in text
        assert "\\u2029" in text
        for breaker in ("\n", "\u0085", "\u2028", "\u2029"):
            for line in text.splitlines():
                if line.startswith("Spelling audit"):
                    continue
                assert breaker not in line
        assert HOSTED_BLOCKED_SEAT in text
        assert HOSTED_BLOCKED_HOST in text
        assert MALFORMED_SEAT_KEY in text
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
