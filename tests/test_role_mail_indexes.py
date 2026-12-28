from pathlib import Path

import asyncpg
import pytest

from server.db import ROLE_MAIL_INDEXES, SCHEMA_SQL, role_mail_index_status

SQL = Path(__file__).resolve().parents[1] / "scripts" / "role-mail-indexes.sql"


def test_role_mail_startup_leaves_inbox_indexes_out_of_band():
    for name in ROLE_MAIL_INDEXES:
        assert name not in SCHEMA_SQL
        assert f"CREATE INDEX CONCURRENTLY IF NOT EXISTS {name}" in SQL.read_text()


@pytest.mark.asyncio
async def test_index_build_handles_invalid_indexes_and_retries(client, db_pool):
    precheck, statements = SQL.read_text().split("$$;", 1)
    recipient, sent = ROLE_MAIL_INDEXES
    async with db_pool.acquire() as conn:
        await conn.execute(
            "INSERT INTO memories (namespace, key, value) VALUES "
            "('index-test','duplicate-one','same'), ('index-test','duplicate-two','same')"
        )
        try:
            with pytest.raises(asyncpg.UniqueViolationError):
                await conn.execute(
                    f"CREATE UNIQUE INDEX CONCURRENTLY {recipient} ON memories (value) "
                    "WHERE namespace = 'index-test'"
                )
            assert (await role_mail_index_status(conn))[recipient] == "invalid"
            health = await client.get("/health")
            assert health.json()["role_mail_indexes"][recipient] == "invalid"
            with pytest.raises(asyncpg.RaiseError, match="Invalid role-mail index"):
                await conn.execute(precheck + "$$;")
            await conn.execute(f"DROP INDEX CONCURRENTLY {recipient}")
            for _ in range(2):
                await conn.execute(precheck + "$$;")
                for statement in statements.split(";"):
                    if statement.strip():
                        await conn.execute(statement)
                assert await role_mail_index_status(conn) == {recipient: "valid", sent: "valid"}
        finally:
            await conn.execute(f"DROP INDEX CONCURRENTLY IF EXISTS {recipient}")
            await conn.execute(f"DROP INDEX CONCURRENTLY IF EXISTS {sent}")
            await conn.execute("DELETE FROM memories WHERE namespace = 'index-test'")
