"""Read-only service for a restored database, with one pool per dump."""
import asyncio
import json
import logging
import time
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path

import asyncpg
from fastapi import HTTPException, Request
from fastapi.responses import JSONResponse
from pgvector.asyncpg import register_vector
from starlette.datastructures import MutableHeaders

from server.config import settings
from server.db import use_standby_pool
from server.embeddings import close_client, init_client
from server.services import address_roles, project_alias
from server.services.display_names import validate_display_aliases
from server.token_format import SESSION_TOKEN_PREFIX

logger = logging.getLogger(__name__)

READ_ROUTES = {
    ("GET", "/health"), ("GET", "/whoami"), ("GET", "/namespaces"),
    ("POST", "/memory/get"), ("POST", "/memory/search"), ("POST", "/memory/keys"),
}
REFUSED_SCOPES = {"inbox", "presence", "seat", "wake"}
REFUSALS = {
    "standby-read-only": "This operation is unavailable on the read-only standby.",
    "standby-restoring": "The standby copy is being replaced.",
    "standby-unavailable": "The standby database is unavailable.",
    "standby-stale": "The standby copy is too old or has no valid dump stamp.",
}
REQUEST_TIMEOUT_SECONDS = 8

# The restored schema must match this server release, including columns added
# by migrations. Extension version skew is allowed.
SCHEMA_COLUMNS = {
    "watch_progress": "subscription binding:jsonb current_grant:timestamptz arm mail_next wake_next "
                      "mail_more:boolean wake_more:boolean bootstrap:jsonb revision:bigint "
                      "epoch:uuid attempt:uuid offers:jsonb last_commit:jsonb updated_at:timestamptz",
    "memories": "id:bigint namespace key value scope user_id project tags tags_search "
                "embedding:vector(768) search_text created_at:timestamptz written_at:timestamptz "
                "last_used_at:timestamptz expires_at:timestamptz metadata:jsonb owner custodian "
                "delivery_xid:xid8",
    "principals": "id:uuid name type is_admin:boolean is_key_admin:boolean assign_roles:boolean provision_smoke:boolean "
                  "token_hash token_lookup password_hash "
                  "read_namespaces:text[] write_namespaces:text[] active:boolean "
                  "created_at:timestamptz updated_at:timestamptz smoke_created_by:uuid smoke_expires_at:timestamptz",
    "principal_keys": "issuer:jsonb id:uuid principal_id:uuid name token_hash token_lookup "
                      "created_at:timestamptz last_used_at:timestamptz active:boolean kind "
                      "parent_key_id:uuid bound_project bound_session_key bound_seat bound_nonce "
                      "claimed_at:timestamptz pending_expires_at:timestamptz deactivated_at:timestamptz "
                      "rotated_at:timestamptz",
    "principal_aliases": "id:uuid principal_id:uuid alias source",
    "consent_grants": "id:uuid granter_id:uuid grantee_id:uuid granted_at:timestamptz "
                      "expires_at:timestamptz revoked_at:timestamptz",
    "audit_log": "id:uuid principal_id:uuid action target_principal_id:uuid detail created_at:timestamptz",
    "request_log": "id:bigint principal auth_source method path status:integer duration_ms:integer "
                   "via_public:boolean machine project principal_key created_at:timestamptz",
    "mail_signal": "id:bigint address principal key_hash issued_by created_at:timestamptz "
                   "revoked_at:timestamptz last_polled_at:timestamptz poll_count:bigint",
    "project_aliases": "old_name new_name created_by created_at:timestamptz",
    "address_roles": "role holder assigned_by assigned_at:timestamptz",
    "address_role_history": "id:bigint role holder assigned_by assigned_at:timestamptz ended_at:timestamptz",
}
READ_TABLES = [
    "memories", "principals", "principal_keys", "principal_aliases",
    "project_aliases", "address_roles", "request_log",
]
REQUIRED_INDEXES = {
    "idx_memories_embedding_hnsw",
    "idx_memories_search_text_trgm",
    "idx_principals_token_lookup",
    "idx_principal_keys_lookup",
    "memories_namespace_key_scope_user_id_project_key",
}


class StandbyConfigurationError(RuntimeError):
    pass


class StampError(StandbyConfigurationError):
    pass


DATABASE_FAILURES = (
    asyncpg.PostgresError, asyncpg.InterfaceError, OSError, TimeoutError,
    StandbyConfigurationError,
)


@dataclass(frozen=True)
class Stamp:
    as_of: datetime
    identity: tuple[int, int, int, int]

    @property
    def text(self) -> str:
        return self.as_of.isoformat().replace("+00:00", "Z")


def _identity(path: Path) -> tuple[int, int, int, int]:
    stat = path.stat()
    return stat.st_dev, stat.st_ino, stat.st_mtime_ns, stat.st_size


def _read_stamp(path: Path) -> Stamp:
    try:
        identity = _identity(path)
        stamp = datetime.fromisoformat(path.read_text(encoding="ascii").strip())
        if stamp.utcoffset() != timedelta(0) or identity != _identity(path):
            raise ValueError("expected a stable UTC stamp")
        if stamp > datetime.now(timezone.utc) + timedelta(minutes=5):
            raise StampError("Standby dump stamp is more than five minutes in the future")
        return Stamp(stamp, identity)
    except (OSError, ValueError) as exc:
        raise StampError("Standby dump stamp is missing, unreadable or invalid") from exc


async def _inspect_database(conn: asyncpg.Connection) -> dict[str, str]:
    row = await conn.fetchrow("""
        SELECT current_database() AS database,
               has_schema_privilege('public', 'CREATE') AS can_create,
               EXISTS (
                   SELECT 1 FROM pg_class c
                   JOIN pg_namespace n ON n.oid = c.relnamespace
                   WHERE n.nspname = 'public' AND c.relkind IN ('r', 'p', 'f', 'v')
                     AND (has_table_privilege(c.oid, 'INSERT, UPDATE, DELETE, TRUNCATE')
                          OR has_any_column_privilege(c.oid, 'INSERT, UPDATE'))
               ) AS can_write,
               EXISTS (
                   SELECT 1 FROM pg_sequence s
                   JOIN pg_class c ON c.oid = s.seqrelid
                   JOIN pg_namespace n ON n.oid = c.relnamespace
                   WHERE n.nspname = 'public'
                     AND has_sequence_privilege(s.seqrelid, 'UPDATE, USAGE')
               ) AS can_advance_sequence,
               EXISTS (
                   SELECT 1 FROM pg_proc p
                   JOIN pg_namespace n ON n.oid = p.pronamespace
                   WHERE n.nspname = 'public' AND p.provolatile = 'v'
                     AND has_function_privilege(p.oid, 'EXECUTE')
                     AND NOT EXISTS (
                         SELECT 1 FROM pg_depend d
                         WHERE d.classid = 'pg_proc'::regclass AND d.objid = p.oid
                           AND d.refclassid = 'pg_extension'::regclass AND d.deptype = 'e'
                     )
               ) AS can_execute_volatile,
               (
                   SELECT c.relname FROM pg_class c
                   JOIN pg_namespace n ON n.oid = c.relnamespace
                   WHERE n.nspname = 'public' AND c.relname = ANY($1::text[])
                     AND NOT has_table_privilege(c.oid, 'SELECT')
                   LIMIT 1
               ) AS unreadable_table
    """, READ_TABLES)
    if row["database"] != settings.db_name:
        raise StandbyConfigurationError("Standby is connected to the wrong database")
    for flag, privilege in (
        ("can_write", "table writes"),
        ("can_create", "CREATE on public"),
        ("can_advance_sequence", "UPDATE or USAGE on a public sequence"),
        ("can_execute_volatile", "EXECUTE on a non-extension volatile public function"),
    ):
        if row[flag]:
            raise StandbyConfigurationError(f"Standby database role has write privileges: {privilege}")
    if row["unreadable_table"]:
        raise StandbyConfigurationError(
            f"Standby database role cannot read public.{row['unreadable_table']}"
        )

    columns = await conn.fetch("""
        SELECT c.relname, a.attname,
               replace(format_type(a.atttypid, a.atttypmod),
                       'timestamp with time zone', 'timestamptz') AS data_type
        FROM pg_class c
        JOIN pg_namespace n ON n.oid = c.relnamespace
        JOIN pg_attribute a ON a.attrelid = c.oid
        WHERE n.nspname = 'public' AND c.relkind IN ('r', 'p')
          AND c.relname = ANY($1::text[]) AND a.attnum > 0 AND NOT a.attisdropped
    """, list(SCHEMA_COLUMNS))
    actual = {}
    for column in columns:
        actual.setdefault(column["relname"], {})[column["attname"]] = column["data_type"]
    for table, columns in SCHEMA_COLUMNS.items():
        expected = {}
        for column in columns.split():
            name, _, data_type = column.partition(":")
            expected[name] = data_type or "text"
        # Every expected column must be there with its type; a column prod
        # added later is fine. An exact match took the standby down for two
        # days when prod's request_log gained principal_key (2026-12-09).
        present = actual.get(table, {})
        if any(present.get(name) != data_type for name, data_type in expected.items()):
            raise StandbyConfigurationError(f"Standby schema mismatch in public.{table}")

    indexes = {row["relname"] for row in await conn.fetch("""
        SELECT c.relname FROM pg_index i
        JOIN pg_class c ON c.oid = i.indexrelid
        JOIN pg_namespace n ON n.oid = c.relnamespace
        WHERE n.nspname = 'public' AND i.indisvalid AND c.relname = ANY($1::text[])
    """, sorted(REQUIRED_INDEXES))}
    if missing := REQUIRED_INDEXES - indexes:
        raise StandbyConfigurationError(
            f"Standby schema is missing required indexes: {', '.join(sorted(missing))}"
        )

    extensions = dict(await conn.fetch("""
        SELECT e.extname, e.extversion FROM pg_extension e
        JOIN pg_namespace n ON n.oid = e.extnamespace
        WHERE n.nspname = 'public' AND e.extname IN ('vector', 'pg_trgm')
    """))
    if extensions.keys() != {"vector", "pg_trgm"}:
        raise StandbyConfigurationError("Standby schema requires vector and pg_trgm")

    hygiene = await conn.fetchrow("""
        SELECT EXISTS (SELECT 1 FROM public.principals WHERE password_hash IS NOT NULL)
                   AS has_password_hash,
               EXISTS (SELECT 1 FROM public.request_log) AS has_request_log
    """)
    if hygiene["has_password_hash"]:
        raise StandbyConfigurationError("Standby restore must clear principals.password_hash")
    if hygiene["has_request_log"]:
        raise StandbyConfigurationError("Standby restore must leave request_log empty")
    return extensions


async def _reset_connection(conn: asyncpg.Connection) -> None:
    # asyncpg already rolls back an open transaction before calling this.
    # RESET ALL restores the connection's startup defaults, including
    # default_transaction_read_only=on.
    await conn.execute("RESET ALL")


@dataclass
class Snapshot:
    stamp: Stamp
    pool: asyncpg.Pool


class Standby:
    def __init__(self, stamp_path: Path, marker: Path):
        self.stamp_path = stamp_path
        self.marker = marker
        self.stamp: Stamp | None = None
        self.extensions: dict[str, str] = {}
        self.snapshot: Snapshot | None = None
        self._lock = asyncio.Lock()

    def marked(self) -> bool:
        try:
            self.marker.lstat()
        except FileNotFoundError:
            return False
        except OSError:
            logger.warning("Cannot inspect the standby restore marker", exc_info=True)
        return True

    def past_age(self, seconds: int) -> bool:
        return self.stamp is None or (
            datetime.now(timezone.utc) - self.stamp.as_of > timedelta(seconds=seconds)
        )

    def matches_disk(self, stamp: Stamp) -> bool:
        try:
            return _identity(self.stamp_path) == stamp.identity
        except OSError:
            return False

    def invalidate(self, snapshot: Snapshot) -> None:
        if self.snapshot is snapshot:
            self.snapshot = None
            snapshot.pool.terminate()

    async def ready(self) -> Snapshot:
        async with self._lock:
            if self.marked():
                raise StandbyConfigurationError("Standby restore marker is present")
            if self.snapshot and self.matches_disk(self.snapshot.stamp):
                return self.snapshot
            if self.snapshot:
                self.invalidate(self.snapshot)
            try:
                stamp = _read_stamp(self.stamp_path)
            except StampError:
                if not self.marked():
                    self.stamp = None
                raise

            versions = {}
            current = None

            async def init(conn: asyncpg.Connection):
                # Also runs before any replacement connection enters the pool.
                if self.marked() or _read_stamp(self.stamp_path) != stamp:
                    raise StandbyConfigurationError("Standby dump changed during reconnect")
                connected_versions = await _inspect_database(conn)
                await register_vector(conn)
                if ((current is not None and current.is_closing())
                        or self.marked() or not self.matches_disk(stamp)):
                    raise StandbyConfigurationError("Standby dump changed during reconnect")
                versions.update(connected_versions)

            current = await asyncpg.create_pool(
                dsn=settings.dsn, min_size=1, max_size=10,
                timeout=2, command_timeout=5, init=init, reset=_reset_connection,
                server_settings={
                    "default_transaction_read_only": "on",
                    "search_path": "public",
                    "statement_timeout": "5000",
                },
            )
            try:
                with use_standby_pool(current):
                    await project_alias.refresh(force=True)
                    await address_roles.refresh(force=True)
                    await validate_display_aliases()
                if self.marked() or not self.matches_disk(stamp):
                    raise StandbyConfigurationError("Standby dump changed during reconnect")
            except BaseException:
                current.terminate()
                raise
            self.stamp = stamp
            self.extensions = versions
            self.snapshot = Snapshot(stamp, current)
            return self.snapshot

    def metadata(self) -> dict:
        return {"standby": True, "data_as_of": self.stamp.text if self.stamp else None}

    def refusal(self, code: str, health: bool = False) -> JSONResponse:
        info = {"code": code, "detail": REFUSALS[code], **self.metadata()}
        if health:
            info.update(status="degraded", extensions=self.extensions)
        return JSONResponse(info, status_code=403 if code == "standby-read-only" else 503)

    def disabled_route_code(self, bearer: bool) -> str:
        if not bearer:
            return "standby-read-only"
        if self.stamp and not self.matches_disk(self.stamp):
            try:
                _read_stamp(self.stamp_path)
            except StampError:
                if self.snapshot:
                    self.invalidate(self.snapshot)
                self.stamp = None
        return ("standby-stale" if self.past_age(settings.standby_stale_hard_seconds)
                else "standby-read-only")


@asynccontextmanager
async def standby_lifespan(app):
    if not settings.require_auth:
        raise StandbyConfigurationError("Standby requires ENGRAM_REQUIRE_AUTH=true")
    if settings.standby_stamp_path is None or settings.standby_restore_marker is None:
        raise StandbyConfigurationError("Standby requires dump stamp and restore marker paths")
    if not 0 < settings.standby_stale_warn_seconds < settings.standby_stale_hard_seconds:
        raise StandbyConfigurationError("Standby requires 0 < STALE_WARN < STALE_HARD")
    if settings.standby_torch_threads < 1:
        raise StandbyConfigurationError("Standby requires ENGRAM_STANDBY_TORCH_THREADS >= 1")
    standby = Standby(settings.standby_stamp_path, settings.standby_restore_marker)
    app.state.standby = standby
    try:
        await standby.ready()
        await init_client()
        yield
    finally:
        await close_client()
        if standby.snapshot:
            standby.invalidate(standby.snapshot)


def reject_scope(scope: str) -> None:
    if settings.standby_mode and scope.lower() in REFUSED_SCOPES:
        raise HTTPException(status_code=403, detail=REFUSALS["standby-read-only"])


class StandbyMiddleware:
    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if not settings.standby_mode or scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        request = Request(scope)
        standby = request.app.state.standby
        route = (request.method, request.url.path)
        health = route == ("GET", "/health")
        authorization = request.headers.get("authorization", "")
        if authorization.startswith("Bearer " + SESSION_TOKEN_PREFIX):
            response = JSONResponse({"detail": "Invalid or inactive token."}, status_code=401)
        else:
            response = await self.dispatch(
                standby, route, health, authorization.startswith("Bearer "), scope, receive,
            )
        await response(scope, receive, send)

    async def dispatch(self, standby, route, health, bearer, scope, receive):
        entered_at = time.monotonic()

        def refuse(code: str, cause: str, *, exc_info: bool = False) -> JSONResponse:
            if route in READ_ROUTES:
                logger.warning(
                    "standby_refusal code=%s route=%s %s cause=%s elapsed_ms=%d",
                    code, *route, cause, int((time.monotonic() - entered_at) * 1000),
                    exc_info=exc_info,
                )
            return standby.refusal(code, health)

        if standby.marked():
            if standby.snapshot:
                standby.invalidate(standby.snapshot)
            return refuse("standby-restoring", "marked-restoring")
        if route not in READ_ROUTES:
            return standby.refusal(standby.disabled_route_code(bearer))

        try:
            async with asyncio.timeout(5):
                snapshot = await standby.ready()
        except StampError:
            code = "standby-restoring" if standby.marked() else "standby-stale"
            return refuse(code, "stamp-stale")
        except DATABASE_FAILURES as exc:
            code = "standby-restoring" if standby.marked() else "standby-unavailable"
            return refuse(code, f"reconnect:{type(exc).__name__}")

        if bearer and standby.past_age(settings.standby_stale_hard_seconds):
            return refuse("standby-stale", "hard-stale")

        start = None
        body = bytearray()

        async def collect(message):
            nonlocal start
            if message["type"] == "http.response.start":
                start = message
            elif message["type"] == "http.response.body":
                body.extend(message.get("body", b""))

        deadline = asyncio.timeout(REQUEST_TIMEOUT_SECONDS)
        try:
            async with deadline:
                with use_standby_pool(snapshot.pool):
                    await self.app(scope, receive, collect)
            data = json.loads(body)
            if start is None or not isinstance(data, dict):
                raise ValueError("Standby routes must return a JSON object")
        except DATABASE_FAILURES as exc:
            if deadline.expired():
                cause = "deadline"
            else:
                standby.invalidate(snapshot)
                cause = f"db-error:{type(exc).__name__}"
            code = "standby-restoring" if standby.marked() else "standby-unavailable"
            return refuse(code, cause)
        except Exception as exc:
            return refuse("standby-unavailable", f"handler-error:{type(exc).__name__}", exc_info=True)

        if standby.marked():
            standby.invalidate(snapshot)
            return refuse("standby-restoring", "marked-restoring")
        if standby.snapshot is not snapshot or not standby.matches_disk(snapshot.stamp):
            standby.invalidate(snapshot)
            return refuse("standby-unavailable", "snapshot-changed")
        if bearer and standby.past_age(settings.standby_stale_hard_seconds):
            return refuse("standby-stale", "hard-stale")

        data.update(standby.metadata())
        if route == ("POST", "/memory/search"):
            data.pop("inbox_banner", None)
        if start["status"] == 403 and data.get("detail") == REFUSALS["standby-read-only"]:
            data["code"] = "standby-read-only"
        if health:
            data["extensions"] = standby.extensions
            if standby.past_age(settings.standby_stale_warn_seconds):
                data["status"] = "degraded"
        response = JSONResponse(data, status_code=start["status"])
        headers = MutableHeaders(raw=start["headers"])
        del headers["content-length"]
        response.headers.update(headers)
        return response
