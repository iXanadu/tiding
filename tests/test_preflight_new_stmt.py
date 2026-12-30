"""PREFLIGHT-NEW-STMT-1: every startup statement is proven 'needed' when missing.

Classification goes through classify_startup_statements (production). Lack
setups are per object: one case per missing column on a multi-column ALTER.
LOCK TABLE stays needed until its copy runs. DML has a per-backfill contract.
Extensions are classified on a template0 database.
"""
from __future__ import annotations

from uuid import uuid4

import asyncpg
import pytest
import pytest_asyncio

from conftest import scratch_database
from server import db as db_mod
from server.config import settings
from server.db import (
    SCHEMA_SQL,
    STARTUP_NOT_CLASSIFIED,
    _ALTER_TABLE,
    _CREATE_EXT,
    _CREATE_FUNC,
    _CREATE_INDEX,
    _CREATE_TABLE,
    _CREATE_TRIGGER,
    _DROP_CONSTRAINT,
    _DROP_DEFAULT,
    _DROP_NOT_NULL,
    _LOCK_TABLE,
    _REVOKE_FN,
    _ADD_CONSTRAINT,
    _added_columns,
    _apply_startup_statement,
    _is_ddl,
    _is_dml,
    _is_do_block,
    _render_migrate_sql,
    _stmt_preview,
    apply_classified_startup_sql,
    classify_startup_statement,
    classify_startup_statements,
    close_pool,
    execute_startup_sql,
    init_pool,
    iter_startup_statements,
    preflight_startup_ddl,
    startup_inventory,
)

_UNCOVERED_MSG = (
    "Add a lack setup that makes preflight report this statement 'needed' "
    "on a database that lacks its object, or a DML/extension contract."
)

_OWNER_RENDERS = ("", "pns-owner-a")
_OWNER_CONFIGURED = ("pns-owner-a", "pns-owner-b")


def _norm(sql: str) -> str:
    return db_mod._WS.sub(" ", sql.strip()).rstrip(";").strip()


def _row_status(rows: list[tuple[str, str]], stmt: str) -> str:
    matched = [status for s, status in rows if s == stmt]
    assert len(matched) == 1, (
        f"production emitted {len(matched)} rows for {_stmt_preview(stmt)}"
    )
    return matched[0]


def _report_status(rows: list[tuple[str, str]], stmt: str) -> str:
    """Status from preflight_startup_ddl (what `--preflight` prints)."""
    preview = _stmt_preview(stmt)
    matched = [status for text, status in rows if text == preview]
    assert len(matched) == 1, (
        f"production preflight report emitted {len(matched)} rows for {preview}"
    )
    return matched[0]


def _dml_kind(stmt: str) -> str | None:
    if not _is_dml(stmt):
        return None
    if "inherited_mail_blocked" in stmt:
        return "inherited_mail"
    if "owner = metadata->>'principal'" in stmt:
        return "owner_from_metadata"
    if "user_id = LOWER(user_id)" in stmt:
        return "inbox_lower"
    if "AND (owner IS NULL OR owner = 'claude-code')" in stmt:
        return "owner_principal"
    if "WHERE scope = 'project' AND project IS NULL" in stmt:
        return "project_column"
    return None


def _needs_copy_pending(stmt: str) -> bool:
    if _LOCK_TABLE.match(stmt):
        return True
    return _is_do_block(stmt) and "name = 'default'" in stmt


def _lack_sql(stmt: str) -> list[str] | None:
    """SQL that removes the object (or creates the precondition) for stmt."""
    if _is_dml(stmt) or _CREATE_EXT.match(stmt):
        return None
    if _is_do_block(stmt):
        if "memories_namespace_key_scope_user_id_project_key" in stmt:
            return [
                "ALTER TABLE memories DROP CONSTRAINT IF EXISTS "
                "memories_namespace_key_scope_user_id_project_key"
            ]
        if "updated_at = created_at" in stmt:
            return ["ALTER TABLE principals DROP COLUMN IF EXISTS updated_at"]
        if "memories_namespace_key_scope_user_id_key" in stmt:
            return [
                "ALTER TABLE memories DROP CONSTRAINT IF EXISTS "
                "memories_namespace_key_scope_user_id_project_key",
                "ALTER TABLE memories DROP CONSTRAINT IF EXISTS "
                "memories_namespace_key_scope_user_id_key",
            ]
        if "name = 'default'" in stmt:
            return []
        return None
    m = _CREATE_TABLE.match(stmt)
    if m:
        return [f'DROP TABLE IF EXISTS {m.group(1)} CASCADE']
    m = _CREATE_INDEX.match(stmt)
    if m:
        return [f'DROP INDEX IF EXISTS {m.group(1)}']
    m = _CREATE_FUNC.match(stmt)
    if m:
        return [f'DROP FUNCTION IF EXISTS {m.group(1)}() CASCADE']
    m = _CREATE_TRIGGER.match(stmt)
    if m:
        return [f'DROP TRIGGER IF EXISTS {m.group(1)} ON {m.group(2)}']
    m = _REVOKE_FN.match(stmt)
    if m:
        return [f'GRANT EXECUTE ON FUNCTION {m.group(1)}() TO PUBLIC']
    if _LOCK_TABLE.match(stmt):
        return []
    m = _DROP_CONSTRAINT.match(stmt)
    if m:
        table, name = m.group(1), m.group(2)
        defs = {
            "memories_key_user_id_key": "UNIQUE (key, user_id)",
            "memories_namespace_key_scope_user_id_key": (
                "UNIQUE (namespace, key, scope, user_id)"
            ),
        }
        body = defs.get(name)
        if body is None:
            return None
        return [
            f"ALTER TABLE {table} DROP CONSTRAINT IF EXISTS {name}",
            f"ALTER TABLE {table} ADD CONSTRAINT {name} {body}",
        ]
    m = _ADD_CONSTRAINT.match(stmt)
    if m:
        return [f"ALTER TABLE {m.group(1)} DROP CONSTRAINT IF EXISTS {m.group(2)}"]
    m = _DROP_NOT_NULL.match(stmt)
    if m:
        table, col = m.group(1), m.group(2)
        return [
            f"UPDATE {table} SET {col} = '' WHERE {col} IS NULL",
            f"ALTER TABLE {table} ALTER COLUMN {col} SET NOT NULL",
        ]
    m = _DROP_DEFAULT.match(stmt)
    if m:
        table, col = m.group(1), m.group(2)
        return [
            f"ALTER TABLE {table} ALTER COLUMN {col} SET DEFAULT 'legacy'"
        ]
    m = _ALTER_TABLE.match(stmt)
    if m and _added_columns(stmt):
        table = m.group(1)
        return [
            f'ALTER TABLE {table} DROP COLUMN IF EXISTS {col} CASCADE'
            for col in _added_columns(stmt)
        ]
    return None


def _principal_keys_create(stmt: str) -> bool:
    m = _CREATE_TABLE.match(stmt)
    return bool(m and m.group(1).lower() == "principal_keys")


def _ddl_need_cases():
    cases = []
    for stmt in iter_startup_statements():
        if _is_dml(stmt) or _CREATE_EXT.match(stmt):
            continue
        cols = _added_columns(stmt) if _ALTER_TABLE.match(stmt) else []
        if len(cols) > 1:
            for col in cols:
                cases.append(pytest.param(
                    stmt, col, id=f"{_stmt_preview(stmt, 70)}[{col}]",
                ))
            continue
        if _lack_sql(stmt) is None and not _needs_copy_pending(stmt):
            continue
        marks = ()
        if _principal_keys_create(stmt):
            marks = (
                pytest.mark.xfail(
                    strict=True, reason="PREFLIGHT-TIMEOUT-PLAN-1",
                ),
            )
        cases.append(pytest.param(
            stmt, None, id=_stmt_preview(stmt, 90), marks=marks,
        ))
    return cases


def _dml_need_cases():
    return [
        pytest.param(stmt, id=_stmt_preview(stmt, 90))
        for stmt in iter_startup_statements()
        if _is_dml(stmt) and _dml_kind(stmt) is not None
    ]


def _ext_need_cases():
    return [
        pytest.param(stmt, id=_stmt_preview(stmt, 90))
        for stmt in iter_startup_statements()
        if _CREATE_EXT.match(stmt)
    ]


# Frozen at import so a monkeypatched extra statement is not auto-covered.
_DML_COVERED_AT_IMPORT = tuple(param.values[0] for param in _dml_need_cases())
_EXT_COVERED_AT_IMPORT = tuple(param.values[0] for param in _ext_need_cases())


def _dml_is_covered(stmt: str) -> bool:
    n = _norm(stmt)
    if any(n == _norm(s) for s in _DML_COVERED_AT_IMPORT):
        return True
    if _dml_kind(stmt) != "owner_principal":
        return False
    matches = [
        s for s in iter_startup_statements() if _dml_kind(s) == "owner_principal"
    ]
    return len(matches) == 1 and n == _norm(matches[0])


def _coverage_problems(stmts: list[str]) -> list[str]:
    problems = []
    case_cols: dict[str, set[str | None]] = {}
    for param in _ddl_need_cases():
        stmt, col = param.values
        case_cols.setdefault(_norm(stmt), set()).add(col)
    covered_ext = {_norm(s) for s in _EXT_COVERED_AT_IMPORT}
    for stmt in stmts:
        if _is_dml(stmt):
            if not _dml_is_covered(stmt):
                problems.append(
                    "uncovered DML (no per-statement contract): "
                    f"{_stmt_preview(stmt)}\n{_UNCOVERED_MSG}"
                )
            continue
        if _CREATE_EXT.match(stmt):
            if _norm(stmt) not in covered_ext:
                problems.append(
                    "uncovered extension (no per-statement case): "
                    f"{_stmt_preview(stmt)}\n{_UNCOVERED_MSG}"
                )
            continue
        cols = _added_columns(stmt) if _ALTER_TABLE.match(stmt) else []
        if len(cols) > 1:
            have = case_cols.get(_norm(stmt), set())
            missing = [c for c in cols if c not in have]
            if missing:
                problems.append(
                    f"multi-column ALTER missing per-column cases {missing}: "
                    f"{_stmt_preview(stmt)}"
                )
            continue
        if _lack_sql(stmt) is None and not _needs_copy_pending(stmt):
            problems.append(
                "uncovered startup statement (not covered, not DML/extension): "
                f"{_stmt_preview(stmt)}\n{_UNCOVERED_MSG}"
            )
    return problems


async def _make_copy_pending(conn) -> None:
    name = f"pns_{uuid4().hex[:12]}"
    await conn.execute(
        """
        INSERT INTO principals (name, type, token_hash, token_lookup)
        VALUES ($1, 'agent', 'pns-hash', $1)
        """,
        name,
    )
    await conn.execute(
        """
        DELETE FROM principal_keys k
        USING principals p
        WHERE k.principal_id = p.id AND p.name = $1
        """,
        name,
    )


async def _apply_lack(conn, stmt: str, column: str | None) -> None:
    if column is not None:
        m = _ALTER_TABLE.match(stmt)
        assert m, stmt
        await conn.execute(
            f'ALTER TABLE {m.group(1)} DROP COLUMN IF EXISTS {column} CASCADE'
        )
        return
    if _needs_copy_pending(stmt):
        await _make_copy_pending(conn)
        return
    cmds = _lack_sql(stmt)
    assert cmds is not None, _coverage_problems([stmt])[0]
    for cmd in cmds:
        await conn.execute(cmd)


async def _insert_memory(conn, **fields):
    key = fields.pop("key", f"pns/{uuid4().hex}")
    await conn.execute(
        """
        INSERT INTO memories (namespace, key, value, scope, user_id, project, metadata, owner)
        VALUES ($1, $2, $3, $4, $5, $6, $7::jsonb, $8)
        """,
        fields.get("namespace", "pns"),
        key,
        fields.get("value", "v"),
        fields.get("scope", "user"),
        fields.get("user_id", "u"),
        fields.get("project"),
        fields.get("metadata", "{}"),
        fields.get("owner"),
    )
    return key


@pytest_asyncio.fixture(scope="module")
async def pns_conn(db_test_target):
    async with scratch_database(
        db_test_target, prefix="engram_test_pns",
    ) as (_name, conn):
        await execute_startup_sql(conn, SCHEMA_SQL)
        await execute_startup_sql(conn, _render_migrate_sql())
        yield conn


@pytest.fixture
async def conn(pns_conn):
    tr = pns_conn.transaction()
    await tr.start()
    try:
        yield pns_conn
    finally:
        await tr.rollback()


def test_inventory_boundary_is_the_startup_list(monkeypatch):
    for owner in _OWNER_RENDERS:
        monkeypatch.setattr(settings, "owner_principal_name", owner)
        inv = startup_inventory()
        classified = [item for kind, item, _ in inv if kind == "classified"]
        assert classified == iter_startup_statements()
        not_classified = [(item, reason) for kind, item, reason in inv if kind == "not classified"]
        assert not_classified == list(STARTUP_NOT_CLASSIFIED)
        for name, reason in STARTUP_NOT_CLASSIFIED:
            assert reason.startswith("not classified:"), name
        problems = _coverage_problems(iter_startup_statements())
        assert problems == []
        kinds = {kind for kind, _, _ in inv}
        assert kinds == {"classified", "not classified"}


def test_guard_fails_when_catalog_check_is_missing(monkeypatch):
    extra = "\nCOMMENT ON TABLE memories IS 'preflight-new-stmt-guard';\n"
    monkeypatch.setattr(db_mod, "SCHEMA_SQL", SCHEMA_SQL + extra)
    problems = _coverage_problems(iter_startup_statements())
    assert problems, "a statement with no catalog check must fail coverage"
    assert any("COMMENT ON TABLE memories" in p for p in problems)


async def test_preflight_rows_come_from_shared_classifier(conn):
    rows = await classify_startup_statements(conn)
    expected = [
        (stmt, await classify_startup_statement(conn, stmt))
        for stmt in iter_startup_statements()
    ]
    assert rows == expected


@pytest.mark.parametrize("stmt, column", _ddl_need_cases())
async def test_preflight_needed_when_object_missing(conn, stmt, column):
    await _apply_lack(conn, stmt, column)
    rows = await preflight_startup_ddl(conn)
    status = _report_status(rows, stmt)
    assert status == "needed", (
        f"production preflight report listed {status!r} after removing the "
        f"object for {_stmt_preview(stmt)}"
        + (f" column={column}" if column else "")
    )


async def test_lock_table_stays_needed_until_copy_runs(conn):
    """LOCK TABLE is needed while the default-key copy is pending, and only
    becomes current after that copy runs — not after the LOCK itself.
    """
    lock = next(s for s in iter_startup_statements() if _LOCK_TABLE.match(s))
    copy = next(
        s for s in iter_startup_statements()
        if _is_do_block(s) and "name = 'default'" in s
    )
    await _make_copy_pending(conn)
    assert _row_status(await classify_startup_statements(conn), lock) == "needed"
    await _apply_startup_statement(conn, lock)
    assert _row_status(await classify_startup_statements(conn), lock) == "needed"
    await _apply_startup_statement(conn, copy)
    assert _row_status(await classify_startup_statements(conn), lock) == "current"


async def _assert_dml_contract(conn, stmt, seed, check):
    await seed()
    rows = await preflight_startup_ddl(conn)
    assert _report_status(rows, stmt) == "dml"
    await apply_classified_startup_sql(conn)
    await check()


@pytest.mark.parametrize("stmt", _dml_need_cases())
async def test_dml_row_keyed_by_statement_in_production_report(conn, stmt):
    rows = await preflight_startup_ddl(conn)
    assert _report_status(rows, stmt) == "dml"


async def test_dml_inherited_mail_backfill(conn):
    stmt = next(s for s in iter_startup_statements() if _dml_kind(s) == "inherited_mail")
    seat = f"s{uuid4().hex[:10]}"
    ns, project = "pns", "pns-proj"

    async def seed():
        await _insert_memory(
            conn, namespace=ns, key=f"seat/{seat}", scope="seat",
            user_id="global", project=project,
            metadata='{"inherited_mail_blocked": "true"}',
        )

    async def check():
        blocked = await conn.fetchval(
            """
            SELECT mail_blocked FROM seat_claimants
            WHERE namespace = $1 AND seat = $2 AND project = $3
            """,
            ns, seat, project,
        )
        assert blocked is True

    await _assert_dml_contract(conn, stmt, seed, check)


async def test_dml_owner_from_metadata(conn):
    stmt = next(s for s in iter_startup_statements() if _dml_kind(s) == "owner_from_metadata")
    key = f"pns/own/{uuid4().hex[:10]}"

    async def seed():
        await _insert_memory(
            conn, key=key, owner=None,
            metadata='{"principal": "from-meta"}',
        )

    async def check():
        assert await conn.fetchval(
            "SELECT owner FROM memories WHERE key = $1", key,
        ) == "from-meta"

    await _assert_dml_contract(conn, stmt, seed, check)


async def test_dml_inbox_lowercase(conn):
    stmt = next(s for s in iter_startup_statements() if _dml_kind(s) == "inbox_lower")
    key = f"inbox/{uuid4().hex[:10]}"

    async def seed():
        await _insert_memory(
            conn, key=key, scope="inbox", user_id="Mixed.Case",
        )

    async def check():
        assert await conn.fetchval(
            "SELECT user_id FROM memories WHERE key = $1", key,
        ) == "mixed.case"

    await _assert_dml_contract(conn, stmt, seed, check)


async def test_dml_project_column(conn):
    stmt = next(s for s in iter_startup_statements() if _dml_kind(s) == "project_column")
    key = f"proj/{uuid4().hex[:10]}"

    async def seed():
        await _insert_memory(
            conn, key=key, scope="project", user_id="old-project",
            project=None, owner="writer",
        )

    async def check():
        row = await conn.fetchrow(
            "SELECT project, user_id FROM memories WHERE key = $1", key,
        )
        assert tuple(row) == ("old-project", "writer")

    await _assert_dml_contract(conn, stmt, seed, check)


@pytest.mark.parametrize("owner", _OWNER_CONFIGURED)
async def test_dml_configured_owner_both_renders(conn, monkeypatch, owner):
    monkeypatch.setattr(settings, "owner_principal_name", owner)
    stmt = next(s for s in iter_startup_statements() if _dml_kind(s) == "owner_principal")
    assert f"owner = '{owner}'" in stmt
    key = f"own/{uuid4().hex[:10]}"

    async def seed():
        await _insert_memory(
            conn, namespace="claude-code", key=key, scope="project",
            user_id="p", project="keep", owner="claude-code",
        )

    async def check():
        assert await conn.fetchval(
            "SELECT owner FROM memories WHERE key = $1", key,
        ) == owner

    await _assert_dml_contract(conn, stmt, seed, check)


@pytest.mark.parametrize("stmt", _ext_need_cases())
async def test_extension_needed_on_template0(db_test_target, stmt):
    async with scratch_database(
        db_test_target, template="template0", prefix="engram_test_pns_ext",
    ) as (_name, conn):
        rows = await preflight_startup_ddl(conn)
        assert _report_status(rows, stmt) == "needed"


def _spy_connection_queries(monkeypatch) -> list[str]:
    captured: list[str] = []
    for name in ("execute", "executemany", "fetch", "fetchrow", "fetchval", "prepare"):
        original = getattr(asyncpg.Connection, name)

        async def spy(self, query, *args, _orig=original, **kwargs):
            captured.append(query)
            return await _orig(self, query, *args, **kwargs)

        monkeypatch.setattr(asyncpg.Connection, name, spy)
    return captured


def _assert_captured_ddl_in_inventory(captured: list[str]) -> None:
    classified_sql = set()
    not_classified_names = set()
    for kind, item, _reason in startup_inventory():
        if kind == "classified":
            classified_sql.add(_norm(item))
        elif kind == "not classified":
            not_classified_names.add(item)
        else:
            raise AssertionError(f"unexpected inventory kind {kind!r}")
    stray = []
    for query in captured:
        if not _is_ddl(query):
            continue
        if _norm(query) in classified_sql:
            continue
        if query in not_classified_names:
            continue
        stray.append(_stmt_preview(query))
    assert stray == [], f"init_pool DDL not in inventory: {stray}"


@pytest.mark.parametrize("owner", _OWNER_RENDERS)
async def test_init_pool_ddl_is_in_inventory(db_test_target, monkeypatch, owner):
    monkeypatch.setattr(settings, "owner_principal_name", owner)
    async with scratch_database(
        db_test_target, prefix="engram_test_pns_pool",
    ) as (name, _conn):
        captured = _spy_connection_queries(monkeypatch)

        async def noop(*_a, **_k):
            return None

        monkeypatch.setattr("server.services.inbox_notify.start_listener", noop)
        monkeypatch.setattr("server.services.inbox_notify.stop_listener", noop)
        for field in ("host", "port", "user", "password"):
            monkeypatch.setattr(settings, f"db_{field}", db_test_target[field])
        monkeypatch.setattr(settings, "db_name", name)
        saved = db_mod.pool
        saved_writer = db_mod.request_log_writer_pool
        db_mod.pool = None
        db_mod.request_log_writer_pool = None
        try:
            await init_pool()
        finally:
            await close_pool()
            db_mod.pool = saved
            db_mod.request_log_writer_pool = saved_writer
        _assert_captured_ddl_in_inventory(captured)


def test_unlisted_create_table_via_fetch_fails_inventory_guard():
    captured = ["CREATE TABLE IF NOT EXISTS pns_unlisted_guard (id integer)"]
    with pytest.raises(AssertionError, match="not in inventory"):
        _assert_captured_ddl_in_inventory(captured)


def test_leading_comment_create_table_fails_inventory_guard():
    captured = [
        "-- migration\nCREATE TABLE IF NOT EXISTS pns_unlisted_comment (id integer)",
    ]
    with pytest.raises(AssertionError, match="not in inventory"):
        _assert_captured_ddl_in_inventory(captured)


def test_leading_block_comment_create_table_fails_inventory_guard():
    captured = [
        "/* migration */ CREATE TABLE IF NOT EXISTS pns_unlisted_block (id integer)",
    ]
    with pytest.raises(AssertionError, match="not in inventory"):
        _assert_captured_ddl_in_inventory(captured)


async def _init_pool_captured(db_test_target, monkeypatch, name) -> list[str]:
    captured = _spy_connection_queries(monkeypatch)

    async def noop(*_a, **_k):
        return None

    monkeypatch.setattr("server.services.inbox_notify.start_listener", noop)
    monkeypatch.setattr("server.services.inbox_notify.stop_listener", noop)
    for field in ("host", "port", "user", "password"):
        monkeypatch.setattr(settings, f"db_{field}", db_test_target[field])
    monkeypatch.setattr(settings, "db_name", name)
    saved = db_mod.pool
    saved_writer = db_mod.request_log_writer_pool
    db_mod.pool = None
    db_mod.request_log_writer_pool = None
    try:
        await init_pool()
    finally:
        await close_pool()
        db_mod.pool = saved
        db_mod.request_log_writer_pool = saved_writer
    return captured


async def test_commented_ddl_via_fetch_in_reconcile_fails_inventory_guard(
    db_test_target, monkeypatch,
):
    original = db_mod.reconcile_role_mail_heads
    injected = (
        "-- migration\nCREATE TABLE IF NOT EXISTS pns_unlisted_comment (id integer)"
    )

    async def fetch_commented_ddl(conn):
        await conn.fetch(injected)
        return await original(conn)

    monkeypatch.setattr(db_mod, "reconcile_role_mail_heads", fetch_commented_ddl)
    async with scratch_database(
        db_test_target, prefix="engram_test_pns_cmt",
    ) as (name, _conn):
        captured = await _init_pool_captured(db_test_target, monkeypatch, name)
        with pytest.raises(AssertionError, match="not in inventory"):
            _assert_captured_ddl_in_inventory(captured)


async def test_prepare_then_fetch_unlisted_ddl_fails_inventory_guard(
    db_test_target, monkeypatch,
):
    original = db_mod.reconcile_role_mail_heads
    injected = "CREATE TABLE IF NOT EXISTS pns_unlisted_prepare (id integer)"

    async def prepare_then_fetch(conn):
        prepared = await conn.prepare(injected)
        await prepared.fetch()
        return await original(conn)

    monkeypatch.setattr(db_mod, "reconcile_role_mail_heads", prepare_then_fetch)
    async with scratch_database(
        db_test_target, prefix="engram_test_pns_prep",
    ) as (name, _conn):
        captured = await _init_pool_captured(db_test_target, monkeypatch, name)
        with pytest.raises(AssertionError, match="not in inventory"):
            _assert_captured_ddl_in_inventory(captured)


def test_guard_fails_on_extra_extension_and_same_kind_dml(monkeypatch):
    extra = (
        "\nCREATE EXTENSION IF NOT EXISTS pgcrypto;\n"
        "UPDATE memories SET owner = metadata->>'principal' "
        "WHERE owner IS NULL AND metadata->>'principal' IS NOT NULL "
        "AND value = 'pns-extra';\n"
    )
    monkeypatch.setattr(db_mod, "SCHEMA_SQL", SCHEMA_SQL + extra)
    problems = _coverage_problems(iter_startup_statements())
    assert any("uncovered extension" in p and "pgcrypto" in p for p in problems)
    assert any("uncovered DML" in p and "pns-extra" in p for p in problems)


@pytest.mark.xfail(strict=True, reason="PREFLIGHT-DEFAULT-KEY-1")
async def test_default_key_backfill_needed_when_legacy_fields_remain(conn):
    name = f"pns_dk_{uuid4().hex[:12]}"
    await conn.execute(
        """
        INSERT INTO principals (name, type, token_hash, token_lookup)
        VALUES ($1, 'agent', 'pns-hash', $1)
        """,
        name,
    )
    await conn.execute(
        """
        INSERT INTO principal_keys (principal_id, name, token_hash, token_lookup)
        SELECT id, 'default', token_hash, token_lookup FROM principals WHERE name = $1
        """,
        name,
    )
    do_stmt = next(
        s for s in iter_startup_statements()
        if _is_do_block(s) and "name = 'default'" in s
    )
    rows = await classify_startup_statements(conn)
    assert _row_status(rows, do_stmt) == "needed"
    await apply_classified_startup_sql(conn)
    leftover = await conn.fetchrow(
        "SELECT token_hash, token_lookup FROM principals WHERE name = $1", name,
    )
    assert leftover["token_hash"] is None and leftover["token_lookup"] is None
