"""PREFLIGHT-NEW-STMT-1: every startup statement is proven 'needed' when missing.

Enumeration uses iter_startup_statements() — the same SCHEMA_SQL + rendered
MIGRATE_SQL walk as --preflight. A later statement is included automatically.
"""
from __future__ import annotations

from uuid import uuid4

import asyncpg
import pytest
import pytest_asyncio

from server import db as db_mod
from server.db import (
    SCHEMA_SQL,
    _ADD_CONSTRAINT,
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
    _added_columns,
    _is_dml,
    _is_do_block,
    _stmt_preview,
    execute_startup_sql,
    iter_startup_statements,
    startup_statement_is_noop,
)

# Statements the test cannot put into a 'lacks its object' state that
# preflight reports as needed. Keys are unique substrings of the SQL.
EXEMPT = {
    "CREATE EXTENSION IF NOT EXISTS vector": (
        "test role cannot DROP EXTENSION (not owner); cannot hide the object"
    ),
    "CREATE EXTENSION IF NOT EXISTS pg_trgm": (
        "test role cannot DROP EXTENSION (not owner); cannot hide the object"
    ),
    "SELECT DISTINCT namespace, substr(key, 6)": (
        "DML; inherited-mail INSERT; classifier labels INSERT as dml, never needed"
    ),
    "owner = metadata->>'principal'": (
        "DML; classifier labels UPDATE as dml, never needed"
    ),
    "user_id = LOWER(user_id)": (
        "DML; classifier labels UPDATE as dml, never needed"
    ),
    "WHERE scope = 'project' AND project IS NULL": (
        "DML; classifier labels UPDATE as dml, never needed"
    ),
    "AND (owner IS NULL OR owner = 'claude-code')": (
        "DML; owner backfill; classifier labels UPDATE as dml, never needed"
    ),
}
# Present only when owner_principal_name is configured; omitted SQL must
# not fail the stale-entry check.
_OPTIONAL_EXEMPT = frozenset({
    "AND (owner IS NULL OR owner = 'claude-code')",
})


_UNCOVERED_MSG = (
    "Add a lack setup that makes preflight report this statement 'needed' "
    "on a database that lacks its object, or list it in EXEMPT with a "
    "one-line reason."
)


def _exempt_key(stmt: str) -> str | None:
    hits = [key for key in EXEMPT if key in stmt]
    if not hits:
        return None
    if len(hits) > 1:
        raise AssertionError(
            f"multiple EXEMPT keys match {_stmt_preview(stmt)}: {hits}"
        )
    return hits[0]


def _coverage_problems(stmts: list[str]) -> list[str]:
    problems = []
    matched: set[str] = set()
    for stmt in stmts:
        key = _exempt_key(stmt)
        if key is not None:
            matched.add(key)
            continue
        if _lack_sql(stmt) is None and not _needs_copy_pending(stmt):
            problems.append(
                "uncovered startup statement (not covered, not EXEMPT): "
                f"{_stmt_preview(stmt)}\n{_UNCOVERED_MSG}"
            )
    for key, reason in EXEMPT.items():
        n = sum(1 for stmt in stmts if key in stmt)
        if n > 1:
            problems.append(
                f"EXEMPT key {key!r} matches {n} statements; it must be unique"
            )
        if key not in matched and key not in _OPTIONAL_EXEMPT:
            problems.append(f"stale EXEMPT entry {key!r}: {reason}")
        if not str(reason).strip():
            problems.append(f"EXEMPT {key!r} needs a one-line reason")
    return problems


def _needs_copy_pending(stmt: str) -> bool:
    if _LOCK_TABLE.match(stmt):
        return True
    return _is_do_block(stmt) and "name = 'default'" in stmt


def _lack_sql(stmt: str) -> list[str] | None:
    """SQL that removes the object (or creates the precondition) for stmt."""
    if _is_dml(stmt):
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
    m = _CREATE_EXT.match(stmt)
    if m:
        return [f'DROP EXTENSION IF EXISTS {m.group(1)} CASCADE']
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


async def _apply_lack(conn, stmt: str) -> None:
    if _needs_copy_pending(stmt):
        await _make_copy_pending(conn)
        return
    cmds = _lack_sql(stmt)
    assert cmds is not None, _coverage_problems([stmt])[0]
    for cmd in cmds:
        await conn.execute(cmd)


def _case_id(stmt: str) -> str:
    return _stmt_preview(stmt, 90)


_STATEMENTS = iter_startup_statements()
_COVERED = [s for s in _STATEMENTS if _exempt_key(s) is None]


@pytest_asyncio.fixture(scope="module")
async def pns_conn(db_test_target):
    name = f"engram_test_pns_{uuid4().hex[:10]}"
    admin = await asyncpg.connect(**{**db_test_target, "database": "postgres"})
    try:
        await admin.execute(f'CREATE DATABASE "{name}"')
        conn = await asyncpg.connect(**{**db_test_target, "database": name})
        try:
            await execute_startup_sql(conn, SCHEMA_SQL)
            from server.db import _render_migrate_sql
            await execute_startup_sql(conn, _render_migrate_sql())
            yield conn
        finally:
            await conn.close()
        await admin.execute(f'DROP DATABASE "{name}"')
    finally:
        await admin.close()


@pytest.fixture
async def conn(pns_conn):
    tr = pns_conn.transaction()
    await tr.start()
    try:
        yield pns_conn
    finally:
        await tr.rollback()


def test_exempt_and_coverage_are_complete():
    problems = _coverage_problems(iter_startup_statements())
    assert problems == []


def test_guard_fails_when_catalog_check_is_missing(monkeypatch):
    extra = "\nCOMMENT ON TABLE memories IS 'preflight-new-stmt-guard';\n"
    monkeypatch.setattr(db_mod, "SCHEMA_SQL", SCHEMA_SQL + extra)
    problems = _coverage_problems(iter_startup_statements())
    assert problems, "a statement with no catalog check must fail coverage"
    assert any("COMMENT ON TABLE memories" in p for p in problems)
    assert any("not EXEMPT" in p for p in problems)


async def _classify_one(conn, stmt: str) -> str:
    """Same status mapping classify_startup_statements uses for one statement."""
    if _is_dml(stmt):
        return "dml"
    try:
        noop = await startup_statement_is_noop(conn, stmt)
    except asyncpg.LockNotAvailableError:
        return "needed"
    return "current" if noop else "needed"


@pytest.mark.parametrize("stmt", _COVERED, ids=_case_id)
async def test_preflight_needed_when_object_missing(conn, stmt):
    await _apply_lack(conn, stmt)
    status = await _classify_one(conn, stmt)
    assert status == "needed", (
        f"preflight reported {status!r} after removing the object for "
        f"{_stmt_preview(stmt)}"
    )
