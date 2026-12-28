import re
from contextlib import asynccontextmanager
from pathlib import Path
from uuid import uuid4

import asyncpg
import pytest

from server.db import (
    MEMORIES_INDEXES,
    SCHEMA_SQL,
    _render_migrate_sql,
    apply_memories_indexes,
    memories_index_status,
    verify_memories_indexes,
)

SQL = Path(__file__).resolve().parents[1] / "scripts" / "memories-indexes.sql"


def test_memories_indexes_are_out_of_band():
    schema = SCHEMA_SQL
    sql = SQL.read_text()
    assert "CREATE INDEX IF NOT EXISTS idx_memories_" not in schema
    assert re.search(r"CREATE INDEX IF NOT EXISTS \S+\s+ON memories\b", schema) is None
    for name in MEMORIES_INDEXES:
        assert f"CREATE INDEX CONCURRENTLY IF NOT EXISTS {name}" in sql
        assert f"CREATE INDEX IF NOT EXISTS {name}" not in schema


@asynccontextmanager
async def _scratch(db_test_target):
    name = f"engram_test_mil_{uuid4().hex[:12]}"
    admin = await asyncpg.connect(**{**db_test_target, "database": "postgres"})
    try:
        await admin.execute(f'CREATE DATABASE "{name}"')
        conn = await asyncpg.connect(**{**db_test_target, "database": name})
        try:
            yield conn
        finally:
            await conn.close()
        await admin.execute(f'DROP DATABASE "{name}"')
    finally:
        await admin.close()


@pytest.mark.asyncio
async def test_fresh_install_ends_with_valid_indexes(db_test_target):
    async with _scratch(db_test_target) as conn:
        await conn.execute(SCHEMA_SQL)
        await conn.execute(_render_migrate_sql())
        status = await verify_memories_indexes(conn)
        assert status == dict.fromkeys(MEMORIES_INDEXES, "valid")


@pytest.mark.asyncio
async def test_apply_memories_indexes_is_idempotent(db_test_target):
    async with _scratch(db_test_target) as conn:
        await conn.execute(SCHEMA_SQL)
        await apply_memories_indexes(conn)
        await apply_memories_indexes(conn)
        assert await memories_index_status(conn) == dict.fromkeys(MEMORIES_INDEXES, "valid")


@pytest.mark.asyncio
async def test_startup_on_populated_db_issues_no_plain_create_index(
    db_test_target, monkeypatch,
):
    async with _scratch(db_test_target) as conn:
        await conn.execute(SCHEMA_SQL)
        await apply_memories_indexes(conn)
        await conn.execute(
            "INSERT INTO memories (namespace, key, value) VALUES "
            "('index-lock-pop','k1','v')"
        )
        await conn.execute("DROP INDEX CONCURRENTLY IF EXISTS idx_memories_user_id")
        executed = []
        original = asyncpg.Connection.execute

        async def spy(self, query, *args, **kwargs):
            executed.append(query)
            return await original(self, query, *args, **kwargs)

        monkeypatch.setattr(asyncpg.Connection, "execute", spy)
        await verify_memories_indexes(conn)
        for query in executed:
            assert not re.search(r"CREATE\s+INDEX", query, re.I), query
        assert (await memories_index_status(conn))["idx_memories_user_id"] == "missing"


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
            assert health["checks"]["memories_indexes"] is False
            assert health["status"] == "degraded"
            await apply_memories_indexes(conn)
            assert (await memories_index_status(conn))[name] == "valid"
        finally:
            await apply_memories_indexes(conn)
            await conn.execute("DELETE FROM memories WHERE namespace = 'index-lock-inv'")
