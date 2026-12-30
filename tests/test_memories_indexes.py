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
from pgvector.asyncpg import register_vector

from server.db import (
    IDX_MEMORIES_NS_SCOPE_UID_DELIVERY_XID,
    MEMORIES_INDEXES,
    SCHEMA_SQL,
    _render_migrate_sql,
    apply_memories_indexes,
    close_pool,
    ensure_extensions,
    fetch_memories_index_catalog,
    init_pool,
    live_index_shape,
    memories_index_ddl,
    memories_index_spec,
    memories_index_status,
    spec_index_shape,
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
        assert "indexdef" not in item
        for key in ("amname", "indisunique", "table", "keys", "predicate", "reloptions"):
            assert key in item
        assert item["keys"]
        for col in item["keys"]:
            for field in ("expr", "opclass", "opclass_schema", "indoption", "collation", "collation_schema"):
                assert field in col
    assert not (ROOT / "scripts" / "memories-indexes.sql").exists()
    assert not (ROOT / "server" / "memories_indexes.sql").exists()
    assert any(
        name == "idx_memories_ns_scope_uid_delivery_xid"
        and create == IDX_MEMORIES_NS_SCOPE_UID_DELIVERY_XID
        for name, create in memories_index_ddl()
    )


@asynccontextmanager
async def _scratch(db_test_target, *, template=None):
    name = f"engram_test_mil_{uuid4().hex[:12]}"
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


def test_one_shared_index_catalog_query():
    text = (ROOT / "server" / "db.py").read_text()
    assert text.count("i.indrelid = 'public.memories'::regclass") == 1
    assert "dsn_from_peer" not in text
    assert "asyncpg.connect(dsn=dsn_from_peer" not in text


def test_start_and_install_print_operator_and_start_does_not_run_it():
    start = (ROOT / "scripts" / "start.sh").read_text()
    install = (ROOT / "scripts" / "install.sh").read_text()
    command = "python scripts/memories-indexes.py"
    assert command in start
    assert command in install
    assert re.search(r"\$PF_PY\b.*memories-indexes\.py", start) is None
    assert "Applying memories indexes" not in start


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
async def test_canonical_create_matches_stored_catalog_fields(db_test_target):
    async with _scratch(db_test_target) as (_name, conn):
        await conn.execute(SCHEMA_SQL)
        for item in memories_index_spec():
            await conn.execute(item["create"])
        live = {
            row["relname"]: row
            for row in await fetch_memories_index_catalog(conn, MEMORIES_INDEXES)
        }
        for item in memories_index_spec():
            assert live_index_shape(live[item["name"]]) == spec_index_shape(item), item["name"]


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
async def test_quoted_with_literal_in_predicate_is_mismatch(db_test_target):
    name = "idx_memories_seat_project"
    async with _scratch(db_test_target) as (_name, conn):
        await conn.execute(SCHEMA_SQL)
        await apply_memories_indexes(conn)
        await conn.execute(f"DROP INDEX CONCURRENTLY IF EXISTS {name}")
        await conn.execute(
            f"CREATE INDEX CONCURRENTLY {name} ON memories (namespace, project) "
            "WHERE scope IN ('project-root WITH (x)', 'seat') AND project IS NOT NULL"
        )
        assert (await memories_index_status(conn))[name] == "mismatch"


@pytest.mark.asyncio
async def test_quote_all_identifiers_on_preserves_oids_without_rebuild(
    db_test_target, monkeypatch,
):
    async with _scratch(db_test_target) as (_name, conn):
        await conn.execute(SCHEMA_SQL)
        await apply_memories_indexes(conn)
        oids_before = {
            row["relname"]: row["oid"]
            for row in await conn.fetch(
                "SELECT relname, oid FROM pg_class WHERE relname = ANY($1::text[])",
                list(MEMORIES_INDEXES),
            )
        }
        await conn.execute("SET quote_all_identifiers = on")
        assert await memories_index_status(conn) == dict.fromkeys(MEMORIES_INDEXES, "valid")
        executed = []
        original = asyncpg.Connection.execute

        async def spy(self, query, *args, **kwargs):
            executed.append(query)
            return await original(self, query, *args, **kwargs)

        monkeypatch.setattr(asyncpg.Connection, "execute", spy)
        await apply_memories_indexes(conn)
        hits = [hit for query in executed for hit in _memories_index_ddl(query)]
        assert hits == []
        oids_after = {
            row["relname"]: row["oid"]
            for row in await conn.fetch(
                "SELECT relname, oid FROM pg_class WHERE relname = ANY($1::text[])",
                list(MEMORIES_INDEXES),
            )
        }
        assert oids_after == oids_before


@pytest.mark.asyncio
async def test_l2_hnsw_is_mismatch_and_repair_uses_cosine_index(db_test_target):
    name = "idx_memories_embedding_hnsw"
    async with _scratch(db_test_target) as (_name, conn):
        await conn.execute(SCHEMA_SQL)
        await apply_memories_indexes(conn)
        await conn.execute(f"DROP INDEX CONCURRENTLY IF EXISTS {name}")
        await conn.execute(
            f"CREATE INDEX CONCURRENTLY {name} ON memories "
            "USING hnsw (embedding vector_l2_ops) WITH (m=16, ef_construction=64)"
        )
        assert (await memories_index_status(conn))[name] == "mismatch"
        await apply_memories_indexes(conn)
        assert (await memories_index_status(conn))[name] == "valid"
        await conn.execute(
            "INSERT INTO memories (namespace, key, value, embedding) "
            "SELECT 'hnsw-plan', 'k' || g, 'v', array_fill(0.1::real, ARRAY[768])::vector "
            "FROM generate_series(1, 32) g"
        )
        await conn.execute("SET enable_seqscan = off")
        vec = "[" + ",".join(["0.1"] * 768) + "]"
        plan = "\n".join(
            row[0]
            for row in await conn.fetch(
                "EXPLAIN SELECT id FROM memories "
                "ORDER BY embedding <=> $1::vector LIMIT 5",
                vec,
            )
        )
        assert name in plan


@pytest.mark.asyncio
async def test_asc_in_place_of_desc_is_mismatch(db_test_target):
    name = "idx_memories_ns_scope_uid_created"
    async with _scratch(db_test_target) as (_name, conn):
        await conn.execute(SCHEMA_SQL)
        await apply_memories_indexes(conn)
        await conn.execute(f"DROP INDEX CONCURRENTLY IF EXISTS {name}")
        await conn.execute(
            f"CREATE INDEX CONCURRENTLY {name} ON memories "
            "(namespace, scope, user_id, created_at)"
        )
        assert (await memories_index_status(conn))[name] == "mismatch"


@pytest.mark.asyncio
async def test_text_pattern_ops_in_place_of_default_is_mismatch(db_test_target):
    name = "idx_memories_key"
    async with _scratch(db_test_target) as (_name, conn):
        await conn.execute(SCHEMA_SQL)
        await apply_memories_indexes(conn)
        await conn.execute(f"DROP INDEX CONCURRENTLY IF EXISTS {name}")
        await conn.execute(
            f"CREATE INDEX CONCURRENTLY {name} ON memories (key text_pattern_ops)"
        )
        assert (await memories_index_status(conn))[name] == "mismatch"


@pytest.mark.asyncio
async def test_verifier_does_not_leak_set_local_into_caller_transaction(db_test_target):
    async with _scratch(db_test_target) as (_name, conn):
        await conn.execute(SCHEMA_SQL)
        await apply_memories_indexes(conn)
        async with conn.transaction():
            await conn.execute("SET LOCAL quote_all_identifiers = on")
            await conn.execute("SET LOCAL search_path = pg_temp, public")
            quote_before = await conn.fetchval("SHOW quote_all_identifiers")
            path_before = await conn.fetchval("SHOW search_path")
            assert await memories_index_status(conn) == dict.fromkeys(MEMORIES_INDEXES, "valid")
            assert await conn.fetchval("SHOW quote_all_identifiers") == quote_before
            assert await conn.fetchval("SHOW search_path") == path_before
            assert quote_before == "on"


@pytest.mark.asyncio
async def test_verifier_does_not_open_a_physical_connection(db_pool, monkeypatch):
    async def boom(*_a, **_k):
        raise AssertionError("verifier must not call asyncpg.connect")

    monkeypatch.setattr(asyncpg, "connect", boom)
    assert await memories_index_status() == dict.fromkeys(MEMORIES_INDEXES, "valid")


@pytest.mark.asyncio
async def test_ipv6_loopback_verifier_uses_the_pool(db_test_target, monkeypatch):
    target = {**db_test_target, "host": "::1"}
    try:
        probe = await asyncpg.connect(**{**target, "database": "postgres"})
        await probe.close()
    except OSError:
        pytest.skip("::1 is not accepting connections on the test instance")
    async with _scratch(target) as (name, conn):
        await conn.execute(SCHEMA_SQL)
        await apply_memories_indexes(conn)
        pool = await asyncpg.create_pool(
            host="::1", port=target["port"], user=target["user"],
            password=target.get("password") or None, database=name,
            min_size=1, max_size=2,
        )
        saved = db_mod.pool
        db_mod.pool = pool
        connects = []
        original = asyncpg.connect

        async def wrap(*args, **kwargs):
            connects.append((args, kwargs))
            return await original(*args, **kwargs)

        monkeypatch.setattr(asyncpg, "connect", wrap)
        try:
            assert await memories_index_status() == dict.fromkeys(MEMORIES_INDEXES, "valid")
            assert connects == []
        finally:
            await pool.close()
            db_mod.pool = saved


@pytest.mark.asyncio
async def test_verifier_too_many_connections_leaves_postgres_true(client, monkeypatch):
    async def fail(*_a, **_k):
        raise asyncpg.TooManyConnectionsError("injected")

    monkeypatch.setattr("server.routers.health.all_index_status", fail)
    health = (await client.get("/health")).json()
    assert health["checks"]["postgres"] is True
    assert health["checks"]["memories_indexes"] is False
    assert health["checks"]["role_mail_indexes"] is False
    assert health["memories_indexes_reason"] == "verify_unavailable"
    assert health["role_mail_indexes_reason"] == "verify_unavailable"


@pytest.mark.asyncio
async def test_health_index_failure_does_not_leak_exception_path(client, monkeypatch):
    path = "/opt/internal/engram/server/db.py"
    async def fail(*_a, **_k):
        raise RuntimeError(f"catalog query failed in {path}")

    monkeypatch.setattr("server.routers.health.all_index_status", fail)
    response = await client.get("/health")
    health = response.json()
    assert health["checks"]["postgres"] is True
    assert health["checks"]["memories_indexes"] is False
    assert health["memories_indexes_reason"] == "verify_unavailable"
    assert health["role_mail_indexes_reason"] == "verify_unavailable"
    assert path not in response.text
    assert "catalog query failed" not in response.text
    for reason in (
        health.get("memories_indexes_reason"),
        health.get("role_mail_indexes_reason"),
    ):
        assert reason in {"verify_unavailable", "missing", "invalid", "mismatch"}


@pytest.mark.asyncio
async def test_operator_uses_one_connection_not_one_per_index(
    db_test_target, monkeypatch,
):
    async with _scratch(db_test_target) as (_name, conn):
        await conn.execute(SCHEMA_SQL)
        connects = []
        original = asyncpg.connect

        async def wrap(*args, **kwargs):
            connects.append((args, kwargs))
            return await original(*args, **kwargs)

        monkeypatch.setattr(asyncpg, "connect", wrap)
        await apply_memories_indexes(conn)
        assert connects == []
        assert await memories_index_status(conn) == dict.fromkeys(MEMORIES_INDEXES, "valid")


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
        saved_writer = db_mod.request_log_writer_pool
        db_mod.pool = None
        db_mod.request_log_writer_pool = None
        try:
            await init_pool()
        finally:
            await close_pool()
            db_mod.pool = saved
            db_mod.request_log_writer_pool = saved_writer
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
        saved_writer = db_mod.request_log_writer_pool
        db_mod.pool = None
        db_mod.request_log_writer_pool = None
        try:
            pool = await init_pool()
            async with pool.acquire() as check:
                status = await memories_index_status(check)
        finally:
            await close_pool()
            db_mod.pool = saved
            db_mod.request_log_writer_pool = saved_writer
        hits = [hit for query in executed for hit in _memories_index_ddl(query)]
        assert hits == [IDX_MEMORIES_NS_SCOPE_UID_DELIVERY_XID]
        expected = dict.fromkeys(MEMORIES_INDEXES, "missing")
        expected["idx_memories_ns_scope_uid_delivery_xid"] = "valid"
        assert status == expected


@pytest.mark.asyncio
async def test_template0_has_files_none_active_and_codec_fails(db_test_target):
    async with _scratch(db_test_target, template="template0") as (_name, conn):
        active = await conn.fetch(
            "SELECT extname FROM pg_extension WHERE extname = ANY($1::text[])",
            ["vector", "pg_trgm"],
        )
        available = await conn.fetch(
            "SELECT name FROM pg_available_extensions WHERE name = ANY($1::text[])",
            ["vector", "pg_trgm"],
        )
        assert [row["extname"] for row in active] == []
        assert {row["name"] for row in available} == {"vector", "pg_trgm"}
        with pytest.raises(ValueError, match="unknown type: public.vector"):
            await register_vector(conn)


@pytest.mark.asyncio
async def test_template0_shared_bootstrap_enables_codec(db_test_target):
    async with _scratch(db_test_target, template="template0") as (_name, conn):
        try:
            await ensure_extensions(conn)
        except asyncpg.InsufficientPrivilegeError:
            pytest.skip(
                "test role cannot CREATE EXTENSION vector on template0; "
                "c40e4f0 fails the same way (codec before CREATE EXTENSION)"
            )
        await register_vector(conn)


@pytest.mark.asyncio
async def test_init_pool_bootstraps_extensions_before_pool(monkeypatch):
    order = []

    async def boot(dsn=None):
        order.append("bootstrap")

    async def create_pool(**kwargs):
        order.append("create_pool")
        assert kwargs.get("init") is db_mod._init_connection
        raise RuntimeError("stop-after-order")

    monkeypatch.setattr(db_mod, "bootstrap_extensions", boot)
    monkeypatch.setattr(db_mod.asyncpg, "create_pool", create_pool)
    with pytest.raises(RuntimeError, match="stop-after-order"):
        await init_pool()
    assert order == ["bootstrap", "create_pool"]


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


@pytest.mark.asyncio
async def test_delivery_xid_page_uses_index_at_100k(db_test_target):
    from server.services.memory_service import INBOX_NAMESPACE, _delivery_page_sql

    async with _scratch(db_test_target) as (_name, conn):
        await conn.execute(SCHEMA_SQL)
        await conn.execute(_render_migrate_sql())
        await apply_memories_indexes(conn)
        await conn.execute("ALTER TABLE memories DISABLE TRIGGER assign_delivery_xid")
        await conn.execute(
            """
            INSERT INTO memories (namespace, key, value, scope, user_id, search_text, delivery_xid)
            SELECT $1, 'inbox/x' || g, 'b', 'inbox',
                   CASE WHEN g % 2 = 0 THEN 'addr-a' ELSE 'addr-b' END,
                   '', ((1000 + g)::text::xid8)
            FROM generate_series(1, 100000) g
            """,
            INBOX_NAMESPACE,
        )
        await conn.execute(
            """
            INSERT INTO memories (namespace, key, value, scope, user_id, search_text,
                                  delivery_xid, expires_at)
            SELECT $1, 'wake/x' || g, 'b', 'wake',
                   CASE WHEN g % 2 = 0 THEN 'addr-a' ELSE 'addr-b' END,
                   '', ((1000 + g)::text::xid8), NOW() + interval '1 hour'
            FROM generate_series(1, 100000) g
            """,
            INBOX_NAMESPACE,
        )
        await conn.execute("ALTER TABLE memories ENABLE TRIGGER assign_delivery_xid")
        await conn.execute("ANALYZE memories")
        match = """
                    FROM memories
                    WHERE namespace = $1
                      AND scope = $2
                      AND user_id = addr
                      AND COALESCE((metadata->>'archived')::bool, false) = false"""
        sql = _delivery_page_sql(
            match, n1="$4", sh="$5", th="$6", tp="$7", holes="$8",
            seek="AND (memories.delivery_xid, memories.id) > ($9::text::xid8, $10::bigint)",
        )
        args = (
            INBOX_NAMESPACE, "inbox", ["addr-a", "addr-b"], 51,
            "1000", "50000", ["1200"], ["1100", "1300"], "2000", 0,
        )
        wake_match = """
                    FROM memories
                    WHERE namespace = $1 AND scope = $2
                      AND user_id = addr
                      AND expires_at > NOW()"""
        wake_sql = _delivery_page_sql(
            wake_match, n1="$4", sh="$5", th="$6", tp="$7", holes="$8",
            seek="AND (memories.delivery_xid, memories.id) > ($9::text::xid8, $10::bigint)",
        )
        await conn.execute("SET plan_cache_mode = force_generic_plan")
        try:
            ns = INBOX_NAMESPACE.replace("'", "''")
            execute_args = (
                f"('{ns}', 'inbox', ARRAY['addr-a','addr-b']::text[], 51, "
                "'1000', '50000', ARRAY['1200']::text[], "
                "ARRAY['1100','3000']::text[], '2999', 0::bigint)"
            )
            wake_execute_args = (
                f"('{ns}', 'wake', ARRAY['addr-a','addr-b']::text[], 51, "
                "'1000', '50000', ARRAY['1200']::text[], "
                "ARRAY['1100','3000']::text[], '2999', 0::bigint)"
            )
            for name, query, exec_args in (
                ("inbox_page", sql, execute_args),
                ("wake_page", wake_sql, wake_execute_args),
            ):
                await conn.execute("DEALLOCATE ALL")
                await conn.execute(
                    f"PREPARE {name} (text, text, text[], integer, text, text, "
                    f"text[], text[], text, bigint) AS {query}"
                )
                plan_rows = await conn.fetch(
                    f"EXPLAIN (ANALYZE, BUFFERS) EXECUTE {name}{exec_args}"
                )
                plan = "\n".join(r[0] for r in plan_rows)
                assert "idx_memories_ns_scope_uid_delivery_xid" in plan, plan
                assert not re.search(r"Seq Scan on memories\b", plan), plan
                got = await conn.fetch(f"EXECUTE {name}{exec_args}")
                assert any(int(r["delivery_xid"]) == 3000 for r in got), [
                    r["delivery_xid"] for r in got
                ]
        finally:
            await conn.execute("SET plan_cache_mode = auto")
            await conn.execute("DEALLOCATE ALL")
