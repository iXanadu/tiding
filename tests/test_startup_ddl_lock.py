import asyncio
import logging
import os
import re
import subprocess
import sys
import time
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
    ADD_DELIVERY_XID_COLUMN,
    ASSIGN_DELIVERY_XID_FUNCTION,
    ASSIGN_DELIVERY_XID_TRIGGER,
    EXPECTED_TRIGGERDEF,
    IDX_AUDIT_LOG_SESSION_MINT,
    IDX_MEMORIES_NS_SCOPE_UID_DELIVERY_XID,
    IDX_PRINCIPAL_KEYS_ACTIVE_NAME,
    MIGRATE_APPROVED,
    REVOKE_ASSIGN_DELIVERY_XID,
    MIGRATE_SQL,
    STARTUP_DDL_LOCK_TIMEOUT,
    pin_catalog_render,
    SCHEMA_SQL,
    STARTUP_BACKFILL_COUNT_SQL,
    _LONG_XACT_SQL,
    _is_dml,
    classify_startup_statements,
    init_pool,
    migrate_main,
    migrate_stmt_allowed,
    preflight_startup_ddl,
    split_sql_statements,
    wait_blocking_xacts,
    wait_xact_main,
    StartupWaitXactTimeout,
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
            ORDER BY c.relname, t.tgname, 1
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
            ORDER BY p.proname, p.prosrc,
                     pg_get_function_identity_arguments(p.oid)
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
            ORDER BY 1, 2, 3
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
            ORDER BY p.proname, pg_get_function_identity_arguments(p.oid)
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
    dml = 0
    bounded = []
    for stmt in split_sql_statements(SCHEMA_SQL) + split_sql_statements(MIGRATE_SQL):
        if _is_dml(stmt):
            dml += 1
            continue
        bounded.append(stmt.split()[0].upper())
    assert dml > 0
    assert "CREATE" in bounded
    assert "ALTER" in bounded
    assert "LOCK" in bounded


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
            if db_mod.pool is not None and db_mod.pool is not saved:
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
        await legacy.execute(
            "ALTER TABLE request_log ADD COLUMN IF NOT EXISTS seat_source TEXT"
        )
        await legacy.execute(
            "ALTER TABLE request_log ADD COLUMN IF NOT EXISTS "
            "seat_claimant_principal_id UUID"
        )
        await legacy.execute(
            "ALTER TABLE request_log ADD COLUMN IF NOT EXISTS actor_principal_id UUID"
        )
        await legacy.execute(
            "ALTER TABLE request_log ADD COLUMN IF NOT EXISTS actor_is_admin BOOLEAN"
        )
        await legacy.execute(
            "ALTER TABLE principals ADD COLUMN IF NOT EXISTS "
            "provision_smoke BOOLEAN NOT NULL DEFAULT false"
        )
        await legacy.execute(
            "ALTER TABLE principals ADD COLUMN IF NOT EXISTS smoke_created_by UUID"
        )
        await legacy.execute(
            "ALTER TABLE principals ADD COLUMN IF NOT EXISTS smoke_expires_at TIMESTAMPTZ"
        )
        await legacy.execute(
            "ALTER TABLE memories ADD COLUMN IF NOT EXISTS delivery_xid xid8 NOT NULL DEFAULT '0'"
        )
        await legacy.execute("""
CREATE OR REPLACE FUNCTION assign_delivery_xid() RETURNS trigger
LANGUAGE plpgsql AS $$
BEGIN
    NEW.delivery_xid := pg_current_xact_id();
    RETURN NEW;
END;
$$;
CREATE OR REPLACE TRIGGER assign_delivery_xid
BEFORE INSERT ON memories
FOR EACH ROW WHEN (NEW.scope IN ('inbox', 'wake'))
EXECUTE FUNCTION assign_delivery_xid();
REVOKE EXECUTE ON FUNCTION assign_delivery_xid() FROM PUBLIC;
""")
        await legacy.execute(IDX_MEMORIES_NS_SCOPE_UID_DELIVERY_XID)
        await legacy.execute("""
            CREATE TABLE watch_progress (
                subscription text PRIMARY KEY,
                binding jsonb NOT NULL,
                current_grant timestamptz,
                arm text NOT NULL,
                mail_next text NOT NULL,
                wake_next text NOT NULL,
                mail_more boolean NOT NULL,
                wake_more boolean NOT NULL,
                bootstrap jsonb NOT NULL,
                revision bigint NOT NULL,
                epoch uuid NOT NULL,
                attempt uuid NOT NULL,
                offers jsonb NOT NULL,
                last_commit jsonb,
                updated_at timestamptz NOT NULL
            )
        """)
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
async def test_preflight_delivery_xid_column_trigger_index_and_scope(
    db_test_target, monkeypatch,
):
    async with _scratch(db_test_target) as (name, conn):
        saved = db_mod.pool
        try:
            await _init_on(name, db_test_target, monkeypatch)
            await _close_init(saved)
            saved = db_mod.pool
            non_mail = await conn.fetchval(
                """
                INSERT INTO memories (namespace, key, value, scope, user_id, search_text)
                VALUES ('p', 'user/k', 'v', 'user', 'u', '')
                RETURNING delivery_xid::text
                """
            )
            assert non_mail == "0"
            mail = await conn.fetchval(
                """
                INSERT INTO memories (namespace, key, value, scope, user_id, search_text)
                VALUES ('p', 'inbox/k', 'v', 'inbox', 'u', '')
                RETURNING delivery_xid::text
                """
            )
            assert mail != "0"

            rows = await preflight_startup_ddl(conn)
            assert {status for _p, status in rows} <= {"current", "dml"}
            await conn.execute(
                "DROP INDEX IF EXISTS idx_memories_ns_scope_uid_delivery_xid"
            )
            missing = await preflight_startup_ddl(conn)
            needed = [p for p, s in missing if s == "needed"]
            assert any("idx_memories_ns_scope_uid_delivery_xid" in p for p in needed)

            await conn.execute(
                "DROP TRIGGER IF EXISTS assign_delivery_xid ON memories"
            )
            missing = await preflight_startup_ddl(conn)
            needed = [p for p, s in missing if s == "needed"]
            assert any("assign_delivery_xid" in p for p in needed)

            await conn.execute("DROP FUNCTION IF EXISTS assign_delivery_xid()")
            missing = await preflight_startup_ddl(conn)
            needed = [p for p, s in missing if s == "needed"]
            assert any("assign_delivery_xid" in p for p in needed)

            await conn.execute(
                "ALTER TABLE memories DROP COLUMN IF EXISTS delivery_xid CASCADE"
            )
            missing = await preflight_startup_ddl(conn)
            needed = [p for p, s in missing if s == "needed"]
            assert any("delivery_xid" in p for p in needed)

            proc = _run_db_cli(["--migrate"], db_test_target, name)
            assert proc.returncode == 0, proc.stdout + proc.stderr
            applied = [
                line[len("apply "):]
                for line in proc.stdout.splitlines()
                if line.startswith("apply ")
            ]
            assert any("delivery_xid" in line for line in applied)
            assert any("assign_delivery_xid" in line for line in applied)
            assert any("idx_memories_ns_scope_uid_delivery_xid" in line for line in applied)
            check = _run_db_cli(["--preflight"], db_test_target, name)
            assert check.returncode == 0, check.stdout + check.stderr
            after = await preflight_startup_ddl(conn)
            assert "needed" not in {status for _p, status in after}
            public_exec = await conn.fetchval(
                "SELECT has_function_privilege('public', 'assign_delivery_xid()', 'EXECUTE')"
            )
            assert public_exec is False
            await conn.execute(
                "DROP TRIGGER IF EXISTS assign_delivery_xid ON memories"
            )
            await conn.execute("DROP FUNCTION IF EXISTS assign_delivery_xid()")
        finally:
            if db_mod.pool is not None and db_mod.pool is not saved:
                await db_mod.close_pool()
            db_mod.pool = saved


@pytest.mark.asyncio
async def test_invalid_delivery_index_is_needed_then_rebuilt(
    db_test_target, monkeypatch,
):
    async with _scratch(db_test_target) as (name, conn):
        saved = db_mod.pool
        try:
            await _init_on(name, db_test_target, monkeypatch)
            await _close_init(saved)
            saved = db_mod.pool
            await conn.execute(
                "DROP INDEX IF EXISTS idx_memories_ns_scope_uid_delivery_xid"
            )
            holder = await asyncpg.connect(**{**db_test_target, "database": name})
            try:
                await holder.execute("BEGIN")
                await holder.execute(
                    """
                    INSERT INTO memories (namespace, key, value, scope, user_id, search_text)
                    VALUES ('held', 'inbox/held', 'v', 'inbox', 'held', '')
                    """
                )
                timed = _run_db_cli(["--migrate"], db_test_target, name)
                assert timed.returncode == 1, timed.stdout + timed.stderr
            finally:
                await holder.execute("ROLLBACK")
                await holder.close()
            valid = await conn.fetchval(
                """
                SELECT i.indisvalid
                FROM pg_class c
                JOIN pg_namespace n ON n.oid = c.relnamespace
                JOIN pg_index i ON i.indexrelid = c.oid
                WHERE n.nspname = 'public' AND c.relname = 'idx_memories_ns_scope_uid_delivery_xid'
                """
            )
            assert valid is False
            pre = _run_db_cli(["--preflight"], db_test_target, name)
            assert pre.returncode == 1, pre.stdout + pre.stderr
            assert "needed" in pre.stdout
            assert "idx_memories_ns_scope_uid_delivery_xid" in pre.stdout
            rebuilt = _run_db_cli(["--migrate"], db_test_target, name)
            assert rebuilt.returncode == 0, rebuilt.stdout + rebuilt.stderr
            check = _run_db_cli(["--preflight"], db_test_target, name)
            assert check.returncode == 0, check.stdout + check.stderr
            valid = await conn.fetchval(
                """
                SELECT i.indisvalid
                FROM pg_class c
                JOIN pg_namespace n ON n.oid = c.relnamespace
                JOIN pg_index i ON i.indexrelid = c.oid
                WHERE n.nspname = 'public' AND c.relname = 'idx_memories_ns_scope_uid_delivery_xid'
                """
            )
            assert valid is True
        finally:
            if db_mod.pool is not None and db_mod.pool is not saved:
                await db_mod.close_pool()
            db_mod.pool = saved


@pytest.mark.asyncio
async def test_migrate_concurrent_index_with_pg_catalog_search_path(
    db_test_target, monkeypatch,
):
    async with _scratch(db_test_target) as (name, conn):
        saved = db_mod.pool
        try:
            await _init_on(name, db_test_target, monkeypatch)
            await _close_init(saved)
            saved = db_mod.pool
            await conn.execute(
                "DROP INDEX IF EXISTS idx_memories_ns_scope_uid_delivery_xid"
            )
            await conn.execute(
                f'ALTER DATABASE "{name}" SET search_path = pg_catalog'
            )
            proc = _run_db_cli(["--migrate"], db_test_target, name)
            assert proc.returncode == 0, proc.stdout + proc.stderr
            exists = await conn.fetchval(
                """
                SELECT EXISTS (
                    SELECT 1 FROM pg_class c
                    JOIN pg_namespace n ON n.oid = c.relnamespace
                    WHERE n.nspname = 'public'
                      AND c.relname = 'idx_memories_ns_scope_uid_delivery_xid'
                )
                """
            )
            assert exists is True
        finally:
            if db_mod.pool is not None and db_mod.pool is not saved:
                await db_mod.close_pool()
            db_mod.pool = saved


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


def _cli_env(db_test_target, name):
    env = {
        **os.environ,
        "ENGRAM_DB_HOST": str(db_test_target["host"]),
        "ENGRAM_DB_PORT": str(db_test_target["port"]),
        "ENGRAM_DB_USER": str(db_test_target["user"]),
        "ENGRAM_DB_NAME": name,
        "ENGRAM_DB_PASSWORD": str(db_test_target.get("password") or ""),
    }
    return env


def _point_cli_settings(monkeypatch, db_test_target, name):
    for field in ("host", "port", "user", "password"):
        monkeypatch.setattr(settings, f"db_{field}", db_test_target[field])
    monkeypatch.setattr(settings, "db_name", name)


def _run_db_cli(args, db_test_target, name, extra_env=None):
    env = _cli_env(db_test_target, name)
    if extra_env:
        env.update(extra_env)
    return subprocess.run(
        [sys.executable, "-m", "server.db", *args],
        cwd=str(ROOT), env=env, capture_output=True, text=True, timeout=30,
    )


@pytest.mark.asyncio
async def test_preflight_current_missing_column_and_altered_trigger(
    db_test_target, monkeypatch,
):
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
                async with asyncio.timeout(10):
                    rows = await preflight_startup_ddl(conn)
                assert {status for _p, status in rows} <= {"current", "dml"}
                assert "needed" not in {status for _p, status in rows}
                proc = _run_db_cli(["--preflight"], db_test_target, name)
                assert proc.returncode == 0, proc.stdout + proc.stderr
                assert "preflight: all startup DDL current" in proc.stdout
            finally:
                await holder.execute("ROLLBACK")
                await holder.close()

            await conn.execute("ALTER TABLE memories DROP COLUMN written_at")
            missing = await preflight_startup_ddl(conn)
            needed = [p for p, s in missing if s == "needed"]
            assert any("written_at" in p for p in needed)
            proc = _run_db_cli(["--preflight"], db_test_target, name)
            assert proc.returncode == 1
            assert "needed" in proc.stdout
            assert "written_at" in proc.stdout

            await conn.execute(
                "ALTER TABLE memories ADD COLUMN IF NOT EXISTS written_at TIMESTAMPTZ"
            )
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
            altered = await preflight_startup_ddl(conn)
            needed = [p for p, s in altered if s == "needed"]
            assert any("remember_seat_claimant" in p for p in needed)
            proc = _run_db_cli(["--preflight"], db_test_target, name)
            assert proc.returncode == 1
            assert "remember_seat_claimant" in proc.stdout
        finally:
            if db_mod.pool is not None and db_mod.pool is not saved:
                await db_mod.close_pool()
            db_mod.pool = saved


@pytest.mark.asyncio
async def test_wait_xact_refuses_long_lock_without_query_text(db_test_target, monkeypatch):
    assert re.search(r"\ba\.query\b", _LONG_XACT_SQL) is None
    async with _scratch(db_test_target) as (name, conn):
        saved = db_mod.pool
        try:
            await _init_on(name, db_test_target, monkeypatch)
            await _close_init(saved)
            saved = db_mod.pool
            holder = await asyncpg.connect(
                **{**db_test_target, "database": name},
                server_settings={"application_name": "engram-ddl-lock-test"},
            )
            try:
                await holder.execute("BEGIN")
                await holder.execute("LOCK TABLE memories IN ROW EXCLUSIVE MODE")
                await asyncio.sleep(1.2)
                rows = await wait_blocking_xacts(conn, age_s=1, wait_s=2)
                assert rows
                assert rows[0]["pid"] == holder.get_server_pid()
                assert rows[0]["application_name"] == "engram-ddl-lock-test"
                proc = _run_db_cli(
                    ["--wait-xact"], db_test_target, name,
                    extra_env={
                        "ENGRAM_RESTART_XACT_AGE_S": "1",
                        "ENGRAM_RESTART_XACT_WAIT_S": "2",
                    },
                )
                assert proc.returncode == 1
                assert f"pid={holder.get_server_pid()}" in proc.stdout
                assert "application_name=engram-ddl-lock-test" in proc.stdout
                assert "LOCK TABLE" not in proc.stdout
                assert "SELECT" not in proc.stdout.split("wait-xact", 1)[-1]
            finally:
                await holder.execute("ROLLBACK")
                await holder.close()
        finally:
            if db_mod.pool is not None and db_mod.pool is not saved:
                await db_mod.close_pool()
            db_mod.pool = saved


def test_restart_sh_refuses_on_failed_preflight(tmp_path):
    scripts = tmp_path / "scripts"
    scripts.mkdir()
    (scripts / "restart.sh").write_text(
        (ROOT / "scripts" / "restart.sh").read_text()
    )
    (scripts / "health_usable.py").write_text("# unused\n")
    (scripts / "resolve-venv-python.sh").write_text(
        '#!/bin/sh\nprintf "%s\\n" "$TEST_PYTHON_WRAPPER"\n'
    )
    (scripts / "resolve-venv-python.sh").chmod(0o755)
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    wrapper = bin_dir / "python-stub"
    wrapper.write_text(
        '#!/bin/sh\n'
        'for a in "$@"; do\n'
        '  if [ "$a" = --preflight ]; then\n'
        '    echo "needed   ALTER TABLE memories ADD COLUMN IF NOT EXISTS written_at"\n'
        '    echo "preflight: 1 needed statement(s); refusing a restart that would stop the running process"\n'
        '    exit 1\n'
        '  fi\n'
        'done\n'
        'echo SHOULD_NOT_REACH\n'
        'exit 0\n'
    )
    wrapper.chmod(0o755)
    for name, body in {
        "uname": "echo Linux",
        "sudo": 'echo STOPPED >&2; exit 1',
        "systemctl": 'echo STOPPED >&2; exit 1',
    }.items():
        path = bin_dir / name
        path.write_text(f"#!/bin/sh\n{body}\n")
        path.chmod(0o755)
    result = subprocess.run(
        ["bash", str(scripts / "restart.sh")],
        env={
            "PATH": f"{bin_dir}{os.pathsep}{os.environ.get('PATH', os.defpath)}",
            "TEST_PYTHON_WRAPPER": str(wrapper),
        },
        capture_output=True, text=True, timeout=10,
    )
    assert result.returncode == 1
    assert "Refusing to stop the running service" in result.stdout
    assert "old process is still serving" in result.stdout
    assert "STOPPED" not in result.stderr
    assert "SHOULD_NOT_REACH" not in result.stdout


@pytest.mark.asyncio
async def test_backfill_wheres_are_empty_on_current_db(db_test_target, monkeypatch):
    async with _scratch(db_test_target) as (name, conn):
        saved = db_mod.pool
        try:
            await _init_on(name, db_test_target, monkeypatch)
            await conn.execute(
                "INSERT INTO memories (namespace, key, value) VALUES ('sdl', 'k1', 'v')"
            )
            for sql in STARTUP_BACKFILL_COUNT_SQL:
                assert await conn.fetchval(sql) == 0, sql
        finally:
            await _close_init(saved)


@pytest.mark.asyncio
async def test_init_pool_with_for_update_on_memories_row(db_test_target, monkeypatch):
    async with _scratch(db_test_target) as (name, conn):
        saved = db_mod.pool
        try:
            await _init_on(name, db_test_target, monkeypatch)
            await _close_init(saved)
            saved = db_mod.pool
            row_id = await conn.fetchval(
                "INSERT INTO memories (namespace, key, value) "
                "VALUES ('sdl-lock', 'k', 'v') RETURNING id"
            )
            holder = await asyncpg.connect(**{**db_test_target, "database": name})
            try:
                await holder.execute("BEGIN")
                await holder.execute(
                    "SELECT id FROM memories WHERE id = $1 FOR UPDATE", row_id
                )
                async with asyncio.timeout(15):
                    await _init_on(name, db_test_target, monkeypatch)
            finally:
                await holder.execute("ROLLBACK")
                await holder.close()
        finally:
            if db_mod.pool is not None and db_mod.pool is not saved:
                await db_mod.close_pool()
            db_mod.pool = saved


@pytest.mark.asyncio
async def test_backfill_defers_held_row_then_runs_next_startup(
    db_test_target, monkeypatch,
):
    async with _scratch(db_test_target) as (name, conn):
        saved = db_mod.pool
        try:
            await _init_on(name, db_test_target, monkeypatch)
            await _close_init(saved)
            saved = db_mod.pool
            row_id = await conn.fetchval(
                """
                INSERT INTO memories (namespace, key, value, metadata)
                VALUES (
                    'sdl-bf', 'k-held', 'v',
                    '{"principal": "held-principal"}'::jsonb
                )
                RETURNING id
                """
            )
            holder = await asyncpg.connect(**{**db_test_target, "database": name})
            try:
                await holder.execute("BEGIN")
                await holder.execute(
                    "SELECT id FROM memories WHERE id = $1 FOR UPDATE", row_id
                )
                async with asyncio.timeout(15):
                    await _init_on(name, db_test_target, monkeypatch)
                await _close_init(saved)
                saved = db_mod.pool
                pending = await conn.fetchval(
                    "SELECT count(*) FROM memories WHERE id = $1 AND owner IS NULL",
                    row_id,
                )
                assert pending == 1
            finally:
                await holder.execute("ROLLBACK")
                await holder.close()
            await _init_on(name, db_test_target, monkeypatch)
            remaining = await conn.fetchval(
                "SELECT count(*) FROM memories WHERE id = $1 AND owner IS NULL",
                row_id,
            )
            assert remaining == 0
        finally:
            if db_mod.pool is not None and db_mod.pool is not saved:
                await db_mod.close_pool()
            db_mod.pool = saved


@pytest.mark.asyncio
async def test_disabled_trigger_is_not_skipped(db_test_target, monkeypatch):
    async with _scratch(db_test_target) as (name, conn):
        saved = db_mod.pool
        try:
            await _init_on(name, db_test_target, monkeypatch)
            await _close_init(saved)
            saved = db_mod.pool
            await conn.execute(
                "ALTER TABLE memories DISABLE TRIGGER remember_seat_claimant"
            )
            executed = []
            original = asyncpg.Connection.execute

            async def spy(self, query, *args, **kwargs):
                executed.append(query)
                return await original(self, query, *args, **kwargs)

            monkeypatch.setattr(asyncpg.Connection, "execute", spy)
            await _init_on(name, db_test_target, monkeypatch)
            assert any(
                isinstance(q, str)
                and re.match(
                    r"CREATE\s+OR\s+REPLACE\s+TRIGGER\s+remember_seat_claimant\b",
                    q.strip(),
                    re.I,
                )
                for q in executed
            )
        finally:
            await _close_init(saved)


@pytest.mark.asyncio
async def test_startup_seat_home_pass_skips_busy_lock(
    db_test_target, monkeypatch,
):
    from server.services import inbox_authz, seat_homes

    async with _scratch(db_test_target) as (name, conn):
        saved = db_mod.pool
        holder = None
        try:
            await _init_on(name, db_test_target, monkeypatch)
            seat = "sdl-busy-cursor-2"
            await conn.execute(
                """
                INSERT INTO memories (namespace, key, value, scope, project)
                VALUES ($1, $2, 'v', 'seat', 'sdl-busy')
                """,
                settings.primary_namespace, f"seat/{seat}",
            )
            holder = await asyncpg.connect(**{**db_test_target, "database": name})
            await holder.execute("BEGIN")
            await inbox_authz.lock_names(holder, "seat", [seat])
            monkeypatch.setattr(settings, "inbox_authz_mode", "enforce")
            monkeypatch.setattr(settings, "standby_mode", False)
            async with asyncio.timeout(8):
                skipped = await seat_homes.prepare_mode(startup=True)
            assert any(name == seat for name, _ in skipped)
        finally:
            if holder is not None:
                await holder.execute("ROLLBACK")
                await holder.close()
            await _close_init(saved)


@pytest.mark.asyncio
async def test_startup_seat_home_retry_logs_are_bounded(
    db_test_target, monkeypatch, caplog,
):
    from server.services import inbox_authz, seat_homes

    async with _scratch(db_test_target) as (name, conn):
        saved = db_mod.pool
        holder = None
        released = False
        caplog.set_level(logging.INFO, logger="server.services.seat_homes")
        try:
            await _init_on(name, db_test_target, monkeypatch)
            seat = "sdl-retry-log-cursor-2"
            await conn.execute(
                """
                INSERT INTO memories (namespace, key, value, scope, project)
                VALUES ($1, $2, 'v', 'seat', 'sdl-retry-log')
                """,
                settings.primary_namespace, f"seat/{seat}",
            )
            holder = await asyncpg.connect(**{**db_test_target, "database": name})
            await holder.execute("BEGIN")
            await inbox_authz.lock_names(holder, "seat", [seat])
            monkeypatch.setattr(settings, "inbox_authz_mode", "enforce")
            monkeypatch.setattr(settings, "standby_mode", False)
            monkeypatch.setattr(seat_homes, "_mode", "off")
            clock = 0.0
            real_sleep = asyncio.sleep

            async def fake_sleep(delay):
                nonlocal clock, released
                clock += delay
                if clock >= 130 and not released:
                    await holder.execute("ROLLBACK")
                    released = True
                await real_sleep(0)

            monkeypatch.setattr(seat_homes, "_monotonic", lambda: clock)
            monkeypatch.setattr(seat_homes.asyncio, "sleep", fake_sleep)
            async with asyncio.timeout(30):
                skipped = await seat_homes.prepare_mode(startup=True)
                assert any(name == seat for name, _ in skipped)
                clock += 7  # embedding/bootstrap gap after the skip
                await seat_homes.retry_skipped_seats(skipped)
            messages = [
                r for r in caplog.records
                if r.name == "server.services.seat_homes" and seat in r.getMessage()
            ]
            skips = [r for r in messages if "startup seat-home skip" in r.getMessage()]
            busy = [r for r in messages if "retry still busy" in r.getMessage()]
            prepared = [r for r in messages if "retry prepared" in r.getMessage()]
            assert len(skips) == 1 and skips[0].levelno == logging.WARNING
            busy_secs = [
                int(re.search(r"\((\d+)s\)", r.getMessage()).group(1)) for r in busy
            ]
            assert busy_secs == [60, 120]
            assert all(r.levelno == logging.WARNING for r in busy)
            assert len(prepared) == 1 and prepared[0].levelno == logging.INFO
            total = int(re.search(r"after (\d+)s", prepared[0].getMessage()).group(1))
            assert total == 130
            assert clock == 130
        finally:
            if holder is not None:
                if not released:
                    await holder.execute("ROLLBACK")
                await holder.close()
            await _close_init(saved)


@pytest.mark.asyncio
async def test_lifespan_shutdown_completes_while_seat_lock_held(
    db_test_target, monkeypatch,
):
    from server.services import inbox_authz

    async with _scratch(db_test_target) as (name, conn):
        saved = db_mod.pool
        holder = None
        try:
            await _init_on(name, db_test_target, monkeypatch)
            seat = "sdl-shutdown-cursor-2"
            await conn.execute(
                """
                INSERT INTO memories (namespace, key, value, scope, project)
                VALUES ($1, $2, 'v', 'seat', 'sdl-shut')
                """,
                settings.primary_namespace, f"seat/{seat}",
            )
            holder = await asyncpg.connect(**{**db_test_target, "database": name})
            await holder.execute("BEGIN")
            await inbox_authz.lock_names(holder, "seat", [seat])
            monkeypatch.setattr(main, "init_pool", AsyncMock())
            monkeypatch.setattr(main, "close_pool", AsyncMock())
            monkeypatch.setattr(main, "init_client", AsyncMock())
            monkeypatch.setattr(main, "close_client", AsyncMock())
            monkeypatch.setattr(main, "_bootstrap_admin", AsyncMock())
            monkeypatch.setattr(main, "install_signal_hook", lambda: None)
            monkeypatch.setattr(main.project_alias, "refresh", AsyncMock())
            monkeypatch.setattr(main.address_roles, "refresh", AsyncMock())
            monkeypatch.setattr(main, "validate_display_aliases", AsyncMock())
            monkeypatch.setattr(main.settings, "inbox_authz_mode", "enforce")
            monkeypatch.setattr(main.settings, "standby_mode", False)

            async def _idle():
                await asyncio.Event().wait()

            monkeypatch.setattr(main, "seat_sweep_loop", _idle)
            monkeypatch.setattr(main, "smoke_expiry_sweep_loop", _idle)
            monkeypatch.setattr(main, "_project_alias_refresh_loop", _idle)
            for flag in (
                "cleanup_enabled", "inbox_autoresolve_enabled",
                "inbox_janitor_enabled", "request_log_enabled",
            ):
                monkeypatch.setattr(main.settings, flag, False)
            async with asyncio.timeout(15):
                async with main.lifespan(main.app):
                    pass
        finally:
            if holder is not None:
                await holder.execute("ROLLBACK")
                await holder.close()
            if db_mod.pool is not None and db_mod.pool is not saved:
                await db_mod.close_pool()
            db_mod.pool = saved


@pytest.mark.asyncio
async def test_fresh_install_triggerdef_matches_constants(db_test_target, monkeypatch):
    async with _scratch(db_test_target) as (name, conn):
        saved = db_mod.pool
        try:
            await _init_on(name, db_test_target, monkeypatch)
            async with conn.transaction():
                await pin_catalog_render(conn)
                live = {
                    (r["tgname"], r["relname"]): r["def"]
                    for r in await conn.fetch(
                        """
                        SELECT t.tgname, c.relname,
                               pg_get_triggerdef(t.oid, true) AS def
                        FROM pg_trigger t
                        JOIN pg_class c ON c.oid = t.tgrelid
                        JOIN pg_namespace n ON n.oid = c.relnamespace
                        WHERE n.nspname = 'public' AND NOT t.tgisinternal
                        """
                    )
                }
            assert live == EXPECTED_TRIGGERDEF
        finally:
            await _close_init(saved)


@pytest.mark.asyncio
async def test_public_seat_trigger_literal_is_needed(db_test_target, monkeypatch):
    async with _scratch(db_test_target) as (name, conn):
        saved = db_mod.pool
        try:
            await _init_on(name, db_test_target, monkeypatch)
            await conn.execute(
                """
                CREATE OR REPLACE TRIGGER remember_seat_claimant
                AFTER INSERT OR UPDATE OF metadata ON memories
                FOR EACH ROW WHEN (NEW.scope = 'public.seat' AND NEW.project IS NOT NULL)
                EXECUTE FUNCTION remember_seat_claimant()
                """
            )
            rows = await preflight_startup_ddl(conn)
            needed = [p for p, s in rows if s == "needed"]
            assert any("remember_seat_claimant" in p for p in needed)
        finally:
            await _close_init(saved)


def test_wait_xact_outer_wait_for_10ms_plus_slack(monkeypatch):
    async def hang(*, age_s, budget, wait_s=None):
        await asyncio.sleep(2)
        return []

    monkeypatch.setattr(db_mod, "_wait_xact_run", hang)
    monkeypatch.setenv("ENGRAM_RESTART_CONNECT_TIMEOUT_S", "0.01")
    monkeypatch.setenv("ENGRAM_RESTART_XACT_WAIT_S", "0")
    monkeypatch.setenv("ENGRAM_WAIT_XACT_SLACK_S", "0.05")
    t0 = time.monotonic()
    rc = asyncio.run(wait_xact_main())
    elapsed = time.monotonic() - t0
    assert rc == 1
    assert elapsed < 0.01 + 0.2


@pytest.mark.asyncio
async def test_wait_blocking_xacts_zero_remainder_fails_closed(db_test_target):
    async with _scratch(db_test_target) as (_name, conn):
        with pytest.raises(StartupWaitXactTimeout):
            await wait_blocking_xacts(conn, age_s=1, wait_s=0)


@pytest.mark.asyncio
async def test_wait_blocking_xacts_recomputes_budget_after_set():
    class Conn:
        async def execute(self, _sql):
            await asyncio.sleep(0.05)

        async def fetch(self, *_a, **_k):
            raise AssertionError("fetch must not run when remainder is 0")

    with pytest.raises(StartupWaitXactTimeout):
        await wait_blocking_xacts(Conn(), age_s=1, wait_s=0.04)


def test_wait_xact_late_empty_fetch_exits_1(monkeypatch):
    class Conn:
        async def execute(self, _sql):
            return None

        async def fetch(self, *_a, **_k):
            await asyncio.sleep(0.08)
            return []

    async def stall(*, age_s, budget, wait_s=None):
        return await wait_blocking_xacts(Conn(), age_s=1, wait_s=0.03)

    monkeypatch.setattr(db_mod, "_wait_xact_run", stall)
    monkeypatch.setenv("ENGRAM_RESTART_CONNECT_TIMEOUT_S", "1")
    monkeypatch.setenv("ENGRAM_RESTART_XACT_WAIT_S", "0.03")
    assert asyncio.run(wait_xact_main()) == 1


@pytest.mark.asyncio
async def test_quote_all_identifiers_database_guc_is_pinned(
    db_test_target, monkeypatch,
):
    async with _scratch(db_test_target) as (name, conn):
        saved = db_mod.pool
        holder = None
        try:
            await _init_on(name, db_test_target, monkeypatch)
            await _close_init(saved)
            saved = db_mod.pool
            admin = await asyncpg.connect(**{**db_test_target, "database": "postgres"})
            try:
                await admin.execute(
                    f'ALTER DATABASE "{name}" SET quote_all_identifiers = on'
                )
            finally:
                await admin.close()
            pinned = await asyncpg.connect(**{**db_test_target, "database": name})
            try:
                assert await pinned.fetchval("SHOW quote_all_identifiers") == "on"
                rows = await preflight_startup_ddl(pinned)
                assert "needed" not in {status for _p, status in rows}
            finally:
                await pinned.close()
            holder = await asyncpg.connect(**{**db_test_target, "database": name})
            await holder.execute("BEGIN")
            await holder.execute(
                "LOCK TABLE memories, request_log IN ROW EXCLUSIVE MODE"
            )
            async with asyncio.timeout(20):
                await _init_on(name, db_test_target, monkeypatch)
        finally:
            if holder is not None:
                await holder.execute("ROLLBACK")
                await holder.close()
            admin = await asyncpg.connect(**{**db_test_target, "database": "postgres"})
            try:
                await admin.execute(
                    f'ALTER DATABASE "{name}" RESET quote_all_identifiers'
                )
            finally:
                await admin.close()
            if db_mod.pool is not None and db_mod.pool is not saved:
                await db_mod.close_pool()
            db_mod.pool = saved


SEAT_ACT_REQUEST_LOG_COLS = ("machine", "project", "seat", "principal_key")


async def _request_log_cols(conn) -> set[str]:
    rows = await conn.fetch(
        """
        SELECT a.attname
        FROM pg_attribute a
        JOIN pg_class c ON c.oid = a.attrelid
        JOIN pg_namespace n ON n.oid = c.relnamespace
        WHERE n.nspname = 'public' AND c.relname = 'request_log'
          AND a.attnum > 0 AND NOT a.attisdropped
        """
    )
    return {r["attname"] for r in rows}


def _lock_timeout_s() -> float:
    text = STARTUP_DDL_LOCK_TIMEOUT.strip().lower()
    if text.endswith("ms"):
        return float(text[:-2]) / 1000.0
    if text.endswith("s"):
        return float(text[:-1])
    return float(text)


@pytest.mark.asyncio
async def test_migrate_adds_missing_seat_act_request_log_columns(
    db_test_target, monkeypatch,
):
    async with _scratch(db_test_target) as (name, conn):
        saved = db_mod.pool
        try:
            await _init_on(name, db_test_target, monkeypatch)
            await _close_init(saved)
            saved = db_mod.pool
            before = await _request_log_cols(conn)
            assert set(SEAT_ACT_REQUEST_LOG_COLS) <= before
            for col in SEAT_ACT_REQUEST_LOG_COLS:
                await conn.execute(f"ALTER TABLE request_log DROP COLUMN {col}")
            missing = await _request_log_cols(conn)
            assert not (set(SEAT_ACT_REQUEST_LOG_COLS) & missing)
            pre = _run_db_cli(["--preflight"], db_test_target, name)
            assert pre.returncode == 1
            needed_previews = [
                line.split(None, 1)[1]
                for line in pre.stdout.splitlines()
                if line.startswith("needed")
            ]
            proc = _run_db_cli(["--migrate"], db_test_target, name)
            assert proc.returncode == 0, proc.stdout + proc.stderr
            apply_lines = [
                line[len("apply "):]
                for line in proc.stdout.splitlines()
                if line.startswith("apply ")
            ]
            assert apply_lines == needed_previews
            for col in SEAT_ACT_REQUEST_LOG_COLS:
                assert any(col in line for line in apply_lines)
            extra_alters = [
                line for line in apply_lines
                if "ADD COLUMN" in line.upper()
                and not any(col in line for col in SEAT_ACT_REQUEST_LOG_COLS)
            ]
            assert extra_alters == []
            after = await _request_log_cols(conn)
            assert set(SEAT_ACT_REQUEST_LOG_COLS) <= after
            assert after - missing == set(SEAT_ACT_REQUEST_LOG_COLS)
            check = _run_db_cli(["--preflight"], db_test_target, name)
            assert check.returncode == 0, check.stdout + check.stderr
            assert "preflight: all startup DDL current" in check.stdout
        finally:
            if db_mod.pool is not None and db_mod.pool is not saved:
                await db_mod.close_pool()
            db_mod.pool = saved


@pytest.mark.asyncio
async def test_migrate_current_db_applies_nothing(db_test_target, monkeypatch):
    async with _scratch(db_test_target) as (name, conn):
        saved = db_mod.pool
        try:
            await _init_on(name, db_test_target, monkeypatch)
            await _close_init(saved)
            saved = db_mod.pool
            fp = await _fingerprint(conn)
            proc = _run_db_cli(["--migrate"], db_test_target, name)
            assert proc.returncode == 0, proc.stdout + proc.stderr
            assert [ln for ln in proc.stdout.splitlines() if ln.startswith("apply ")] == []
            assert "migrate: all startup DDL current" in proc.stdout
            assert await _fingerprint(conn) == fp
        finally:
            if db_mod.pool is not None and db_mod.pool is not saved:
                await db_mod.close_pool()
            db_mod.pool = saved


@pytest.mark.asyncio
async def test_migrate_lock_timeout_applies_nothing_further(
    db_test_target, monkeypatch,
):
    bound = _lock_timeout_s()
    async with _scratch(db_test_target) as (name, conn):
        saved = db_mod.pool
        holder = None
        try:
            await _init_on(name, db_test_target, monkeypatch)
            await _close_init(saved)
            saved = db_mod.pool
            for col in SEAT_ACT_REQUEST_LOG_COLS:
                await conn.execute(f"ALTER TABLE request_log DROP COLUMN {col}")
            fp = await _fingerprint(conn)
            holder = await asyncpg.connect(**{**db_test_target, "database": name})
            await holder.execute("BEGIN")
            await holder.execute("LOCK TABLE request_log")
            t0 = time.monotonic()
            proc = _run_db_cli(["--migrate"], db_test_target, name)
            elapsed = time.monotonic() - t0
            assert proc.returncode != 0, proc.stdout + proc.stderr
            assert elapsed >= bound - 0.5
            assert elapsed < bound + 8
            assert STARTUP_DDL_LOCK_TIMEOUT in proc.stdout
            assert "request_log" in proc.stdout
            still = await _request_log_cols(conn)
            assert not (set(SEAT_ACT_REQUEST_LOG_COLS) & still)
        finally:
            if holder is not None:
                await holder.execute("ROLLBACK")
                await holder.close()
                holder = None
            if db_mod.pool is not None and db_mod.pool is not saved:
                await db_mod.close_pool()
            db_mod.pool = saved
        assert await _fingerprint(conn) == fp


@pytest.mark.asyncio
async def test_migrate_never_executes_dml(db_test_target, monkeypatch):
    async with _scratch(db_test_target) as (name, conn):
        saved = db_mod.pool
        try:
            await _init_on(name, db_test_target, monkeypatch)
            await _close_init(saved)
            saved = db_mod.pool
            row_id = await conn.fetchval(
                """
                INSERT INTO memories (namespace, key, value, metadata)
                VALUES (
                    'mig-dml', 'k', 'v',
                    '{"principal": "held-principal"}'::jsonb
                )
                RETURNING id
                """
            )
            classified = await classify_startup_statements(conn)
            dml_stmts = [stmt for stmt, status in classified if status == "dml"]
            assert dml_stmts, "classifier must still report dml backfills"
            executed = []
            original = asyncpg.Connection.execute

            async def spy(self, query, *args, **kwargs):
                executed.append(query)
                return await original(self, query, *args, **kwargs)

            monkeypatch.setattr(asyncpg.Connection, "execute", spy)
            for field in ("host", "port", "user", "password"):
                monkeypatch.setattr(settings, f"db_{field}", db_test_target[field])
            monkeypatch.setattr(settings, "db_name", name)
            rc = await migrate_main(dry_run=False)
            assert rc == 0
            collapsed = [
                re.sub(r"\s+", " ", q.strip())
                for q in executed
                if isinstance(q, str)
            ]
            for stmt in dml_stmts:
                needle = re.sub(r"\s+", " ", stmt.strip())
                assert all(needle not in q for q in collapsed)
            assert not any(
                isinstance(q, str)
                and re.match(r"(INSERT|UPDATE|DELETE)\b", q.strip(), re.I)
                for q in executed
            )
            owner = await conn.fetchval(
                "SELECT owner FROM memories WHERE id = $1", row_id,
            )
            assert owner is None
        finally:
            if db_mod.pool is not None and db_mod.pool is not saved:
                await db_mod.close_pool()
            db_mod.pool = saved


@pytest.mark.asyncio
async def test_migrate_dry_run_changes_nothing(db_test_target, monkeypatch):
    async with _scratch(db_test_target) as (name, conn):
        saved = db_mod.pool
        try:
            await _init_on(name, db_test_target, monkeypatch)
            await _close_init(saved)
            saved = db_mod.pool
            for col in SEAT_ACT_REQUEST_LOG_COLS:
                await conn.execute(f"ALTER TABLE request_log DROP COLUMN {col}")
            fp = await _fingerprint(conn)
            proc = _run_db_cli(["--migrate", "--dry-run"], db_test_target, name)
            assert proc.returncode == 1, proc.stdout + proc.stderr
            assert "apply " in proc.stdout
            assert "dry-run" in proc.stdout
            assert await _fingerprint(conn) == fp
            still = await _request_log_cols(conn)
            assert not (set(SEAT_ACT_REQUEST_LOG_COLS) & still)
        finally:
            if db_mod.pool is not None and db_mod.pool is not saved:
                await db_mod.close_pool()
            db_mod.pool = saved


def test_migrate_stmt_allowed_by_shape_not_first_keyword():
    assert migrate_stmt_allowed("CREATE TABLE IF NOT EXISTS scratch (id integer)")
    assert not migrate_stmt_allowed("CREATE TABLE IF NOT EXISTS scratch (id int)")
    assert not migrate_stmt_allowed(
        "CREATE TABLE IF NOT EXISTS scratch AS SELECT 1 AS id"
    )
    assert not migrate_stmt_allowed(
        "CREATE TABLE IF NOT EXISTS scratch (id integer); DROP TABLE scratch"
    )
    assert not migrate_stmt_allowed(
        "CREATE UNIQUE INDEX IF NOT EXISTS idx_x ON t (a) WHERE a IS NOT NULL"
    )
    assert migrate_stmt_allowed(IDX_PRINCIPAL_KEYS_ACTIVE_NAME)
    assert IDX_PRINCIPAL_KEYS_ACTIVE_NAME in MIGRATE_APPROVED
    assert not migrate_stmt_allowed(IDX_AUDIT_LOG_SESSION_MINT)
    assert IDX_AUDIT_LOG_SESSION_MINT not in MIGRATE_APPROVED
    assert migrate_stmt_allowed("CREATE EXTENSION IF NOT EXISTS vector")
    assert migrate_stmt_allowed("CREATE EXTENSION IF NOT EXISTS pg_trgm")
    assert not migrate_stmt_allowed("CREATE EXTENSION IF NOT EXISTS citext")
    assert migrate_stmt_allowed(
        "ALTER TABLE request_log ADD COLUMN IF NOT EXISTS machine TEXT"
    )
    assert migrate_stmt_allowed(
        "ALTER TABLE principals ADD COLUMN IF NOT EXISTS "
        "is_key_admin BOOLEAN NOT NULL DEFAULT FALSE"
    )
    assert migrate_stmt_allowed(
        "ALTER TABLE principals ADD COLUMN IF NOT EXISTS "
        "assign_roles BOOLEAN NOT NULL DEFAULT false"
    )
    assert migrate_stmt_allowed(
        "ALTER TABLE principal_keys ADD COLUMN IF NOT EXISTS "
        "issuer JSONB NOT NULL DEFAULT '{\"is_admin\": true}'"
    )
    assert not migrate_stmt_allowed(
        "ALTER TABLE t ADD COLUMN IF NOT EXISTS c serial"
    )
    assert not migrate_stmt_allowed(
        "ALTER TABLE t ADD COLUMN IF NOT EXISTS c TEXT NOT NULL DEFAULT NULL"
    )
    assert not migrate_stmt_allowed("CREATE INDEX CONCURRENTLY IF NOT EXISTS idx_x ON t (a)")
    assert migrate_stmt_allowed(IDX_MEMORIES_NS_SCOPE_UID_DELIVERY_XID)
    assert migrate_stmt_allowed(ADD_DELIVERY_XID_COLUMN)
    assert migrate_stmt_allowed(
        "ALTER TABLE memories ADD COLUMN IF NOT EXISTS delivery_xid "
        "xid8 NOT NULL DEFAULT '0'"
    )
    assert migrate_stmt_allowed(ASSIGN_DELIVERY_XID_FUNCTION)
    assert migrate_stmt_allowed(ASSIGN_DELIVERY_XID_TRIGGER)
    assert migrate_stmt_allowed(REVOKE_ASSIGN_DELIVERY_XID)
    assert not migrate_stmt_allowed(
        "ALTER TABLE t ADD COLUMN IF NOT EXISTS c xid8 NOT NULL"
    )
    assert not migrate_stmt_allowed(
        "ALTER TABLE t ADD COLUMN IF NOT EXISTS c xid8 NOT NULL DEFAULT '0'"
    )
    assert not migrate_stmt_allowed("CREATE TABLE IF NOT EXISTS scratch (id xid8)")
    assert not migrate_stmt_allowed(
        "CREATE TABLE IF NOT EXISTS scratch (delivery_xid xid8 NOT NULL DEFAULT '0')"
    )
    assert not migrate_stmt_allowed("LOCK TABLE principals, principal_keys IN SHARE ROW EXCLUSIVE MODE")
    assert not migrate_stmt_allowed(
        "ALTER TABLE memories DROP CONSTRAINT IF EXISTS "
        "memories_namespace_key_scope_user_id_key"
    )
    assert not migrate_stmt_allowed("CREATE OR REPLACE FUNCTION remember_seat_claimant() RETURNS trigger LANGUAGE plpgsql AS $$ BEGIN RETURN NEW; END $$")
    assert not migrate_stmt_allowed(
        "ALTER TABLE principals ADD COLUMN IF NOT EXISTS person TEXT "
        "REFERENCES principals(name) ON UPDATE CASCADE"
    )
    assert not migrate_stmt_allowed(
        "ALTER TABLE t ADD COLUMN IF NOT EXISTS c TIMESTAMPTZ DEFAULT now()"
    )
    do_block = """
    DO $$
    BEGIN
        INSERT INTO principal_keys (principal_id, name, token_hash)
        SELECT p.id, 'default', p.token_hash FROM principals p
        WHERE p.token_hash IS NOT NULL;
        UPDATE principals SET token_hash = NULL;
    END $$
    """
    assert not _is_dml(do_block)
    assert not migrate_stmt_allowed(do_block)


def test_migrate_create_table_not_null_allowed():
    assert migrate_stmt_allowed(
        "CREATE TABLE IF NOT EXISTS seat_homes ("
        "namespace TEXT NOT NULL, seat TEXT NOT NULL, project TEXT, "
        "PRIMARY KEY (namespace, seat))"
    )
    assert migrate_stmt_allowed(
        "CREATE TABLE IF NOT EXISTS seat_claimants ("
        "namespace TEXT NOT NULL, seat TEXT NOT NULL, project TEXT NOT NULL, "
        "claimant TEXT, host TEXT, mail_blocked BOOLEAN NOT NULL DEFAULT false, "
        "PRIMARY KEY (namespace, seat, project))"
    )


def test_migrate_refuses_quoted_primary_key():
    assert not migrate_stmt_allowed(
        'CREATE TABLE IF NOT EXISTS t (id integer, PRIMARY KEY ("id"))'
    )


def test_migrate_refuses_unique_with_comment():
    assert not migrate_stmt_allowed(
        "CREATE TABLE IF NOT EXISTS t (id integer, UNIQUE (id /* x */))"
    )


def test_migrate_refuses_primary_key_missing_column():
    assert not migrate_stmt_allowed(
        "CREATE TABLE IF NOT EXISTS t (id integer, PRIMARY KEY (missing_col))"
    )


def test_migrate_refuses_empty_comma_item():
    assert not migrate_stmt_allowed(
        "CREATE TABLE IF NOT EXISTS t (id integer,)"
    )
    assert not migrate_stmt_allowed(
        "CREATE TABLE IF NOT EXISTS t (id integer,, name text)"
    )


def test_migrate_accepts_text_array_and_vector_in_both_forms():
    assert migrate_stmt_allowed(
        "CREATE TABLE IF NOT EXISTS t (tags text[], emb vector(3))"
    )
    assert migrate_stmt_allowed(
        "ALTER TABLE t ADD COLUMN IF NOT EXISTS tags text[]"
    )
    assert migrate_stmt_allowed(
        "ALTER TABLE t ADD COLUMN IF NOT EXISTS emb vector(3)"
    )


def test_migrate_refuses_like_as_column_name():
    assert not migrate_stmt_allowed(
        "CREATE TABLE IF NOT EXISTS t (LIKE text)"
    )
    assert not migrate_stmt_allowed(
        "ALTER TABLE t ADD COLUMN IF NOT EXISTS like text"
    )


def test_migrate_refuses_constraint_as_column_name():
    assert not migrate_stmt_allowed(
        "CREATE TABLE IF NOT EXISTS t (constraint text)"
    )
    assert not migrate_stmt_allowed(
        "ALTER TABLE t ADD COLUMN IF NOT EXISTS CONSTRAINT text"
    )


def test_migrate_refuses_backslash_and_escape_default_literals():
    assert not migrate_stmt_allowed(
        "ALTER TABLE t ADD COLUMN IF NOT EXISTS c TEXT DEFAULT 'a\\b'"
    )
    assert not migrate_stmt_allowed(
        "ALTER TABLE t ADD COLUMN IF NOT EXISTS c TEXT DEFAULT E'x'"
    )
    assert not migrate_stmt_allowed(
        "ALTER TABLE t ADD COLUMN IF NOT EXISTS c TEXT DEFAULT $$x$$"
    )
    assert not migrate_stmt_allowed(
        "CREATE TABLE IF NOT EXISTS t (c TEXT DEFAULT $tag$x$tag$)"
    )
    assert migrate_stmt_allowed(
        "ALTER TABLE t ADD COLUMN IF NOT EXISTS c TEXT DEFAULT 'ok'"
    )


def test_migrate_cli_usage_has_copyable_migrate_lines():
    import io
    from contextlib import redirect_stdout, redirect_stderr

    buf = io.StringIO()
    err = io.StringIO()
    try:
        with redirect_stdout(buf), redirect_stderr(err):
            db_mod.run_cli(["--help"])
    except SystemExit as exc:
        assert exc.code == 0
    text = buf.getvalue() + err.getvalue()
    assert "[--dry-run]" not in text
    assert "python -m server.db --migrate --dry-run" in text
    assert "python -m server.db --migrate" in text


async def _memories_uniques(conn) -> set[str]:
    rows = await conn.fetch(
        """
        SELECT conname FROM pg_constraint
        WHERE conrelid = 'memories'::regclass AND contype = 'u'
        """
    )
    return {r["conname"] for r in rows}


def _cli_has_plan(proc) -> bool:
    return any(
        line.startswith(("needed", "current", "dml", "apply ", "refused "))
        for line in proc.stdout.splitlines()
    )


def _cli_traceback(proc) -> bool:
    blob = proc.stderr + proc.stdout
    return "Traceback" in blob or "TimeoutError" in blob


@pytest.mark.asyncio
async def test_migrate_refuses_needed_do_block_unchanged(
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
                INSERT INTO principals (name, type, token_hash, token_lookup)
                VALUES ('mig-copy-probe', 'agent', 'held-hash', 'held-lookup')
                """
            )
            pid = await conn.fetchval(
                "SELECT id FROM principals WHERE name = 'mig-copy-probe'"
            )
            await conn.execute(
                "DELETE FROM principal_keys WHERE principal_id = $1", pid,
            )
            fp = await _fingerprint(conn)
            hash_before = await conn.fetchval(
                "SELECT token_hash FROM principals WHERE name = 'mig-copy-probe'"
            )
            keys_before = await conn.fetchval(
                "SELECT count(*) FROM principal_keys WHERE principal_id = $1", pid,
            )
            proc = _run_db_cli(["--migrate"], db_test_target, name)
            dry = _run_db_cli(["--migrate", "--dry-run"], db_test_target, name)
            assert proc.returncode == 3, proc.stdout + proc.stderr
            assert dry.returncode == 3, dry.stdout + dry.stderr
            assert "refused " in proc.stdout
            assert "needs startup or a reviewed manual step" in proc.stdout
            assert "DO $$" in proc.stdout.upper() or "do $$" in proc.stdout.lower()
            assert await _fingerprint(conn) == fp
            hash_after = await conn.fetchval(
                "SELECT token_hash FROM principals WHERE name = 'mig-copy-probe'"
            )
            keys_after = await conn.fetchval(
                "SELECT count(*) FROM principal_keys WHERE principal_id = $1", pid,
            )
            assert hash_after == hash_before == "held-hash"
            assert keys_after == keys_before == 0
        finally:
            if db_mod.pool is not None and db_mod.pool is not saved:
                await db_mod.close_pool()
            db_mod.pool = saved


@pytest.mark.asyncio
async def test_migrate_legacy_unique_never_drops_both_constraints(
    db_test_target, monkeypatch,
):
    async with _scratch(db_test_target) as (name, conn):
        saved = db_mod.pool
        try:
            await _init_on(name, db_test_target, monkeypatch)
            await _close_init(saved)
            saved = db_mod.pool
            await conn.execute(
                "ALTER TABLE memories DROP CONSTRAINT IF EXISTS "
                "memories_namespace_key_scope_user_id_project_key"
            )
            await conn.execute(
                "ALTER TABLE memories ADD CONSTRAINT "
                "memories_namespace_key_scope_user_id_key "
                "UNIQUE (namespace, key, scope, user_id)"
            )
            before = await _memories_uniques(conn)
            assert "memories_namespace_key_scope_user_id_key" in before
            assert "memories_namespace_key_scope_user_id_project_key" not in before
            proc = _run_db_cli(["--migrate"], db_test_target, name)
            after = await _memories_uniques(conn)
            assert after, proc.stdout + proc.stderr
            assert not (
                "memories_namespace_key_scope_user_id_key" not in after
                and "memories_namespace_key_scope_user_id_project_key" not in after
            )
            if proc.returncode == 3:
                assert after == before
            else:
                assert proc.returncode == 0, proc.stdout + proc.stderr
                assert "memories_namespace_key_scope_user_id_project_key" in after
        finally:
            if db_mod.pool is not None and db_mod.pool is not saved:
                await db_mod.close_pool()
            db_mod.pool = saved


@pytest.mark.asyncio
async def test_preflight_and_migrate_same_lock_same_outcome(
    db_test_target, monkeypatch,
):
    async with _scratch(db_test_target) as (name, conn):
        saved = db_mod.pool
        holder = None
        try:
            await _init_on(name, db_test_target, monkeypatch)
            await _close_init(saved)
            saved = db_mod.pool
            holder = await asyncpg.connect(**{**db_test_target, "database": name})
            await holder.execute("BEGIN")
            await holder.execute("LOCK TABLE principals")
            pre = _run_db_cli(["--preflight"], db_test_target, name)
            mig = _run_db_cli(["--migrate"], db_test_target, name)
            assert _cli_has_plan(pre) == _cli_has_plan(mig), (
                pre.stdout + pre.stderr + "\n---\n" + mig.stdout + mig.stderr
            )
            assert _cli_traceback(pre) == _cli_traceback(mig), (
                pre.stdout + pre.stderr + "\n---\n" + mig.stdout + mig.stderr
            )
        finally:
            if holder is not None:
                await holder.execute("ROLLBACK")
                await holder.close()
            if db_mod.pool is not None and db_mod.pool is not saved:
                await db_mod.close_pool()
            db_mod.pool = saved


async def _init_scratch(db_test_target, monkeypatch, name):
    saved = db_mod.pool
    await _init_on(name, db_test_target, monkeypatch)
    await _close_init(saved)
    return db_mod.pool


@pytest.mark.asyncio
async def test_migrate_refuses_ctas(db_test_target, monkeypatch):
    async with _scratch(db_test_target) as (name, conn):
        saved = db_mod.pool
        try:
            saved = await _init_scratch(db_test_target, monkeypatch, name)
            fp = await _fingerprint(conn)
            monkeypatch.setattr(
                db_mod, "SCHEMA_SQL",
                SCHEMA_SQL + (
                    "\nCREATE TABLE IF NOT EXISTS mig_ctas_probe "
                    "AS SELECT 1 AS id;\n"
                ),
            )
            _point_cli_settings(monkeypatch, db_test_target, name)
            rc = await migrate_main(dry_run=False)
            assert rc == 3
            assert await _fingerprint(conn) == fp
            exists = await conn.fetchval(
                """
                SELECT EXISTS (
                    SELECT 1 FROM pg_class c
                    JOIN pg_namespace n ON n.oid = c.relnamespace
                    WHERE n.nspname = 'public' AND c.relname = 'mig_ctas_probe'
                )
                """
            )
            assert not exists
        finally:
            if db_mod.pool is not None and db_mod.pool is not saved:
                await db_mod.close_pool()
            db_mod.pool = saved


@pytest.mark.asyncio
async def test_migrate_mixed_allowed_and_like_applies_nothing(
    db_test_target, monkeypatch,
):
    async with _scratch(db_test_target) as (name, conn):
        saved = db_mod.pool
        try:
            saved = await _init_scratch(db_test_target, monkeypatch, name)
            fp = await _fingerprint(conn)
            extra = (
                "\nALTER TABLE request_log ADD COLUMN IF NOT EXISTS "
                "mig_r5_extra TEXT;\n"
                "CREATE TABLE IF NOT EXISTS mig_like_probe (LIKE text);\n"
            )
            monkeypatch.setattr(db_mod, "SCHEMA_SQL", SCHEMA_SQL + extra)
            _point_cli_settings(monkeypatch, db_test_target, name)
            rc = await migrate_main(dry_run=False)
            assert rc == 3
            assert await _fingerprint(conn) == fp
            assert "mig_r5_extra" not in await _request_log_cols(conn)
            exists = await conn.fetchval(
                """
                SELECT EXISTS (
                    SELECT 1 FROM pg_class c
                    JOIN pg_namespace n ON n.oid = c.relnamespace
                    WHERE n.nspname = 'public' AND c.relname = 'mig_like_probe'
                )
                """
            )
            assert not exists
        finally:
            if db_mod.pool is not None and db_mod.pool is not saved:
                await db_mod.close_pool()
            db_mod.pool = saved


@pytest.mark.asyncio
async def test_migrate_refuses_multi_statement(db_test_target, monkeypatch):
    async with _scratch(db_test_target) as (name, conn):
        saved = db_mod.pool
        try:
            saved = await _init_scratch(db_test_target, monkeypatch, name)
            fp = await _fingerprint(conn)
            extra = (
                "CREATE TABLE IF NOT EXISTS mig_multi_probe (id integer); "
                "DROP TABLE IF EXISTS request_log"
            )
            monkeypatch.setattr(
                db_mod, "SCHEMA_SQL", SCHEMA_SQL + "\n" + extra + ";\n",
            )
            _point_cli_settings(monkeypatch, db_test_target, name)
            rc = await migrate_main(dry_run=False)
            assert rc == 3
            assert await _fingerprint(conn) == fp
            exists = await conn.fetchval(
                """
                SELECT EXISTS (
                    SELECT 1 FROM pg_class c
                    JOIN pg_namespace n ON n.oid = c.relnamespace
                    WHERE n.nspname = 'public' AND c.relname = 'mig_multi_probe'
                )
                """
            )
            assert not exists
            assert await conn.fetchval(
                """
                SELECT EXISTS (
                    SELECT 1 FROM pg_class c
                    JOIN pg_namespace n ON n.oid = c.relnamespace
                    WHERE n.nspname = 'public' AND c.relname = 'request_log'
                )
                """
            )
        finally:
            if db_mod.pool is not None and db_mod.pool is not saved:
                await db_mod.close_pool()
            db_mod.pool = saved


@pytest.mark.asyncio
async def test_migrate_refuses_serial_add_column(db_test_target, monkeypatch):
    async with _scratch(db_test_target) as (name, conn):
        saved = db_mod.pool
        try:
            saved = await _init_scratch(db_test_target, monkeypatch, name)
            fp = await _fingerprint(conn)
            monkeypatch.setattr(
                db_mod, "MIGRATE_SQL",
                MIGRATE_SQL + (
                    "\nALTER TABLE request_log ADD COLUMN IF NOT EXISTS "
                    "mig_serial serial;\n"
                ),
            )
            _point_cli_settings(monkeypatch, db_test_target, name)
            rc = await migrate_main(dry_run=False)
            assert rc == 3
            assert await _fingerprint(conn) == fp
            assert "mig_serial" not in await _request_log_cols(conn)
        finally:
            if db_mod.pool is not None and db_mod.pool is not saved:
                await db_mod.close_pool()
            db_mod.pool = saved


@pytest.mark.asyncio
async def test_migrate_refuses_not_null_default_null(
    db_test_target, monkeypatch,
):
    async with _scratch(db_test_target) as (name, conn):
        saved = db_mod.pool
        try:
            saved = await _init_scratch(db_test_target, monkeypatch, name)
            fp = await _fingerprint(conn)
            monkeypatch.setattr(
                db_mod, "MIGRATE_SQL",
                MIGRATE_SQL + (
                    "\nALTER TABLE request_log ADD COLUMN IF NOT EXISTS "
                    "mig_nnnull TEXT NOT NULL DEFAULT NULL;\n"
                ),
            )
            _point_cli_settings(monkeypatch, db_test_target, name)
            rc = await migrate_main(dry_run=False)
            assert rc == 3
            assert await _fingerprint(conn) == fp
            assert "mig_nnnull" not in await _request_log_cols(conn)
        finally:
            if db_mod.pool is not None and db_mod.pool is not saved:
                await db_mod.close_pool()
            db_mod.pool = saved


@pytest.mark.asyncio
async def test_migrate_applies_create_table_not_null(
    db_test_target, monkeypatch,
):
    async with _scratch(db_test_target) as (name, conn):
        saved = db_mod.pool
        try:
            saved = await _init_scratch(db_test_target, monkeypatch, name)
            extra = (
                "\nCREATE TABLE IF NOT EXISTS mig_nn_probe (\n"
                "    id integer NOT NULL,\n"
                "    name text NOT NULL,\n"
                "    PRIMARY KEY (id)\n"
                ");\n"
            )
            monkeypatch.setattr(db_mod, "SCHEMA_SQL", SCHEMA_SQL + extra)
            _point_cli_settings(monkeypatch, db_test_target, name)
            rc = await migrate_main(dry_run=False)
            assert rc == 0
            rows = {
                r["attname"]: r["attnotnull"]
                for r in await conn.fetch(
                    """
                    SELECT a.attname, a.attnotnull
                    FROM pg_attribute a
                    JOIN pg_class c ON c.oid = a.attrelid
                    JOIN pg_namespace n ON n.oid = c.relnamespace
                    WHERE n.nspname = 'public' AND c.relname = 'mig_nn_probe'
                      AND a.attnum > 0 AND NOT a.attisdropped
                    """
                )
            }
            assert rows["id"] is True
            assert rows["name"] is True
        finally:
            if db_mod.pool is not None and db_mod.pool is not saved:
                await db_mod.close_pool()
            db_mod.pool = saved


@pytest.mark.asyncio
async def test_migrate_applies_not_null_default_false(
    db_test_target, monkeypatch,
):
    async with _scratch(db_test_target) as (name, conn):
        saved = db_mod.pool
        try:
            saved = await _init_scratch(db_test_target, monkeypatch, name)
            await conn.execute(
                "ALTER TABLE principals DROP COLUMN IF EXISTS assign_roles"
            )
            has_col = await conn.fetchval(
                """
                SELECT EXISTS (
                    SELECT 1 FROM pg_attribute a
                    JOIN pg_class c ON c.oid = a.attrelid
                    JOIN pg_namespace n ON n.oid = c.relnamespace
                    WHERE n.nspname = 'public' AND c.relname = 'principals'
                      AND a.attname = 'assign_roles' AND a.attnum > 0
                      AND NOT a.attisdropped
                )
                """
            )
            assert not has_col
            proc = _run_db_cli(["--migrate"], db_test_target, name)
            assert proc.returncode == 0, proc.stdout + proc.stderr
            has_col = await conn.fetchval(
                """
                SELECT EXISTS (
                    SELECT 1 FROM pg_attribute a
                    JOIN pg_class c ON c.oid = a.attrelid
                    JOIN pg_namespace n ON n.oid = c.relnamespace
                    WHERE n.nspname = 'public' AND c.relname = 'principals'
                      AND a.attname = 'assign_roles' AND a.attnum > 0
                      AND NOT a.attisdropped
                )
                """
            )
            assert has_col
            check = _run_db_cli(["--preflight"], db_test_target, name)
            assert check.returncode == 0, check.stdout + check.stderr
        finally:
            if db_mod.pool is not None and db_mod.pool is not saved:
                await db_mod.close_pool()
            db_mod.pool = saved


@pytest.mark.asyncio
async def test_migrate_index_name_collision_rolls_back_column(
    db_test_target, monkeypatch,
):
    async with _scratch(db_test_target) as (name, conn):
        saved = db_mod.pool
        try:
            saved = await _init_scratch(db_test_target, monkeypatch, name)
            await conn.execute(
                "ALTER TABLE principals DROP COLUMN IF EXISTS assign_roles"
            )
            await conn.execute("DROP INDEX IF EXISTS idx_principals_type")
            await conn.execute(
                "CREATE TABLE idx_principals_type (id integer)"
            )
            fp = await _fingerprint(conn)
            proc = _run_db_cli(["--migrate"], db_test_target, name)
            assert proc.returncode == 1, proc.stdout + proc.stderr
            assert "still needed after apply" in proc.stdout
            assert "idx_principals_type" in proc.stdout
            assert await _fingerprint(conn) == fp
            has_col = await conn.fetchval(
                """
                SELECT EXISTS (
                    SELECT 1 FROM pg_attribute a
                    JOIN pg_class c ON c.oid = a.attrelid
                    JOIN pg_namespace n ON n.oid = c.relnamespace
                    WHERE n.nspname = 'public' AND c.relname = 'principals'
                      AND a.attname = 'assign_roles' AND a.attnum > 0
                      AND NOT a.attisdropped
                )
                """
            )
            assert not has_col
        finally:
            if db_mod.pool is not None and db_mod.pool is not saved:
                await db_mod.close_pool()
            db_mod.pool = saved


@pytest.mark.asyncio
async def test_migrate_refuses_unapproved_index_in_startup_source(
    db_test_target, monkeypatch,
):
    async with _scratch(db_test_target) as (name, conn):
        saved = db_mod.pool
        try:
            saved = await _init_scratch(db_test_target, monkeypatch, name)
            await conn.execute("DROP INDEX IF EXISTS idx_audit_log_session_mint")
            fp = await _fingerprint(conn)
            assert IDX_AUDIT_LOG_SESSION_MINT in MIGRATE_SQL
            assert IDX_AUDIT_LOG_SESSION_MINT not in MIGRATE_APPROVED
            proc = _run_db_cli(["--migrate"], db_test_target, name)
            assert proc.returncode == 3, proc.stdout + proc.stderr
            assert "refused " in proc.stdout
            assert "idx_audit_log_session_mint" in proc.stdout
            assert await _fingerprint(conn) == fp
        finally:
            if db_mod.pool is not None and db_mod.pool is not saved:
                await db_mod.close_pool()
            db_mod.pool = saved


@pytest.mark.asyncio
async def test_migrate_namespace_default_legacy_rolls_back(
    db_test_target, monkeypatch,
):
    async with _scratch(db_test_target) as (name, conn):
        saved = db_mod.pool
        try:
            saved = await _init_scratch(db_test_target, monkeypatch, name)
            await conn.execute(
                "ALTER TABLE memories ALTER COLUMN namespace SET DEFAULT 'legacy'"
            )
            fp = await _fingerprint(conn)
            proc = _run_db_cli(["--migrate"], db_test_target, name)
            assert proc.returncode in (1, 3), proc.stdout + proc.stderr
            assert await _fingerprint(conn) == fp
            default = await conn.fetchval(
                """
                SELECT pg_get_expr(ad.adbin, ad.adrelid)
                FROM pg_attrdef ad
                JOIN pg_attribute a ON a.attrelid = ad.adrelid AND a.attnum = ad.adnum
                JOIN pg_class c ON c.oid = a.attrelid
                JOIN pg_namespace n ON n.oid = c.relnamespace
                WHERE n.nspname = 'public' AND c.relname = 'memories'
                  AND a.attname = 'namespace'
                """
            )
            assert default is not None
            assert "legacy" in default
        finally:
            if db_mod.pool is not None and db_mod.pool is not saved:
                await db_mod.close_pool()
            db_mod.pool = saved


@pytest.mark.asyncio
async def test_migrate_refuses_backslash_default_when_scs_off(
    db_test_target, monkeypatch,
):
    async with _scratch(db_test_target) as (name, conn):
        saved = db_mod.pool
        try:
            saved = await _init_scratch(db_test_target, monkeypatch, name)
            await conn.execute("SET standard_conforming_strings = off")
            fp = await _fingerprint(conn)
            extra = (
                "\nALTER TABLE request_log ADD COLUMN IF NOT EXISTS "
                "mig_bs TEXT DEFAULT 'a\\b';\n"
            )
            monkeypatch.setattr(db_mod, "MIGRATE_SQL", MIGRATE_SQL + extra)
            _point_cli_settings(monkeypatch, db_test_target, name)
            orig = db_mod._cli_connect_apply

            async def connect_scs_off():
                apply_conn = await orig()
                await apply_conn.execute("SET standard_conforming_strings = off")
                return apply_conn

            monkeypatch.setattr(db_mod, "_cli_connect_apply", connect_scs_off)
            rc = await migrate_main(dry_run=False)
            assert rc == 3
            assert await _fingerprint(conn) == fp
            assert "mig_bs" not in await _request_log_cols(conn)
        finally:
            if db_mod.pool is not None and db_mod.pool is not saved:
                await db_mod.close_pool()
            db_mod.pool = saved


@pytest.mark.asyncio
async def test_migrate_apply_show_standard_conforming_strings_on(
    db_test_target, monkeypatch,
):
    async with _scratch(db_test_target) as (name, conn):
        saved = db_mod.pool
        try:
            saved = await _init_scratch(db_test_target, monkeypatch, name)
            extra = (
                "\nALTER TABLE request_log ADD COLUMN IF NOT EXISTS "
                "mig_scs_probe TEXT;\n"
            )
            monkeypatch.setattr(db_mod, "SCHEMA_SQL", SCHEMA_SQL + extra)
            _point_cli_settings(monkeypatch, db_test_target, name)
            shown = []
            orig = db_mod._cli_connect_apply

            async def connect_scs_off():
                apply_conn = await orig()
                await apply_conn.execute("SET standard_conforming_strings = off")
                return apply_conn

            monkeypatch.setattr(db_mod, "_cli_connect_apply", connect_scs_off)
            original = asyncpg.Connection.execute

            async def spy(self, query, *args, **kwargs):
                result = await original(self, query, *args, **kwargs)
                if (
                    isinstance(query, str)
                    and "SET LOCAL standard_conforming_strings" in query
                ):
                    shown.append(
                        await self.fetchval("SHOW standard_conforming_strings")
                    )
                return result

            monkeypatch.setattr(asyncpg.Connection, "execute", spy)
            rc = await migrate_main(dry_run=False)
            assert rc == 0, shown
            assert shown
            assert shown[0] in ("on", True)
            assert "mig_scs_probe" in await _request_log_cols(conn)
        finally:
            if db_mod.pool is not None and db_mod.pool is not saved:
                await db_mod.close_pool()
            db_mod.pool = saved


