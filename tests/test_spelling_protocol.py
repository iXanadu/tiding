import asyncio
from uuid import UUID

import asyncpg
import pytest

from server.services.spelling_cutover import _install_spelling_projection
from tests.test_spelling import audit_fixture_conn  # noqa: F401

A = UUID("21540a22-81f8-4cf0-97f0-272072e4f998")
B = UUID("fc7a85c7-25f6-4711-afe1-113f71ece931")


async def setup_projection(conn):
    from server.db import _render_migrate_sql

    async with conn.transaction():
        await conn.execute(_render_migrate_sql())
        await conn.executemany(
            "INSERT INTO principals (id, name, type) VALUES ($1, $2, 'human')",
            [(A, "holder-a"), (B, "holder-b")],
        )
        await _install_spelling_projection(conn)


async def alias(conn, name, holder, source="test"):
    await conn.execute(
        "INSERT INTO principal_aliases (alias, principal_id, source) VALUES ($1, $2, $3)",
        name, holder, source,
    )


async def prepare(conn, ownership=(), routes=()):
    await conn.execute(
        "SELECT prepare_spellings($1::text[], $2::text[])", ownership, routes,
    )


async def finish(conn):
    await conn.execute("SELECT finish_spellings()")


async def test_preparation_and_commit_invariants(audit_fixture_conn):
    conn = audit_fixture_conn
    await setup_projection(conn)

    with pytest.raises(asyncpg.RaiseError, match="spelling_unprepared"):
        await alias(conn, "new@host", A)
    with pytest.raises(asyncpg.RaiseError, match="spelling_unfinished"):
        async with conn.transaction():
            await prepare(conn, ["new"])
    assert await conn.fetchval("SELECT count(*) FROM spelling_registry WHERE spelling = 'new'") == 0

    async with conn.transaction():
        await prepare(conn, routes=["new"])
        assert await conn.fetchval("SELECT count(*) FROM spelling_registry WHERE spelling = 'new'") == 0
        await finish(conn)

    async with conn.transaction():
        await prepare(conn, ["new"], ["holder-a"])
        await alias(conn, "\tNew@Host", A, "first")
        await alias(conn, "new", A, "second")
        await finish(conn)
    assert await conn.fetchval("SELECT principal_id FROM spelling_registry WHERE spelling = 'new'") == A

    with pytest.raises(asyncpg.RaiseError, match="spelling_occupied"):
        async with conn.transaction():
            await prepare(conn, ["new"], ["holder-b"])
            await alias(conn, "new@other", B)
    async with conn.transaction():
        await prepare(conn, ["new", "new@example.com"], ["holder-a", "holder-b"])
        await alias(conn, "new@example.com", B)
        await conn.execute("DELETE FROM principal_aliases WHERE source = 'first'")
        await finish(conn)
    assert await conn.fetchval("SELECT principal_id FROM spelling_registry WHERE spelling = 'new'") == A
    assert await conn.fetchval(
        "SELECT principal_id FROM spelling_registry WHERE spelling = 'new@example.com'"
    ) == B


async def test_role_transfer_authorization_is_consumed(audit_fixture_conn):
    conn = audit_fixture_conn
    await setup_projection(conn)
    async with conn.transaction():
        await prepare(conn, ["example", "other"], ["holder-a"])
        await conn.execute("""
            INSERT INTO address_roles (role, holder, holder_id)
            VALUES ('example', 'holder-a', $1), ('other', 'holder-a', $1)
        """, A)
        await finish(conn)

    async with conn.transaction():
        await prepare(conn, ["example", "other"], ["holder-b", "holder-a"])
        assert await conn.fetchval("SELECT handover('example', $1, $2, 'operator')", B, A)
        with pytest.raises(asyncpg.RaiseError, match="spelling_occupied"):
            async with conn.transaction():
                await conn.execute(
                    "UPDATE address_roles SET holder = 'holder-b', holder_id = $1 WHERE role = 'other'", B,
                )
        with pytest.raises(asyncpg.RaiseError, match="spelling_occupied"):
            async with conn.transaction():
                await conn.fetchval("SELECT handover('other', $1, $1, 'operator')", B)
        await finish(conn)
    assert dict(await conn.fetch("SELECT role, holder_id FROM address_roles")) == {
        "example": B, "other": A,
    }
    assert await conn.fetchval("SELECT count(*) FROM spelling_role_handover") == 0


async def test_seat_metadata_replacement_and_delete_keep_durable_claim(audit_fixture_conn):
    conn = audit_fixture_conn
    await setup_projection(conn)
    async with conn.transaction():
        await prepare(conn, ["desk"], ["holder-a", "workspace"])
        await conn.execute("""
            INSERT INTO memories (namespace, key, scope, value, project, claimant_id, metadata)
            VALUES ('demo', 'seat/desk', 'seat', '', 'workspace', $1,
                    jsonb_build_object('claimant_principal', 'holder-a',
                                       'claimant_principal_id', $1::uuid::text,
                                       'inherited_mail_blocked', true))
        """, A)
        await finish(conn)
    await conn.execute("UPDATE memories SET metadata = metadata || '{\"note\": \"x\"}'")
    with pytest.raises(asyncpg.RaiseError, match="spelling_unprepared"):
        await conn.execute("UPDATE memories SET metadata = '{}'::jsonb")
    with pytest.raises(asyncpg.RaiseError, match="spelling_unprepared"):
        await conn.execute("UPDATE memories SET scope = 'shared'")
    async with conn.transaction():
        await prepare(conn, ["desk"], ["holder-a", "workspace"])
        await conn.execute("DELETE FROM memories WHERE key = 'seat/desk'")
        await finish(conn)
    assert await conn.fetchval("SELECT mail_blocked FROM seat_claimants")
    assert await conn.fetchval("SELECT claimant_id FROM seat_claimants") == A
    assert await conn.fetchval("SELECT kind FROM spelling_claims WHERE spelling = 'desk'") == "durable-seat"


@pytest.mark.parametrize("first_commits", [True, False])
async def test_competing_writers_serialize_without_holding_source_rows(
    audit_fixture_conn, db_test_target, first_commits,
):
    conn = audit_fixture_conn
    await setup_projection(conn)
    other = await asyncpg.connect(**{**db_test_target, "database": (await conn.fetchval("SELECT current_database()"))})
    started = asyncio.Event()

    async def contend():
        started.set()
        async with other.transaction():
            await prepare(other, ["new", "overlap"], ["holder-b"])
            await alias(other, "new", B)
            await finish(other)

    try:
        first = conn.transaction()
        await first.start()
        await prepare(conn, ["overlap", "new"], ["holder-a"])
        await alias(conn, "new@host", A)
        contender = asyncio.create_task(contend())
        await started.wait()
        # The second transaction must be waiting on the advisory phase before
        # reaching either a registry tuple or any source row.
        async with asyncio.timeout(3):
            while not await conn.fetchval("""
                SELECT count(*) FROM pg_locks WHERE pid = $1 AND locktype = 'advisory' AND NOT granted
            """, other.get_server_pid()):
                if contender.done():
                    await contender
                    pytest.fail("the contender did not wait for preparation")
                await asyncio.sleep(0.01)
        if first_commits:
            await finish(conn)
            await first.commit()
            with pytest.raises(asyncpg.RaiseError, match="spelling_occupied"):
                await asyncio.wait_for(contender, timeout=3)
        else:
            await first.rollback()
            await asyncio.wait_for(contender, timeout=3)
        owner = A if first_commits else B
        assert await conn.fetchval("SELECT principal_id FROM spelling_registry WHERE spelling = 'new'") == owner
    finally:
        await other.close()


async def test_explicit_alias_transfer_preserves_provenance_and_checks_surviving_claims(audit_fixture_conn):
    conn = audit_fixture_conn
    await setup_projection(conn)
    async with conn.transaction():
        await prepare(conn, ["new"], ["holder-a"])
        await alias(conn, "New@host", A, "main")
        await alias(conn, "NEW@other-host", A, "other")
        await finish(conn)
    source_id = await conn.fetchval("SELECT id FROM principal_aliases WHERE source = 'main'")
    async with conn.transaction():
        await prepare(conn, ["new"], ["holder-a", "holder-b"])
        with pytest.raises(asyncpg.RaiseError, match="spelling_occupied"):
            async with conn.transaction():
                await conn.fetchval("SELECT transfer_alias('new@host', 'main', $1, $2)", B, A)
        await conn.execute("DELETE FROM principal_aliases WHERE source = 'other'")
        assert await conn.fetchval("SELECT transfer_alias('new@host', 'main', $1, $2)", B, A) == source_id
        with pytest.raises(asyncpg.RaiseError, match="spelling_occupied"):
            async with conn.transaction():
                await conn.fetchval("SELECT transfer_alias('new@host', 'main', $1, $2)", B, A)
        await finish(conn)
    row = await conn.fetchrow("SELECT id, alias, source, principal_id FROM principal_aliases")
    assert tuple(row) == (source_id, "New@host", "main", B)


async def test_bare_and_dotted_preparation_do_not_wait(audit_fixture_conn, db_test_target):
    conn = audit_fixture_conn
    await setup_projection(conn)
    name = await conn.fetchval("SELECT current_database()")
    other = await asyncpg.connect(**{**db_test_target, "database": name})

    async def claim_dotted():
        async with other.transaction():
            await prepare(other, ["new@example.com"], ["holder-b"])
            await alias(other, "New@example.com", B)
            await finish(other)

    try:
        async with conn.transaction():
            await prepare(conn, ["new"], ["holder-a"])
            await alias(conn, "new", A)
            await asyncio.wait_for(claim_dotted(), timeout=3)
            await finish(conn)
    finally:
        await other.close()
    assert dict(await conn.fetch("""
        SELECT spelling, principal_id FROM spelling_registry WHERE spelling LIKE 'new%'
    """)) == {"new": A, "new@example.com": B}


async def test_migration_refuses_runtime_that_owns_schema(audit_fixture_conn, db_test_target):
    from server.services.spelling_cutover import migrate_spellings

    conn = audit_fixture_conn
    with pytest.raises(RuntimeError, match="runtime role must be distinct"):
        await migrate_spellings(conn, db_test_target["user"], {})
    assert not await conn.fetchval("SELECT to_regclass('public.spelling_registry') IS NOT NULL")


@pytest.mark.parametrize("first_kind", ["canonical", "alias", "role", "seat"])
@pytest.mark.parametrize("second_kind", ["canonical", "alias", "role", "seat"])
async def test_source_insert_pairs_have_one_committed_owner(
    audit_fixture_conn, db_test_target, first_kind, second_kind,
):
    conn = audit_fixture_conn
    await setup_projection(conn)
    name = await conn.fetchval("SELECT current_database()")
    other = await asyncpg.connect(**{**db_test_target, "database": name})
    begun = asyncio.Event()

    async def add(connection, kind, holder, canonical):
        await prepare(connection, ["contested"], [canonical, "workspace"])
        if kind == "canonical":
            return await connection.fetchval("""
                INSERT INTO principals (name, type) VALUES ('contested', 'human') RETURNING id
            """)
        if kind == "alias":
            await alias(connection, "contested@host", holder, canonical)
        if kind == "role":
            await connection.execute("""
                INSERT INTO address_roles (role, holder, holder_id) VALUES ('contested', $1, $2)
            """, canonical, holder)
        if kind == "seat":
            await connection.execute("""
                INSERT INTO memories (namespace, key, scope, value, project, claimant_id, metadata)
                VALUES ('demo', 'seat/contested', 'seat', '', 'workspace', $1,
                    jsonb_build_object('claimant_principal', $2::text, 'claimant_principal_id', $1::uuid::text))
            """, holder, canonical)
        return holder

    async def contend():
        async with other.transaction():
            begun.set()
            await add(other, second_kind, B, "holder-b")
            await finish(other)

    task = None
    try:
        async with conn.transaction():
            winner = await add(conn, first_kind, A, "holder-a")
            task = asyncio.create_task(contend())
            await begun.wait()
            async with asyncio.timeout(3):
                while not await conn.fetchval("""
                    SELECT count(*) FROM pg_locks WHERE pid = $1 AND locktype = 'advisory' AND NOT granted
                """, other.get_server_pid()):
                    if task.done():
                        await task
                        pytest.fail("the writer bypassed spelling preparation")
                    await asyncio.sleep(0.01)
            await finish(conn)
        with pytest.raises((asyncpg.RaiseError, asyncpg.UniqueViolationError)) as refused:
            await asyncio.wait_for(task, timeout=3)
        if isinstance(refused.value, asyncpg.RaiseError):
            assert refused.value.message == "spelling_occupied"
        assert await conn.fetchval(
            "SELECT principal_id FROM spelling_registry WHERE spelling = 'contested'"
        ) == winner
        assert await conn.fetchval(
            "SELECT count(DISTINCT principal_id) FROM spelling_claims WHERE spelling = 'contested'"
        ) == 1
    finally:
        if task is not None and not task.done():
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
        await other.close()


async def test_displaced_seat_requires_credential_prelock(audit_fixture_conn):
    conn = audit_fixture_conn
    await setup_projection(conn)
    parent = await conn.fetchval("""
        INSERT INTO principal_keys (principal_id, name, token_hash)
        VALUES ($1, 'machine', 'fixture') RETURNING id
    """, A)
    child = await conn.fetchval("""
        INSERT INTO principal_keys
            (principal_id, name, token_hash, kind, parent_key_id, bound_project,
             bound_seat, bound_session_key, bound_nonce, claimed_at)
        VALUES ($1, 'child', 'fixture', 'session', $2, 'workspace',
                'desk', 'slot', 'nonce', now()) RETURNING id
    """, A, parent)
    async with conn.transaction():
        await prepare(conn, ["desk"], ["holder-a", "workspace"])
        await conn.execute("""
            INSERT INTO memories (namespace, key, scope, value, user_id, project, claimant_id, metadata)
            VALUES ('demo', 'seat/desk', 'seat', '', 'global', 'workspace', $1,
                jsonb_build_object('claimant_principal', 'holder-a', 'claimant_principal_id', $1::uuid::text,
                    'session_key', 'slot', 'session_nonce', 'nonce', 'session_credential_id', $2::uuid::text))
        """, A, child)
        await finish(conn)
    with pytest.raises(asyncpg.RaiseError, match="spelling_credentials_unprepared"):
        async with conn.transaction():
            await prepare(conn, ["desk"], ["holder-a", "workspace"])
            await conn.execute("DELETE FROM memories WHERE key = 'seat/desk'")
    assert await conn.fetchval("SELECT active FROM principal_keys WHERE id = $1", child)
    async with conn.transaction():
        await prepare(conn, ["desk"], ["holder-a", "workspace"])
        await conn.execute("SELECT prelock_spelling_credentials($1::uuid[])", [child])
        await conn.execute("DELETE FROM memories WHERE key = 'seat/desk'")
        await finish(conn)
    assert not await conn.fetchval("SELECT active FROM principal_keys WHERE id = $1", child)
    assert await conn.fetchval("SELECT claimant_id FROM seat_claimants WHERE seat = 'desk'") == A
