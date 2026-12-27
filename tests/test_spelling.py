"""Parity and read-only audit tests for PRINCIPAL-RENAME-2 phasing step 1."""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import uuid
from pathlib import Path

import asyncpg
import asyncpg.connection
import pytest
import pytest_asyncio

from server.db import SCHEMA_SQL
from server.services import spelling
from server.services.spelling import (
    ASCII_CLASS,
    AUDIT_CONSTANTS_SQL,
    AUDIT_FOLD_HOLDER,
    AUDIT_FOLD_RAW,
    AUDIT_SQL,
    PREFLIGHT_FAMILY_KEY_SQL,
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
    spelling_family_key,
    spelling_family_key_sql,
    run_audit,
    source_policy_violation,
    sql_string,
    sql_text_param,
    validate_timeouts,
)
from tests.spelling_fixture import (
    DEL_ALIAS,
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
    PUNCT_ROLE,
    CASE_SEAT,
    GHOST_PAIR_SEAT,
    LONG_ROLE,
    NULL_CONTROL_SEAT,
    NULL_BLOCKED_SEAT,
    PADDED_ROLE,
    SENTINEL,
    TWIN_SEAT,
    install_fixture,
    parity_cases,
    snapshot_inventory,
)

REPO = Path(__file__).resolve().parents[1]
_GRAMMAR_RE = re.compile(GRAMMAR)


def _patch_locale_intercept(monkeypatch, seen, expected_host, expected_port):
    original_connect = asyncpg.connect
    orig_execute = asyncpg.connection.Connection.execute

    async def intercept_connect(*args, **kwargs):
        assert kwargs["host"] == expected_host, kwargs
        assert kwargs["port"] == expected_port, kwargs
        seen.append(("connect", kwargs["host"], kwargs["port"], kwargs.get("database")))
        return await original_connect(*args, **kwargs)

    async def intercept_execute(self, query, *qargs, **qkwargs):
        text = query if isinstance(query, str) else str(query)
        kind = "execute"
        if "CREATE DATABASE" in text:
            kind = "create_database"
        elif "DROP DATABASE" in text:
            kind = "drop_database"
        seen.append((kind, expected_host, expected_port, text[:120]))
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
    assert PREFLIGHT_FAMILY_KEY_SQL in AUDIT_SQL
    design = (REPO / "docs" / "design" / "spelling-registry.md").read_text()
    assert " ".join(PREFLIGHT_FAMILY_KEY_SQL.split()) in " ".join(design.split())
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
    inputs = [(sql_text_param(raw), "alias") for raw, _, _ in cases]
    inputs.append(("k@host.example.com", "canonical"))
    sql_raws, sql_kinds = zip(*inputs)
    preflight = await conn.fetch(audit_fold_values_sql(len(inputs)), *sql_raws, *sql_kinds)
    assert len(preflight) == len(inputs)
    for result, (raw, full, family) in zip(preflight, cases):
        assert normalize_spelling(raw) == full
        assert spelling_family_key(full) == family
        sql = await conn.fetchrow(
            f"SELECT full_key, {spelling_family_key_sql('full_key')} AS family_key "
            "FROM (SELECT normalize_spelling($1) AS full_key) normalized",
            sql_text_param(raw),
        )
        assert sql["full_key"] == full
        assert sql["family_key"] == family
        folded = fold_spelling(raw)
        assert result["raw"] == sql_text_param(raw)
        assert result["full_key"] == folded
        assert result["invalid"] is _expected_invalid(folded, "alias")
        assert result["family_key"] == family
    assert preflight[-1]["invalid"] is True
    assert preflight[-1]["family_key"] is None
    return len(cases)


@pytest.mark.asyncio
async def test_parity_under_database_locales(db_test_target, monkeypatch):
    expected_host, expected_port = db_test_target["host"], db_test_target["port"]
    seen = []
    _patch_locale_intercept(monkeypatch, seen, expected_host, expected_port)
    cases = parity_cases()
    created = []
    try:
        locales = await _required_locales(db_test_target)
        admin = await asyncpg.connect(**{**db_test_target, "database": "postgres"})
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
            conn = await asyncpg.connect(**{**db_test_target, "database": name})
            try:
                await conn.execute(NORMALIZE_SPELLING_SQL)
                ran = await _assert_parity(conn, cases)
                assert ran == len(cases)
            finally:
                await conn.close()
    finally:
        admin = await asyncpg.connect(**{**db_test_target, "database": "postgres"})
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


async def _required_locales(db_test_target: dict) -> list[str]:
    """Return C plus a UTF-8 locale, or fail the test."""
    utf8_candidates = ("en_US.UTF-8", "C.UTF-8", "en_US.utf8")
    chosen = []
    admin = await asyncpg.connect(**{**db_test_target, "database": "postgres"})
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


@pytest.mark.parametrize("value", [0, -1])
def test_nonpositive_timeout_is_refused(value):
    with pytest.raises(InvalidAuditTimeout, match="statement_timeout_ms"):
        validate_timeouts(value, 5000, 120000)
    with pytest.raises(InvalidAuditTimeout, match="lock_timeout_ms"):
        validate_timeouts(60000, value, 120000)
    with pytest.raises(InvalidAuditTimeout, match="audit_timeout_ms"):
        validate_timeouts(60000, 5000, value)

    script = REPO / "scripts" / "spelling-audit.py"
    for flag in ("--statement-timeout-ms", "--lock-timeout-ms", "--audit-timeout-ms"):
        result = subprocess.run(
            [sys.executable, str(script), flag, str(value)],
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
            await run_audit(conn, audit_timeout_ms=0)


@pytest.mark.asyncio
async def test_audit_deadline_cancels_fetch_and_rolls_back(db_pool, monkeypatch):
    monkeypatch.setattr(spelling, "AUDIT_SQL", "SELECT pg_sleep(10)")
    async with db_pool.acquire() as conn:
        with pytest.raises(TimeoutError):
            await run_audit(conn, statement_timeout_ms=2000, audit_timeout_ms=100)
        assert not conn.is_in_transaction()
        assert await conn.fetchval("SELECT 1") == 1


@pytest_asyncio.fixture
async def audit_fixture_conn(db_test_target):
    """Give the whole-inventory assertions a database containing only their fixture."""
    name = f"engram_test_spla_{uuid.uuid4().hex[:12]}"
    admin = await asyncpg.connect(**{**db_test_target, "database": "postgres"})
    try:
        await admin.execute(f'CREATE DATABASE "{name}"')
        try:
            conn = await asyncpg.connect(**{**db_test_target, "database": name})
            try:
                await conn.execute(SCHEMA_SQL)
                yield conn
            finally:
                await conn.close()
        finally:
            await admin.execute(f'DROP DATABASE "{name}"')
    finally:
        await admin.close()


@pytest.mark.asyncio
async def test_audit_fixture_counts_and_read_only(audit_fixture_conn, db_test_target):
    conn = audit_fixture_conn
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
    assert report["transaction"]["audit_timeout_ms"] > 0
    assert report["families"]["multi_owner"][0]["family_key"] == "k"
    assert max(family["null_holders"] for family in report["families"]["null_holders"]) >= 1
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
    paired_rows = report["live_durable_seats"]
    assert report["counts"]["live_durable_seat_rows"] == len(paired_rows)
    expected_pairs = {
        "mixchair": ("hostless", "ghost-holder", False),
        CASE_SEAT: ("hostless", "HOSTLESS", False),
        GHOST_PAIR_SEAT: ("ghost-a", "ghost-b", False),
        NULL_CONTROL_SEAT: ("hostless", None, False),
        NULL_BLOCKED_SEAT: ("hostless", None, True),
    }
    for seat, (live_holder, durable_holder, durable_blocked) in expected_pairs.items():
        pair = [item for item in paired_rows if item["spelling"] == seat]
        assert len(pair) == 2
        by_kind = {item["kind"]: item for item in pair}
        assert by_kind["live-seat"]["holder_spelling"] == live_holder
        assert by_kind["durable-seat"]["holder_spelling"] == durable_holder
        assert by_kind["durable-seat"]["blocked"] is durable_blocked
        assert len({(item["namespace"], item["project"], item["spelling"]) for item in pair}) == 1
        assert all("seat_precedence" not in item for item in pair)
    twins = [
        item for item in report["rows"]
        if item["spelling"] == TWIN_SEAT and item["kind"] == "live-seat"
    ]
    assert len(twins) == 2
    assert all(item["ambiguous_live_seat"] for item in twins)
    padded = next(item for item in report["rows"] if item["spelling"] == PADDED_ROLE)
    assert padded["source_policy_violation"] is False
    plus = next(item for item in report["rows"] if item["spelling"] == PLUS_CANONICAL)
    assert plus["invalid"] is False
    assert plus["source_policy_violation"] is True
    assert plus["source_policy_message"]
    assert source_policy_violation("canonical", "ok-name") is False
    punct = next(item for item in report["rows"] if item["spelling"] == PUNCT_ROLE)
    assert punct["source_policy_violation"] is True
    assert punct["source_policy_message"]
    long_role = next(item for item in report["rows"] if item["spelling"] == LONG_ROLE)
    assert long_role["source_policy_violation"] is True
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
        family["family_key"] for family in report["families"]["null_holders"]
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
    cli_target = {**db_test_target, "database": await conn.fetchval("SELECT current_database()")}
    result = subprocess.run(
        [sys.executable, str(REPO / "scripts" / "spelling-audit.py"), "--json"],
        cwd=REPO,
        env={
            **os.environ,
            "ENGRAM_DB_HOST": cli_target["host"],
            "ENGRAM_DB_PORT": str(cli_target["port"]),
            "ENGRAM_DB_USER": cli_target["user"],
            "ENGRAM_DB_PASSWORD": cli_target["password"] or "",
            "ENGRAM_DB_NAME": cli_target["database"],
        },
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, result.stderr
    dumped = result.stdout
    decoded = json.loads(dumped)
    assert any(item["spelling"] == DEL_ALIAS for item in decoded["rows"])
    assert decoded["live_durable_seats"] == paired_rows
    assert "seat_precedence" not in decoded
    for escaped in (r"\u007f", r"\u0085", r"\u2028", r"\u2029"):
        assert escaped in dumped
        assert chr(int(escaped[2:], 16)) not in dumped
    assert "live and durable seat rows" in text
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
    assert "\\u007f" in text
    assert "\x7f" not in text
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
    assert SENTINEL not in text
    assert SENTINEL not in dumped
    assert any(row["value"] == SENTINEL for row in (await conn.fetch("SELECT value FROM memories")))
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


@pytest.mark.asyncio
async def test_routing_impact_compares_live_and_projected_routes(audit_fixture_conn, monkeypatch):
    from server.services import inbox_authz, project_alias

    conn = audit_fixture_conn
    await install_fixture(conn)
    await conn.execute(
        """
        INSERT INTO project_aliases (old_name, new_name) VALUES ('old-project', 'root-project');
        INSERT INTO principals (name, type) VALUES ('role-holder', 'agent');
        UPDATE address_roles SET holder = 'role-holder' WHERE role = 'fixture-role';
        """
    )
    await conn.execute(
        """
        INSERT INTO memories (namespace, key, value, scope, user_id, project, metadata)
        SELECT namespace, key, $1, scope, user_id, project, metadata::jsonb
        FROM (VALUES
            ('fleet', 'seat/null-flip-on', 'seat', 'one', 'fixture', '{"claimant_principal":"hostless"}'),
            ('fleet', 'seat/NULL-FLIP-OFF', 'seat', 'one', 'fixture', '{"claimant_principal":"hostless"}'),
            ('fleet', 'seat/TWIN-DELTA', 'seat', 'one', 'fixture', '{"claimant_principal":"hostless"}'),
            ('fleet', 'seat/TWIN-DELTA', 'seat', 'two', 'fixture', '{"claimant_principal":"hostless"}'),
            ('fleet', 'seat/fixture-role', 'seat', 'one', 'fixture', '{"claimant_principal":"hostless"}'),
            ('fleet', 'seat/running-worker', 'seat', 'one', 'root-project',
                '{"claimant_principal":"hostless","provider":"claude","host":"box.example.com"}'),
            ('other', 'seat/old-project', 'seat', 'one', NULL, '{"claimant_principal":"hostless"}'),
            ('fleet', 'project/root-project', 'project-root', 'one', 'root-project', '{}'),
            ('fleet', 'cursor/root-project-claude', 'lane_cursor', 'one', 'root-project', '{}'),
            ('fleet', 'mail-open', 'inbox', 'casechair', NULL, '{}'),
            ('fleet', 'mail-explicit-open', 'inbox', 'casechair', NULL, '{"status":"open"}'),
            ('fleet', 'mail-resolved', 'inbox', 'casechair', NULL, '{"status":"resolved"}'),
            ('fleet', 'mail-superseded', 'inbox', 'casechair', NULL, '{"status":"superseded"}'),
            ('fleet', 'mail-archived', 'inbox', 'casechair', NULL, '{"archived":true}'),
            ('other', 'mail-open', 'inbox', 'casechair', NULL, '{}'),
            ('fleet', 'mail-qualified', 'inbox', 'casechair@different.example.com', NULL, '{}')
        ) AS rows(namespace, key, scope, user_id, project, metadata)
        """,
        SENTINEL,
    )
    await conn.execute(
        """
        UPDATE seat_claimants SET seat = 'NULL-FLIP-ON', claimant = NULL, mail_blocked = true
        WHERE seat = 'null-flip-on';
        UPDATE seat_claimants SET claimant = NULL WHERE seat = 'NULL-FLIP-OFF';
        INSERT INTO mail_signal (address, principal, key_hash, revoked_at)
        VALUES ('casechair', 'hostless', 'private-fixture-signal-a', NULL),
               ('casechair', 'hostless', 'private-fixture-signal-b', now()),
               ('casechair@different.example.com', 'hostless', 'private-fixture-signal-c', NULL);
        """
    )
    await conn.execute(
        """
        INSERT INTO principal_aliases (principal_id, alias, source)
        VALUES ($1, 'exact-only@box.example.com', 'bridge')
        """,
        ID_HOSTLESS,
    )

    original = inbox_authz.held_addresses
    current_calls = []
    old_cache = {"old-project": "stale-project"}
    monkeypatch.setattr(project_alias, "_aliases", old_cache)

    async def checked_held(connection, policy, addresses, **kwargs):
        assert connection is conn
        assert await connection.fetchval("SHOW transaction_read_only") == "on"
        assert await connection.fetchval("SHOW transaction_isolation") == "repeatable read"
        assert project_alias.family("old-project") == ["root-project", "old-project"]
        if kwargs.get("projection") is None:
            current_calls.append(policy.name)
        return await original(connection, policy, addresses, **kwargs)

    monkeypatch.setattr(inbox_authz, "held_addresses", checked_held)
    report = await run_audit(conn)
    assert project_alias._aliases is old_cache
    assert project_alias.canonical("old-project") == "stale-project"
    assert "hostless" in current_calls and "k" in current_calls
    impact = report["routing_impact"]
    routes = {route["address"]: route for route in impact["addresses"]}

    def check(address, current_owner, current_recipient, current_reason,
              proposed_owner, proposed_recipient, proposed_reason, *, changed=True):
        route = routes[address]
        for side, owner, recipient, reason in (
            ("current", current_owner, current_recipient, current_reason),
            ("proposed", proposed_owner, proposed_recipient, proposed_reason),
        ):
            assert route[side]["owners"] == ([owner] if owner else [])
            assert route[side]["recipients"] == ([recipient] if recipient else [])
            assert route[side]["reasons"] == [reason]
            assert {item["principal"] for item in route[side]["claimants"] if item["eligible"]} == (
                {recipient} if recipient else set()
            )
        assert route["changed"] is changed
        if changed:
            assert route["reason"]

    check(CASE_SEAT, "hostless", None, "mail-blocked", "hostless", "hostless", "live-seat")
    check(NULL_BLOCKED_SEAT, "hostless", None, "mail-blocked", "hostless", None, "mail-blocked",
          changed=False)
    check(NULL_CONTROL_SEAT, "hostless", "hostless", "live-seat", "hostless", "hostless", "live-seat",
          changed=False)
    check("null-flip-on", "hostless", "hostless", "live-seat", "hostless", None, "mail-blocked")
    check("null-flip-off", None, None, "unclaimed", "hostless", "hostless", "live-seat")
    check(TWIN_SEAT, None, None, "ambiguous-live-seat", None, None, "ambiguous-live-seat", changed=False)
    check("twin-delta", None, None, "unclaimed", None, None, "ambiguous-live-seat")
    check("fixture-role", "role-holder", "role-holder", "role", None, None, "registry-owner-conflict")
    check("old-project", "hostless", "hostless", "shared", "hostless", "hostless", "shared",
          changed=False)
    assert "exact-only" not in routes
    check("exact-only@box.example.com", "hostless", "hostless", "name-or-alias",
          "hostless", "hostless", "name-or-alias", changed=False)
    assert routes["old-project"]["sources"][0]["project_root"] is None
    assert routes["old-project"]["sources"][0]["lane"] is None
    project_routes = routes["running-worker"]["project_routes"]
    assert [(row["project_root"], row["lane"]) for row in project_routes] == [
        ("root-project", None), ("root-project", "root-project-claude"),
    ]
    assert routes[CASE_SEAT]["open_mail"] == 2
    assert routes["casechair@different.example.com"]["open_mail"] == 1
    assert routes["casechair@different.example.com"]["proposed"]["recipients"] == []
    assert [(row["active"], row["changed"]) for row in routes[CASE_SEAT]["signals"]] == [
        (True, True), (False, False),
    ]
    assert routes["null-flip-off"]["signals"] == []
    assert impact["counts"]["open_mail"] == 3
    assert impact["counts"]["changed_signals"] == 1
    assert "private-fixture-signal" not in json.dumps(report)
    rendered = format_audit_text(report)
    assert "CURRENT=" in rendered and "PROPOSED=" in rendered and "CHANGED=true" in rendered
    assert "private-fixture-signal" not in rendered
    assert SENTINEL not in rendered


@pytest.mark.asyncio
async def test_audit_deadline_includes_routing(audit_fixture_conn, monkeypatch):
    from server.services import spelling_impact

    async def slow_lookup(conn):
        await conn.execute("SELECT pg_sleep(10)")

    monkeypatch.setattr(spelling_impact, "inbox_open_counts_by_address", slow_lookup)
    conn = audit_fixture_conn
    with pytest.raises(TimeoutError):
        await run_audit(conn, statement_timeout_ms=2000, audit_timeout_ms=100)
    assert not conn.is_in_transaction()
    assert await conn.fetchval("SELECT 1") == 1


@pytest.mark.asyncio
async def test_dotted_alias_beside_the_fleet_admin_family(audit_fixture_conn):
    conn = audit_fixture_conn
    await conn.execute(
        """
        INSERT INTO principals (name, type) VALUES ('admin', 'agent'), ('alias-holder', 'agent');
        INSERT INTO principal_aliases (principal_id, alias, source)
        SELECT id, 'admin@box', 'bridge' FROM principals WHERE name = 'admin'
        UNION ALL
        SELECT id, 'admin@example.com', 'bridge' FROM principals WHERE name = 'alias-holder';
        INSERT INTO memories (namespace, key, value, scope, user_id)
        SELECT 'fleet', 'mail-test', '', 'inbox', address
        FROM unnest(ARRAY['admin', 'admin@box', 'admin@example.com',
                          'admin@unreserved.example.com']) address;
        """
    )
    report = await run_audit(conn)
    assert report["counts"]["multi_owner_families"] == 0
    assert report["counts"]["normalized_duplicate_rows"] == 0
    assert {row["spelling"]: row["family_key"] for row in report["rows"]} == {
        "admin": "admin",
        "admin@box": "admin",
        "admin@example.com": "admin@example.com",
        "alias-holder": "alias-holder",
    }

    routes = {row["address"]: row for row in report["routing_impact"]["addresses"]}
    for address in ("admin", "admin@box", "admin@unreserved.example.com"):
        route = routes[address]
        assert route["open_mail"] == 1
        assert route["registry_owners"] == ["admin"]
        assert route["registry_blockers"] == []
        assert route["current"] == route["proposed"]
        assert route["proposed"]["recipients"] == ["admin"]
    exact = routes["admin@example.com"]
    assert exact["registry_owners"] == ["alias-holder"]
    assert exact["current"]["recipients"] == ["admin"]
    assert exact["proposed"]["recipients"] == ["alias-holder"]
    assert "alias-holder@example.com" not in routes

    await conn.execute("UPDATE principals SET active = false WHERE name = 'alias-holder'")
    report = await run_audit(conn)
    exact = next(row for row in report["routing_impact"]["addresses"]
                 if row["address"] == "admin@example.com")
    assert exact["registry_owners"] == ["alias-holder"]
    assert exact["proposed"]["recipients"] == []


@pytest.mark.asyncio
async def test_owner_relay_delivery(audit_fixture_conn, monkeypatch):
    from server.config import settings

    monkeypatch.setattr(settings, "owner_principal_name", "mail-owner")
    monkeypatch.setattr(settings, "owner_relay_principals", "relay-agent")
    conn = audit_fixture_conn
    await conn.execute(
        """
        INSERT INTO principals (name, type)
        VALUES ('mail-owner', 'agent'), ('relay-agent', 'agent'), ('other-mailbox', 'agent');
        INSERT INTO principal_aliases (principal_id, alias, source)
        SELECT id, 'mail-owner@conflict.example.com', 'bridge'
        FROM principals WHERE name = 'other-mailbox'
        UNION ALL
        SELECT id, 'mail-owner@conflict.example.com', 'other'
        FROM principals WHERE name = 'mail-owner';
        INSERT INTO memories (namespace, key, value, scope, user_id)
        SELECT 'fleet', 'mail-test', '', 'inbox', address
        FROM unnest(ARRAY['mail-owner', 'mail-owner@box.example.com',
                          'mail-owner@conflict.example.com', 'mail-owner@bad host',
                          ' mail-owner@box.example.com', 'other-mailbox']) address;
        """
    )
    report = await run_audit(conn)
    routes = {row["address"]: row for row in report["routing_impact"]["addresses"]}
    eligible = {"principal": "relay-agent", "eligible": True, "reason": "owner-relay"}
    for address in ("mail-owner", "mail-owner@box.example.com"):
        route = routes[address]
        assert route["open_mail"] == 1
        assert route["registry_owners"] == ["mail-owner"]
        assert route["current"] == route["proposed"]
        assert route["proposed"]["owners"] == ["mail-owner"]
        assert eligible in route["proposed"]["claimants"]

    for address, blocker in (("mail-owner@conflict.example.com", "registry-owner-conflict"),
                             ("mail-owner@bad host", "invalid-spelling")):
        route = routes[address]
        assert route["open_mail"] == 1
        assert route["registry_blockers"] == [blocker]
        assert eligible in route["current"]["claimants"]
        assert eligible in route["proposed"]["claimants"]
        assert route["proposed"]["recipients"] == ["relay-agent"]
    for address in ("other-mailbox", " mail-owner@box.example.com"):
        for side in ("current", "proposed"):
            assert "relay-agent" not in routes[address][side]["recipients"]

    assert [family["family_key"] for family in report["families"]["multi_owner"]] == [
        "mail-owner@conflict.example.com",
    ]
