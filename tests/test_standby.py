"""Standby acceptance tests against disposable databases on the test instance."""

import asyncio
import hashlib
import json
import logging
import re
import threading
import time
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from uuid import uuid4

import asyncpg
import bcrypt
import numpy as np
import pytest
import pytest_asyncio
from httpx import ASGITransport, AsyncClient

from server import db, embeddings, main, standby
from server.config import settings
from server.main import app
from server.routers import health, memory
from server.services import address_roles, memory_service, project_alias

READER = {"Authorization": "Bearer fixture-reader"}
LEGACY = {"Authorization": "Bearer fixture-legacy"}
NAMED = {"Authorization": "Bearer fixture-named"}
INACTIVE = {"Authorization": "Bearer fixture-inactive"}
ADMIN = {"Authorization": "Bearer fixture-admin"}
READ_BODY = {"namespace": "sample", "scope": "shared"}
VECTOR = np.full(768, 0.1, dtype=np.float32)


class DisposableDatabases:
    def __init__(self, admin, options):
        self.admin = admin
        self.options = options
        self.prefix = f"standby_test_{uuid4().hex[:12]}"
        self.names = set()

    async def connect(self, name, *, control=False):
        options = dict(self.options)
        if control:
            options["server_settings"] = {"default_transaction_read_only": "off"}
        return await asyncpg.connect(database=name, **options)

    async def create(self, suffix, *, value="original copy", active=True, named_active=True):
        name = f"{self.prefix}_{suffix}"
        await self.admin.execute(f'CREATE DATABASE "{name}"')
        self.names.add(name)
        conn = await self.connect(name, control=True)
        try:
            await conn.execute(db.SCHEMA_SQL)
            await db.apply_memories_indexes(conn)
            for token, principal, is_admin, enabled in (
                ("fixture-reader", "reader", False, active),
                ("fixture-legacy", "legacy", False, True),
                ("fixture-inactive", "inactive", False, False),
                ("fixture-admin", "operator", True, True),
            ):
                raw = token.encode()
                token_hash = bcrypt.hashpw(raw, bcrypt.gensalt(rounds=4)).decode()
                lookup = hashlib.sha256(raw).hexdigest() if principal != "legacy" else None
                await conn.execute("""
                    INSERT INTO principals (
                        name, type, is_admin, read_namespaces, active, token_hash, token_lookup
                    ) VALUES ($1, 'agent', $2, $3, $4, $5, $6)
                """, principal, is_admin, ["*"] if is_admin else ["sample"],
                    enabled, token_hash, lookup)
            await conn.execute(db._render_migrate_sql())
            named_raw = b"fixture-named"
            await conn.execute(
                """
                INSERT INTO principal_keys (principal_id, name, token_hash, token_lookup, active)
                SELECT id, 'laptop', $1, $2, $3 FROM principals WHERE name = 'legacy'
                """,
                bcrypt.hashpw(named_raw, bcrypt.gensalt(rounds=4)).decode(),
                hashlib.sha256(named_raw).hexdigest(), named_active,
            )
            await conn.execute("""
                INSERT INTO memories (namespace, key, value, scope, user_id, embedding, search_text)
                SELECT namespace, 'sample/key', $1, 'shared', 'global',
                       array_fill(0.1::real, ARRAY[768])::vector, 'original copy'
                FROM (VALUES ('sample'), ('private')) AS namespaces(namespace)
            """, value)
            await conn.execute("""
                INSERT INTO memories (namespace, key, value, scope, user_id, project)
                VALUES ('sample', 'sample/project', $1, 'project', 'reader', 'new-project'),
                       ('sample', 'inbox/test', 'private mail preview', 'inbox', 'reader', NULL)
            """, value)
            await conn.execute("""
                INSERT INTO project_aliases (old_name, new_name) VALUES ('old-project', 'new-project');
                INSERT INTO address_roles (role, holder) VALUES ('test-role', 'reader');
            """)
        finally:
            await conn.close()
        return name

    async def make_read_only(self, name):
        conn = await self.connect(name, control=True)
        try:
            # The fixture role owns this disposable database. Revoking even
            # its ordinary table privileges makes the app's sessions SELECT-only.
            await conn.execute("""
                REVOKE INSERT, UPDATE, DELETE, TRUNCATE ON ALL TABLES IN SCHEMA public FROM CURRENT_USER;
                REVOKE CREATE ON SCHEMA public FROM CURRENT_USER, PUBLIC, pg_database_owner;
                REVOKE UPDATE, USAGE ON ALL SEQUENCES IN SCHEMA public FROM CURRENT_USER, PUBLIC;
                REVOKE EXECUTE ON FUNCTION remember_seat_claimant() FROM CURRENT_USER;
                REVOKE EXECUTE ON FUNCTION notify_inbox_changed() FROM CURRENT_USER;
                REVOKE EXECUTE ON FUNCTION audit_session_key_deactivation() FROM CURRENT_USER;
                REVOKE EXECUTE ON FUNCTION revoke_displaced_session_key() FROM CURRENT_USER;
                REVOKE EXECUTE ON FUNCTION preserve_sender_binding() FROM CURRENT_USER;
                REVOKE EXECUTE ON FUNCTION assign_delivery_xid() FROM CURRENT_USER;
            """)
        finally:
            await conn.close()
        await self.admin.execute(
            f'ALTER ROLE CURRENT_USER IN DATABASE "{name}" SET default_transaction_read_only = on'
        )

    async def rename(self, old, new):
        self.names.add(new)
        await self.admin.execute(f'ALTER DATABASE "{old}" RENAME TO "{new}"')

    async def terminate(self, name):
        results = await self.admin.fetch("""
            SELECT pid, pg_terminate_backend(pid, 2000) AS terminated
            FROM pg_stat_activity
            WHERE datname = $1
              AND usename = CURRENT_USER
              AND backend_type = 'client backend'
              AND pid <> pg_backend_pid()
        """, name)
        assert results, f"No pooled connections found for {name}"
        for row in results:
            assert row["terminated"], f"Failed to terminate backend {row['pid']}"


@pytest_asyncio.fixture
async def databases():
    host, port = settings.test_db_host or settings.db_host, settings.test_db_port
    if not port:
        pytest.fail("standby tests require ENGRAM_TEST_DB_PORT for a disposable PostgreSQL instance")
    options = {
        "host": host, "port": port, "user": settings.test_db_user or settings.db_user,
        "password": settings.test_db_password or None,
    }
    admin = await asyncpg.connect(database="postgres", **options)
    fixture = DisposableDatabases(admin, options)
    try:
        yield fixture
    finally:
        try:
            for name in sorted(fixture.names):
                await admin.execute(f'DROP DATABASE IF EXISTS "{name}"')
        finally:
            await admin.close()


@pytest.fixture
def configure_standby(monkeypatch, tmp_path):
    stamp_path, marker = tmp_path / "dump.stamp", tmp_path / "restoring"

    def stamp(age=timedelta(minutes=15)):
        value = (datetime.now(timezone.utc) - age).isoformat().replace("+00:00", "Z")
        next_stamp = stamp_path.with_suffix(".next")
        next_stamp.write_text(value + "\n")
        next_stamp.replace(stamp_path)
        return value

    async def offline_model():
        return True

    async def fixed_embedding(_text):
        return VECTOR

    def configure(databases, name):
        for field, value in databases.options.items():
            monkeypatch.setattr(settings, f"db_{field}", value or "")
        monkeypatch.setattr(settings, "db_name", name)
        monkeypatch.setattr(settings, "standby_mode", True)
        monkeypatch.setattr(settings, "require_auth", True)
        monkeypatch.setattr(settings, "api_token", "fixture-legacy-api-token")
        monkeypatch.setattr(settings, "standby_stamp_path", stamp_path)
        monkeypatch.setattr(settings, "standby_restore_marker", marker)
        monkeypatch.setattr(settings, "standby_stale_warn_seconds", 2 * 60 * 60)
        monkeypatch.setattr(settings, "standby_stale_hard_seconds", 7 * 24 * 60 * 60)
        monkeypatch.setattr(settings, "request_log_enabled", True)
        monkeypatch.setattr(settings, "cleanup_enabled", True)
        monkeypatch.setattr(settings, "inbox_autoresolve_enabled", True)

    monkeypatch.setattr(standby, "init_client", offline_model)
    monkeypatch.setattr(standby, "close_client", offline_model)
    monkeypatch.setattr(health, "check_embeddings", offline_model)
    monkeypatch.setattr(memory_service, "embed", fixed_embedding)
    monkeypatch.setattr(project_alias, "_aliases", {})
    monkeypatch.setattr(project_alias, "_loaded_at", 0)
    monkeypatch.setattr(address_roles, "_holder_of", {})
    monkeypatch.setattr(address_roles, "_loaded_at", 0)
    return configure, stamp, stamp_path, marker


@asynccontextmanager
async def running_app():
    async with app.router.lifespan_context(app):
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://localhost") as client:
            yield client


class RecordingProtocol:
    """Observe SQL at the asyncpg protocol boundary, including driver SELECTs."""

    def __init__(self, protocol, queries):
        self.protocol = protocol
        self.queries = queries

    def __getattr__(self, name):
        return getattr(self.protocol, name)

    def query(self, sql, *args, **kwargs):
        self.queries.append(sql)
        return self.protocol.query(sql, *args, **kwargs)

    def prepare(self, statement, sql, *args, **kwargs):
        self.queries.append(sql)
        return self.protocol.prepare(statement, sql, *args, **kwargs)

    def bind_execute(self, state, *args, **kwargs):
        self.queries.append(state.query)
        return self.protocol.bind_execute(state, *args, **kwargs)

    def bind_execute_many(self, state, *args, **kwargs):
        self.queries.append(state.query)
        return self.protocol.bind_execute_many(state, *args, **kwargs)


@pytest.fixture
def record_pool_sql(monkeypatch):
    queries = []
    create_pool = standby.asyncpg.create_pool

    class RecordingConnection(asyncpg.Connection):
        def __init__(self, *args, **kwargs):
            super().__init__(*args, **kwargs)
            self._protocol = RecordingProtocol(self._protocol, queries)

    def record(*args, **kwargs):
        return create_pool(*args, connection_class=RecordingConnection, **kwargs)

    monkeypatch.setattr(standby.asyncpg, "create_pool", record)
    return queries


def marked(response, stamp):
    payload = response.json()
    assert payload.pop("standby") is True
    assert payload.pop("data_as_of") == stamp
    return payload


def standby_records(caplog):
    return [record for record in caplog.records if record.name == standby.__name__]


def assert_refusal_warning(caplog, code, route, cause):
    (record,) = standby_records(caplog)
    assert record.levelno == logging.WARNING
    prefix = f"standby_refusal code={code} route={route} cause={cause} elapsed_ms="
    assert re.fullmatch(re.escape(prefix) + r"\d+", record.getMessage())
    return record


async def test_standby_pool_executes_only_reads_across_startup_and_all_routes(
    databases, configure_standby, record_pool_sql, monkeypatch, caplog,
):
    configure, stamp, _, _ = configure_standby
    name = await databases.create("live")
    expected_stamp = stamp()
    configure(databases, name)
    queries = record_pool_sql

    allowed = [
        ("GET", "/health", None, {}),
        ("GET", "/whoami", None, READER),
        ("GET", "/namespaces", None, ADMIN),
        ("POST", "/memory/get", {**READ_BODY, "key": "sample/key"}, READER),
        ("POST", "/memory/search", {**READ_BODY, "query": "original copy"}, READER),
        ("POST", "/memory/keys", {**READ_BODY, "prefix": "sample/"}, READER),
        ("POST", "/memory/get", {**READ_BODY, "scope": "project", "project": "old-project",
                                "user_id": "reader", "key": "sample/project"}, READER),
    ]
    reference = []
    with monkeypatch.context() as patch:
        patch.setattr(settings, "standby_mode", False)
        patch.setattr(settings, "request_log_enabled", False)
        patch.setattr(db, "pool", None)
        await db.init_pool()
        try:
            await project_alias.refresh(force=True)
            await address_roles.refresh(force=True)
            async with AsyncClient(transport=ASGITransport(app=app), base_url="http://localhost") as client:
                for method, path, body, headers in allowed:
                    response = await client.request(method, path, json=body, headers=headers)
                    assert response.status_code == 200, response.text
                    reference.append(response.json())
        finally:
            await db.close_pool()

    await databases.make_read_only(name)
    control = await databases.connect(name)
    try:
        assert await control.fetchval("SELECT current_setting('default_transaction_read_only')") == "on"
        assert not await control.fetchval("SELECT has_table_privilege('memories', 'UPDATE')")
        before = await control.fetch("SELECT id, last_used_at FROM memories ORDER BY id")
        keys_before = await control.fetch("SELECT id, token_lookup, last_used_at FROM principal_keys ORDER BY id")

        async def unexpected_banner(*args, **kwargs):
            pytest.fail("standby search tried to compute an inbox banner")

        def unexpected_writer():
            pytest.fail("standby startup invoked a primary startup or cleanup writer")

        monkeypatch.setattr(memory, "inbox_banner", unexpected_banner)
        for writer in (
            "_bootstrap_admin", "expiration_cleanup_loop",
            "inbox_autoresolve_loop", "request_log_prune_loop",
            "seat_act_check_loop",
        ):
            monkeypatch.setattr(main, writer, unexpected_writer)
        queries.clear()
        async with running_app() as client:
            for (method, path, body, headers), primary in zip(allowed, reference, strict=True):
                if path == "/memory/search":
                    body = {**body, "listen_set": ["reader"], "reader_identity": "reader"}
                    assert primary.pop("inbox_banner") is None
                response = await client.request(method, path, json=body, headers=headers)
                assert response.status_code == 200, response.text
                current = marked(response, expected_stamp)
                if path == "/health":
                    assert current.pop("extensions").keys() == {"vector", "pg_trgm"}
                    assert current["role_mail_indexes"] == dict.fromkeys(db.ROLE_MAIL_INDEXES, "missing")
                    assert current["checks"]["role_mail_indexes"] is False
                    assert current.pop("status") == "ok"
                    assert primary.pop("status") == "degraded"
                assert current == primary

            response = await client.post("/memory/search", headers=READER, json={
                **READ_BODY, "query": "original copy", "listen_set": {"malformed": "ignored"},
                "reader_identity": 23,
            })
            assert response.status_code == 200 and "inbox_banner" not in response.json()
            assert response.json()["results"]

            for scope in ("inbox", "Presence", "seat", "WAKE"):
                body = {**READ_BODY, "scope": scope, "key": "inbox/test", "query": "mail"}
                for verb in ("get", "search", "keys"):
                    response = await client.post(f"/memory/{verb}", json=body, headers=READER)
                    assert response.status_code == 403
                    assert marked(response, expected_stamp)["code"] == "standby-read-only"

            for verb in ("get", "search", "keys"):
                body = {**READ_BODY, "namespace": "private", "key": "sample/key", "query": "copy"}
                response = await client.post(f"/memory/{verb}", json=body, headers=READER)
                assert response.status_code == 403
                assert "code" not in marked(response, expected_stamp)

            active = await client.get("/whoami", headers=LEGACY)
            assert active.status_code == 200 and marked(active, expected_stamp)["name"] == "legacy"
            assert active.json()["key_name"] == "default"
            named = await client.get("/whoami", headers=NAMED)
            assert named.status_code == 200 and marked(named, expected_stamp)["key_name"] == "laptop"
            for headers in ({}, INACTIVE, {"Authorization": f"Bearer {settings.api_token}"}):
                invalid = await client.get("/whoami", headers=headers)
                assert invalid.status_code == 401
                assert "detail" in marked(invalid, expected_stamp)
            invalid = await client.post("/memory/get", json={}, headers=READER)
            assert invalid.status_code == 422
            assert "detail" in marked(invalid, expected_stamp)

            count_at_allowlist = len(queries)
            for route in app.routes:
                methods = getattr(route, "methods", {"GET"})
                path = re.sub(r"\{[^}]+\}", "fixture", route.path)
                for method in methods:
                    if (method, path) in standby.READ_ROUTES:
                        continue
                    response = await client.request(method, path, headers=ADMIN, json={})
                    if method == "HEAD":
                        assert response.status_code == 403
                        continue
                    assert response.status_code == 403, (method, path, response.text)
                    assert marked(response, expected_stamp)["code"] == "standby-read-only"

            for path in ("/memory/set", "/memory/signal/example", "/memory/inbox/wait/"):
                method = "GET" if path.startswith("/memory/signal/") else "POST"
                response = await client.request(method, path)
                assert response.status_code == 403 and marked(response, expected_stamp)["code"] == "standby-read-only"
            assert len(queries) == count_at_allowlist
            assert not standby_records(caplog)

        assert await control.fetch("SELECT id, last_used_at FROM memories ORDER BY id") == before
        assert await control.fetchval("SELECT count(*) FROM request_log") == 0
        assert await control.fetchval("SELECT token_lookup FROM principals WHERE name = 'legacy'") is None
        assert await control.fetch(
            "SELECT id, token_lookup, last_used_at FROM principal_keys ORDER BY id"
        ) == keys_before
        assert not await control.fetchval("SELECT EXISTS (SELECT 1 FROM principals WHERE name = '_bootstrap')")
    finally:
        await control.close()

    assert any("has_table_privilege" in sql for sql in queries)
    assert any("similarity(search_text" in sql for sql in queries)
    for sql in queries:
        uncommented = re.sub(r"--[^\n]*", "", sql)
        statement = " ".join(uncommented.upper().split()).rstrip(";")
        assert ";" not in statement, sql
        if statement in (
            "RESET ALL",
            "BEGIN",
            "COMMIT",
            "ROLLBACK",
            "SET LOCAL QUOTE_ALL_IDENTIFIERS = OFF",
            "SET LOCAL SEARCH_PATH = PG_CATALOG, PUBLIC",
        ):
            continue
        assert statement.startswith(("SELECT ", "WITH VECTOR_RESULTS ", "WITH RECURSIVE ")), sql
    print(f"Recorded {len(queries)} standby SQL statements at the asyncpg protocol boundary")
    print(json.dumps(queries, indent=2))


@pytest.mark.parametrize(
    ("defect", "reason"),
    [
        ("auth", "ENGRAM_REQUIRE_AUTH=true"),
        ("missing", "dump stamp"),
        ("invalid", "dump stamp"),
        ("future", "dump stamp"),
        ("writable-table", "write privileges"),
        ("writable-column", "write privileges"),
        ("schema-create", "CREATE on public"),
        ("sequence-update", "UPDATE or USAGE on a public sequence"),
        ("sequence-usage", "UPDATE or USAGE on a public sequence"),
        ("volatile-function", "EXECUTE on a non-extension volatile public function"),
        ("old-schema", "schema mismatch in public.principals"),
        ("no-smoke-expiry", "schema mismatch in public.principals"),
        ("wrong-type", "schema mismatch in public.request_log"),
        ("missing-index", "missing required indexes"),
        ("missing-key-index", "missing required indexes"),
        ("password-hash", "password_hash"),
        ("request-history", "request_log"),
    ],
)
async def test_standby_refuses_unsafe_startup(
    defect, reason, databases, configure_standby, monkeypatch,
):
    configure, stamp, stamp_path, _ = configure_standby
    name = await databases.create("live")
    configure(databases, name)
    if defect != "missing":
        stamp()
    if defect == "invalid":
        stamp_path.write_text("2026-11-30T15:00:00-05:00")
    if defect == "future":
        stamp(timedelta(minutes=-6))
    if defect == "auth":
        monkeypatch.setattr(settings, "require_auth", False)
        monkeypatch.setattr(settings, "allow_insecure_bind", True)

    restored_data = {
        "password-hash": "UPDATE principals SET password_hash = 'fixture' WHERE name = 'inactive'",
        "request-history": """
            INSERT INTO request_log (method, path, status, duration_ms)
            VALUES ('GET', '/health', 200, 1)
        """,
    }
    if defect in restored_data:
        conn = await databases.connect(name, control=True)
        try:
            await conn.execute(restored_data[defect])
        finally:
            await conn.close()
    await databases.make_read_only(name)
    changes = {
        "writable-table": """
            GRANT CREATE ON SCHEMA public TO CURRENT_USER;
            CREATE TABLE fixture_extra (id integer);
            REVOKE CREATE ON SCHEMA public FROM CURRENT_USER
        """,
        "writable-column": "GRANT UPDATE (value) ON memories TO CURRENT_USER",
        "schema-create": "GRANT CREATE ON SCHEMA public TO PUBLIC",
        "sequence-update": "GRANT UPDATE ON SEQUENCE memories_id_seq TO CURRENT_USER",
        "sequence-usage": "GRANT USAGE ON SEQUENCE memories_id_seq TO PUBLIC",
        "volatile-function": """
            GRANT CREATE ON SCHEMA public TO CURRENT_USER;
            CREATE FUNCTION fixture_volatile() RETURNS integer
            LANGUAGE sql VOLATILE AS 'SELECT 1';
            REVOKE CREATE ON SCHEMA public FROM CURRENT_USER
        """,
        "old-schema": "ALTER TABLE principals DROP COLUMN updated_at",
        "no-smoke-expiry": "ALTER TABLE principals DROP COLUMN smoke_expires_at",
        "wrong-type": "ALTER TABLE request_log ALTER COLUMN duration_ms TYPE text",
        "missing-index": "DROP INDEX idx_principals_token_lookup",
        "missing-key-index": "DROP INDEX idx_principal_keys_lookup",
    }
    if defect in changes:
        conn = await databases.connect(name, control=True)
        try:
            await conn.execute(changes[defect])
        finally:
            await conn.close()

    async def unexpected_embedding_start():
        pytest.fail("unsafe standby accepted the database and reached model startup")

    monkeypatch.setattr(standby, "init_client", unexpected_embedding_start)
    with pytest.raises(RuntimeError, match=reason):
        async with running_app():
            pytest.fail("unsafe standby accepted requests")


async def test_standby_starts_when_prod_has_added_a_column(
    databases, configure_standby,
):
    # Prod gains columns before the standby's code is re-rolled; the restored
    # copy then has them. Reads name their columns, so an extra one is harmless.
    configure, stamp, _, _ = configure_standby
    name = await databases.create("live")
    conn = await databases.connect(name, control=True)
    try:
        await conn.execute("ALTER TABLE request_log ADD COLUMN later_column text")
        await conn.execute("ALTER TABLE memories ADD COLUMN later_column text")
    finally:
        await conn.close()
    await databases.make_read_only(name)
    configure(databases, name)
    stamp()
    async with running_app() as client:
        response = await client.get("/whoami", headers=READER)
        assert response.status_code == 200


async def test_standby_rejects_a_future_stamp_after_start(
    databases, configure_standby,
):
    configure, stamp, _, _ = configure_standby
    name = await databases.create("live")
    await databases.make_read_only(name)
    configure(databases, name)
    nearby = stamp(timedelta(minutes=-4))
    async with running_app() as client:
        response = await client.get("/whoami", headers=READER)
        assert response.status_code == 200
        marked(response, nearby)

        stamp(timedelta(minutes=-6))
        response = await client.get("/whoami", headers=READER)
        assert response.status_code == 503
        assert marked(response, None)["code"] == "standby-stale"


async def test_standby_lifespan_loads_embeddings_offline(
    databases, configure_standby, monkeypatch,
):
    configure, stamp, _, _ = configure_standby
    name = await databases.create("live")
    await databases.make_read_only(name)
    configure(databases, name)
    expected_stamp = stamp()
    calls = []

    class Loaded:
        max_seq_length = 8192

    model = Loaded()

    def offline_constructor(*args, local_files_only=False, **kwargs):
        assert local_files_only is True
        assert kwargs["device"] == "cpu"
        calls.append(args)
        return model

    monkeypatch.setenv("HF_HUB_OFFLINE", "1")
    monkeypatch.setattr(standby, "init_client", embeddings.init_client)
    monkeypatch.setattr(standby, "close_client", embeddings.close_client)
    monkeypatch.setattr(health, "check_embeddings", embeddings.check_health)
    monkeypatch.setattr(embeddings, "_model", None)
    monkeypatch.setattr(embeddings, "SentenceTransformer", offline_constructor)
    monkeypatch.setattr(embeddings.torch, "set_num_threads", lambda _threads: None)

    async with running_app() as client:
        assert embeddings._model is model
        response = await client.get("/health")
        assert response.status_code == 200
        assert marked(response, expected_stamp)["checks"]["embeddings"] is True
    assert calls == [(settings.embed_model,)]
    assert embeddings._model is None


async def test_standby_handler_timeout_returns_unavailable(
    databases, configure_standby, monkeypatch, caplog,
):
    configure, stamp, _, _ = configure_standby
    name = await databases.create("live")
    await databases.make_read_only(name)
    configure(databases, name)
    expected_stamp = stamp()

    async def stuck(_query):
        await asyncio.sleep(1)

    monkeypatch.setattr(standby, "REQUEST_TIMEOUT_SECONDS", 0.1)
    monkeypatch.setattr(memory_service, "embed", stuck)
    async with running_app() as client:
        async with asyncio.timeout(3):
            response = await client.post(
                "/memory/search", params={"q": "private URL query"},
                headers=READER, json={**READ_BODY, "query": "private search text"},
            )
        assert response.status_code == 503
        assert marked(response, expected_stamp)["code"] == "standby-unavailable"
        assert (await client.get("/whoami", headers=READER)).status_code == 200
        record = assert_refusal_warning(caplog, "standby-unavailable", "POST /memory/search", "deadline")
        assert int(record.getMessage().rsplit("=", 1)[1]) >= 90


async def test_standby_cancelled_search_keeps_model_serialized(monkeypatch):
    first_started, finish_first, second_started = (threading.Event() for _ in range(3))
    monkeypatch.setattr(settings, "standby_mode", True)
    monkeypatch.setattr(embeddings, "_model", object())
    monkeypatch.setattr(embeddings, "_encode_lock", asyncio.Lock())

    def encode(text):
        if text == "first":
            first_started.set()
            assert finish_first.wait(3)
        else:
            second_started.set()
        return VECTOR

    monkeypatch.setattr(embeddings, "_encode", encode)
    first = asyncio.create_task(embeddings.embed("first"))
    assert await asyncio.to_thread(first_started.wait, 2)
    first.cancel()
    with pytest.raises(asyncio.CancelledError):
        await first
    second = asyncio.create_task(embeddings.embed("second"))
    try:
        assert not await asyncio.to_thread(second_started.wait, 0.1)
    finally:
        finish_first.set()
        await second


@pytest.mark.parametrize(("error", "cause"), [
    (RuntimeError, "handler-error:RuntimeError"),
    (TimeoutError, "db-error:TimeoutError"),
])
async def test_standby_read_failure_returns_unavailable(
    error, cause, databases, configure_standby, monkeypatch, caplog,
):
    configure, stamp, _, _ = configure_standby
    name = await databases.create("live")
    await databases.make_read_only(name)
    configure(databases, name)
    expected_stamp = stamp()

    async def broken_model():
        raise error("synthetic health failure")

    monkeypatch.setattr(health, "check_embeddings", broken_model)
    async with running_app() as client:
        response = await client.get("/health")
        assert response.status_code == 503
        payload = marked(response, expected_stamp)
        assert payload["code"] == "standby-unavailable"
        assert payload["extensions"].keys() == {"vector", "pg_trgm"}
        assert "synthetic" not in response.text
        record = assert_refusal_warning(caplog, "standby-unavailable", "GET /health", cause)
        if error is RuntimeError:
            assert record.exc_info[0] is RuntimeError
            assert str(record.exc_info[1]) == "synthetic health failure"
        else:
            assert not record.exc_info


async def test_standby_lifespan_connects_through_unix_socket(
    databases, configure_standby, monkeypatch,
):
    port = databases.options["port"]
    directories = [Path("/tmp"), Path("/var/run/postgresql")]
    if databases.options["host"].startswith("/"):
        directories.insert(0, Path(databases.options["host"]))
    candidates = (directory / f".s.PGSQL.{port}" for directory in directories)
    socket_path = next((path for path in candidates if path.is_socket()), None)
    if socket_path is None:
        pytest.skip("test PostgreSQL has no local filesystem socket")
    try:
        _, probe = await asyncio.open_unix_connection(socket_path)
    except PermissionError as exc:
        pytest.skip(f"test PostgreSQL Unix socket {socket_path} cannot be opened: {exc.strerror}")
    probe.close()
    await probe.wait_closed()

    configure, stamp, _, _ = configure_standby
    name = await databases.create("live")
    await databases.make_read_only(name)
    configure(databases, name)
    monkeypatch.setattr(settings, "db_host", str(socket_path.parent))
    expected_stamp = stamp()
    async with running_app() as client:
        response = await client.get("/whoami", headers=READER)
        assert response.status_code == 200
        assert marked(response, expected_stamp)["name"] == "reader"
        async with app.state.standby.snapshot.pool.acquire() as connection:
            assert await connection.fetchval("SELECT inet_server_addr() IS NULL")


async def test_standby_pool_resets_session_state_and_keeps_transactions_read_only(
    databases, configure_standby,
):
    configure, stamp, _, _ = configure_standby
    name = await databases.create("live")
    await databases.make_read_only(name)
    configure(databases, name)
    stamp()
    async with running_app():
        pool = app.state.standby.snapshot.pool
        async with pool.acquire() as connection:
            pid = connection.get_server_pid()
            await connection.execute("SET default_transaction_read_only = off")
            await connection.execute("SET statement_timeout = 0")
        async with pool.acquire() as connection:
            assert connection.get_server_pid() == pid
            assert await connection.fetchval("SELECT current_setting('default_transaction_read_only')") == "on"
            assert await connection.fetchval("SELECT current_setting('statement_timeout')") == "5s"


async def test_standby_accepts_stock_extension_execute_grants(
    databases, configure_standby,
):
    configure, stamp, _, _ = configure_standby
    name = await databases.create("live")
    await databases.make_read_only(name)
    configure(databases, name)
    expected_stamp = stamp()
    conn = await databases.connect(name)
    try:
        assert await conn.fetchval("""
            SELECT has_function_privilege('public.set_limit(real)', 'EXECUTE')
        """)
    finally:
        await conn.close()
    async with running_app() as client:
        response = await client.get("/health")
        assert response.status_code == 200
        assert marked(response, expected_stamp)["extensions"].keys() == {"vector", "pg_trgm"}


async def test_standby_model_load_is_single_cpu_only_and_reports_missing_cache(monkeypatch):
    monkeypatch.setattr(settings, "standby_mode", True)
    monkeypatch.setattr(settings, "standby_torch_threads", 2)
    monkeypatch.setattr(settings, "embed_device", "mps")
    monkeypatch.setattr(embeddings, "_model", None)
    calls = []

    class Loaded:
        max_seq_length = 8192

    model = Loaded()

    def load(*args, **kwargs):
        calls.append((args, kwargs))
        return model

    monkeypatch.setattr(embeddings.torch, "set_num_threads", calls.append)
    monkeypatch.setattr(embeddings, "SentenceTransformer", load)
    await embeddings.init_client()
    assert embeddings._model is model
    assert embeddings._model.max_seq_length == settings.embed_max_seq_length
    assert calls == [2, ((settings.embed_model,), {
        "trust_remote_code": True, "revision": settings.embed_model_revision or None,
        "device": "cpu", "local_files_only": True,
    })]
    await embeddings.close_client()

    def missing(*args, **kwargs):
        raise OSError("cache entry missing")

    monkeypatch.setattr(embeddings, "SentenceTransformer", missing)
    with pytest.raises(RuntimeError, match="already on disk"):
        await embeddings.init_client()
    assert embeddings._model is None


async def test_standby_reports_extension_version_skew(
    databases, configure_standby, monkeypatch,
):
    configure, stamp, _, _ = configure_standby
    name = await databases.create("live")
    await databases.make_read_only(name)
    configure(databases, name)
    expected_stamp = stamp()
    create_pool = asyncpg.create_pool

    class DifferentExtensionVersion(asyncpg.Connection):
        async def fetch(self, query, *args, **kwargs):
            rows = await super().fetch(query, *args, **kwargs)
            if "FROM pg_extension e" in query:
                return [(key, "0.8.7" if key == "vector" else version) for key, version in rows]
            return rows

    def pool_with_version(*args, **kwargs):
        return create_pool(*args, connection_class=DifferentExtensionVersion, **kwargs)

    monkeypatch.setattr(standby.asyncpg, "create_pool", pool_with_version)
    async with running_app() as client:
        response = await client.get("/health")
        assert response.status_code == 200
        payload = marked(response, expected_stamp)
        assert payload["status"] == "ok" and payload["extensions"]["vector"] == "0.8.7"


async def test_standby_reports_invalid_role_mail_index_without_degrading(databases, configure_standby):
    configure, stamp, _, _ = configure_standby
    name = await databases.create("live")
    recipient, sent = db.ROLE_MAIL_INDEXES
    control = await databases.connect(name)
    try:
        with pytest.raises(asyncpg.UniqueViolationError):
            await control.execute(f"CREATE UNIQUE INDEX CONCURRENTLY {recipient} ON memories ((1))")
    finally:
        await control.close()
    await databases.make_read_only(name)
    configure(databases, name)
    expected_stamp = stamp()

    async with running_app() as client:
        response = await client.get("/health")
        assert response.status_code == 200
        health_status = marked(response, expected_stamp)
        assert health_status["role_mail_indexes"] == {recipient: "invalid", sent: "missing"}
        assert health_status["checks"]["role_mail_indexes"] is False
        assert health_status["status"] == "ok"


async def test_standby_freshness_warns_then_refuses_and_recovers(
    databases, configure_standby, caplog,
):
    configure, stamp, stamp_path, marker = configure_standby
    name = await databases.create("live")
    await databases.make_read_only(name)
    configure(databases, name)
    soft = stamp(timedelta(hours=3))
    async with running_app() as client:
        health_response = await client.get("/health")
        assert health_response.status_code == 200
        assert marked(health_response, soft)["status"] == "degraded"

        # Soft staleness leaves reads up even when the primary outage stops dumps.
        response = await client.get("/whoami", headers=READER)
        assert response.status_code == 200
        assert marked(response, soft)["name"] == "reader"

        marker.touch()
        stamp_path.write_text("broken")
        for method, path in (("GET", "/health"), ("GET", "/whoami"), ("POST", "/memory/set")):
            caplog.clear()
            response = await client.request(method, path, headers=READER)
            assert response.status_code == 503
            assert marked(response, soft)["code"] == "standby-restoring"
            if method == "GET":
                assert_refusal_warning(caplog, "standby-restoring", f"{method} {path}", "marked-restoring")
            else:
                assert not standby_records(caplog)

        marker.unlink()
        for method, path in (("POST", "/memory/set"), ("GET", "/health"), ("GET", "/whoami")):
            caplog.clear()
            response = await client.request(method, path, headers=READER)
            assert response.status_code == 503
            assert marked(response, None)["code"] == "standby-stale"
            if method == "GET":
                assert_refusal_warning(caplog, "standby-stale", f"{method} {path}", "stamp-stale")

        hard = stamp(timedelta(days=8))
        health_response = await client.get("/health")
        assert health_response.status_code == 200
        assert marked(health_response, hard)["status"] == "degraded"
        for method, path in (("GET", "/health"), ("GET", "/whoami"), ("POST", "/memory/set")):
            caplog.clear()
            response = await client.request(method, path, headers=READER)
            assert response.status_code == 503
            assert marked(response, hard)["code"] == "standby-stale"
            if method == "GET":
                assert_refusal_warning(caplog, "standby-stale", f"{method} {path}", "hard-stale")

        fresh = stamp()
        response = await client.get("/whoami", headers=READER)
        assert response.status_code == 200 and marked(response, fresh)["name"] == "reader"
        stamp_path.unlink()
        response = await client.get("/health")
        assert response.status_code == 503 and marked(response, None)["code"] == "standby-stale"


@pytest.mark.parametrize(("cause", "code"), [
    ("snapshot-changed", "standby-unavailable"),
    ("marked-restoring", "standby-restoring"),
])
async def test_standby_refuses_when_restore_state_changes_during_read(
    cause, code, databases, configure_standby, monkeypatch, caplog,
):
    configure, stamp, _, marker = configure_standby
    name = await databases.create("live")
    await databases.make_read_only(name)
    configure(databases, name)
    expected_stamp = stamp()

    async def change_restore_state():
        if cause == "snapshot-changed":
            stamp()
        else:
            marker.touch()
        return True

    monkeypatch.setattr(health, "check_embeddings", change_restore_state)
    async with running_app() as client:
        response = await client.get("/health")
        assert response.status_code == 503
        assert marked(response, expected_stamp)["code"] == code
        assert_refusal_warning(caplog, code, "GET /health", cause)


async def test_standby_refuses_in_flight_read_and_recovers_after_database_rename(
    databases, configure_standby, monkeypatch,
):
    configure, stamp, _, marker = configure_standby
    live = await databases.create("live")
    incoming = await databases.create("incoming", value="replacement copy", active=False, named_active=False)
    await databases.make_read_only(live)
    await databases.make_read_only(incoming)
    configure(databases, live)
    original = stamp(timedelta(minutes=30))

    encoding = asyncio.Event()
    finish_encoding = asyncio.Event()

    async def wait_for_swap(_text):
        encoding.set()
        await finish_encoding.wait()
        return VECTOR

    monkeypatch.setattr(memory_service, "embed", wait_for_swap)
    async with running_app() as client:
        body = {**READ_BODY, "key": "sample/key"}
        response = await client.post("/memory/get", json=body, headers=READER)
        assert marked(response, original)["memory"]["value"] == "original copy"
        assert (await client.get("/whoami", headers=NAMED)).status_code == 200

        pending = asyncio.create_task(client.post(
            "/memory/search", json={**READ_BODY, "query": "original copy"}, headers=READER,
        ))
        try:
            await asyncio.wait_for(encoding.wait(), 2)
            original_pool = app.state.standby.snapshot.pool
            assert original_pool.get_size() > 0
            started = time.monotonic()
            marker.touch()
            await databases.admin.execute(f'ALTER DATABASE "{live}" WITH ALLOW_CONNECTIONS false')
            await databases.terminate(live)
            response = await client.get("/health")
            assert response.status_code == 503 and marked(response, original)["code"] == "standby-restoring"

            finish_encoding.set()
            response = await asyncio.wait_for(pending, 3)
            assert response.status_code == 503 and marked(response, original)["code"] == "standby-restoring"

            await databases.rename(live, f"{live}_previous")
            await databases.rename(incoming, live)
            replacement = stamp()
            marker.unlink()
            async with asyncio.timeout(10):
                response = await client.post("/memory/get", json=body, headers=ADMIN)
            assert response.status_code == 200 and marked(response, replacement)["memory"]["value"] == "replacement copy"
            elapsed = time.monotonic() - started
            assert elapsed < 10
            print(f"Terminated pooled connections, renamed the databases and recovered in {elapsed:.3f} s")
            response = await client.get("/whoami", headers=READER)
            assert response.status_code == 401
            assert "invalid or inactive" in marked(response, replacement)["detail"].lower()
            assert (await client.get("/whoami", headers=NAMED)).status_code == 401
            assert (await client.get("/whoami", headers=LEGACY)).status_code == 200
            assert app.state.standby.snapshot.pool is not original_pool
        finally:
            finish_encoding.set()
            if not pending.done():
                await pending


async def test_standby_probes_write_privileges_again_on_reconnect(
    databases, configure_standby, caplog,
):
    configure, stamp, _, _ = configure_standby
    name = await databases.create("live")
    await databases.make_read_only(name)
    configure(databases, name)
    expected_stamp = stamp()
    async with running_app() as client:
        assert (await client.get("/whoami", headers=READER)).status_code == 200

        control = await databases.connect(name, control=True)
        try:
            await control.execute("GRANT TRUNCATE ON request_log TO CURRENT_USER")
        finally:
            await control.close()
        await databases.terminate(name)

        for path in ("/health", "/whoami", "/namespaces"):
            caplog.clear()
            response = await client.get(path, headers=READER)
            assert response.status_code == 503, (path, response.text)
            assert marked(response, expected_stamp)["code"] == "standby-unavailable"
            if path != "/health":
                assert_refusal_warning(
                    caplog, "standby-unavailable", f"GET {path}", "reconnect:StandbyConfigurationError",
                )

        await databases.make_read_only(name)
        response = await client.get("/whoami", headers=READER)
        assert response.status_code == 200 and marked(response, expected_stamp)["name"] == "reader"


async def test_standby_rejects_session_credentials_on_every_route_and_serves_machine(
    databases, configure_standby,
):
    from server.token_format import SESSION_TOKEN_PREFIX, generate_raw_token

    configure, stamp, _, _ = configure_standby
    name = await databases.create("session_keys")
    child = generate_raw_token(SESSION_TOKEN_PREFIX)
    generic = "fixture-session-credential"
    control = await databases.connect(name, control=True)
    try:
        for index, token in enumerate((child, generic)):
            await control.execute(
                """
                INSERT INTO principal_keys
                    (principal_id, name, token_hash, token_lookup, kind, parent_key_id,
                     bound_project, bound_session_key, pending_expires_at)
                SELECT principal_id, $1, $2, $3, 'session', id, 'fixture', $1, now() + interval '10 minutes'
                FROM principal_keys WHERE token_lookup = $4
                """,
                f"s-fixture-{index}", bcrypt.hashpw(token.encode(), bcrypt.gensalt(rounds=4)).decode(),
                hashlib.sha256(token.encode()).hexdigest(), hashlib.sha256(b"fixture-reader").hexdigest(),
            )
    finally:
        await control.close()
    configure(databases, name)
    stamp()
    await databases.make_read_only(name)
    async with running_app() as client:
        authenticated = {"Authorization": "Bearer " + child}
        for method, path, body in (
            ("GET", "/health", None),
            ("GET", "/whoami", None),
            ("POST", "/memory/get", {**READ_BODY, "key": "sample/key"}),
            ("POST", "/session/claim", {}),
        ):
            response = await client.request(method, path, headers=authenticated, json=body)
            assert response.status_code == 401, response.text
        # Lookup explicitly inspects kind even for a row with an unmarked bearer.
        response = await client.get("/whoami", headers={"Authorization": "Bearer " + generic})
        assert response.status_code == 401, response.text
        machine = await client.get("/whoami", headers=READER)
        assert machine.status_code == 200 and machine.json()["key_kind"] == "machine"
