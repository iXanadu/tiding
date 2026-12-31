import argparse
import asyncio
import json
import logging
import os
import re
import sys
import time
from collections.abc import Sequence
from contextlib import contextmanager, suppress
from contextvars import ContextVar
from importlib.resources import files
import asyncpg
from pgvector.asyncpg import register_vector

from server.config import settings

logger = logging.getLogger(__name__)

pool: asyncpg.Pool | None = None
request_log_writer_pool: asyncpg.Pool | None = None
_role_mail_backlog_task: asyncio.Task[None] | None = None
_request_log_evidence_columns = False
REQUEST_LOG_INDEX_NAMES = (
    "idx_request_log_created",
    "idx_request_log_principal",
    "idx_request_log_path",
    "idx_request_log_machine",
    "idx_request_log_public",
)
IDX_REQUEST_LOG_CREATED = (
    "CREATE INDEX IF NOT EXISTS idx_request_log_created ON request_log (created_at)"
)
IDX_REQUEST_LOG_PRINCIPAL = (
    "CREATE INDEX IF NOT EXISTS idx_request_log_principal "
    "ON request_log (principal, created_at)"
)
IDX_REQUEST_LOG_PATH = (
    "CREATE INDEX IF NOT EXISTS idx_request_log_path ON request_log (path, created_at)"
)
IDX_REQUEST_LOG_MACHINE = (
    "CREATE INDEX IF NOT EXISTS idx_request_log_machine "
    "ON request_log (machine, created_at)"
)
IDX_REQUEST_LOG_PUBLIC = (
    "CREATE INDEX IF NOT EXISTS idx_request_log_public "
    "ON request_log (via_public, created_at)"
)
IDX_ROLE_MAIL_OCCUPANCIES_TUPLE = (
    "CREATE INDEX IF NOT EXISTS role_mail_occupancies_tuple\n"
    "    ON role_mail_occupancies (namespace, person, role, project)"
)
IDX_PRINCIPALS_TYPE = (
    "CREATE INDEX IF NOT EXISTS idx_principals_type ON principals (type)"
)
IDX_PRINCIPALS_ACTIVE = (
    "CREATE INDEX IF NOT EXISTS idx_principals_active ON principals (id)\n"
    "    WHERE active = TRUE"
)
IDX_PRINCIPAL_KEYS_LOOKUP = (
    "CREATE UNIQUE INDEX IF NOT EXISTS idx_principal_keys_lookup "
    "ON principal_keys (token_lookup)"
)
IDX_PRINCIPAL_KEYS_ACTIVE_NAME = (
    "CREATE UNIQUE INDEX IF NOT EXISTS idx_principal_keys_active_name\n"
    "    ON principal_keys (principal_id, name) WHERE active"
)
IDX_PRINCIPAL_KEYS_HISTORY = (
    "CREATE INDEX IF NOT EXISTS idx_principal_keys_history "
    "ON principal_keys (principal_id, name)"
)
IDX_PRINCIPAL_ALIASES_PRINCIPAL = (
    "CREATE INDEX IF NOT EXISTS idx_principal_aliases_principal "
    "ON principal_aliases (principal_id)"
)
IDX_PRINCIPAL_ALIASES_ALIAS = (
    "CREATE INDEX IF NOT EXISTS idx_principal_aliases_alias "
    "ON principal_aliases (alias)"
)
IDX_CONSENT_GRANTS_GRANTER = (
    "CREATE INDEX IF NOT EXISTS idx_consent_grants_granter "
    "ON consent_grants (granter_id)"
)
IDX_CONSENT_GRANTS_GRANTEE = (
    "CREATE INDEX IF NOT EXISTS idx_consent_grants_grantee "
    "ON consent_grants (grantee_id)"
)
IDX_AUDIT_LOG_PRINCIPAL = (
    "CREATE INDEX IF NOT EXISTS idx_audit_log_principal ON audit_log (principal_id)"
)
IDX_AUDIT_LOG_CREATED = (
    "CREATE INDEX IF NOT EXISTS idx_audit_log_created ON audit_log (created_at)"
)
IDX_LESSON_READS_KEY = (
    "CREATE INDEX IF NOT EXISTS idx_lesson_reads_key ON lesson_reads (key, created_at)"
)
IDX_MAIL_SIGNAL_ADDRESS = (
    "CREATE INDEX IF NOT EXISTS idx_mail_signal_address ON mail_signal (address)"
)
IDX_ADDRESS_ROLE_HISTORY_ROLE = (
    "CREATE INDEX IF NOT EXISTS idx_address_role_history_role\n"
    "    ON address_role_history (role, assigned_at)"
)
IDX_PRINCIPALS_TOKEN_LOOKUP = (
    "CREATE INDEX IF NOT EXISTS idx_principals_token_lookup\n"
    "    ON principals (token_lookup) WHERE token_lookup IS NOT NULL"
)
IDX_PRINCIPAL_KEYS_ACTIVE_CHILD = (
    "CREATE UNIQUE INDEX IF NOT EXISTS idx_principal_keys_active_child\n"
    "    ON principal_keys (parent_key_id, bound_session_key) "
    "WHERE kind = 'session' AND active"
)
IDX_PRINCIPAL_KEYS_CHILDREN = (
    "CREATE INDEX IF NOT EXISTS idx_principal_keys_children\n"
    "    ON principal_keys (principal_id) WHERE kind = 'session' AND active"
)
IDX_PRINCIPAL_KEYS_BOUND_SLOT = (
    "CREATE INDEX IF NOT EXISTS idx_principal_keys_bound_slot\n"
    "    ON principal_keys (bound_project, bound_session_key)\n"
    "    WHERE kind = 'session' AND active AND claimed_at IS NOT NULL"
)
IDX_PRINCIPAL_KEYS_SESSION_PRUNE = (
    "CREATE INDEX IF NOT EXISTS idx_principal_keys_session_prune\n"
    "    ON principal_keys (deactivated_at) WHERE kind = 'session' AND NOT active"
)
IDX_AUDIT_LOG_SESSION_MINT = (
    "CREATE INDEX IF NOT EXISTS idx_audit_log_session_mint\n"
    "    ON audit_log ((detail::jsonb->>'parent_key_id'), created_at)\n"
    "    WHERE action = 'session_key.mint'"
)
ADD_DELIVERY_XID_COLUMN = (
    "ALTER TABLE memories ADD COLUMN IF NOT EXISTS delivery_xid xid8 NOT NULL DEFAULT '0'"
)
ASSIGN_DELIVERY_XID_FUNCTION = """CREATE OR REPLACE FUNCTION assign_delivery_xid() RETURNS trigger
LANGUAGE plpgsql AS $$
BEGIN
    NEW.delivery_xid := pg_current_xact_id();
    RETURN NEW;
END;
$$"""
ASSIGN_DELIVERY_XID_TRIGGER = """CREATE OR REPLACE TRIGGER assign_delivery_xid
BEFORE INSERT ON memories
FOR EACH ROW WHEN (NEW.scope IN ('inbox', 'wake'))
EXECUTE FUNCTION assign_delivery_xid()"""
REVOKE_ASSIGN_DELIVERY_XID = (
    "REVOKE EXECUTE ON FUNCTION assign_delivery_xid() FROM PUBLIC"
)
IDX_MEMORIES_NS_SCOPE_UID_DELIVERY_XID = (
    "CREATE INDEX CONCURRENTLY IF NOT EXISTS idx_memories_ns_scope_uid_delivery_xid "
    "ON memories (namespace, scope, user_id, delivery_xid, id)"
)
REQUEST_LOG_INDEX_SQL = {
    "idx_request_log_created": IDX_REQUEST_LOG_CREATED,
    "idx_request_log_principal": IDX_REQUEST_LOG_PRINCIPAL,
    "idx_request_log_path": IDX_REQUEST_LOG_PATH,
    "idx_request_log_machine": IDX_REQUEST_LOG_MACHINE,
    "idx_request_log_public": IDX_REQUEST_LOG_PUBLIC,
}
MIGRATE_APPROVED = frozenset({
    IDX_REQUEST_LOG_CREATED,
    IDX_REQUEST_LOG_PRINCIPAL,
    IDX_REQUEST_LOG_PATH,
    IDX_REQUEST_LOG_MACHINE,
    IDX_REQUEST_LOG_PUBLIC,
    IDX_ROLE_MAIL_OCCUPANCIES_TUPLE,
    IDX_PRINCIPALS_TYPE,
    IDX_PRINCIPALS_ACTIVE,
    IDX_PRINCIPAL_KEYS_LOOKUP,
    IDX_PRINCIPAL_KEYS_ACTIVE_NAME,
    IDX_PRINCIPAL_KEYS_HISTORY,
    IDX_PRINCIPAL_ALIASES_PRINCIPAL,
    IDX_PRINCIPAL_ALIASES_ALIAS,
    IDX_CONSENT_GRANTS_GRANTER,
    IDX_CONSENT_GRANTS_GRANTEE,
    IDX_AUDIT_LOG_PRINCIPAL,
    IDX_AUDIT_LOG_CREATED,
    IDX_LESSON_READS_KEY,
    IDX_MAIL_SIGNAL_ADDRESS,
    IDX_ADDRESS_ROLE_HISTORY_ROLE,
    ADD_DELIVERY_XID_COLUMN,
    ASSIGN_DELIVERY_XID_FUNCTION,
    ASSIGN_DELIVERY_XID_TRIGGER,
    REVOKE_ASSIGN_DELIVERY_XID,
    IDX_MEMORIES_NS_SCOPE_UID_DELIVERY_XID,
})
REQUEST_LOG_WRITER_SERVER_SETTINGS = {
    "statement_timeout": "5s",
    "idle_in_transaction_session_timeout": "5s",
}
_REQUEST_LOG_INDEX_RE = re.compile(
    r"\nCREATE INDEX IF NOT EXISTS idx_request_log_"
    r"(?:created|principal|path|machine|public)[^;]+;",
    re.IGNORECASE,
)

REQUEST_LOG_EVIDENCE_COLUMNS = (
    "seat_source",
    "seat_claimant_principal_id",
    "actor_principal_id",
    "actor_is_admin",
)
REQUEST_LOG_LEGACY_ALTER_COLUMNS = frozenset({
    "via_public", "machine", "project", "seat", "principal_key",
})
_REQUEST_LOG_ALTER_RE = re.compile(
    r"\nALTER TABLE request_log ADD COLUMN IF NOT EXISTS [^;]+;",
    re.IGNORECASE,
)


def request_log_evidence_columns_ready() -> bool:
    return _request_log_evidence_columns


async def request_log_column_names(conn) -> set[str]:
    rows = await conn.fetch(
        """
        SELECT column_name FROM information_schema.columns
        WHERE table_schema = 'public' AND table_name = 'request_log'
        """,
    )
    return {r["column_name"] for r in rows}


async def request_log_evidence_columns_exist(conn) -> bool:
    names = await request_log_column_names(conn)
    return set(REQUEST_LOG_EVIDENCE_COLUMNS) <= names


def strip_request_log_alters(sql: str) -> str:
    """Drop request_log ADD COLUMN statements from the broad migrate block."""
    return _REQUEST_LOG_ALTER_RE.sub("", sql)


def strip_request_log_indexes(sql: str) -> str:
    """Drop request_log machine/public index creates from the migrate block."""
    return _REQUEST_LOG_INDEX_RE.sub("", sql)


async def request_log_index_names(conn, names: tuple[str, ...] | list[str] | None = None) -> set[str]:
    """Existing request_log indexes via pg_class/pg_index — no relation lock."""
    wanted = list(names or REQUEST_LOG_INDEX_NAMES)
    rows = await conn.fetch(
        """
        SELECT c.relname
        FROM pg_class c
        JOIN pg_index i ON i.indexrelid = c.oid
        JOIN pg_namespace n ON n.oid = c.relnamespace
        WHERE n.nspname = 'public' AND c.relname = ANY($1::text[])
        """,
        wanted,
    )
    return {r["relname"] for r in rows}


async def ensure_request_log_indexes(target_pool) -> None:
    """Create missing request_log indexes via execute_startup_sql.

    Skip when pg_class already lists them so startup takes no lock. A
    remaining CREATE runs under STARTUP_DDL_LOCK_TIMEOUT.
    """
    try:
        async with target_pool.acquire() as conn:
            await execute_startup_sql(
                conn,
                ";\n".join(
                    REQUEST_LOG_INDEX_SQL[name] for name in REQUEST_LOG_INDEX_NAMES
                )
                + ";",
            )
    except StartupDdlTimeout:
        logger.warning(
            "request_log index create skipped (lock timeout); retry next boot"
        )
    except Exception:
        logger.exception("request_log index create failed; retry next boot")


async def ensure_request_log_evidence_columns(target_pool) -> bool:
    """Add request_log evidence columns in their own lock_timeout transaction.

    Skip the ALTER when the columns already exist. A lock timeout is logged
    and startup continues; the next boot retries.
    """
    global _request_log_evidence_columns
    try:
        async with target_pool.acquire() as conn:
            async with conn.transaction():
                await conn.execute("SET LOCAL lock_timeout = '2s'")
                if await request_log_evidence_columns_exist(conn):
                    _request_log_evidence_columns = True
                    return True
                await conn.execute(
                    "ALTER TABLE request_log ADD COLUMN IF NOT EXISTS seat_source TEXT"
                )
                await conn.execute(
                    "ALTER TABLE request_log ADD COLUMN IF NOT EXISTS "
                    "seat_claimant_principal_id UUID"
                )
                await conn.execute(
                    "ALTER TABLE request_log ADD COLUMN IF NOT EXISTS actor_principal_id UUID"
                )
                await conn.execute(
                    "ALTER TABLE request_log ADD COLUMN IF NOT EXISTS actor_is_admin BOOLEAN"
                )
        _request_log_evidence_columns = True
        return True
    except asyncpg.LockNotAvailableError:
        logger.warning(
            "request_log evidence columns ALTER skipped (lock timeout); "
            "retry next boot"
        )
        _request_log_evidence_columns = False
        return False
    except Exception:
        logger.exception("request_log evidence columns ALTER failed; retry next boot")
        _request_log_evidence_columns = False
        return False


class StandbyPool:
    """Bound pool wait time, including connection setup after a swap."""

    def __init__(self, pool: asyncpg.Pool):
        self._pool = pool

    def acquire(self):
        return self._pool.acquire(timeout=3)


_standby_pool: ContextVar[StandbyPool | None] = ContextVar("standby_pool", default=None)

STARTUP_DDL_LOCK_TIMEOUT = "2s"
RESTART_XACT_AGE_S = int(os.environ.get("ENGRAM_RESTART_XACT_AGE_S", "30"))
RESTART_XACT_WAIT_S = int(os.environ.get("ENGRAM_RESTART_XACT_WAIT_S", "60"))
RESTART_CONNECT_TIMEOUT_S = int(os.environ.get("ENGRAM_RESTART_CONNECT_TIMEOUT_S", "5"))
WAIT_XACT_SLACK_S = float(os.environ.get("ENGRAM_WAIT_XACT_SLACK_S", "0.05"))
_LONG_XACT_SQL = """
SELECT DISTINCT a.pid,
       COALESCE(NULLIF(btrim(a.application_name), ''), '-') AS application_name,
       EXTRACT(EPOCH FROM (now() - a.xact_start))::bigint AS age_s
FROM pg_stat_activity a
JOIN pg_locks l ON l.pid = a.pid AND l.granted
JOIN pg_class c ON c.oid = l.relation
WHERE c.relname IN ('memories', 'request_log')
  AND a.datname = current_database()
  AND a.pid <> pg_backend_pid()
  AND a.xact_start IS NOT NULL
  AND a.xact_start < now() - ($1 * interval '1 second')
ORDER BY age_s DESC, a.pid
"""


class StartupWaitXactTimeout(RuntimeError):
    """wait-xact remaining time hit zero; fail closed."""


class StartupDdlTimeout(RuntimeError):
    """Startup DDL waited more than lock_timeout for a relation lock."""


class MigrateStillNeeded(RuntimeError):
    """Apply ran, but the classifier still reports needed DDL; rollback."""

# Keep server.standby.SCHEMA_COLUMNS in sync when changing the schema.
SCHEMA_SQL = """
CREATE EXTENSION IF NOT EXISTS vector;
CREATE EXTENSION IF NOT EXISTS pg_trgm;

CREATE TABLE IF NOT EXISTS memories (
    id              BIGSERIAL PRIMARY KEY,
    namespace       TEXT NOT NULL,
    key             TEXT NOT NULL,
    value           TEXT NOT NULL,
    scope           TEXT NOT NULL DEFAULT 'user',
    user_id         TEXT NOT NULL DEFAULT 'default',
    project         TEXT,
    tags            TEXT NOT NULL DEFAULT '',
    tags_search     TEXT NOT NULL DEFAULT '',
    embedding       vector(768),
    search_text     TEXT NOT NULL DEFAULT '',
    created_at      TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    written_at      TIMESTAMPTZ,
    last_used_at    TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    expires_at      TIMESTAMPTZ,
    metadata        JSONB,
    owner           TEXT,
    custodian       TEXT,
    delivery_xid    xid8 NOT NULL DEFAULT '0',
    UNIQUE NULLS NOT DISTINCT (namespace, key, scope, user_id, project)
);

-- Memories indexes are out of band (server/memories_indexes.json).
-- Startup only verifies. scripts/memories-indexes.py builds and repairs.

-- Durable claimant of a flat inbox address. Active seat rows may be deleted
-- at release or renamed, but mail can still be addressed to the old seat.
CREATE TABLE IF NOT EXISTS seat_claimants (
    namespace TEXT NOT NULL,
    seat TEXT NOT NULL,
    project TEXT NOT NULL,
    claimant TEXT,
    host TEXT,
    mail_blocked BOOLEAN NOT NULL DEFAULT false,
    PRIMARY KEY (namespace, seat, project)
);

ALTER TABLE seat_claimants ADD COLUMN IF NOT EXISTS host TEXT;
ALTER TABLE seat_claimants ADD COLUMN IF NOT EXISTS mail_blocked BOOLEAN NOT NULL DEFAULT false;
ALTER TABLE seat_claimants ALTER COLUMN claimant DROP NOT NULL;

-- Retain marks written by earlier versions before an off-mode renewal can erase them.
INSERT INTO seat_claimants (namespace, seat, project, mail_blocked)
SELECT DISTINCT namespace, substr(key, 6), project, true FROM memories
WHERE scope = 'seat' AND project IS NOT NULL AND metadata->>'inherited_mail_blocked' = 'true'
ON CONFLICT (namespace, seat, project) DO UPDATE SET mail_blocked = true
WHERE NOT seat_claimants.mail_blocked;

ALTER TABLE seat_claimants ADD COLUMN IF NOT EXISTS role_occupancy_id UUID;

CREATE TABLE IF NOT EXISTS role_mail_occupancies (
    id UUID PRIMARY KEY,
    namespace TEXT NOT NULL,
    project TEXT NOT NULL,
    person TEXT NOT NULL,
    role TEXT NOT NULL CHECK (role IN ('senior_staff', 'product', 'pm', 'worker')),
    seat TEXT NOT NULL,
    host TEXT,
    session_key TEXT NOT NULL,
    nonce TEXT NOT NULL,
    child_id UUID UNIQUE,
    parent_id UUID,
    launcher_id UUID,
    granted_at TIMESTAMPTZ NOT NULL,
    certificate_id BIGINT,
    certificate_revision TIMESTAMPTZ,
    certificate_evidence JSONB,
    CHECK ((certificate_id IS NULL) = (certificate_revision IS NULL))
);
ALTER TABLE role_mail_occupancies ADD COLUMN IF NOT EXISTS certificate_evidence JSONB;

CREATE TABLE IF NOT EXISTS role_mail_legacy_evidence (
    occupancy_id UUID REFERENCES role_mail_occupancies(id),
    message_id BIGINT NOT NULL,
    message_key TEXT NOT NULL,
    direction TEXT CHECK (direction IN ('to', 'from')),
    PRIMARY KEY (occupancy_id, message_id, direction)
);
<<IDX_ROLE_MAIL_OCCUPANCIES_TUPLE>>;
CREATE OR REPLACE FUNCTION remember_seat_claimant() RETURNS trigger
LANGUAGE plpgsql AS $$
BEGIN
    UPDATE seat_claimants h SET role_occupancy_id = NULL
    FROM role_mail_occupancies o
    WHERE h.role_occupancy_id = o.id
      AND h.namespace = NEW.namespace AND h.project = NEW.project
      AND h.seat = substr(NEW.key, 6)
      AND (NEW.metadata->>'session_nonce', NEW.metadata->>'session_key', NEW.metadata->>'session_credential_id')
          IS DISTINCT FROM (o.nonce, o.session_key, o.child_id::text);
    IF NEW.metadata->>'claimant_principal' IS NULL
       AND NEW.metadata->>'inherited_mail_blocked' IS DISTINCT FROM 'true' THEN
        RETURN NEW;
    END IF;
    -- Death stamps and unchanged claim renewals have nothing to persist.
    IF TG_OP = 'UPDATE' AND
       (OLD.namespace, OLD.key, OLD.project, OLD.metadata->>'claimant_principal',
        OLD.metadata->>'host', OLD.metadata->>'inherited_mail_blocked') IS NOT DISTINCT FROM
       (NEW.namespace, NEW.key, NEW.project, NEW.metadata->>'claimant_principal',
        NEW.metadata->>'host', NEW.metadata->>'inherited_mail_blocked') THEN
        RETURN NEW;
    END IF;
    INSERT INTO seat_claimants (namespace, seat, project, claimant, host, mail_blocked)
    VALUES (NEW.namespace, substr(NEW.key, 6), NEW.project,
            CASE WHEN NEW.metadata->>'inherited_mail_blocked' IS DISTINCT FROM 'true'
                 THEN NEW.metadata->>'claimant_principal' END,
            CASE WHEN NEW.metadata->>'inherited_mail_blocked' IS DISTINCT FROM 'true'
                 THEN NEW.metadata->>'host' END,
            COALESCE(NEW.metadata->>'inherited_mail_blocked' = 'true', false))
    ON CONFLICT (namespace, seat, project) DO UPDATE
        SET claimant = CASE WHEN EXCLUDED.mail_blocked THEN seat_claimants.claimant
                            ELSE EXCLUDED.claimant END,
            host = CASE WHEN EXCLUDED.mail_blocked THEN seat_claimants.host ELSE EXCLUDED.host END,
            mail_blocked = EXCLUDED.mail_blocked
        WHERE seat_claimants.mail_blocked IS DISTINCT FROM EXCLUDED.mail_blocked
           OR (NOT EXCLUDED.mail_blocked AND (seat_claimants.claimant, seat_claimants.host)
               IS DISTINCT FROM (EXCLUDED.claimant, EXCLUDED.host));
    RETURN NEW;
END;
$$;
CREATE OR REPLACE TRIGGER remember_seat_claimant
AFTER INSERT OR UPDATE OF metadata ON memories
FOR EACH ROW WHEN (NEW.scope = 'seat' AND NEW.project IS NOT NULL)
EXECUTE FUNCTION remember_seat_claimant();
REVOKE EXECUTE ON FUNCTION remember_seat_claimant() FROM PUBLIC;

-- PERF-POLL-1: one coarse channel, no payload. Address matching stays in
-- the listing SQL (role/project/@host expansion). NOTIFY is in this
-- trigger so it commits with the write on every path (send, ack, resolve,
-- wake, raw SQL) rather than each service function having to remember.
CREATE OR REPLACE FUNCTION notify_inbox_changed() RETURNS trigger
LANGUAGE plpgsql AS $$
BEGIN
    PERFORM pg_notify('engram_inbox_changed', '');
    RETURN COALESCE(NEW, OLD);
END;
$$;
CREATE OR REPLACE TRIGGER notify_inbox_changed_ins_upd
AFTER INSERT OR UPDATE OF metadata ON memories
FOR EACH ROW WHEN (NEW.scope IN ('inbox', 'wake'))
EXECUTE FUNCTION notify_inbox_changed();
CREATE OR REPLACE TRIGGER notify_inbox_changed_del
AFTER DELETE ON memories
FOR EACH ROW WHEN (OLD.scope IN ('inbox', 'wake'))
EXECUTE FUNCTION notify_inbox_changed();
REVOKE EXECUTE ON FUNCTION notify_inbox_changed() FROM PUBLIC;

CREATE TABLE IF NOT EXISTS seat_homes (
    namespace TEXT NOT NULL,
    seat TEXT NOT NULL,
    project TEXT,
    PRIMARY KEY (namespace, seat)
);

CREATE TABLE IF NOT EXISTS seat_merge_snapshots (
    id BIGSERIAL PRIMARY KEY,
    namespace TEXT NOT NULL,
    seat TEXT NOT NULL,
    removed JSONB NOT NULL,
    survivor JSONB NOT NULL,
    history JSONB
);

-- Principals: identity & access control
CREATE TABLE IF NOT EXISTS principals (
    id                  UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    name                TEXT NOT NULL UNIQUE,
    type                TEXT NOT NULL CHECK (type IN ('human', 'agent')),
    is_admin            BOOLEAN NOT NULL DEFAULT FALSE,
    is_key_admin        BOOLEAN NOT NULL DEFAULT FALSE,
    token_hash          TEXT,
    -- SHA-256 hex of the raw token: O(1) indexed lookup instead of a
    -- full bcrypt scan per auth attempt (auth-spray DoS). bcrypt hash
    -- stays the verifier; this only narrows the candidate row.
    token_lookup        TEXT,
    password_hash       TEXT,
    read_namespaces     TEXT[] NOT NULL DEFAULT '{}',
    write_namespaces    TEXT[] NOT NULL DEFAULT '{}',
    active              BOOLEAN NOT NULL DEFAULT TRUE,
    created_at          TIMESTAMPTZ NOT NULL DEFAULT NOW()
);
<<IDX_PRINCIPALS_TYPE>>;
<<IDX_PRINCIPALS_ACTIVE>>;
-- idx_principals_token_lookup lives in MIGRATE_SQL: on an existing DB this
-- CREATE TABLE no-ops, so an index here would reference the column before
-- the migration adds it.

ALTER TABLE principals ADD COLUMN IF NOT EXISTS assign_roles BOOLEAN NOT NULL DEFAULT false;
ALTER TABLE principals ADD COLUMN IF NOT EXISTS provision_smoke BOOLEAN NOT NULL DEFAULT false;
ALTER TABLE principals ADD COLUMN IF NOT EXISTS smoke_created_by UUID;
ALTER TABLE principals ADD COLUMN IF NOT EXISTS smoke_expires_at TIMESTAMPTZ;

CREATE TABLE IF NOT EXISTS principal_keys (
    issuer          JSONB NOT NULL DEFAULT '{"is_admin": true}',
    id              UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    principal_id    UUID NOT NULL REFERENCES principals(id) ON DELETE CASCADE,
    name            TEXT NOT NULL CHECK (name ~ '^[a-z0-9][a-z0-9._-]{0,62}$'),
    token_hash      TEXT NOT NULL,
    token_lookup    TEXT,
    created_at      TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    last_used_at    TIMESTAMPTZ,
    active          BOOLEAN NOT NULL DEFAULT TRUE
);
<<IDX_PRINCIPAL_KEYS_LOOKUP>>;
<<IDX_PRINCIPAL_KEYS_ACTIVE_NAME>>;
<<IDX_PRINCIPAL_KEYS_HISTORY>>;

CREATE TABLE IF NOT EXISTS principal_aliases (
    id                  UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    principal_id        UUID NOT NULL REFERENCES principals(id) ON DELETE CASCADE,
    alias               TEXT NOT NULL,
    source              TEXT NOT NULL,
    UNIQUE (alias, source)
);
<<IDX_PRINCIPAL_ALIASES_PRINCIPAL>>;
<<IDX_PRINCIPAL_ALIASES_ALIAS>>;

CREATE TABLE IF NOT EXISTS consent_grants (
    id                  UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    granter_id          UUID NOT NULL REFERENCES principals(id) ON DELETE CASCADE,
    grantee_id          UUID NOT NULL REFERENCES principals(id) ON DELETE CASCADE,
    granted_at          TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    expires_at          TIMESTAMPTZ,
    revoked_at          TIMESTAMPTZ
);
<<IDX_CONSENT_GRANTS_GRANTER>>;
<<IDX_CONSENT_GRANTS_GRANTEE>>;

CREATE TABLE IF NOT EXISTS audit_log (
    id                      UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    principal_id            UUID REFERENCES principals(id) ON DELETE SET NULL,
    action                  TEXT NOT NULL,
    target_principal_id     UUID REFERENCES principals(id) ON DELETE SET NULL,
    detail                  TEXT,
    created_at              TIMESTAMPTZ NOT NULL DEFAULT NOW()
);
<<IDX_AUDIT_LOG_PRINCIPAL>>;
<<IDX_AUDIT_LOG_CREATED>>;

-- OBS-REQLOG-1: the request trail. Before this, nothing could answer "which
-- credential called what, and when" for any surface, ever — which is why an
-- identity question once had to be settled by hashing tokens, and why
-- narrowing the public allowlist was a guess rather than a measurement.
-- DELIBERATELY NOT RECORDED: request bodies, and query-string VALUES (the
-- path is stored with its query stripped). The rows name principals, so
-- retention is bounded (ENGRAM_REQUEST_LOG_RETENTION_DAYS, pruned by the
-- existing cleanup loop) rather than kept forever.
CREATE TABLE IF NOT EXISTS request_log (
    id            BIGSERIAL PRIMARY KEY,
    principal     TEXT,
    auth_source   TEXT,
    method        TEXT NOT NULL,
    path          TEXT NOT NULL,
    status        INTEGER NOT NULL,
    duration_ms   INTEGER NOT NULL,
    -- True when the request carried the public-edge tag (PUBLIC-SURFACE-2
    -- header). Lets the trail separate internet traffic from tailnet/local —
    -- the question PUBLIC-SURFACE-1 has to answer before the allowlist is cut.
    via_public    BOOLEAN NOT NULL DEFAULT FALSE,
    -- OBS-SESSION-1: WHICH BOX and WHICH PROJECT, not just which credential.
    -- Every agent on the fleet authenticates as the same principal, so
    -- `principal` alone cannot separate this host from the rest of the fleet —
    -- measured 2026-08-26, when answering "what does one session cost" needed
    -- local `ps` plus arithmetic and still could not see the remote boxes.
    -- Both values ride provenance headers the bridge ALREADY sends, so this
    -- costs no client change and no fleet sweep.
    machine       TEXT,
    project       TEXT,
    -- Seat is client-asserted and unauthenticated. NULL means an older bridge or no seat.
    seat          TEXT,
    created_at    TIMESTAMPTZ NOT NULL DEFAULT NOW()
);
<<IDX_REQUEST_LOG_CREATED>>;
-- idx_request_log_public lives in MIGRATE_SQL: on an existing DB this block
-- runs BEFORE the via_public column is added, and an index on a column that
-- does not exist yet aborts the whole SCHEMA_SQL transaction. Same class as
-- idx_principals_token_lookup above — the upgrade-ordering bug, repeated
-- once (2026-08-25) and caught by the test DB before it reached prod.
<<IDX_REQUEST_LOG_PRINCIPAL>>;
<<IDX_REQUEST_LOG_PATH>>;

-- LESSON-TREE-1: who read which shared lesson, and how. `memories.last_used_at`
-- keeps only the latest touch, so one bulk crawl (2026-11-28: 2,376 gets in
-- five minutes) erased every earlier read and made "do agents use lessons?"
-- unanswerable. Pruned with request_log (same retention).
CREATE TABLE IF NOT EXISTS lesson_reads (
    id          BIGSERIAL PRIMARY KEY,
    principal   TEXT,
    project     TEXT,
    key         TEXT NOT NULL,
    how         TEXT NOT NULL,
    created_at  TIMESTAMPTZ NOT NULL DEFAULT NOW()
);
<<IDX_LESSON_READS_KEY>>;

-- WEBPUSH-1: the mail signal. One row per issued capability URL. Only the
-- SHA-256 of the key is stored — the raw key is shown once at issue and never
-- again, so a DB dump cannot be turned into working signal URLs. A row is
-- dead once revoked_at is set; re-issuing for an address revokes the old row
-- (rotation). last_polled_at/poll_count answer "is the agent's hook really
-- polling?" without anyone having to ask the agent.
CREATE TABLE IF NOT EXISTS mail_signal (
    id              BIGSERIAL PRIMARY KEY,
    address         TEXT NOT NULL,
    principal       TEXT NOT NULL,
    key_hash        TEXT NOT NULL UNIQUE,
    issued_by       TEXT,
    created_at      TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    revoked_at      TIMESTAMPTZ,
    last_polled_at  TIMESTAMPTZ,
    poll_count      BIGINT NOT NULL DEFAULT 0
);
<<IDX_MAIL_SIGNAL_ADDRESS>>;

-- PROJECT-RENAME-1: old project name -> current name. One hop as stored;
-- resolution follows chains, and relabel flattens them as it writes.
CREATE TABLE IF NOT EXISTS project_aliases (
    old_name    TEXT PRIMARY KEY,
    new_name    TEXT NOT NULL,
    created_by  TEXT,
    created_at  TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

-- ROLE-1: owner-assigned roles (an address one agent holds at a time).
CREATE TABLE IF NOT EXISTS address_roles (
    role         TEXT PRIMARY KEY,
    holder       TEXT NOT NULL,
    assigned_by  TEXT,
    assigned_at  TIMESTAMPTZ NOT NULL DEFAULT NOW()
);
CREATE TABLE IF NOT EXISTS address_role_history (
    id           BIGSERIAL PRIMARY KEY,
    role         TEXT NOT NULL,
    holder       TEXT NOT NULL,
    assigned_by  TEXT,
    assigned_at  TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    ended_at     TIMESTAMPTZ
);
<<IDX_ADDRESS_ROLE_HISTORY_ROLE>>;
"""

# Migration: add namespace column to tables created before this column existed.
MIGRATE_SQL = """
ALTER TABLE memories ADD COLUMN IF NOT EXISTS written_at TIMESTAMPTZ;
ALTER TABLE request_log ADD COLUMN IF NOT EXISTS via_public BOOLEAN NOT NULL DEFAULT FALSE;
ALTER TABLE request_log ADD COLUMN IF NOT EXISTS machine TEXT;
ALTER TABLE request_log ADD COLUMN IF NOT EXISTS project TEXT;
ALTER TABLE request_log ADD COLUMN IF NOT EXISTS seat TEXT;
ALTER TABLE request_log ADD COLUMN IF NOT EXISTS principal_key TEXT;
ALTER TABLE request_log ADD COLUMN IF NOT EXISTS seat_source TEXT;
ALTER TABLE request_log ADD COLUMN IF NOT EXISTS seat_claimant_principal_id UUID;
ALTER TABLE request_log ADD COLUMN IF NOT EXISTS actor_principal_id UUID;
ALTER TABLE request_log ADD COLUMN IF NOT EXISTS actor_is_admin BOOLEAN;
<<IDX_REQUEST_LOG_MACHINE>>;
<<IDX_REQUEST_LOG_PUBLIC>>;

-- Unwrapped from a single DO block so each relation-locking statement can
-- skip from the catalog when already current (STARTUP-DDL-LOCK-1). Order
-- and outcomes on a fresh database stay the same.
ALTER TABLE memories ADD COLUMN IF NOT EXISTS namespace TEXT NOT NULL DEFAULT 'legacy';
ALTER TABLE memories ALTER COLUMN namespace DROP DEFAULT;
ALTER TABLE memories ADD COLUMN IF NOT EXISTS metadata JSONB;

-- Replace old UNIQUE(key, user_id) with UNIQUE(namespace, key, scope, user_id)
ALTER TABLE memories DROP CONSTRAINT IF EXISTS memories_key_user_id_key;

-- Create the 4-tuple unique constraint only if NO unique constraint
-- exists yet on memories. Phase 4 (below) supersedes this with a
-- 5-tuple constraint including project — never re-add the 4-tuple
-- once Phase 4 has run.
DO $$
BEGIN
    IF NOT EXISTS (
        SELECT 1 FROM pg_constraint
        WHERE conrelid = 'memories'::regclass
          AND contype = 'u'
    ) THEN
        ALTER TABLE memories ADD CONSTRAINT memories_namespace_key_scope_user_id_key
            UNIQUE (namespace, key, scope, user_id);
    END IF;
END $$;

ALTER TABLE memories ADD COLUMN IF NOT EXISTS owner TEXT;

-- Backfill owner from metadata.principal where available
UPDATE memories SET owner = metadata->>'principal'
WHERE owner IS NULL AND metadata->>'principal' IS NOT NULL;

-- MEM-8: custody is separable from authorship. `owner` records who WROTE
-- the row and never changes; `custodian` records who currently holds
-- destruction rights (NULL = the author). Estate transfer sets it.
ALTER TABLE memories ADD COLUMN IF NOT EXISTS custodian TEXT;

-- Normalize inbox addresses to lowercase (case-insensitive addressing)
UPDATE memories SET user_id = LOWER(user_id)
WHERE scope = 'inbox' AND user_id != LOWER(user_id);

-- ---- Phase 4: project as first-class column -----------------------------
ALTER TABLE memories ADD COLUMN IF NOT EXISTS project TEXT;

-- DROP the old 4-tuple constraint BEFORE running backfill — the backfill
-- can collapse multiple rows onto the same (ns, key, scope, user_id)
-- because user_id is being moved into the new project column.
ALTER TABLE memories DROP CONSTRAINT IF EXISTS memories_namespace_key_scope_user_id_key;

-- Owner backfill: rows from claude-code MCP traffic were previously owned
-- by the 'claude-code' agent principal; the MCP bridge now authenticates
-- as the deployment's owner principal. Backfill old + NULL owners to it
-- (claude-code namespace, non-inbox/user scopes only — don't touch ha or
-- inbox).
--
-- ⚠️ THIS NAME IS FUNCTIONAL, NOT COSMETIC. A 2026-08-26 public-repo
-- scrub rewrote this literal as if it were prose and pointed the backfill
-- at a principal that does not exist — which would have stamped ownership
-- of the legacy corpus to a non-existent owner and locked the real one out
-- behind the OWN-1 gate. Caught before deploy. It is fed from settings so
-- the tree carries no hardcoded identity and a rename cannot silently
-- corrupt ownership again.
UPDATE memories SET owner = '__OWNER_PRINCIPAL__'
WHERE namespace = 'claude-code'
  AND scope IN ('shared', 'machine', 'project')
  AND (owner IS NULL OR owner = 'claude-code');

-- Phase 4 backfill: for scope=project rows, move user_id (the project
-- name) into the new project column, and set user_id to the owner
-- (the person who wrote it). Only runs on rows that haven't been
-- migrated yet (project IS NULL).
UPDATE memories
SET project = user_id,
    user_id = COALESCE(owner, 'unknown')
WHERE scope = 'project' AND project IS NULL;

ALTER TABLE principals ADD COLUMN IF NOT EXISTS is_key_admin BOOLEAN NOT NULL DEFAULT FALSE;

ALTER TABLE principals ADD COLUMN IF NOT EXISTS person TEXT
    REFERENCES principals(name) ON UPDATE CASCADE;

-- Keys predating issuer tracking are treated as admin-issued.
ALTER TABLE principal_keys ADD COLUMN IF NOT EXISTS issuer JSONB NOT NULL DEFAULT '{"is_admin": true}';

-- Pre-lookup databases need this column before the default-key copy.
ALTER TABLE principals ADD COLUMN IF NOT EXISTS token_lookup TEXT;
<<IDX_PRINCIPALS_TOKEN_LOOKUP>>;

-- AUDIT-2: principals had created_at and nothing else, so "when did this
-- token die" — the first question asked during the 2026-08-16 rotated-
-- credential incident — was unanswerable from the store. Existing rows
-- get created_at as their honest floor: we know they have not been
-- touched since we started recording, and we must not invent a date we
-- never observed.
DO $$
BEGIN
    IF NOT EXISTS (
        SELECT 1 FROM information_schema.columns
        WHERE table_schema = 'public' AND table_name = 'principals'
          AND column_name = 'updated_at'
    ) THEN
        ALTER TABLE principals ADD COLUMN updated_at TIMESTAMPTZ;
        UPDATE principals SET updated_at = created_at WHERE updated_at IS NULL;
    END IF;
END $$;

-- Add the new 5-tuple unique constraint (NULLS NOT DISTINCT so NULL
-- projects collide with each other — required for back-compat with
-- scope=machine/shared/user/inbox rows where project IS NULL).
DO $$
BEGIN
    IF NOT EXISTS (
        SELECT 1 FROM pg_constraint
        WHERE conrelid = 'memories'::regclass
          AND contype = 'u'
          AND conname = 'memories_namespace_key_scope_user_id_project_key'
    ) THEN
        ALTER TABLE memories ADD CONSTRAINT memories_namespace_key_scope_user_id_project_key
            UNIQUE NULLS NOT DISTINCT (namespace, key, scope, user_id, project);
    END IF;
END $$;

ALTER TABLE principal_keys
    ADD COLUMN IF NOT EXISTS kind TEXT NOT NULL DEFAULT 'machine' CHECK (kind IN ('machine', 'session')),
    ADD COLUMN IF NOT EXISTS parent_key_id UUID REFERENCES principal_keys(id),
    ADD COLUMN IF NOT EXISTS bound_project TEXT,
    ADD COLUMN IF NOT EXISTS bound_session_key TEXT,
    ADD COLUMN IF NOT EXISTS bound_seat TEXT,
    ADD COLUMN IF NOT EXISTS bound_nonce TEXT,
    ADD COLUMN IF NOT EXISTS claimed_at TIMESTAMPTZ,
    ADD COLUMN IF NOT EXISTS pending_expires_at TIMESTAMPTZ,
    ADD COLUMN IF NOT EXISTS deactivated_at TIMESTAMPTZ,
    ADD COLUMN IF NOT EXISTS rotated_at TIMESTAMPTZ;
<<IDX_PRINCIPAL_KEYS_ACTIVE_CHILD>>;
<<IDX_PRINCIPAL_KEYS_CHILDREN>>;
<<IDX_PRINCIPAL_KEYS_BOUND_SLOT>>;
<<IDX_PRINCIPAL_KEYS_SESSION_PRUNE>>;
<<IDX_AUDIT_LOG_SESSION_MINT>>;

CREATE OR REPLACE FUNCTION audit_session_key_deactivation() RETURNS trigger
LANGUAGE plpgsql AS $$
BEGIN
    NEW.deactivated_at := clock_timestamp();
    INSERT INTO audit_log (action, principal_id, target_principal_id, detail, created_at)
    SELECT 'session_key.deactivate', actor.id, p.id, jsonb_build_object(
        'target', p.name, 'parent_key_name', parent.name, 'child_key_name', OLD.name,
        'actor', COALESCE(actor.name, NULLIF(current_setting('tiding.session_actor', true), ''), 'system'),
        'reason', COALESCE(NULLIF(current_setting('tiding.session_reason', true), ''), 'deactivated')
    )::text, NEW.deactivated_at
    FROM principals p
    JOIN principal_keys parent ON parent.id = OLD.parent_key_id
    LEFT JOIN principals actor ON actor.name = current_setting('tiding.session_actor', true)
    WHERE p.id = OLD.principal_id;
    RETURN NEW;
END $$;
REVOKE EXECUTE ON FUNCTION audit_session_key_deactivation() FROM PUBLIC;
CREATE OR REPLACE TRIGGER audit_session_key_deactivation
    BEFORE UPDATE OF active ON principal_keys FOR EACH ROW
    WHEN (OLD.kind = 'session' AND OLD.active AND NOT NEW.active)
    EXECUTE FUNCTION audit_session_key_deactivation();

CREATE OR REPLACE FUNCTION revoke_displaced_session_key() RETURNS trigger
LANGUAGE plpgsql AS $$
BEGIN
    IF TG_OP = 'UPDATE' AND
       ROW(NEW.namespace, NEW.scope, NEW.user_id, NEW.project, NEW.key,
           NEW.metadata->>'session_key', NEW.metadata->>'session_nonce',
           NEW.metadata->>'session_credential_id')
       IS NOT DISTINCT FROM
       ROW(OLD.namespace, OLD.scope, OLD.user_id, OLD.project, OLD.key,
           OLD.metadata->>'session_key', OLD.metadata->>'session_nonce',
           OLD.metadata->>'session_credential_id') THEN
        RETURN NULL;
    END IF;
    UPDATE principal_keys SET active = false
    WHERE id = (OLD.metadata->>'session_credential_id')::uuid
      AND kind = 'session' AND active
      AND bound_project = OLD.project AND bound_seat = substr(OLD.key, 6)
      AND bound_session_key = OLD.metadata->>'session_key'
      AND bound_nonce = OLD.metadata->>'session_nonce';
    RETURN NULL;
END $$;
REVOKE EXECUTE ON FUNCTION revoke_displaced_session_key() FROM PUBLIC;
CREATE OR REPLACE TRIGGER revoke_displaced_session_key
    AFTER UPDATE OF namespace, scope, user_id, project, key, metadata OR DELETE
    ON memories FOR EACH ROW
    WHEN (OLD.scope = 'seat' AND OLD.user_id = 'global'
          AND OLD.metadata->>'session_credential_id' IS NOT NULL)
    EXECUTE FUNCTION revoke_displaced_session_key();

CREATE OR REPLACE FUNCTION preserve_sender_binding() RETURNS trigger
LANGUAGE plpgsql AS $$
DECLARE
    binding jsonb;
BEGIN
    SELECT jsonb_object_agg(key, value) INTO binding
    FROM jsonb_each(OLD.metadata)
    WHERE key IN ('from', 'from_principal', 'from_project', 'from_parent_key_id',
                  'from_child_key_id', 'from_seat', 'from_nonce');
    NEW.metadata := COALESCE(NEW.metadata, '{}'::jsonb) || binding;
    RETURN NEW;
END $$;
REVOKE EXECUTE ON FUNCTION preserve_sender_binding() FROM PUBLIC;
CREATE OR REPLACE TRIGGER preserve_sender_binding
    BEFORE UPDATE OF metadata ON memories FOR EACH ROW
    WHEN (OLD.metadata->>'from_child_key_id' IS NOT NULL)
    EXECUTE FUNCTION preserve_sender_binding();

-- WATCH-CUT-DELIVERY-1: immutable insert XID for inbox/wake snapshot paging.
-- Literal 0 is pre-trigger history (including upgrade-gap rows); the trigger
-- does not rewrite existing rows. Metadata UPDATEs leave delivery_xid alone.
<<ADD_DELIVERY_XID_COLUMN>>;
<<ASSIGN_DELIVERY_XID_FUNCTION>>;
<<ASSIGN_DELIVERY_XID_TRIGGER>>;
<<REVOKE_ASSIGN_DELIVERY_XID>>;

LOCK TABLE principals, principal_keys IN SHARE ROW EXCLUSIVE MODE;
DO $$
DECLARE
    conflicting_names TEXT;
BEGIN
    WITH verifiers AS (
        SELECT p.name, p.token_lookup
        FROM principals p
        WHERE p.token_hash IS NOT NULL AND p.token_lookup IS NOT NULL
          AND NOT EXISTS (
              SELECT 1 FROM principal_keys k WHERE k.principal_id = p.id AND k.name = 'default'
          )
        UNION ALL
        SELECT p.name, k.token_lookup
        FROM principal_keys k JOIN principals p ON p.id = k.principal_id
        WHERE k.token_lookup IS NOT NULL
    ), conflicts AS (
        SELECT token_lookup FROM verifiers GROUP BY token_lookup HAVING COUNT(*) > 1
    )
    SELECT string_agg(DISTINCT name, ', ' ORDER BY name) INTO conflicting_names
    FROM verifiers JOIN conflicts USING (token_lookup);

    IF conflicting_names IS NOT NULL THEN
        RAISE EXCEPTION 'Duplicate principal token lookups for: %', conflicting_names;
    END IF;

    INSERT INTO principal_keys (principal_id, name, token_hash, token_lookup, created_at)
    SELECT p.id, 'default', p.token_hash, p.token_lookup, p.created_at
    FROM principals p
    WHERE p.token_hash IS NOT NULL
      AND NOT EXISTS (
          SELECT 1 FROM principal_keys k WHERE k.principal_id = p.id AND k.name = 'default'
      );

    UPDATE principals p
    SET token_hash = NULL, token_lookup = NULL
    WHERE (p.token_hash IS NOT NULL OR p.token_lookup IS NOT NULL)
      AND EXISTS (
          SELECT 1 FROM principal_keys k WHERE k.principal_id = p.id AND k.name = 'default'
      );
END $$;
"""


def _bind_sql_constants(sql: str) -> str:
    for name, stmt in (
        ("IDX_ROLE_MAIL_OCCUPANCIES_TUPLE", IDX_ROLE_MAIL_OCCUPANCIES_TUPLE),
        ("IDX_PRINCIPALS_TYPE", IDX_PRINCIPALS_TYPE),
        ("IDX_PRINCIPALS_ACTIVE", IDX_PRINCIPALS_ACTIVE),
        ("IDX_PRINCIPAL_KEYS_LOOKUP", IDX_PRINCIPAL_KEYS_LOOKUP),
        ("IDX_PRINCIPAL_KEYS_ACTIVE_NAME", IDX_PRINCIPAL_KEYS_ACTIVE_NAME),
        ("IDX_PRINCIPAL_KEYS_HISTORY", IDX_PRINCIPAL_KEYS_HISTORY),
        ("IDX_PRINCIPAL_ALIASES_PRINCIPAL", IDX_PRINCIPAL_ALIASES_PRINCIPAL),
        ("IDX_PRINCIPAL_ALIASES_ALIAS", IDX_PRINCIPAL_ALIASES_ALIAS),
        ("IDX_CONSENT_GRANTS_GRANTER", IDX_CONSENT_GRANTS_GRANTER),
        ("IDX_CONSENT_GRANTS_GRANTEE", IDX_CONSENT_GRANTS_GRANTEE),
        ("IDX_AUDIT_LOG_PRINCIPAL", IDX_AUDIT_LOG_PRINCIPAL),
        ("IDX_AUDIT_LOG_CREATED", IDX_AUDIT_LOG_CREATED),
        ("IDX_REQUEST_LOG_CREATED", IDX_REQUEST_LOG_CREATED),
        ("IDX_REQUEST_LOG_PRINCIPAL", IDX_REQUEST_LOG_PRINCIPAL),
        ("IDX_REQUEST_LOG_PATH", IDX_REQUEST_LOG_PATH),
        ("IDX_REQUEST_LOG_MACHINE", IDX_REQUEST_LOG_MACHINE),
        ("IDX_REQUEST_LOG_PUBLIC", IDX_REQUEST_LOG_PUBLIC),
        ("IDX_LESSON_READS_KEY", IDX_LESSON_READS_KEY),
        ("IDX_MAIL_SIGNAL_ADDRESS", IDX_MAIL_SIGNAL_ADDRESS),
        ("IDX_ADDRESS_ROLE_HISTORY_ROLE", IDX_ADDRESS_ROLE_HISTORY_ROLE),
        ("IDX_PRINCIPALS_TOKEN_LOOKUP", IDX_PRINCIPALS_TOKEN_LOOKUP),
        ("IDX_PRINCIPAL_KEYS_ACTIVE_CHILD", IDX_PRINCIPAL_KEYS_ACTIVE_CHILD),
        ("IDX_PRINCIPAL_KEYS_CHILDREN", IDX_PRINCIPAL_KEYS_CHILDREN),
        ("IDX_PRINCIPAL_KEYS_BOUND_SLOT", IDX_PRINCIPAL_KEYS_BOUND_SLOT),
        ("IDX_PRINCIPAL_KEYS_SESSION_PRUNE", IDX_PRINCIPAL_KEYS_SESSION_PRUNE),
        ("IDX_AUDIT_LOG_SESSION_MINT", IDX_AUDIT_LOG_SESSION_MINT),
        ("ADD_DELIVERY_XID_COLUMN", ADD_DELIVERY_XID_COLUMN),
        ("ASSIGN_DELIVERY_XID_FUNCTION", ASSIGN_DELIVERY_XID_FUNCTION),
        ("ASSIGN_DELIVERY_XID_TRIGGER", ASSIGN_DELIVERY_XID_TRIGGER),
        ("REVOKE_ASSIGN_DELIVERY_XID", REVOKE_ASSIGN_DELIVERY_XID),
    ):
        sql = sql.replace(f"<<{name}>>", stmt)
    return sql


SCHEMA_SQL = _bind_sql_constants(SCHEMA_SQL)
MIGRATE_SQL = _bind_sql_constants(MIGRATE_SQL)


ROLE_MAIL_INDEXES = ("role_mail_inbox_recipient", "role_mail_inbox_sent_occupancy")
MEMORIES_INDEX_LOCK = (87201401, 1)
MEMORIES_INDEX_LOCK_WAIT_S = 600
MEMORIES_INDEX_LOCK_POLL_S = 1
_INDEX_CATALOG_SQL = """
SELECT ic.relname,
       i.indisvalid,
       i.indisunique,
       am.amname,
       tc.relname AS table_name,
       COALESCE(ic.reloptions, '{}'::text[]) AS reloptions,
       pg_get_expr(i.indpred, i.indrelid, true) AS predicate,
       (
           SELECT jsonb_agg(j.obj ORDER BY j.ord)
           FROM (
               SELECT k.k AS ord,
                      jsonb_build_object(
                          'expr', pg_get_indexdef(i.indexrelid, k.k + 1, true),
                          'opclass', opc.opcname,
                          'opclass_schema', nsp.nspname,
                          'indoption', i.indoption[k.k],
                          'collation', CASE WHEN i.indcollation[k.k] = 0 THEN NULL ELSE col.collname END,
                          'collation_schema', CASE WHEN i.indcollation[k.k] = 0 THEN NULL ELSE cn.nspname END
                      ) AS obj
               FROM generate_series(0, i.indnkeyatts - 1) AS k(k)
               JOIN pg_opclass opc ON opc.oid = i.indclass[k.k]
               JOIN pg_namespace nsp ON nsp.oid = opc.opcnamespace
               LEFT JOIN pg_collation col ON col.oid = i.indcollation[k.k]
               LEFT JOIN pg_namespace cn ON cn.oid = col.collnamespace
           ) j
       ) AS keys
FROM pg_index i
JOIN pg_class ic ON ic.oid = i.indexrelid
JOIN pg_class tc ON tc.oid = i.indrelid
JOIN pg_am am ON am.oid = ic.relam
WHERE i.indrelid = 'public.memories'::regclass AND ic.relname = ANY($1::text[])
"""


def memories_index_spec() -> list[dict]:
    payload = json.loads(
        files("server").joinpath("memories_indexes.json").read_text(encoding="utf-8")
    )
    return list(payload["indexes"])


def memories_index_ddl() -> tuple[tuple[str, str], ...]:
    return tuple((item["name"], item["create"]) for item in memories_index_spec())


MEMORIES_INDEXES = tuple(name for name, _ in memories_index_ddl())


def _spec_by_name() -> dict[str, dict]:
    return {item["name"]: item for item in memories_index_spec()}


def _key_shape(key) -> tuple:
    if isinstance(key, str):
        key = json.loads(key)
    return (
        key["expr"],
        key["opclass"],
        key["opclass_schema"],
        int(key["indoption"]),
        key.get("collation"),
        key.get("collation_schema"),
    )


def _parse_keys(keys) -> list[tuple]:
    if not keys:
        return []
    if isinstance(keys, str):
        keys = json.loads(keys)
    return [_key_shape(key) for key in keys]


def _index_shape(amname, indisunique, table_name, keys, predicate, reloptions) -> tuple:
    return (
        amname,
        bool(indisunique),
        table_name,
        _parse_keys(keys),
        predicate,
        tuple(sorted(reloptions or ())),
    )


def spec_index_shape(spec: dict) -> tuple:
    return _index_shape(
        spec["amname"], spec["indisunique"], spec["table"],
        spec["keys"], spec.get("predicate"), spec.get("reloptions") or [],
    )


def live_index_shape(row) -> tuple:
    return _index_shape(
        row["amname"], row["indisunique"], row["table_name"],
        row["keys"], row["predicate"], row["reloptions"],
    )


# Startup DDL (STARTUP-DDL-LOCK-1): skip a statement only when running it
# would leave the catalog byte-identical (a true no-op). Callers only run
# execute_startup_sql. Exact skip tests live here, not at the call site.
#
# skipped-if-current: CREATE EXTENSION/TABLE/INDEX IF NOT EXISTS when the
#   object exists; ADD COLUMN IF NOT EXISTS when the column exists;
#   DROP NOT NULL / DROP DEFAULT when already applied; DROP CONSTRAINT
#   when absent; ADD CONSTRAINT / 5-tuple unique DO when
#   pg_get_constraintdef equals EXPECTED_CONSTRAINTDEF; CREATE OR REPLACE
#   FUNCTION when prosrc equals the SCHEMA body and catalog fields match;
#   CREATE OR REPLACE TRIGGER when pg_get_triggerdef equals
#   EXPECTED_TRIGGERDEF byte for byte and tgenabled=O; REVOKE when
#   public already lacks EXECUTE; LOCK TABLE + default-key copy DO when
#   the copy has nothing to do.
# Out of scope: other drift the statement would not repair (a dropped
#   base column under CREATE TABLE IF NOT EXISTS; index definition drift
#   when the index name already exists).
# bounded (lock_timeout 2s, fail naming the statement): those same
#   statements when they still have to run.
# DML backfills always run, each under lock_timeout 2s; a held row logs
#   the backfill as deferred and startup continues.

_DOLLAR_TAG = re.compile(r"\$[A-Za-z0-9_]*\$")
_CREATE_TABLE = re.compile(
    r"^CREATE\s+TABLE\s+IF\s+NOT\s+EXISTS\s+([A-Za-z_][A-Za-z0-9_]*)", re.I
)
_CREATE_INDEX = re.compile(
    r"^CREATE\s+(?:UNIQUE\s+)?INDEX\s+(?:CONCURRENTLY\s+)?IF\s+NOT\s+EXISTS\s+"
    r"([A-Za-z_][A-Za-z0-9_]*)",
    re.I,
)
_CREATE_INDEX_CONCURRENT = re.compile(
    r"^CREATE\s+(?:UNIQUE\s+)?INDEX\s+CONCURRENTLY\b",
    re.I,
)
_CREATE_EXT = re.compile(
    r"^CREATE\s+EXTENSION\s+IF\s+NOT\s+EXISTS\s+([A-Za-z_][A-Za-z0-9_]*)", re.I
)
_CREATE_FUNC = re.compile(
    r"^CREATE\s+OR\s+REPLACE\s+FUNCTION\s+([A-Za-z_][A-Za-z0-9_]*)\s*\(", re.I
)
_CREATE_TRIGGER = re.compile(
    r"^CREATE\s+OR\s+REPLACE\s+TRIGGER\s+([A-Za-z_][A-Za-z0-9_]*)\s+"
    r".*?\s+ON\s+([A-Za-z_][A-Za-z0-9_]*)\b",
    re.I | re.S,
)
_REVOKE_FN = re.compile(
    r"^REVOKE\s+EXECUTE\s+ON\s+FUNCTION\s+([A-Za-z_][A-Za-z0-9_]*)\s*\(\s*\)\s+FROM\s+PUBLIC",
    re.I,
)
_LOCK_TABLE = re.compile(r"^LOCK\s+TABLE\b", re.I)
_DROP_CONSTRAINT = re.compile(
    r"^ALTER\s+TABLE\s+([A-Za-z_][A-Za-z0-9_]*)\s+"
    r"DROP\s+CONSTRAINT\s+(?:IF\s+EXISTS\s+)?([A-Za-z_][A-Za-z0-9_]*)",
    re.I,
)
_ADD_CONSTRAINT = re.compile(
    r"^ALTER\s+TABLE\s+([A-Za-z_][A-Za-z0-9_]*)\s+"
    r"ADD\s+CONSTRAINT\s+([A-Za-z_][A-Za-z0-9_]*)",
    re.I,
)
_DROP_NOT_NULL = re.compile(
    r"^ALTER\s+TABLE\s+([A-Za-z_][A-Za-z0-9_]*)\s+"
    r"ALTER\s+COLUMN\s+([A-Za-z_][A-Za-z0-9_]*)\s+DROP\s+NOT\s+NULL",
    re.I,
)
_DROP_DEFAULT = re.compile(
    r"^ALTER\s+TABLE\s+([A-Za-z_][A-Za-z0-9_]*)\s+"
    r"ALTER\s+COLUMN\s+([A-Za-z_][A-Za-z0-9_]*)\s+DROP\s+DEFAULT",
    re.I,
)
_ADD_COLUMN = re.compile(
    r"ADD\s+COLUMN\s+(?:IF\s+NOT\s+EXISTS\s+)?([A-Za-z_][A-Za-z0-9_]*)",
    re.I,
)
_ALTER_TABLE = re.compile(r"^ALTER\s+TABLE\s+([A-Za-z_][A-Za-z0-9_]*)\b", re.I)
_FUNC_BODY = re.compile(r"\bAS\s+(\$[A-Za-z0-9_]*\$)(.*?)\1", re.I | re.S)
_WS = re.compile(r"\s+")


def split_sql_statements(sql: str) -> list[str]:
    """Split on semicolons; respect quotes and dollar-quoted bodies."""
    out: list[str] = []
    buf: list[str] = []
    i = 0
    n = len(sql)
    in_single = False
    dollar: str | None = None
    while i < n:
        if dollar is not None:
            end = sql.find(dollar, i)
            if end < 0:
                buf.append(sql[i:])
                break
            buf.append(sql[i:end + len(dollar)])
            i = end + len(dollar)
            dollar = None
            continue
        ch = sql[i]
        if in_single:
            if ch == "'" and i + 1 < n and sql[i + 1] == "'":
                buf.append("''")
                i += 2
                continue
            if ch == "'":
                in_single = False
            buf.append(ch)
            i += 1
            continue
        if ch == "-" and i + 1 < n and sql[i + 1] == "-":
            nl = sql.find("\n", i)
            i = n if nl < 0 else nl + 1
            buf.append("\n")
            continue
        if ch == "'":
            in_single = True
            buf.append(ch)
            i += 1
            continue
        if ch == "$":
            m = _DOLLAR_TAG.match(sql, i)
            if m:
                dollar = m.group(0)
                buf.append(dollar)
                i = m.end()
                continue
        if ch == ";":
            stmt = "".join(buf).strip()
            if stmt:
                out.append(stmt)
            buf = []
            i += 1
            continue
        buf.append(ch)
        i += 1
    tail = "".join(buf).strip()
    if tail:
        out.append(tail)
    return out


def _added_columns(stmt: str) -> list[str]:
    return [m.group(1).lower() for m in _ADD_COLUMN.finditer(stmt)]


_ADD_COL_TYPE = re.compile(
    r"(?:double\s+precision|timestamp(?:tz|\s+with\s+time\s+zone)|"
    r"text\s*\[\s*\]|vector\s*\(\s*\d+\s*\)|[A-Za-z_][A-Za-z0-9_]*)",
    re.I,
)


def _norm_catalog_type(value: str) -> str:
    text = _WS.sub(" ", (value or "").strip().lower())
    text = text.replace("timestamp with time zone", "timestamptz")
    if text == "bool":
        return "boolean"
    return text


def _norm_catalog_default(value: str | None) -> str | None:
    if value is None:
        return None
    text = value.strip()
    text = re.sub(r"::[A-Za-z_][A-Za-z0-9_\[\]\s]*$", "", text).strip()
    if text.lower() in {"true", "false"}:
        return text.lower()
    return text


def _parse_sql_default(text: str) -> str | None:
    raw = text.strip()
    if not raw:
        return None
    if raw[0] in {"'", '"'}:
        quote = raw[0]
        i = 1
        while i < len(raw):
            if raw[i] == quote:
                if i + 1 < len(raw) and raw[i + 1] == quote:
                    i += 2
                    continue
                return raw[: i + 1]
            i += 1
        return None
    return re.split(r"\s", raw, 1)[0].rstrip(",")


SMOKE_COLUMN_SPECS = {
    "provision_smoke": ("boolean", True, "false"),
    "smoke_created_by": ("uuid", False, None),
    "smoke_expires_at": ("timestamptz", False, None),
}


async def _principal_column_catalog(conn, column: str):
    return await conn.fetchrow(
        """
        SELECT replace(format_type(a.atttypid, a.atttypmod),
                       'timestamp with time zone', 'timestamptz') AS data_type,
               a.attnotnull,
               a.atthasdef AND a.attgenerated = '' AS has_default,
               pg_get_expr(ad.adbin, ad.adrelid) AS column_default
        FROM pg_attribute a
        JOIN pg_class c ON c.oid = a.attrelid
        JOIN pg_namespace n ON n.oid = c.relnamespace
        LEFT JOIN pg_attrdef ad ON ad.adrelid = a.attrelid AND ad.adnum = a.attnum
        WHERE n.nspname = 'public' AND c.relname = 'principals' AND a.attname = $1
          AND a.attnum > 0 AND NOT a.attisdropped
        """,
        column,
    )


async def smoke_columns_match(conn) -> bool:
    for column, (col_type, not_null, default) in SMOKE_COLUMN_SPECS.items():
        att = await _principal_column_catalog(conn, column)
        if att is None:
            return False
        if _norm_catalog_type(att["data_type"]) != col_type:
            return False
        if bool(att["attnotnull"]) != not_null:
            return False
        live_default = _norm_catalog_default(att["column_default"]) if att["has_default"] else None
        if live_default != default:
            return False
    return True


def _add_column_specs(stmt: str) -> list[tuple[str, str, str, bool, str | None]] | None:
    """Return (table, column, type, not_null, default) for each ADD COLUMN, or None if unparseable."""
    m = _ALTER_TABLE.match(stmt)
    if not m:
        return None
    table = m.group(1).lower()
    matches = list(_ADD_COLUMN.finditer(stmt))
    if not matches:
        return None
    specs: list[tuple[str, str, str, bool, str | None]] = []
    for index, col_m in enumerate(matches):
        column = col_m.group(1).lower()
        end = matches[index + 1].start() if index + 1 < len(matches) else len(stmt)
        rest = stmt[col_m.end():end].strip().rstrip(",").strip()
        type_m = _ADD_COL_TYPE.match(rest)
        if not type_m:
            return None
        col_type = _norm_catalog_type(type_m.group(0))
        after = rest[type_m.end():]
        not_null = bool(re.search(r"\bNOT\s+NULL\b", after, re.I))
        default = None
        default_m = re.search(r"\bDEFAULT\s+", after, re.I)
        if default_m:
            parsed = _parse_sql_default(after[default_m.end():])
            if parsed is None:
                return None
            default = _norm_catalog_default(parsed)
        specs.append((table, column, col_type, not_null, default))
    return specs


def _is_dml(stmt: str) -> bool:
    head = stmt.lstrip().split(None, 1)[0].upper()
    return head in {"INSERT", "UPDATE", "DELETE", "SELECT"}


_DDL_HEADS = frozenset({
    "CREATE", "ALTER", "DROP", "LOCK", "DO", "REVOKE", "GRANT", "COMMENT",
    "TRUNCATE",
})


def _is_ddl(stmt: str) -> bool:
    text = _strip_sql_line_comments(stmt)
    while True:
        text = text.lstrip()
        if text.startswith("/*"):
            end = text.find("*/", 2)
            if end < 0:
                return False
            text = text[end + 2:]
            continue
        break
    parts = text.split(None, 1)
    return bool(parts) and parts[0].upper() in _DDL_HEADS


def _is_do_block(stmt: str) -> bool:
    return stmt.lstrip()[:2].upper() == "DO"


_IDENT = r"[A-Za-z_][A-Za-z0-9_]*"
# Unquoted names that PostgreSQL can treat as table elements, not columns.
_COL_NAME_RESERVED = frozenset({
    "like", "constraint", "check", "unique", "primary", "foreign",
    "exclude", "references", "default", "generated", "inherits",
    "partition", "table", "as",
})
_MIGRATE_REFUSED = "needs startup or a reviewed manual step"
# CREATE TABLE vs ADD COLUMN: a new table has no rows, so column NOT NULL
# and column PRIMARY KEY/UNIQUE backfill nothing and are allowed. ADD COLUMN
# NOT NULL still requires a literal DEFAULT (existing rows would fail).
_MIGRATE_COL_TYPE = (
    r"(?:text(?:\s*\[\s*\])?|integer|bigint|boolean|uuid|timestamptz|"
    r"jsonb|double\s+precision|real|vector\s*\(\s*\d+\s*\))"
)
_MIGRATE_COL_TYPE_RE = re.compile(
    _MIGRATE_COL_TYPE + r"(?=\s|$)", re.I,
)
# Standard-conforming '…' only: no backslash, no E'…', no $…$ (schema needs none).
_SQL_NONNULL_LITERAL = (
    r"(?:TRUE|FALSE|"
    r"[+-]?\d+(?:\.\d*)?(?:[eE][+-]?\d+)?|"
    r"'(?:[^'\\]|'')*')"
)
_SQL_REFUSED_DEFAULT_LITERAL = re.compile(
    r"(?i)DEFAULT\s+(?:E'|\$)",
)
_CREATE_COL_CONS = re.compile(
    rf"^(?:NOT\s+NULL|PRIMARY\s+KEY|UNIQUE|DEFAULT\s+{_SQL_NONNULL_LITERAL})"
    rf"(?:\s+(?:NOT\s+NULL|PRIMARY\s+KEY|UNIQUE|DEFAULT\s+{_SQL_NONNULL_LITERAL}))*$",
    re.I,
)
_ADD_COL_CONS = re.compile(
    rf"""
    ^(?:
        NOT\s+NULL\s+DEFAULT\s+{_SQL_NONNULL_LITERAL}
      | DEFAULT\s+{_SQL_NONNULL_LITERAL}\s+NOT\s+NULL
      | DEFAULT\s+{_SQL_NONNULL_LITERAL}
    )$
    """,
    re.I | re.X,
)
_CREATE_EXT_APPROVED = re.compile(
    rf"^CREATE\s+EXTENSION\s+IF\s+NOT\s+EXISTS\s+(vector|pg_trgm)$", re.I
)
_ADD_COLUMN_HEAD = re.compile(
    rf"^ALTER\s+TABLE\s+{_IDENT}\s+ADD\s+COLUMN\s+IF\s+NOT\s+EXISTS\s+",
    re.I,
)
_CREATE_TABLE_HEAD = re.compile(
    rf"^CREATE\s+TABLE\s+IF\s+NOT\s+EXISTS\s+{_IDENT}\s*\(", re.I
)
_TABLE_PK = re.compile(rf"^PRIMARY\s+KEY\s*\(", re.I)
_TABLE_UQ = re.compile(rf"^UNIQUE(?:\s+NULLS\s+NOT\s+DISTINCT)?\s*\(", re.I)
_UNQUOTED_IDENT_LIST = re.compile(
    rf"^\(\s*{_IDENT}(?:\s*,\s*{_IDENT})*\s*\)$"
)


def _strip_sql_line_comments(sql: str) -> str:
    """Drop -- comments; keep quotes and dollar-quotes, same as the splitter."""
    out: list[str] = []
    i = 0
    n = len(sql)
    in_single = False
    dollar: str | None = None
    while i < n:
        if dollar is not None:
            end = sql.find(dollar, i)
            if end < 0:
                out.append(sql[i:])
                break
            out.append(sql[i:end + len(dollar)])
            i = end + len(dollar)
            dollar = None
            continue
        ch = sql[i]
        if in_single:
            if ch == "'" and i + 1 < n and sql[i + 1] == "'":
                out.append("''")
                i += 2
                continue
            if ch == "'":
                in_single = False
            out.append(ch)
            i += 1
            continue
        if ch == "-" and i + 1 < n and sql[i + 1] == "-":
            nl = sql.find("\n", i)
            i = n if nl < 0 else nl + 1
            out.append("\n")
            continue
        if ch == "'":
            in_single = True
            out.append(ch)
            i += 1
            continue
        if ch == "$":
            m = _DOLLAR_TAG.match(sql, i)
            if m:
                dollar = m.group(0)
                out.append(dollar)
                i = m.end()
                continue
        out.append(ch)
        i += 1
    return "".join(out)


def _closing_paren(text: str, open_idx: int) -> int:
    depth = 0
    in_single = False
    i = open_idx
    n = len(text)
    while i < n:
        ch = text[i]
        if in_single:
            if ch == "'" and i + 1 < n and text[i + 1] == "'":
                i += 2
                continue
            if ch == "'":
                in_single = False
            i += 1
            continue
        if ch == "'":
            in_single = True
            i += 1
            continue
        if ch == "(":
            depth += 1
        elif ch == ")":
            depth -= 1
            if depth == 0:
                return i
        i += 1
    return -1


def _split_top_level_commas(body: str) -> list[str]:
    items: list[str] = []
    buf: list[str] = []
    depth = 0
    in_single = False
    i = 0
    n = len(body)
    while i < n:
        ch = body[i]
        if in_single:
            if ch == "'" and i + 1 < n and body[i + 1] == "'":
                buf.append("''")
                i += 2
                continue
            if ch == "'":
                in_single = False
            buf.append(ch)
            i += 1
            continue
        if ch == "'":
            in_single = True
            buf.append(ch)
            i += 1
            continue
        if ch == "(":
            depth += 1
            buf.append(ch)
            i += 1
            continue
        if ch == ")":
            depth -= 1
            buf.append(ch)
            i += 1
            continue
        if ch == "," and depth == 0:
            items.append("".join(buf).strip())
            buf = []
            i += 1
            continue
        buf.append(ch)
        i += 1
    items.append("".join(buf).strip())
    return items


def _migrate_coldef_allowed(text: str, *, new_table: bool) -> bool:
    """Name + listed type + form-specific constraints. Shared by both forms.

    CREATE TABLE may use NOT NULL / PRIMARY KEY / UNIQUE without DEFAULT.
    ADD COLUMN allows NOT NULL only with a literal DEFAULT.
    The name must be an unquoted identifier that is not a table-element
    keyword (LIKE, CONSTRAINT, PRIMARY, …); otherwise `(LIKE text)` would
    parse as a column named LIKE.
    """
    work = text.strip()
    m = re.match(rf"^({_IDENT})\s+", work)
    if not m:
        return False
    if m.group(1).lower() in _COL_NAME_RESERVED:
        return False
    rest = work[m.end():]
    tm = _MIGRATE_COL_TYPE_RE.match(rest)
    if not tm:
        return False
    cons = rest[tm.end():].strip()
    if not cons:
        return True
    if _SQL_REFUSED_DEFAULT_LITERAL.search(cons):
        return False
    if new_table:
        return _CREATE_COL_CONS.match(cons) is not None
    return _ADD_COL_CONS.match(cons) is not None


def _unquoted_ident_list(paren: str) -> list[str] | None:
    """Comma list of unquoted identifiers. Quotes, comments, expressions refuse."""
    if _UNQUOTED_IDENT_LIST.fullmatch(paren) is None:
        return None
    return re.findall(_IDENT, paren)


def _add_column_allowed(text: str) -> bool:
    m = _ADD_COLUMN_HEAD.match(text)
    if not m:
        return False
    return _migrate_coldef_allowed(text[m.end():], new_table=False)


def _create_table_allowed(text: str) -> bool:
    m = _CREATE_TABLE_HEAD.match(text)
    if not m:
        return False
    close = _closing_paren(text, m.end() - 1)
    if close < 0 or text[close + 1:].strip():
        return False
    items = _split_top_level_commas(text[m.end():close])
    if not items or any(not item for item in items):
        return False
    columns: list[str] = []
    key_lists: list[list[str]] = []
    for item in items:
        if _TABLE_PK.match(item) or _TABLE_UQ.match(item):
            cols = _unquoted_ident_list(item[item.find("("):])
            if cols is None:
                return False
            key_lists.append(cols)
            continue
        if not _migrate_coldef_allowed(item, new_table=True):
            return False
        name = re.match(_IDENT, item)
        if name is None:
            return False
        columns.append(name.group(0).lower())
    defined = set(columns)
    return all(col.lower() in defined for cols in key_lists for col in cols)


def migrate_stmt_allowed(stmt: str) -> bool:
    """True for approved constants or simple additive grammar. Fail closed.

    CREATE TABLE IF NOT EXISTS: column NOT NULL / PRIMARY KEY / UNIQUE are
    additive (new table, no rows). ADD COLUMN: NOT NULL only with a literal
    DEFAULT. DEFAULT strings are standard-conforming '…' with no backslash;
    E'…' and $…$ literals are refused. Table PRIMARY KEY/UNIQUE lists are
    unquoted columns defined in the same statement.
    """
    text = _strip_sql_line_comments(stmt).strip()
    if not text:
        return False
    if text in MIGRATE_APPROVED:
        return True
    if ";" in text:
        return False
    if _CREATE_EXT_APPROVED.match(text):
        return True
    if _CREATE_TABLE_HEAD.match(text):
        return _create_table_allowed(text)
    return _add_column_allowed(text)


def _migrate_refusal_line(stmt: str) -> str:
    return f"refused {_stmt_preview(stmt)}: {_MIGRATE_REFUSED}"


async def _copy_pending(conn) -> bool:
    """True if the default-key copy still has work. Bounded; fail closed."""
    try:
        async with conn.transaction():
            await conn.execute("SET LOCAL lock_timeout = '2s'")
            exists = await conn.fetchval(
                """
                SELECT EXISTS (
                    SELECT 1 FROM pg_class c
                    JOIN pg_namespace n ON n.oid = c.relnamespace
                    WHERE n.nspname = 'public' AND c.relname = 'principals'
                )
                """
            )
            if not exists:
                return False
            return bool(
                await conn.fetchval(
                    """
                    SELECT EXISTS (
                        SELECT 1 FROM principals p
                        WHERE p.token_hash IS NOT NULL
                          AND NOT EXISTS (
                              SELECT 1 FROM principal_keys k
                              WHERE k.principal_id = p.id AND k.name = 'default'
                          )
                    )
                    """
                )
            )
    except asyncpg.LockNotAvailableError:
        raise


# Live pg_get_triggerdef(oid, true) after a fresh SCHEMA+MIGRATE apply.
# Compared byte for byte; never rewritten.
EXPECTED_TRIGGERDEF = {
    ("remember_seat_claimant", "memories"): (
        "CREATE TRIGGER remember_seat_claimant AFTER INSERT OR UPDATE OF metadata "
        "ON memories FOR EACH ROW WHEN (new.scope = 'seat'::text AND new.project "
        "IS NOT NULL) EXECUTE FUNCTION remember_seat_claimant()"
    ),
    ("notify_inbox_changed_ins_upd", "memories"): (
        "CREATE TRIGGER notify_inbox_changed_ins_upd AFTER INSERT OR UPDATE OF "
        "metadata ON memories FOR EACH ROW WHEN (new.scope = ANY "
        "(ARRAY['inbox'::text, 'wake'::text])) EXECUTE FUNCTION notify_inbox_changed()"
    ),
    ("notify_inbox_changed_del", "memories"): (
        "CREATE TRIGGER notify_inbox_changed_del AFTER DELETE ON memories FOR EACH "
        "ROW WHEN (old.scope = ANY (ARRAY['inbox'::text, 'wake'::text])) "
        "EXECUTE FUNCTION notify_inbox_changed()"
    ),
    ("audit_session_key_deactivation", "principal_keys"): (
        "CREATE TRIGGER audit_session_key_deactivation BEFORE UPDATE OF active ON "
        "principal_keys FOR EACH ROW WHEN (old.kind = 'session'::text AND "
        "old.active AND NOT new.active) EXECUTE FUNCTION "
        "audit_session_key_deactivation()"
    ),
    ("revoke_displaced_session_key", "memories"): (
        "CREATE TRIGGER revoke_displaced_session_key AFTER DELETE OR UPDATE OF "
        "namespace, scope, user_id, project, key, metadata ON memories FOR EACH "
        "ROW WHEN (old.scope = 'seat'::text AND old.user_id = 'global'::text AND "
        "(old.metadata ->> 'session_credential_id'::text) IS NOT NULL) "
        "EXECUTE FUNCTION revoke_displaced_session_key()"
    ),
    ("preserve_sender_binding", "memories"): (
        "CREATE TRIGGER preserve_sender_binding BEFORE UPDATE OF metadata ON "
        "memories FOR EACH ROW WHEN ((old.metadata ->> 'from_child_key_id'::text) "
        "IS NOT NULL) EXECUTE FUNCTION preserve_sender_binding()"
    ),
    ("assign_delivery_xid", "memories"): (
        "CREATE TRIGGER assign_delivery_xid BEFORE INSERT ON memories FOR EACH "
        "ROW WHEN (new.scope = ANY (ARRAY['inbox'::text, 'wake'::text])) "
        "EXECUTE FUNCTION assign_delivery_xid()"
    ),
}

EXPECTED_CONSTRAINTDEF = {
    "memories_namespace_key_scope_user_id_project_key": (
        "UNIQUE NULLS NOT DISTINCT (namespace, key, scope, user_id, project)"
    ),
}


def _function_body(stmt: str) -> str | None:
    m = _FUNC_BODY.search(stmt)
    return None if m is None else m.group(2)


async def _function_is_noop(conn, stmt: str, name: str) -> bool:
    """Skip only when prosrc equals the SCHEMA body and catalog fields match."""
    body = _function_body(stmt)
    if body is None:
        return False
    ret = re.search(r"(?i)\bRETURNS\s+([A-Za-z_][A-Za-z0-9_]*)", stmt)
    lang = re.search(r"(?i)\bLANGUAGE\s+([A-Za-z_][A-Za-z0-9_]*)", stmt)
    if ret is None or lang is None:
        return False
    header = stmt.split("AS", 1)[0]
    if re.search(r"(?i)\bSET\b", header):
        return False
    volatile = "v"
    if re.search(r"\bIMMUTABLE\b", stmt, re.I):
        volatile = "i"
    elif re.search(r"\bSTABLE\b", stmt, re.I):
        volatile = "s"
    secdef = bool(re.search(r"(?i)\bSECURITY\s+DEFINER\b", stmt))
    row = await conn.fetchrow(
        """
        SELECT p.prosrc, p.proargtypes::text AS proargtypes, p.prorettype,
               p.prolang, p.provolatile, p.prosecdef, p.proconfig
        FROM pg_proc p
        JOIN pg_namespace n ON n.oid = p.pronamespace
        WHERE n.nspname = 'public' AND p.proname = $1
          AND pg_get_function_identity_arguments(p.oid) = ''
        """,
        name,
    )
    if row is None:
        return False
    if row["prosrc"] != body:
        return False
    if row["proargtypes"] not in ("", " "):
        return False
    ret_oid = await conn.fetchval(
        "SELECT oid FROM pg_catalog.pg_type WHERE typname = $1",
        ret.group(1).lower(),
    )
    lang_oid = await conn.fetchval(
        "SELECT oid FROM pg_catalog.pg_language WHERE lanname = $1",
        lang.group(1).lower(),
    )
    if ret_oid is None or row["prorettype"] != ret_oid:
        return False
    if lang_oid is None or row["prolang"] != lang_oid:
        return False
    vol = row["provolatile"]
    if isinstance(vol, (bytes, bytearray)):
        vol = vol.decode()
    if vol != volatile:
        return False
    if bool(row["prosecdef"]) != secdef:
        return False
    if row["proconfig"] is not None:
        return False
    return True


async def pin_catalog_render(conn) -> None:
    """Deparser settings the EXPECTED_* constants were captured under."""
    await conn.execute("SET LOCAL quote_all_identifiers = off")
    await conn.execute("SET LOCAL search_path = pg_catalog, public")
    await conn.execute("SET LOCAL standard_conforming_strings = on")
    await conn.execute("SET LOCAL DateStyle = 'ISO, MDY'")
    await conn.execute("SET LOCAL IntervalStyle = postgres")


async def startup_statement_is_noop(conn, stmt: str) -> bool:
    """Skip only when running stmt would leave the catalog byte-identical.

    Out of scope: a dropped base column under CREATE TABLE IF NOT EXISTS,
    index definition drift when the index name already exists, and any
    other damage the statement itself would not repair.
    """
    if _is_dml(stmt):
        return False
    transaction = conn.transaction()
    await transaction.start()
    try:
        await pin_catalog_render(conn)
        return await _startup_statement_is_noop_pinned(conn, stmt)
    finally:
        await transaction.rollback()


async def _startup_statement_is_noop_pinned(conn, stmt: str) -> bool:
    if _is_dml(stmt):
        return False
    if _is_do_block(stmt):
        if "memories_namespace_key_scope_user_id_project_key" in stmt:
            live = await conn.fetchval(
                """
                SELECT pg_get_constraintdef(con.oid)
                FROM pg_constraint con
                JOIN pg_class c ON c.oid = con.conrelid
                JOIN pg_namespace n ON n.oid = c.relnamespace
                WHERE n.nspname = 'public' AND c.relname = 'memories'
                  AND con.conname = 'memories_namespace_key_scope_user_id_project_key'
                """
            )
            if live is None:
                return False
            expected = EXPECTED_CONSTRAINTDEF.get(
                "memories_namespace_key_scope_user_id_project_key"
            )
            return expected is not None and live == expected
        if "updated_at = created_at" in stmt:
            return bool(
                await conn.fetchval(
                    """
                    SELECT EXISTS (
                        SELECT 1 FROM pg_attribute a
                        JOIN pg_class c ON c.oid = a.attrelid
                        JOIN pg_namespace n ON n.oid = c.relnamespace
                        WHERE n.nspname = 'public' AND c.relname = 'principals'
                          AND a.attname = 'updated_at' AND a.attnum > 0
                          AND NOT a.attisdropped
                    )
                    """
                )
            )
        if "memories_namespace_key_scope_user_id_key" in stmt:
            n = await conn.fetchval(
                """
                SELECT count(*) FROM pg_constraint con
                JOIN pg_class c ON c.oid = con.conrelid
                JOIN pg_namespace n ON n.oid = c.relnamespace
                WHERE n.nspname = 'public' AND c.relname = 'memories' AND con.contype = 'u'
                """
            )
            return int(n or 0) > 0
        if "name = 'default'" in stmt:
            return not await _copy_pending(conn)
        return False
    m = _CREATE_EXT.match(stmt)
    if m:
        return bool(
            await conn.fetchval(
                "SELECT EXISTS (SELECT 1 FROM pg_extension WHERE extname = $1)",
                m.group(1).lower(),
            )
        )
    m = _CREATE_TABLE.match(stmt)
    if m:
        return bool(
            await conn.fetchval(
                """
                SELECT EXISTS (
                    SELECT 1 FROM pg_class c
                    JOIN pg_namespace n ON n.oid = c.relnamespace
                    WHERE n.nspname = 'public' AND c.relkind IN ('r', 'p')
                      AND c.relname = $1
                )
                """,
                m.group(1).lower(),
            )
        )
    m = _CREATE_INDEX.match(stmt)
    if m:
        valid = await conn.fetchval(
            """
            SELECT i.indisvalid
            FROM pg_class c
            JOIN pg_namespace n ON n.oid = c.relnamespace
            JOIN pg_index i ON i.indexrelid = c.oid
            WHERE n.nspname = 'public' AND c.relkind = 'i' AND c.relname = $1
            """,
            m.group(1).lower(),
        )
        return bool(valid)
    m = _CREATE_FUNC.match(stmt)
    if m:
        return await _function_is_noop(conn, stmt, m.group(1))
    m = _CREATE_TRIGGER.match(stmt)
    if m:
        name, table = m.group(1), m.group(2).lower()
        row = await conn.fetchrow(
            """
            SELECT pg_get_triggerdef(t.oid, true) AS def, t.tgenabled
            FROM pg_trigger t
            JOIN pg_class c ON c.oid = t.tgrelid
            JOIN pg_namespace n ON n.oid = c.relnamespace
            WHERE n.nspname = 'public' AND NOT t.tgisinternal
              AND t.tgname = $1 AND c.relname = $2
            """,
            name,
            table,
        )
        if row is None:
            return False
        enabled = row["tgenabled"]
        if isinstance(enabled, (bytes, bytearray)):
            enabled = enabled.decode()
        if enabled != "O":
            return False
        expected = EXPECTED_TRIGGERDEF.get((name, table))
        if expected is None:
            return False
        return row["def"] == expected
    m = _REVOKE_FN.match(stmt)
    if m:
        name = m.group(1)
        oid = await conn.fetchval(
            """
            SELECT p.oid FROM pg_proc p
            JOIN pg_namespace n ON n.oid = p.pronamespace
            WHERE n.nspname = 'public' AND p.proname = $1
              AND pg_get_function_identity_arguments(p.oid) = ''
            """,
            name,
        )
        if oid is None:
            return False
        return not bool(
            await conn.fetchval(
                "SELECT has_function_privilege('public', $1::oid, 'EXECUTE')",
                oid,
            )
        )
    if _LOCK_TABLE.match(stmt):
        return not await _copy_pending(conn)
    m = _DROP_CONSTRAINT.match(stmt)
    if m:
        table, name = m.group(1).lower(), m.group(2)
        return not bool(
            await conn.fetchval(
                """
                SELECT EXISTS (
                    SELECT 1 FROM pg_constraint con
                    JOIN pg_class c ON c.oid = con.conrelid
                    JOIN pg_namespace n ON n.oid = c.relnamespace
                    WHERE n.nspname = 'public' AND c.relname = $1 AND con.conname = $2
                )
                """,
                table,
                name,
            )
        )
    m = _ADD_CONSTRAINT.match(stmt)
    if m:
        table, name = m.group(1).lower(), m.group(2)
        live = await conn.fetchval(
            """
            SELECT pg_get_constraintdef(con.oid)
            FROM pg_constraint con
            JOIN pg_class c ON c.oid = con.conrelid
            JOIN pg_namespace n ON n.oid = c.relnamespace
            WHERE n.nspname = 'public' AND c.relname = $1 AND con.conname = $2
            """,
            table,
            name,
        )
        if live is None:
            return False
        expected = EXPECTED_CONSTRAINTDEF.get(name)
        return expected is not None and live == expected
    m = _DROP_NOT_NULL.match(stmt)
    if m:
        table, col = m.group(1).lower(), m.group(2)
        att = await conn.fetchrow(
            """
            SELECT NOT a.attnotnull AS nullable
            FROM pg_attribute a
            JOIN pg_class c ON c.oid = a.attrelid
            JOIN pg_namespace n ON n.oid = c.relnamespace
            WHERE n.nspname = 'public' AND c.relname = $1 AND a.attname = $2
              AND a.attnum > 0 AND NOT a.attisdropped
            """,
            table,
            col,
        )
        return bool(att and att["nullable"])
    m = _DROP_DEFAULT.match(stmt)
    if m:
        table, col = m.group(1).lower(), m.group(2)
        att = await conn.fetchrow(
            """
            SELECT a.atthasdef AND a.attgenerated = '' AS has_default
            FROM pg_attribute a
            JOIN pg_class c ON c.oid = a.attrelid
            JOIN pg_namespace n ON n.oid = c.relnamespace
            WHERE n.nspname = 'public' AND c.relname = $1 AND a.attname = $2
              AND a.attnum > 0 AND NOT a.attisdropped
            """,
            table,
            col,
        )
        if att is None:
            return True
        return not bool(att["has_default"])
    m = _ALTER_TABLE.match(stmt)
    if m and _added_columns(stmt):
        table = m.group(1).lower()
        cols = _added_columns(stmt)
        smoke_cols = {"provision_smoke", "smoke_created_by", "smoke_expires_at"}
        specs = _add_column_specs(stmt)
        if any(col in smoke_cols for col in cols) and specs is None:
            return False
        spec_by_col = {spec[1]: spec for spec in (specs or [])}
        for col in cols:
            if col not in smoke_cols:
                exists = await conn.fetchval(
                    """
                    SELECT EXISTS (
                        SELECT 1 FROM pg_attribute a
                        JOIN pg_class c ON c.oid = a.attrelid
                        JOIN pg_namespace n ON n.oid = c.relnamespace
                        WHERE n.nspname = 'public' AND c.relname = $1 AND a.attname = $2
                          AND a.attnum > 0 AND NOT a.attisdropped
                    )
                    """,
                    table,
                    col,
                )
                if not exists:
                    return False
                continue
            att = await _principal_column_catalog(conn, col) if table == "principals" else await conn.fetchrow(
                """
                SELECT replace(format_type(a.atttypid, a.atttypmod),
                               'timestamp with time zone', 'timestamptz') AS data_type,
                       a.attnotnull,
                       a.atthasdef AND a.attgenerated = '' AS has_default,
                       pg_get_expr(ad.adbin, ad.adrelid) AS column_default
                FROM pg_attribute a
                JOIN pg_class c ON c.oid = a.attrelid
                JOIN pg_namespace n ON n.oid = c.relnamespace
                LEFT JOIN pg_attrdef ad ON ad.adrelid = a.attrelid AND ad.adnum = a.attnum
                WHERE n.nspname = 'public' AND c.relname = $1 AND a.attname = $2
                  AND a.attnum > 0 AND NOT a.attisdropped
                """,
                table,
                col,
            )
            if att is None:
                return False
            spec = spec_by_col.get(col)
            if spec is None:
                return False
            _table, _col, col_type, not_null, default = spec
            if _norm_catalog_type(att["data_type"]) != col_type:
                return False
            if bool(att["attnotnull"]) != not_null:
                return False
            live_default = _norm_catalog_default(att["column_default"]) if att["has_default"] else None
            if live_default != default:
                return False
        return True
    return False


def _stmt_preview(stmt: str, limit: int = 160) -> str:
    text = _WS.sub(" ", stmt.strip())
    return text if len(text) <= limit else text[: limit - 3] + "..."


def _is_concurrent_index(stmt: str) -> bool:
    text = _strip_sql_line_comments(stmt).strip()
    return bool(_CREATE_INDEX_CONCURRENT.match(text))


async def _drop_invalid_index_if_needed(conn, stmt: str) -> None:
    """DROP INDEX CONCURRENTLY when the namesake exists with indisvalid=false."""
    text = _strip_sql_line_comments(stmt).strip()
    m = _CREATE_INDEX.match(text)
    if m is None:
        return
    name = m.group(1).lower()
    valid = await conn.fetchval(
        """
        SELECT i.indisvalid
        FROM pg_class c
        JOIN pg_namespace n ON n.oid = c.relnamespace
        JOIN pg_index i ON i.indexrelid = c.oid
        WHERE n.nspname = 'public' AND c.relkind = 'i' AND c.relname = $1
        """,
        name,
    )
    if valid is False:
        await conn.execute(f"DROP INDEX CONCURRENTLY IF EXISTS public.{name}")


async def _execute_bounded_ddl(conn, stmt: str) -> None:
    if _is_concurrent_index(stmt):
        if conn.is_in_transaction():
            raise StartupDdlTimeout(
                "CREATE INDEX CONCURRENTLY cannot run in a transaction: "
                f"{_stmt_preview(stmt)}"
            )
        prev_lock = await conn.fetchval("SHOW lock_timeout")
        prev_stmt = await conn.fetchval("SHOW statement_timeout")
        try:
            await conn.execute(f"SET lock_timeout = '{STARTUP_DDL_LOCK_TIMEOUT}'")
            await conn.execute(
                f"SET statement_timeout = '{STARTUP_DDL_LOCK_TIMEOUT}'"
            )
            await _drop_invalid_index_if_needed(conn, stmt)
            await conn.execute(stmt)
            return
        except asyncpg.LockNotAvailableError as exc:
            raise StartupDdlTimeout(
                f"startup DDL timed out after {STARTUP_DDL_LOCK_TIMEOUT} waiting for a lock: "
                f"{_stmt_preview(stmt)}"
            ) from exc
        except asyncpg.QueryCanceledError as exc:
            raise StartupDdlTimeout(
                f"startup DDL timed out after {STARTUP_DDL_LOCK_TIMEOUT} waiting for a lock: "
                f"{_stmt_preview(stmt)}"
            ) from exc
        finally:
            with suppress(Exception):
                await conn.execute(f"SET lock_timeout = {prev_lock!r}")
            with suppress(Exception):
                await conn.execute(f"SET statement_timeout = {prev_stmt!r}")
    try:
        async with conn.transaction():
            await conn.execute(f"SET LOCAL lock_timeout = '{STARTUP_DDL_LOCK_TIMEOUT}'")
            await conn.execute(stmt)
    except asyncpg.LockNotAvailableError as exc:
        raise StartupDdlTimeout(
            f"startup DDL timed out after {STARTUP_DDL_LOCK_TIMEOUT} waiting for a lock: "
            f"{_stmt_preview(stmt)}"
        ) from exc


async def _apply_startup_statement(conn, stmt: str) -> None:
    """Apply one inventory statement. Skip exact catalog no-ops; bound the rest."""
    try:
        if await startup_statement_is_noop(conn, stmt):
            return
    except asyncpg.LockNotAvailableError:
        if _is_dml(stmt):
            logger.warning(
                "startup backfill deferred (lock timeout): %s", _stmt_preview(stmt)
            )
            return
        # Cannot prove a no-op; run the statement under lock_timeout.
    if _is_dml(stmt):
        try:
            async with conn.transaction():
                await conn.execute(
                    f"SET LOCAL lock_timeout = '{STARTUP_DDL_LOCK_TIMEOUT}'"
                )
                await conn.execute(stmt)
        except asyncpg.LockNotAvailableError:
            logger.warning(
                "startup backfill deferred (lock timeout): %s", _stmt_preview(stmt)
            )
        return
    await _execute_bounded_ddl(conn, stmt)


async def execute_startup_sql(conn, sql: str) -> None:
    """Apply schema/migrate SQL. Skip exact catalog no-ops; bound the rest."""
    for stmt in split_sql_statements(sql):
        await _apply_startup_statement(conn, stmt)


async def apply_classified_startup_sql(conn) -> None:
    """Apply every classified inventory statement. Same list as --preflight.

    CREATE INDEX CONCURRENTLY cannot run inside the startup transaction;
    those statements are applied by apply_classified_concurrent_indexes.
    """
    for stmt in iter_startup_statements():
        if _is_concurrent_index(stmt):
            continue
        await _apply_startup_statement(conn, stmt)


async def apply_classified_concurrent_indexes(conn) -> None:
    """Apply classified concurrent indexes outside a transaction."""
    for stmt in iter_startup_statements():
        if _is_concurrent_index(stmt):
            await _apply_startup_statement(conn, stmt)


STARTUP_BACKFILL_COUNT_SQL = (
    """
    SELECT count(*) FROM memories
    WHERE scope = 'seat' AND project IS NOT NULL
      AND metadata->>'inherited_mail_blocked' = 'true'
    """,
    """
    SELECT count(*) FROM memories
    WHERE owner IS NULL AND metadata->>'principal' IS NOT NULL
    """,
    """
    SELECT count(*) FROM memories
    WHERE scope = 'inbox' AND user_id != LOWER(user_id)
    """,
    """
    SELECT count(*) FROM memories
    WHERE namespace = 'claude-code'
      AND scope IN ('shared', 'machine', 'project')
      AND (owner IS NULL OR owner = 'claude-code')
    """,
    """
    SELECT count(*) FROM memories
    WHERE scope = 'project' AND project IS NULL
    """,
    """
    SELECT count(*) FROM principals WHERE updated_at IS NULL
    """,
)


# Startup paths that run outside --preflight. Each reason must start with
# "not classified:". Tests and init_pool share this list with the SQL
# batches via startup_inventory(); do not add a parallel copy.
STARTUP_NOT_CLASSIFIED: tuple[tuple[str, str], ...] = (
    (
        "reconcile_role_mail_heads",
        "not classified: occupancy-head UPDATE after schema apply, not catalog DDL",
    ),
    (
        "STARTUP_BACKFILL_COUNT_SQL",
        "not classified: diagnostic SELECT counts, never applied as startup SQL",
    ),
    (
        "seat_homes.prepare_mode",
        "not classified: seat-home preparation after init_pool, not catalog DDL",
    ),
    (
        "_bootstrap_admin",
        "not classified: conditional admin principal insert, not schema",
    ),
)


def startup_inventory() -> list[tuple[str, str, str | None]]:
    """Every startup path, in one list. kind is classified or not classified.

    Classified items are the SQL statements init_pool applies and --preflight
    walks. Not-classified items are named paths with a mandatory reason.
    """
    rows: list[tuple[str, str, str | None]] = [
        ("classified", stmt, None)
        for stmt in (
            split_sql_statements(SCHEMA_SQL)
            + split_sql_statements(_render_migrate_sql())
            + [IDX_MEMORIES_NS_SCOPE_UID_DELIVERY_XID]
        )
    ]
    for name, reason in STARTUP_NOT_CLASSIFIED:
        if not reason.startswith("not classified:"):
            raise RuntimeError(f"STARTUP_NOT_CLASSIFIED {name!r} reason must start with 'not classified:'")
        rows.append(("not classified", name, reason))
    return rows


def iter_startup_statements() -> list[str]:
    """Statements --preflight classifies. Same list init_pool applies."""
    return [item for kind, item, _ in startup_inventory() if kind == "classified"]


async def classify_startup_statement(conn, stmt: str) -> str:
    """Status for one startup statement. Preflight walks this per statement."""
    if _is_dml(stmt):
        return "dml"
    try:
        noop = await startup_statement_is_noop(conn, stmt)
    except asyncpg.LockNotAvailableError:
        return "needed"
    return "current" if noop else "needed"


async def classify_startup_statements(conn) -> list[tuple[str, str]]:
    """Classify each startup statement. DDL: current or needed. DML is dml.

    Single classifier for --preflight and --migrate. Returns (statement, status).
    UPDATE and INSERT are `dml`, not `needed`: --migrate skips them and does
    not exit 3; startup still applies those backfills.
    """
    return [
        (stmt, await classify_startup_statement(conn, stmt))
        for stmt in iter_startup_statements()
    ]


async def preflight_startup_ddl(conn) -> list[tuple[str, str]]:
    """Classify each startup statement. DDL: current or needed. DML is dml."""
    return [
        (_stmt_preview(stmt), status)
        for stmt, status in await classify_startup_statements(conn)
    ]


async def fetch_blocking_xacts(conn, age_s: int):
    return await conn.fetch(_LONG_XACT_SQL, age_s)


async def wait_blocking_xacts(
    conn, *, age_s: int = RESTART_XACT_AGE_S, wait_s: float = RESTART_XACT_WAIT_S,
    deadline: float | None = None,
) -> list:
    if deadline is None:
        deadline = time.monotonic() + wait_s
    rows: list = []
    while True:
        rem = deadline - time.monotonic()
        if rem <= 0:
            if rows:
                return list(rows)
            raise StartupWaitXactTimeout()
        await conn.execute(
            f"SET statement_timeout = '{max(1, int(rem * 1000))}ms'"
        )
        rem = deadline - time.monotonic()
        if rem <= 0:
            if rows:
                return list(rows)
            raise StartupWaitXactTimeout()
        fetched = await conn.fetch(_LONG_XACT_SQL, age_s, timeout=rem)
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            kept = list(fetched) if fetched else list(rows)
            if kept:
                return kept
            raise StartupWaitXactTimeout()
        if not fetched:
            return []
        rows = list(fetched)
        await asyncio.sleep(min(1.0, remaining))


async def _cli_connect(*, timeout: float | None = None, statement_timeout_s: float = 2):
    conn = await asyncpg.connect(
        dsn=settings.dsn,
        timeout=RESTART_CONNECT_TIMEOUT_S if timeout is None else timeout,
        command_timeout=statement_timeout_s,
    )
    await conn.execute("SET default_transaction_read_only = on")
    await conn.execute("SET lock_timeout = '2s'")
    ms = max(1, int(float(statement_timeout_s) * 1000))
    await conn.execute(f"SET statement_timeout = '{ms}ms'")
    return conn


def _lock_timeout_seconds() -> float:
    text = STARTUP_DDL_LOCK_TIMEOUT.strip().lower()
    if text.endswith("ms"):
        return float(text[:-2]) / 1000.0
    if text.endswith("s"):
        return float(text[:-1])
    return float(text)


async def _cli_connect_apply():
    """Writable apply connection. command_timeout sits above lock/statement timeout."""
    lock_s = _lock_timeout_seconds()
    conn = await asyncpg.connect(
        dsn=settings.dsn,
        timeout=RESTART_CONNECT_TIMEOUT_S,
        command_timeout=max(15.0, lock_s + 5.0),
    )
    await conn.execute("SET search_path = public")
    await conn.execute("SET standard_conforming_strings = on")
    await conn.execute(f"SET lock_timeout = '{STARTUP_DDL_LOCK_TIMEOUT}'")
    await conn.execute(f"SET statement_timeout = '{STARTUP_DDL_LOCK_TIMEOUT}'")
    return conn


async def migrate_main(*, dry_run: bool = False) -> int:
    conn = await _cli_connect()
    try:
        classified = await classify_startup_statements(conn)
    finally:
        await conn.close()
    needed = [stmt for stmt, status in classified if status == "needed"]
    refused = False
    for stmt in needed:
        if migrate_stmt_allowed(stmt):
            print(f"apply {_stmt_preview(stmt)}")
        else:
            refused = True
            print(_migrate_refusal_line(stmt))
    if refused:
        print("migrate: refused; applied nothing")
        return 3
    if dry_run:
        print("migrate: dry-run (nothing applied)")
        if needed:
            print(f"migrate: {len(needed)} needed statement(s) remain")
            return 1
        print("migrate: all startup DDL current")
        return 0
    if not needed:
        print("migrate: all startup DDL current")
        return 0
    allowed = [stmt for stmt in needed if migrate_stmt_allowed(stmt)]
    transactional = [stmt for stmt in allowed if not _is_concurrent_index(stmt)]
    concurrent = [stmt for stmt in allowed if _is_concurrent_index(stmt)]
    conn = await _cli_connect_apply()
    failed = None
    tx = None
    try:
        if transactional:
            tx = conn.transaction()
            await tx.start()
            try:
                await conn.execute("SET LOCAL standard_conforming_strings = on")
                await conn.execute("SET LOCAL search_path = public")
                await conn.execute(
                    f"SET LOCAL lock_timeout = '{STARTUP_DDL_LOCK_TIMEOUT}'"
                )
                await conn.execute(
                    f"SET LOCAL statement_timeout = '{STARTUP_DDL_LOCK_TIMEOUT}'"
                )
                for stmt in transactional:
                    failed = stmt
                    await conn.execute(stmt)
                failed = None
                classified = await classify_startup_statements(conn)
                still = [
                    stmt for stmt, status in classified
                    if status == "needed" and not _is_concurrent_index(stmt)
                ]
                if still:
                    print(
                        "migrate: still needed after apply: "
                        f"{_stmt_preview(still[0])}"
                    )
                    await tx.rollback()
                    return 1
            except Exception as exc:
                with suppress(Exception):
                    if tx is not None:
                        await tx.rollback()
                preview = _stmt_preview(failed or transactional[0])
                timed_out = isinstance(
                    exc,
                    (asyncpg.LockNotAvailableError, asyncpg.QueryCanceledError, TimeoutError),
                )
                if timed_out:
                    print(
                        f"migrate: startup DDL timed out after {STARTUP_DDL_LOCK_TIMEOUT} "
                        f"waiting for a lock: {preview}"
                    )
                else:
                    print(f"migrate: {preview}: {exc}")
                return 1
            try:
                await tx.commit()
            except Exception:
                print(
                    "migrate: outcome unknown: re-run --preflight before retrying"
                )
                return 1
            tx = None
        if concurrent:
            await conn.execute("SET search_path = public")
            await conn.execute("SET standard_conforming_strings = on")
        for stmt in concurrent:
            failed = stmt
            await _drop_invalid_index_if_needed(conn, stmt)
            await conn.execute(stmt)
        failed = None
        classified = await classify_startup_statements(conn)
        still = [stmt for stmt, status in classified if status == "needed"]
        if still:
            print(
                "migrate: still needed after apply: "
                f"{_stmt_preview(still[0])}"
            )
            return 1
        print("migrate: all startup DDL current")
        return 0
    except Exception as exc:
        preview = _stmt_preview(failed or (concurrent[0] if concurrent else allowed[0]))
        timed_out = isinstance(
            exc,
            (asyncpg.LockNotAvailableError, asyncpg.QueryCanceledError, TimeoutError),
        )
        if timed_out:
            print(
                f"migrate: startup DDL timed out after {STARTUP_DDL_LOCK_TIMEOUT} "
                f"waiting for a lock: {preview}"
            )
        else:
            print(f"migrate: {preview}: {exc}")
        return 1
    finally:
        await conn.close()


async def preflight_main() -> int:
    conn = await _cli_connect()
    try:
        rows = await preflight_startup_ddl(conn)
    finally:
        await conn.close()
    needed = 0
    for preview, status in rows:
        print(f"{status:8} {preview}")
        needed += status == "needed"
    if needed:
        print(f"preflight: {needed} needed statement(s); refusing a restart that would stop the running process")
        return 1
    print("preflight: all startup DDL current")
    return 0


async def _wait_xact_run(*, age_s: int, budget: float, wait_s: float | None = None):
    outer = time.monotonic() + budget
    rem = outer - time.monotonic()
    if rem <= 0:
        raise StartupWaitXactTimeout()
    conn = await asyncpg.connect(
        dsn=settings.dsn, timeout=rem, command_timeout=rem,
    )
    try:
        await conn.execute("SET default_transaction_read_only = on")
        await conn.execute("SET lock_timeout = '2s'")
        probe = wait_s if wait_s is not None else budget
        deadline = min(outer, time.monotonic() + probe)
        return await wait_blocking_xacts(conn, age_s=age_s, deadline=deadline)
    finally:
        slack = float(os.environ.get("ENGRAM_WAIT_XACT_SLACK_S", str(WAIT_XACT_SLACK_S)))
        try:
            await asyncio.wait_for(conn.close(), timeout=max(slack, 0.001))
        except (asyncio.TimeoutError, Exception):
            try:
                conn.terminate()
            except Exception:
                pass


async def wait_xact_main() -> int:
    age_s = int(os.environ.get("ENGRAM_RESTART_XACT_AGE_S", str(RESTART_XACT_AGE_S)))
    wait_s = float(os.environ.get("ENGRAM_RESTART_XACT_WAIT_S", str(RESTART_XACT_WAIT_S)))
    connect_s = float(os.environ.get(
        "ENGRAM_RESTART_CONNECT_TIMEOUT_S", str(RESTART_CONNECT_TIMEOUT_S),
    ))
    budget = connect_s + wait_s
    try:
        rows = await asyncio.wait_for(
            _wait_xact_run(age_s=age_s, budget=budget, wait_s=wait_s),
            timeout=budget,
        )
    except (asyncio.TimeoutError, StartupWaitXactTimeout):
        print("wait-xact: refusing to stop; deadline exceeded")
        return 1
    if not rows:
        print("wait-xact: no long transactions holding locks on memories or request_log")
        return 0
    print("wait-xact: refusing to stop; long transactions still hold locks:")
    for row in rows:
        print(
            f"  pid={row['pid']} age_s={row['age_s']} "
            f"application_name={row['application_name']}"
        )
    return 1


def run_cli(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="python -m server.db",
        usage=(
            "%(prog)s --preflight\n"
            "       %(prog)s --wait-xact\n"
            "       %(prog)s --migrate --dry-run\n"
            "       %(prog)s --migrate"
        ),
    )
    group = parser.add_mutually_exclusive_group(required=True)
    group.add_argument(
        "--preflight", action="store_true",
        help="classify startup DDL as current or needed; exit 0 only if none needed",
    )
    group.add_argument(
        "--wait-xact", action="store_true",
        help="wait, then refuse if old transactions hold locks on memories or request_log",
    )
    group.add_argument(
        "--migrate", action="store_true",
        help="atomically apply allowlisted needed DDL; refuse anything else",
    )
    parser.add_argument(
        "--dry-run", action="store_true",
        help="with --migrate, print the apply plan and apply nothing",
    )
    args = parser.parse_args(argv)
    if args.dry_run and not args.migrate:
        parser.error("--dry-run requires --migrate")
    if args.preflight:
        return asyncio.run(preflight_main())
    if args.migrate:
        return asyncio.run(migrate_main(dry_run=args.dry_run))
    return asyncio.run(wait_xact_main())


async def ensure_extensions(conn) -> None:
    ext = [stmt for stmt in iter_startup_statements() if _CREATE_EXT.match(stmt)]
    if ext:
        await execute_startup_sql(conn, ";\n".join(ext))


async def bootstrap_extensions(dsn: str | None = None) -> None:
    """Plain connection: CREATE EXTENSION before any codec registration."""
    conn = await asyncpg.connect(dsn=dsn or settings.dsn)
    try:
        await ensure_extensions(conn)
    finally:
        await conn.close()


async def fetch_memories_index_catalog(conn, names: Sequence[str]) -> list:
    """Pinned catalog read in a transaction that always rolls back."""
    transaction = conn.transaction()
    await transaction.start()
    try:
        await conn.execute("SET LOCAL quote_all_identifiers = off")
        await conn.execute("SET LOCAL search_path = pg_catalog, public")
        return await conn.fetch(_INDEX_CATALOG_SQL, list(names))
    finally:
        await transaction.rollback()


def _status_from_catalog(
    names: Sequence[str], rows, expected: dict[str, dict] | None,
) -> dict[str, str]:
    status = dict.fromkeys(tuple(names), "missing")
    for row in rows:
        if not row["indisvalid"]:
            status[row["relname"]] = "invalid"
            continue
        spec = (expected or {}).get(row["relname"])
        if spec is None:
            status[row["relname"]] = "valid"
            continue
        status[row["relname"]] = (
            "valid" if live_index_shape(row) == spec_index_shape(spec) else "mismatch"
        )
    return status


async def index_status(
    names: Sequence[str], *, expected: dict[str, dict] | None = None, conn=None,
) -> dict[str, str]:
    """Structural catalog check. Optional `expected` per name; omit for presence/validity.

    Uses `conn` when the operator already holds one. Otherwise acquires from
    the existing pool — never a new physical connection, never the caller's.
    """
    names = tuple(names)
    if not names:
        return {}

    async def _run(owned):
        rows = await fetch_memories_index_catalog(owned, names)
        return _status_from_catalog(names, rows, expected)

    if conn is not None:
        return await _run(conn)
    pool = await get_pool()
    async with pool.acquire() as owned:
        return await _run(owned)


async def role_mail_index_status(conn=None) -> dict[str, str]:
    return await index_status(ROLE_MAIL_INDEXES, conn=conn)


async def memories_index_status(conn=None) -> dict[str, str]:
    return await index_status(MEMORIES_INDEXES, expected=_spec_by_name(), conn=conn)


async def all_index_status(conn=None) -> tuple[dict[str, str], dict[str, str]]:
    combined = await index_status(
        (*ROLE_MAIL_INDEXES, *MEMORIES_INDEXES),
        expected=_spec_by_name(),
        conn=conn,
    )
    return (
        {name: combined[name] for name in ROLE_MAIL_INDEXES},
        {name: combined[name] for name in MEMORIES_INDEXES},
    )


class MemoriesIndexError(RuntimeError):
    pass


async def _acquire_memories_index_lock(
    conn, *, wait_s: float = MEMORIES_INDEX_LOCK_WAIT_S, poll_s: float = MEMORIES_INDEX_LOCK_POLL_S,
) -> None:
    if conn.is_in_transaction():
        raise MemoriesIndexError("memories index lock requires autocommit")
    deadline = time.monotonic() + wait_s
    while True:
        if await conn.fetchval("SELECT pg_try_advisory_lock($1, $2)", *MEMORIES_INDEX_LOCK):
            return
        if time.monotonic() >= deadline:
            raise MemoriesIndexError(
                f"could not acquire memories index lock after {wait_s:.0f}s; another operator is running"
            )
        await asyncio.sleep(poll_s)


async def apply_memories_indexes(conn) -> None:
    """CREATE INDEX CONCURRENTLY from the packaged spec. Drop invalid/mismatch, retry once."""
    if conn.is_in_transaction():
        raise MemoriesIndexError("CREATE INDEX CONCURRENTLY cannot run in a transaction")
    await _acquire_memories_index_lock(conn)
    try:
        for name, ddl in memories_index_ddl():
            last_error = None
            for _attempt in range(2):
                state = (await memories_index_status(conn))[name]
                if state == "valid":
                    break
                if state in ("invalid", "mismatch"):
                    await conn.execute(f"DROP INDEX CONCURRENTLY IF EXISTS {name}")
                try:
                    await conn.execute(ddl)
                except Exception as exc:
                    last_error = exc
                    continue
                state = (await memories_index_status(conn))[name]
                if state == "valid":
                    break
                last_error = MemoriesIndexError(f"{name} is {state}")
            else:
                raise MemoriesIndexError(
                    f"memories index {name} is not valid after retry"
                ) from last_error
    finally:
        await conn.fetchval("SELECT pg_advisory_unlock($1, $2)", *MEMORIES_INDEX_LOCK)


async def verify_memories_indexes(conn) -> dict[str, str]:
    """Startup: verify only. Never CREATE or DROP memories indexes."""
    status = await memories_index_status(conn)
    for name, state in status.items():
        if state != "valid":
            logger.warning(
                "Memories index %s is %s; queries may sequential-scan", name, state,
            )
    return status


# The caller supplies a seat_claimants row as h. Require the stored grant
# and the exact current seat together, including after a rollback.
CURRENT_ROLE_MAIL_HEAD = """
    EXISTS (
        SELECT 1 FROM role_mail_occupancies occupancy
        JOIN memories seat ON seat.namespace = occupancy.namespace
             AND seat.project = occupancy.project AND seat.key = 'seat/' || occupancy.seat
             AND seat.scope = 'seat' AND seat.user_id = 'global'
        WHERE occupancy.id = h.role_occupancy_id
          AND (occupancy.namespace, occupancy.project, occupancy.seat) = (h.namespace, h.project, h.seat)
          AND (seat.metadata->>'session_nonce', seat.metadata->>'session_key',
               seat.metadata->>'session_credential_id')
              = (occupancy.nonce, occupancy.session_key, occupancy.child_id::text)
    )
"""


async def clear_stale_role_mail_heads(conn, namespace=None, seats=None) -> int:
    result = await conn.execute(
        f"""
        UPDATE seat_claimants h SET role_occupancy_id = NULL
        WHERE h.role_occupancy_id IS NOT NULL
          AND ($1::text IS NULL OR h.namespace = $1)
          AND ($2::text[] IS NULL OR h.seat = ANY($2))
          AND NOT {CURRENT_ROLE_MAIL_HEAD}
        """,
        namespace, seats,
    )
    return int(result.rsplit(" ", 1)[1])


async def reconcile_role_mail_heads(conn) -> tuple[int, int]:
    result = await conn.fetchrow(
        f"""
        WITH stale AS MATERIALIZED (
            SELECT h.namespace, h.project, h.seat, h.role_occupancy_id
            FROM seat_claimants h
            WHERE h.role_occupancy_id IS NOT NULL AND NOT {CURRENT_ROLE_MAIL_HEAD}
        ), unlocked AS MATERIALIZED (
            SELECT h.namespace, h.project, h.seat, h.role_occupancy_id
            FROM seat_claimants h JOIN stale
              USING (namespace, project, seat, role_occupancy_id)
            FOR NO KEY UPDATE OF h SKIP LOCKED
        ), cleared AS (
            UPDATE seat_claimants h SET role_occupancy_id = NULL
            FROM unlocked u
            WHERE (h.namespace, h.project, h.seat, h.role_occupancy_id)
                = (u.namespace, u.project, u.seat, u.role_occupancy_id)
            RETURNING h.seat
        )
        SELECT (SELECT count(*) FROM cleared) AS cleared,
               (SELECT count(*) FROM stale) - (SELECT count(*) FROM unlocked) AS deferred
        """,
    )
    return result["cleared"], result["deferred"]


async def _log_role_mail_backlog(dsn: str) -> None:
    # An exclusive table lock can also delay the count. Wait for it on a
    # separate connection without holding up startup or holding DDL locks.
    try:
        conn = await asyncpg.connect(dsn=dsn)
        try:
            remaining = await conn.fetchval(
                f"""
                SELECT count(*) FROM seat_claimants h
                WHERE h.role_occupancy_id IS NOT NULL AND NOT {CURRENT_ROLE_MAIL_HEAD}
                """,
            )
        finally:
            await conn.close()
        logger.warning("Role mail reconciliation backlog after lock timeout: %d stale heads", remaining)
    except Exception:
        logger.exception("Could not count the role mail reconciliation backlog")


async def init_pool() -> asyncpg.Pool:
    global pool, request_log_writer_pool, _role_mail_backlog_task
    global _request_log_evidence_columns
    await bootstrap_extensions()
    primary_pool = await asyncpg.create_pool(
        dsn=settings.dsn,
        min_size=min(2, settings.db_pool_max_size),
        max_size=settings.db_pool_max_size,
        init=_init_connection,
    )
    writer_pool = None
    try:
        async with primary_pool.acquire() as conn, conn.transaction():
            await apply_classified_startup_sql(conn)
        async with primary_pool.acquire() as conn:
            await apply_classified_concurrent_indexes(conn)
        async with primary_pool.acquire() as probe:
            _request_log_evidence_columns = await request_log_evidence_columns_exist(probe)
        writer_pool = await asyncpg.create_pool(
            dsn=settings.dsn,
            min_size=1,
            max_size=1,
            server_settings=REQUEST_LOG_WRITER_SERVER_SETTINGS,
        )
        try:
            async with primary_pool.acquire() as conn, conn.transaction():
                await conn.execute("SET LOCAL lock_timeout = '250ms'")
                cleared, deferred = await reconcile_role_mail_heads(conn)
        except asyncpg.LockNotAvailableError:
            logger.warning("Role mail reconciliation deferred because its table was locked")
            _role_mail_backlog_task = asyncio.create_task(_log_role_mail_backlog(settings.dsn))
        else:
            logger.info(
                "Role mail reconciliation cleared %d stale seat claimant heads and deferred %d",
                cleared, deferred,
            )
    except BaseException:
        if writer_pool is not None:
            await writer_pool.close()
        await primary_pool.close()
        raise
    pool = primary_pool
    request_log_writer_pool = writer_pool
    role_status, mem_status = await all_index_status()
    for name, state in mem_status.items():
        if state != "valid":
            logger.warning(
                "Memories index %s is %s; queries may sequential-scan", name, state,
            )
    for name, state in role_status.items():
        if state != "valid":
            logger.warning("Role mail index %s is %s; history queries may be slower", name, state)
    try:
        from server.services.inbox_notify import start_listener
        await start_listener()
    except Exception:
        logger.exception(
            "inbox notify listener failed to start; waiters use 2s fallback")
    return pool


def _render_migrate_sql() -> str:
    """MIGRATE_SQL with the owner-backfill target resolved from settings.

    The owner principal cannot be a bind parameter: MIGRATE_SQL is one
    multi-statement block, executed whole. So it is substituted — and
    VALIDATED first, because a name interpolated into SQL is an injection
    site if it is ever attacker- or typo-shaped.

    If no owner principal is configured, the backfill is REMOVED rather than
    run with a guess. Stamping the legacy corpus with a wrong owner would lock
    the real one out behind the OWN-1 gate, and only a restore would undo it —
    exactly the damage a 2026-08-26 scrub nearly caused by rewriting the
    literal as if it were prose. Doing nothing is recoverable; doing the wrong
    thing is not.
    """
    name = (settings.owner_principal_name or "").strip()
    if not name or not re.fullmatch(r"[A-Za-z0-9_.@-]{1,64}", name):
        if name:
            logger.warning(
                "owner backfill SKIPPED: owner_principal_name %r is not a "
                "plain principal name; refusing to interpolate it into SQL",
                name,
            )
        else:
            logger.info(
                "owner backfill skipped: no owner_principal_name configured"
            )
        # Drop just the backfill statement, keep every other migration.
        return re.sub(
            r"\n\s*UPDATE memories SET owner = '__OWNER_PRINCIPAL__'.*?;",
            "", MIGRATE_SQL, flags=re.DOTALL,
        )
    return MIGRATE_SQL.replace("__OWNER_PRINCIPAL__", name)


async def _init_connection(conn: asyncpg.Connection) -> None:
    await register_vector(conn)


async def close_pool() -> None:
    global pool, request_log_writer_pool, _role_mail_backlog_task
    from server.services.inbox_notify import stop_listener
    await stop_listener(reconnect=False)
    if _role_mail_backlog_task is not None:
        _role_mail_backlog_task.cancel()
        with suppress(asyncio.CancelledError):
            await _role_mail_backlog_task
        _role_mail_backlog_task = None
    if request_log_writer_pool:
        await request_log_writer_pool.close()
        request_log_writer_pool = None
    if pool:
        await pool.close()
        pool = None


async def get_pool() -> asyncpg.Pool | StandbyPool:
    if settings.standby_mode:
        current = _standby_pool.get()
        if current is None:
            raise RuntimeError("Standby database pool is unavailable")
        return current
    if pool is None:
        raise RuntimeError("Database pool not initialized")
    return pool


async def get_request_log_writer_pool() -> asyncpg.Pool | StandbyPool:
    """Dedicated pool of 1 for request_log INSERT (one autocommit exchange)."""
    global request_log_writer_pool
    if settings.standby_mode:
        return await get_pool()
    if request_log_writer_pool is None:
        request_log_writer_pool = await asyncpg.create_pool(
            dsn=settings.dsn,
            min_size=1,
            max_size=1,
            server_settings=REQUEST_LOG_WRITER_SERVER_SETTINGS,
        )
    return request_log_writer_pool


@contextmanager
def use_standby_pool(current: asyncpg.Pool):
    token = _standby_pool.set(StandbyPool(current))
    try:
        yield
    finally:
        _standby_pool.reset(token)


if __name__ == "__main__":
    sys.exit(run_cli())
