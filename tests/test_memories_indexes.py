import asyncio
import os
import re
import subprocess
import sys
from contextlib import asynccontextmanager
from pathlib import Path
from uuid import uuid4

import asyncpg
import pytest

from server import db as db_mod
from server.config import settings
from server.db import (
    MEMORIES_INDEX_LOCK,
    MEMORIES_INDEXES,
    SCHEMA_SQL,
    _render_migrate_sql,
    apply_memories_indexes,
    indexdef_without_with,
    init_pool,
    memories_index_ddl,
    memories_index_spec,
    memories_index_status,
    verify_memories_indexes,
)

ROOT = Path(__file__).resolve().parents[1]
_INDEX_DDL = re.compile(r"\b(?:CREATE|DROP)\s+(?:UNIQUE\s+)?INDEX\b", re.I)


def _memories_index_ddl(query) -> list[str]:
    if not isinstance(query, str):
        return []
    hits = []
    for stmt in query.split(";"):
        if not _INDEX_DDL.search(stmt):
            continue
        if re.search(r"\bON\s+(public\.)?memories\b", stmt, re.I):
            hits.append(stmt.strip())
        elif re.search(r"\bDROP\s+INDEX\b", stmt, re.I) and any(
            name in stmt for name in MEMORIES_INDEXES
        ):
            hits.append(stmt.strip())
    return hits


def test_memories_indexes_are_out_of_band():
    spec = memories_index_spec()
    assert "CREATE INDEX IF NOT EXISTS idx_memories_" not in SCHEMA_SQL
    assert re.search(r"CREATE INDEX IF NOT EXISTS \S+\s+ON memories\b", SCHEMA_SQL) is None
    for item in spec:
        assert item["create"].startswith("CREATE INDEX CONCURRENTLY IF NOT EXISTS ")
        assert f"CREATE INDEX IF NOT EXISTS {item['name']}" not in SCHEMA_SQL
    assert not (ROOT / "scripts" / "memories-indexes.sql").exists()
    assert not (ROOT / "server" / "memories_indexes.sql").exists()


@asynccontextmanager
async def _scratch(db_test_target):
    name = f"engram_test_mil_{uuid4().hex[:12]}"
    admin = await asyncpg.connect(**{**db_test_target, "database": "postgres"})
    try:
        await admin.execute(f'CREATE DATABASE "{name}"')
        conn = await asyncpg.connect(**{**db_test_target, "database": name})
        try:
            yield name, conn
        finally:
            await conn.close()
        await admin.execute(f'DROP DATABASE "{name}"')
    finally:
        await admin.close()


def _operator_env(db_test_target, name):
    env = {
        **os.environ,
        "ENGRAM_DB_HOST": str(db_test_target["host"]),
        "ENGRAM_DB_PORT": str(db_test_target["port"]),
        "ENGRAM_DB_USER": str(db_test_target["user"]),
        "ENGRAM_DB_NAME": name,
    }
    if db_test_target.get("password"):
        env["ENGRAM_DB_PASSWORD"] = db_test_target["password"]
    return env


@pytest.mark.asyncio
async def test_startup_on_empty_db_reports_missing_and_does_not_build(db_test_target):
    async with _scratch(db_test_target) as (_name, conn):
        await conn.execute(SCHEMA_SQL)
        await conn.execute(_render_migrate_sql())
        status = await verify_memories_indexes(conn)
        assert status == dict.fromkeys(MEMORIES_INDEXES, "missing")


@pytest.mark.asyncio
async def test_operator_without_schema_exits_nonzero(db_test_target):
    async with _scratch(db_test_target) as (name, _conn):
        result = subprocess.run(
            [sys.executable, str(ROOT / "scripts" / "memories-indexes.py")],
            env=_operator_env(db_test_target, name), cwd=str(ROOT),
            capture_output=True, text=True, timeout=30,
        )
        assert result.returncode != 0
        assert "start the server once to create the schema, then re-run" in result.stderr


@pytest.mark.asyncio
async def test_operator_builds_indexes_on_empty_db(db_test_target):
    async with _scratch(db_test_target) as (name, conn):
        await conn.execute(SCHEMA_SQL)
        subprocess.run(
            [sys.executable, str(ROOT / "scripts" / "memories-indexes.py")],
            env=_operator_env(db_test_target, name), check=True, cwd=str(ROOT), timeout=120,
        )
        assert await memories_index_status(conn) == dict.fromkeys(MEMORIES_INDEXES, "valid")


@pytest.mark.asyncio
async def test_canonical_create_matches_stored_pg_get_indexdef(db_test_target):
    async with _scratch(db_test_target) as (_name, conn):
        await conn.execute(SCHEMA_SQL)
        for item in memories_index_spec():
            await conn.execute(item["create"])
            row = await conn.fetchrow(
                """
                SELECT pg_get_indexdef(i.indexrelid) AS indexdef,
                       COALESCE(c.reloptions, '{}'::text[]) AS reloptions
                FROM pg_index i JOIN pg_class c ON c.oid = i.indexrelid
                WHERE c.relname = $1
                """,
                item["name"],
            )
            assert row["indexdef"] == item["indexdef"], item["name"]
            assert sorted(row["reloptions"]) == sorted(item["reloptions"]), item["name"]


@pytest.mark.asyncio
async def test_uppercase_partial_predicate_is_mismatch(db_test_target):
    name = "idx_memories_seat_project"
    async with _scratch(db_test_target) as (_name, conn):
        await conn.execute(SCHEMA_SQL)
        await apply_memories_indexes(conn)
        await conn.execute(f"DROP INDEX CONCURRENTLY IF EXISTS {name}")
        await conn.execute(
            f"CREATE INDEX CONCURRENTLY {name} ON memories (namespace, project) "
            "WHERE scope IN ('PROJECT-ROOT', 'seat') AND project IS NOT NULL"
        )
        assert (await memories_index_status(conn))[name] == "mismatch"


@pytest.mark.asyncio
async def test_reordered_with_options_are_a_match(db_test_target):
    name = "idx_memories_embedding_hnsw"
    async with _scratch(db_test_target) as (_name, conn):
        await conn.execute(SCHEMA_SQL)
        await conn.execute(
            f"CREATE INDEX CONCURRENTLY IF NOT EXISTS {name} ON memories "
            "USING hnsw (embedding vector_cosine_ops) WITH (ef_construction=64, m=16)"
        )
        for item in memories_index_spec():
            if item["name"] != name:
                await conn.execute(item["create"])
        live = await conn.fetchval(
            "SELECT pg_get_indexdef(i.indexrelid) FROM pg_index i "
            "JOIN pg_class c ON c.oid = i.indexrelid WHERE c.relname = $1",
            name,
        )
        expected = next(item["indexdef"] for item in memories_index_spec() if item["name"] == name)
        assert indexdef_without_with(live) == indexdef_without_with(expected)
        assert (await memories_index_status(conn))[name] == "valid"


@pytest.mark.asyncio
async def test_apply_memories_indexes_is_idempotent(db_test_target):
    async with _scratch(db_test_target) as (_name, conn):
        await conn.execute(SCHEMA_SQL)
        await apply_memories_indexes(conn)
        await apply_memories_indexes(conn)
        assert await memories_index_status(conn) == dict.fromkeys(MEMORIES_INDEXES, "valid")


@pytest.mark.asyncio
async def test_two_operators_with_writer_serialize_and_second_is_noop(
    db_test_target, monkeypatch,
):
    async with _scratch(db_test_target) as (name, conn):
        await conn.execute(SCHEMA_SQL)
        writer = await asyncpg.connect(**{**db_test_target, "database": name})
        first = await asyncpg.connect(**{**db_test_target, "database": name})
        second = await asyncpg.connect(**{**db_test_target, "database": name})
        stop = asyncio.Event()
        writes = {"n": 0}

        async def pump():
            i = 0
            while not stop.is_set():
                await writer.execute(
                    "INSERT INTO memories (namespace, key, value) VALUES ($1, $2, 'w')",
                    "idx-lock-writer", f"k{i}",
                )
                writes["n"] += 1
                i += 1
                await asyncio.sleep(0.01)

        task = asyncio.create_task(pump())
        try:
            await asyncio.gather(apply_memories_indexes(first), apply_memories_indexes(second))
        finally:
            stop.set()
            await task
            await writer.close()
            await first.close()
            await second.close()
        assert await memories_index_status(conn) == dict.fromkeys(MEMORIES_INDEXES, "valid")
        assert writes["n"] >= 1

        executed = []
        original = asyncpg.Connection.execute

        async def spy(self, query, *args, **kwargs):
            executed.append(query)
            return await original(self, query, *args, **kwargs)

        monkeypatch.setattr(asyncpg.Connection, "execute", spy)
        third = await asyncpg.connect(**{**db_test_target, "database": name})
        try:
            await apply_memories_indexes(third)
        finally:
            await third.close()
        hits = [hit for query in executed for hit in _memories_index_ddl(query)]
        assert hits == []


@pytest.mark.asyncio
async def test_init_pool_on_existing_indexes_issues_no_memories_index_ddl(
    db_test_target, monkeypatch,
):
    async with _scratch(db_test_target) as (name, conn):
        await conn.execute(SCHEMA_SQL)
        await apply_memories_indexes(conn)
        executed = []
        original = asyncpg.Connection.execute

        async def spy(self, query, *args, **kwargs):
            executed.append(query)
            return await original(self, query, *args, **kwargs)

        monkeypatch.setattr(asyncpg.Connection, "execute", spy)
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
            await init_pool()
        finally:
            if db_mod.pool is not None:
                await db_mod.pool.close()
            db_mod.pool = saved
        hits = [hit for query in executed for hit in _memories_index_ddl(query)]
        assert hits == []


@pytest.mark.asyncio
async def test_init_pool_on_empty_db_does_not_build_indexes(
    db_test_target, monkeypatch,
):
    async with _scratch(db_test_target) as (name, conn):
        await conn.execute(SCHEMA_SQL)
        executed = []
        original = asyncpg.Connection.execute

        async def spy(self, query, *args, **kwargs):
            executed.append(query)
            return await original(self, query, *args, **kwargs)

        monkeypatch.setattr(asyncpg.Connection, "execute", spy)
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
            pool = await init_pool()
            async with pool.acquire() as check:
                status = await memories_index_status(check)
        finally:
            if db_mod.pool is not None:
                await db_mod.pool.close()
            db_mod.pool = saved
        hits = [hit for query in executed for hit in _memories_index_ddl(query)]
        assert hits == []
        assert status == dict.fromkeys(MEMORIES_INDEXES, "missing")


@pytest.mark.asyncio
async def test_wrong_definition_is_detected_and_repaired(client, db_pool):
    name = "idx_memories_scope"
    async with db_pool.acquire() as conn:
        try:
            await conn.execute(f"DROP INDEX CONCURRENTLY IF EXISTS {name}")
            await conn.execute(f"CREATE INDEX CONCURRENTLY {name} ON memories (key)")
            assert (await memories_index_status(conn))[name] == "mismatch"
            health = (await client.get("/health")).json()
            assert health["memories_indexes"][name] == "mismatch"
            assert health["checks"]["memories_indexes"] is False
            assert health["status"] == "degraded"
            await apply_memories_indexes(conn)
            assert (await memories_index_status(conn))[name] == "valid"
        finally:
            await apply_memories_indexes(conn)


@pytest.mark.asyncio
async def test_invalid_memories_index_is_reported_and_repaired(client, db_pool):
    name = "idx_memories_key"
    async with db_pool.acquire() as conn:
        await conn.execute(
            "INSERT INTO memories (namespace, key, value) VALUES "
            "('index-lock-inv','duplicate-one','same'), "
            "('index-lock-inv','duplicate-two','same')"
        )
        try:
            await conn.execute(f"DROP INDEX CONCURRENTLY IF EXISTS {name}")
            with pytest.raises(asyncpg.UniqueViolationError):
                await conn.execute(
                    f"CREATE UNIQUE INDEX CONCURRENTLY {name} ON memories (value) "
                    "WHERE namespace = 'index-lock-inv'"
                )
            assert (await memories_index_status(conn))[name] == "invalid"
            health = (await client.get("/health")).json()
            assert health["memories_indexes"][name] == "invalid"
            await apply_memories_indexes(conn)
            assert (await memories_index_status(conn))[name] == "valid"
        finally:
            await apply_memories_indexes(conn)
            await conn.execute("DELETE FROM memories WHERE namespace = 'index-lock-inv'")


def test_installed_wheel_imports_server_db(tmp_path):
    wheels = tmp_path / "wheels"
    wheels.mkdir()
    subprocess.run(
        [sys.executable, "-m", "pip", "wheel", "--no-deps", "--wheel-dir", str(wheels), "."],
        cwd=str(ROOT), check=True, timeout=120, capture_output=True,
    )
    [wheel] = list(wheels.glob("engram-*.whl"))
    venv = tmp_path / "venv"
    subprocess.run(
        [sys.executable, "-m", "venv", "--system-site-packages", str(venv)],
        check=True, timeout=60,
    )
    python = venv / "bin" / "python"
    subprocess.run(
        [str(python), "-m", "pip", "install", "--no-deps", "--force-reinstall", str(wheel)],
        check=True, timeout=60, capture_output=True,
    )
    site_packages = next(p for p in (venv / "lib").glob("python*/site-packages"))
    env = {**os.environ, "PYTHONPATH": str(site_packages)}
    probe = r"""
from pathlib import Path
from importlib.resources import files
import server.db as d
path = Path(d.__file__).resolve()
root = Path(r'''%s''').resolve()
assert root in path.parents, (path, root)
assert files('server').joinpath('memories_indexes.json').is_file()
assert d.memories_index_ddl()
assert 'idx_memories_embedding_hnsw' in dict(d.memories_index_ddl())
""" % str(venv)
    result = subprocess.run(
        [sys.executable, "-c", probe],
        env=env, cwd=str(tmp_path), timeout=30, capture_output=True, text=True,
    )
    assert result.returncode == 0, result.stdout + result.stderr
