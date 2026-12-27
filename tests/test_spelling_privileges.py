"""Run cutover privilege checks with separately provisioned PostgreSQL logins."""

import os
from uuid import uuid4

import asyncpg
import pytest

from server.services.spelling_cutover import migrate_spellings

OWNER = "spelling_owner"
MAINTENANCE = "spelling_maintenance"


async def test_registry_guards_under_runtime_grants(db_test_target):
    target = db_test_target
    runtime = target["user"]
    database = f"engram_test_sacl_{uuid4().hex[:12]}"
    admin = await asyncpg.connect(**{**target, "database": "postgres"})
    try:
        present = await admin.fetchval(
            "SELECT count(*) FROM pg_roles WHERE rolname = ANY($1::text[])",
            [OWNER, MAINTENANCE],
        )
        if present != 2:
            pytest.skip("requires provisioned spelling_owner and spelling_maintenance on the test instance")
        await admin.execute(f'CREATE DATABASE "{database}"')
        try:
            await admin.execute(f'GRANT CONNECT ON DATABASE "{database}" TO {MAINTENANCE}')
            target = {**target, "database": database}
            runtime_conn = await asyncpg.connect(**target)
            try:
                await runtime_conn.execute("""
                    CREATE EXTENSION IF NOT EXISTS vector;
                    CREATE EXTENSION IF NOT EXISTS pg_trgm;
                """)
                await runtime_conn.execute(f"GRANT USAGE, CREATE ON SCHEMA public TO {OWNER}")
                maintenance = await asyncpg.connect(**{
                    **target,
                    "user": MAINTENANCE,
                    "password": os.environ.get("ENGRAM_TEST_SPELLING_MAINTENANCE_PASSWORD", ""),
                })
                try:
                    await maintenance.execute(f"SET ROLE {OWNER}")
                    await migrate_spellings(maintenance, runtime, {})
                    await migrate_spellings(maintenance, runtime, {})
                    runtime_ident = await maintenance.fetchval("SELECT quote_ident($1)", runtime)
                    await maintenance.execute(f"""
                        GRANT SELECT, INSERT, UPDATE, DELETE ON principals TO {runtime_ident};
                    """)
                    await assert_runtime_guards(runtime_conn)
                    with pytest.raises(RuntimeError, match="runtime privileges"):
                        async with maintenance.transaction():
                            await maintenance.execute(f"""
                                GRANT UPDATE (principal_id) ON spelling_registry TO {runtime_ident}
                            """)
                            await migrate_spellings(maintenance, runtime, {})
                finally:
                    await maintenance.close()
            finally:
                await runtime_conn.close()
        finally:
            await admin.execute(f'DROP DATABASE "{database}"')
    finally:
        await admin.close()


async def assert_runtime_guards(conn):
    for role in (OWNER, MAINTENANCE):
        with pytest.raises(asyncpg.InsufficientPrivilegeError):
            await conn.execute(f"SET ROLE {role}")
    for statement in (
        "INSERT INTO spelling_registry (spelling) VALUES ('forbidden')",
        "UPDATE spelling_claims SET full_spelling = 'forbidden'",
        "DELETE FROM seat_claimants",
        "TRUNCATE spelling_preparation",
        "DELETE FROM spelling_role_handover",
        "SELECT put_spelling_claim('alias', 'forbidden', 'forbidden', NULL::uuid)",
    ):
        with pytest.raises(asyncpg.InsufficientPrivilegeError):
            await conn.execute(statement)

    create_principal = "INSERT INTO principals (name, type) VALUES ('example', 'human') RETURNING id"
    with pytest.raises(asyncpg.RaiseError, match="spelling_unprepared"):
        await conn.fetchval(create_principal)
    async with conn.transaction():
        await conn.execute("SELECT prepare_spellings(ARRAY['example'], ARRAY[]::text[])")
        owner = await conn.fetchval(create_principal)
        await conn.execute("SELECT finish_spellings()")
    assert await conn.fetchval("SELECT principal_id FROM spelling_registry WHERE spelling = 'example'") == owner
