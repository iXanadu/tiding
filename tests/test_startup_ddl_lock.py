import asyncio
import os
import re
import subprocess
from contextlib import asynccontextmanager
from pathlib import Path
from unittest.mock import AsyncMock
from uuid import uuid4

import asyncpg
import pytest

from server import db as db_mod
from server import main
from server.config import settings
from server.db import (
    MIGRATE_SQL,
    SCHEMA_SQL,
    SchemaSnapshot,
    _is_dml,
    init_pool,
    split_sql_statements,
    startup_ddl_is_current,
)

ROOT = Path(__file__).resolve().parents[1]


@asynccontextmanager
async def _scratch(db_test_target, *, template=None):
    name = f"engram_test_sdl_{uuid4().hex[:12]}"
    admin = await asyncpg.connect(**{**db_test_target, "database": "postgres"})
    try:
        extra = f" TEMPLATE {template}" if template else ""
        await admin.execute(f'CREATE DATABASE "{name}"{extra}')
        conn = await asyncpg.connect(**{**db_test_target, "database": name})
        try:
            yield name, conn
        finally:
            await conn.close()
        await admin.execute(f'DROP DATABASE "{name}"')
    finally:
        await admin.close()


def _git_sql(rev: str, assign: str) -> str:
    src = subprocess.check_output(
        ["git", "show", f"{rev}:server/db.py"], cwd=str(ROOT), text=True,
    )
    match = re.search(rf'^{assign} = """(.*?)"""', src, re.M | re.S)
    assert match, assign
    return match.group(1)


def _migrate_for_test(sql: str) -> str:
    name = (settings.owner_principal_name or "").strip()
    if not name or not re.fullmatch(r"[A-Za-z0-9_.@-]{1,64}", name):
        return re.sub(
            r"\n\s*UPDATE memories SET owner = '__OWNER_PRINCIPAL__'.*?;",
            "", sql, flags=re.DOTALL,
        )
    return sql.replace("__OWNER_PRINCIPAL__", name)


async def _fingerprint(conn) -> dict:
    cols = [
        tuple(r)
        for r in await conn.fetch(
            """
            SELECT c.relname, a.attname,
                   pg_catalog.format_type(a.atttypid, a.atttypmod),
                   a.attnotnull,
                   pg_get_expr(ad.adbin, ad.adrelid)
            FROM pg_attribute a
            JOIN pg_class c ON c.oid = a.attrelid
            JOIN pg_namespace n ON n.oid = c.relnamespace
            LEFT JOIN pg_attrdef ad
              ON ad.adrelid = a.attrelid AND ad.adnum = a.attnum
            WHERE n.nspname = 'public' AND c.relkind = 'r'
              AND a.attnum > 0 AND NOT a.attisdropped
            ORDER BY 1, 2
            """
        )
    ]
    indexes = [
        r["indexdef"]
        for r in await conn.fetch(
            """
            SELECT indexdef FROM pg_indexes
            WHERE schemaname = 'public'
            ORDER BY tablename, indexname
            """
        )
    ]
    triggers = [
        r["def"]
        for r in await conn.fetch(
            """
            SELECT pg_get_triggerdef(t.oid, true) AS def
            FROM pg_trigger t
            JOIN pg_class c ON c.oid = t.tgrelid
            JOIN pg_namespace n ON n.oid = c.relnamespace
            WHERE n.nspname = 'public' AND NOT t.tgisinternal
            ORDER BY 1
            """
        )
    ]
    functions = [
        (r["proname"], r["prosrc"].strip())
        for r in await conn.fetch(
            """
            SELECT p.proname, p.prosrc
            FROM pg_proc p
            JOIN pg_namespace n ON n.oid = p.pronamespace
            WHERE n.nspname = 'public'
            ORDER BY 1
            """
        )
    ]
    constraints = [
        (r["rel"], r["conname"], r["def"])
        for r in await conn.fetch(
            """
            SELECT conrelid::regclass::text AS rel, conname,
                   pg_get_constraintdef(oid) AS def
            FROM pg_constraint
            WHERE connamespace = 'public'::regnamespace
            ORDER BY 1, 2
            """
        )
    ]
    execute = [
        (r["proname"], r["ok"])
        for r in await conn.fetch(
            """
            SELECT p.proname,
                   has_function_privilege('public', p.oid, 'EXECUTE') AS ok
            FROM pg_proc p
            JOIN pg_namespace n ON n.oid = p.pronamespace
            WHERE n.nspname = 'public'
            ORDER BY 1
            """
        )
    ]
    return {
        "cols": cols,
        "indexes": indexes,
        "triggers": triggers,
        "functions": functions,
        "constraints": constraints,
        "execute": execute,
    }


async def _init_on(name, db_test_target, monkeypatch):
    async def noop(*_a, **_k):
        return None

    monkeypatch.setattr("server.services.inbox_notify.start_listener", noop)
    monkeypatch.setattr("server.services.inbox_notify.stop_listener", noop)
    for field in ("host", "port", "user", "password"):
        monkeypatch.setattr(settings, f"db_{field}", db_test_target[field])
    monkeypatch.setattr(settings, "db_name", name)
    saved = db_mod.pool
    db_mod.pool = None
    try:
        return await init_pool()
    except BaseException:
        db_mod.pool = saved
        raise


async def _close_init(saved):
    from server.db import close_pool
    await close_pool()
    db_mod.pool = saved


def test_startup_sql_inventory_names_skip_or_bounded():
    empty = SchemaSnapshot()
    skipped_if_current = []
    bounded = []
    always = []
    full = SchemaSnapshot(
        tables={"memories", "request_log", "principals", "principal_keys"},
        indexes={"idx_request_log_created"},
        extensions={"vector", "pg_trgm"},
        default_key_copy_pending=False,
    )
    for stmt in split_sql_statements(SCHEMA_SQL) + split_sql_statements(MIGRATE_SQL):
        if _is_dml(stmt):
            always.append(stmt.split()[0].upper())
            assert startup_ddl_is_current(stmt, empty) is False
            continue
        if startup_ddl_is_current(stmt, empty):
            head = stmt.upper()
            assert "DROP CONSTRAINT" in head or "DROP DEFAULT" in head, stmt[:80]
        bounded.append(stmt.split()[0].upper())
        # Current-schema skip uses the snapshot, not a per-caller check.
        if stmt.lstrip().upper().startswith("LOCK TABLE"):
            assert startup_ddl_is_current(stmt, full) is True
            skipped_if_current.append("LOCK")
    assert "LOCK" in skipped_if_current
    assert "CREATE" in bounded
    assert "ALTER" in bounded
    assert "INSERT" in always or "UPDATE" in always


@pytest.mark.asyncio
async def test_init_pool_and_lifespan_with_row_exclusive(db_test_target, monkeypatch):
    async with _scratch(db_test_target) as (name, conn):
        saved = db_mod.pool
        try:
            await _init_on(name, db_test_target, monkeypatch)
            await _close_init(saved)
            saved = db_mod.pool
            holder = await asyncpg.connect(**{**db_test_target, "database": name})
            try:
                await holder.execute("BEGIN")
                await holder.execute(
                    "LOCK TABLE memories, request_log IN ROW EXCLUSIVE MODE"
                )
                async with asyncio.timeout(20):
                    await _init_on(name, db_test_target, monkeypatch)
                await _close_init(saved)
                saved = db_mod.pool
                monkeypatch.setattr(main, "init_client", AsyncMock())
                monkeypatch.setattr(main, "close_client", AsyncMock())
                monkeypatch.setattr(main, "_bootstrap_admin", AsyncMock())
                monkeypatch.setattr(main, "install_signal_hook", lambda: None)
                monkeypatch.setattr(main.seat_homes, "prepare_mode", AsyncMock())
                monkeypatch.setattr(main.project_alias, "refresh", AsyncMock())
                monkeypatch.setattr(main.address_roles, "refresh", AsyncMock())
                monkeypatch.setattr(main, "validate_display_aliases", AsyncMock())
                for flag in (
                    "cleanup_enabled", "inbox_autoresolve_enabled",
                    "inbox_janitor_enabled", "request_log_enabled",
                ):
                    monkeypatch.setattr(main.settings, flag, False)
                async with asyncio.timeout(20):
                    async with main.lifespan(main.app):
                        pass
            finally:
                await holder.execute("ROLLBACK")
                await holder.close()
        finally:
            if db_mod.pool is not None:
                await db_mod.close_pool()
            db_mod.pool = saved


@pytest.mark.asyncio
async def test_fresh_db_matches_e24d162_catalog(db_test_target, monkeypatch):
    old_schema = _git_sql("e24d162", "SCHEMA_SQL")
    old_migrate = _migrate_for_test(_git_sql("e24d162", "MIGRATE_SQL"))
    async with _scratch(db_test_target) as (legacy_name, legacy):
        await legacy.execute("CREATE EXTENSION IF NOT EXISTS vector")
        await legacy.execute("CREATE EXTENSION IF NOT EXISTS pg_trgm")
        await legacy.execute(old_schema)
        await legacy.execute(old_migrate)
        expected = await _fingerprint(legacy)
        async with _scratch(db_test_target) as (name, _conn):
            saved = db_mod.pool
            try:
                await _init_on(name, db_test_target, monkeypatch)
                async with db_mod.pool.acquire() as check:
                    got = await _fingerprint(check)
            finally:
                await _close_init(saved)
        assert got == expected


@pytest.mark.asyncio
async def test_c40e4f0_schema_still_applies(db_test_target, monkeypatch):
    old_schema = _git_sql("c40e4f0", "SCHEMA_SQL")
    old_migrate = _migrate_for_test(_git_sql("c40e4f0", "MIGRATE_SQL"))
    async with _scratch(db_test_target) as (name, conn):
        saved = db_mod.pool
        try:
            await _init_on(name, db_test_target, monkeypatch)
            await conn.execute(old_schema)
            await conn.execute(old_migrate)
        finally:
            await _close_init(saved)


@pytest.mark.asyncio
async def test_altered_trigger_function_body_is_reinstalled(
    db_test_target, monkeypatch,
):
    async with _scratch(db_test_target) as (name, conn):
        saved = db_mod.pool
        try:
            await _init_on(name, db_test_target, monkeypatch)
            await _close_init(saved)
            saved = db_mod.pool
            await conn.execute(
                """
                CREATE OR REPLACE FUNCTION remember_seat_claimant() RETURNS trigger
                LANGUAGE plpgsql AS $$
                BEGIN
                    RAISE EXCEPTION 'tampered-trigger-body';
                END;
                $$
                """
            )
            tampered = await conn.fetchval(
                "SELECT prosrc FROM pg_proc WHERE proname = 'remember_seat_claimant'"
            )
            assert "tampered-trigger-body" in tampered
            await _init_on(name, db_test_target, monkeypatch)
            restored = await conn.fetchval(
                "SELECT prosrc FROM pg_proc WHERE proname = 'remember_seat_claimant'"
            )
            assert "tampered-trigger-body" not in restored
            assert "INSERT INTO seat_claimants" in restored
        finally:
            await _close_init(saved)


@pytest.mark.asyncio
async def test_current_schema_skips_relation_locking_ddl(db_test_target, monkeypatch):
    async with _scratch(db_test_target) as (name, conn):
        saved = db_mod.pool
        try:
            await _init_on(name, db_test_target, monkeypatch)
            await _close_init(saved)
            saved = db_mod.pool
            executed = []
            original = asyncpg.Connection.execute

            async def spy(self, query, *args, **kwargs):
                executed.append(query)
                return await original(self, query, *args, **kwargs)

            monkeypatch.setattr(asyncpg.Connection, "execute", spy)
            await _init_on(name, db_test_target, monkeypatch)
            locking = []
            for q in executed:
                if not isinstance(q, str):
                    continue
                head = q.strip()
                if re.match(r"CREATE\s+OR\s+REPLACE\s+TRIGGER\b", head, re.I):
                    locking.append(head[:80])
                if re.match(r"LOCK\s+TABLE\b", head, re.I):
                    locking.append(head[:80])
                if re.match(r"ALTER\s+TABLE\s+(memories|request_log)\b", head, re.I):
                    locking.append(head[:80])
            assert locking == []
        finally:
            await _close_init(saved)
