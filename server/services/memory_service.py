import contextlib
import hashlib
import json
import re
import uuid

from server.services.smoke_gate import blocks_alias_expansion, refuse_mutation
from server.services.project_partition import (
    LIVE_PROJECT_ROW,
    ProjectPartition,
    lock_project_write,
    newest_project_row,
    project_mutation_targets,
)
from server.services.identity import admin_listen_expansion
from server.services import address_roles
from server.services.project_alias import canonical as canonical_project
from server.services.project_alias import expand_listen_set
from server.services.project_alias import family as project_alias_family
from server.services.project_alias import refresh as project_alias_refresh
from datetime import datetime, timedelta, timezone

import asyncpg
import numpy as np
from fastapi import HTTPException

from server.services import project_alias, role_mail
from server.config import settings
from server.db import clear_stale_role_mail_heads, get_pool
from server.embeddings import embed
from server.models import InboxMessage, MemoryItem, SenderBinding
from server.services.display_names import display_address
from server.services.inbox_authz import PRINCIPAL_RENAME_ALIASES_SQL, Decision, held_addresses, lock_names
from server.services.delivery_cursor import (
    DeliveryPosition,
    DeliverySnapshot,
    delivery_bind_args,
    next_delivery_position,
    normalize_delivery_addresses,
)

# NS-1: inbox/presence rows live in the primary (provider-agnostic) namespace.
INBOX_NAMESPACE = settings.primary_namespace
INBOX_SCOPE = "inbox"
INBOX_EXPIRATION_DAYS = 0  # never expire; inbox is not TTL'd
# Read-side staleness: an open message older than this is flagged "verify before
# acting" — annotated, NEVER auto-deleted (knowledge is durable; the annotation
# is the cheap, reversible variant of a coordination TTL).
INBOX_STALE_AFTER_HOURS = 72
# Lifecycle statuses. Only "open" is actionable; the rest are drained.
INBOX_OPEN = "open"
INBOX_RESOLVED = "resolved"
INBOX_SUPERSEDED = "superseded"
INBOX_UNARCHIVED_SQL = "COALESCE((metadata->>'archived')::bool, false) = false"


def inbox_open_sql(status_param: str) -> str:
    """Missing status is open. Preserve the planner's status selectivity."""
    return f"COALESCE(metadata->>'status' = {status_param}, true)"


async def inbox_open_counts_by_address(conn) -> dict[str, int]:
    """Count exact stored destinations without loading any message content."""
    rows = await conn.fetch(
        f"""
        SELECT user_id, count(*) AS open
        FROM memories
        WHERE namespace = $1 AND scope = $2 AND {INBOX_UNARCHIVED_SQL}
          AND {inbox_open_sql("$3")}
        GROUP BY user_id
        """,
        INBOX_NAMESPACE, INBOX_SCOPE, INBOX_OPEN,
    )
    return {row["user_id"]: row["open"] for row in rows}


# Marker recorded as resolved_by when the background stale-sweep drains a
# read-but-unresolved message — distinguishes a policy drain from a human/agent
# resolve in the audit trail.
INBOX_STALE_SWEEP_ACTOR = "system:stale-sweep"

# Model composition leak: some Claude sessions emit memory_reply bodies ending
# with tool-call closing tags (e.g. "</body></invoke>") when the parameter
# value bleeds into the tool-call XML envelope. Strip any trailing combination
# of </body>, </invoke>, </parameter> before persisting.
_TOOLCALL_TRAILER_RE = re.compile(
    r"\s*(?:</body>|</invoke>|</parameter>)+\s*$",
    re.IGNORECASE,
)


# --- Optimistic concurrency (MEM-4) --------------------------------------
#
# A "version" is a content hash of the stored value. Callers that do a
# read-modify-write (the motivating case: several agents each rewriting their
# own SECTION of one shared handoff document) pass the version they read as
# ``if_match``; a mismatch means someone else wrote in between and the write is
# refused rather than silently discarding their edit.
#
# Why a content hash rather than the two obvious alternatives:
#   · a TIMESTAMP cannot work — ``memory_get`` bumps ``last_used_at`` on every
#     read, so a concurrent READER would invalidate the token and produce
#     conflicts that aren't conflicts.
#   · a version COLUMN would need a schema migration; engram is public and a
#     hash needs none. It also has a better property: two writers producing
#     identical content don't conflict, because there is nothing to lose.
#
# Truncated to 16 hex chars: this guards against accidental clobbering by
# cooperating agents, not against an adversary engineering a collision.
_VERSION_LEN = 16


def compute_version(value: str | None) -> str:
    """The version token for a stored value (``''`` for a missing row)."""
    if value is None:
        return ""
    return hashlib.sha256(value.encode("utf-8")).hexdigest()[:_VERSION_LEN]


class VersionConflict(Exception):
    """Raised when ``if_match`` doesn't match the stored value.

    Carries the CURRENT value so the caller can re-merge immediately instead
    of paying another round trip to find out what it lost the race to.
    """

    def __init__(self, current_value: str | None, current_version: str):
        self.current_value = current_value
        self.current_version = current_version
        super().__init__("version mismatch")


class OwnershipConflict(Exception):
    """Raised when a principal tries to overwrite a row another one wrote.

    The owner's rule (2026-08-05): a development agent may READ any project
    memory in the fleet, but may not CHANGE one another agent wrote — shared
    scope excepted, because shared is deliberately everyone's.

    This is enforceable only because ``owner`` is recorded SERVER-SIDE from the
    authenticated token and is therefore authoritative, unlike ``user_id``,
    which the client supplies and can simply assert. Measured 2026-08-05: one
    agent wrote a project row claiming a peer's ``user_id``, the server
    returned 200, and the peer's value was gone — while ``owner`` on that same
    row correctly recorded the real writer the whole time. The data to stop it
    was already being collected; nothing consulted it.

    Carries both names so the refusal names who holds the row rather than
    saying "denied" — a caller that cannot see the holder cannot tell a
    permission problem from a partition mistake.
    """

    def __init__(self, current_owner: str, attempted_by: str | None):
        self.current_owner = current_owner
        self.attempted_by = attempted_by
        super().__init__(
            f"owned by {current_owner!r}, not {attempted_by!r}"
        )


class ForgetDenied(Exception):
    """Raised when a principal tries to hard-delete a row it does not control.

    MEM-8 (2026-08-16): destruction is self-only. The controller of a row is
    its ``custodian`` when set (estate transfer), otherwise its ``owner`` (the
    original author — immutable). Anyone with namespace write may still
    supersede or flag the row for deletion; only the controller or an admin
    may make it physically cease to exist, because deletion is the one verb
    whose damage only backups can undo. Before this gate, any fleet writer
    could hard-delete any other writer's rows — the namespace wall was the
    only check, and every dev agent shares the namespace.

    Carries the controller's name so the refusal is diagnosable, same
    doctrine as OwnershipConflict.
    """

    def __init__(self, controller: str, attempted_by: str | None):
        self.controller = controller
        self.attempted_by = attempted_by
        super().__init__(
            f"controlled by {controller!r}, not {attempted_by!r}"
        )


# MEM-8: lifecycle statuses that drain a row from default reads. 'superseded'
# is retirement (MEM-3); 'deletion_requested' additionally queues the row for
# physical purge by an admin/librarian — hidden IMMEDIATELY so a flagged
# secret's exposure window closes at flag time, not at sweep time.
HIDDEN_STATUSES = ("superseded", "deletion_requested")


def _normalize_key_fields(
    namespace: str | None = None,
    key: str | None = None,
    scope: str | None = None,
    user_id: str | None = None,
    project: str | None = None,
) -> tuple:
    """Lowercase partition key fields for case-insensitive matching."""
    return (
        namespace.lower() if namespace else namespace,
        key.lower() if key else key,
        scope.lower() if scope else scope,
        user_id.lower() if user_id else user_id,
        project.lower() if project else project,
    )


def _strip_toolcall_trailer(text: str) -> str:
    if not text:
        return text
    prev = None
    cur = text
    while prev != cur:
        prev = cur
        cur = _TOOLCALL_TRAILER_RE.sub("", cur)
    return cur


def _expand_key(key: str) -> str:
    """Expand snake_case/camelCase key into natural words.

    'my_location' → 'my location'
    'wifeName' → 'wife Name'
    """
    expanded = key.replace("_", " ").replace("-", " ")
    expanded = re.sub(r"([a-z])([A-Z])", r"\1 \2", expanded)
    return expanded.lower().strip()


def _build_search_text(key: str, value: str, tags: str) -> str:
    """Build the combined text stored for search. ``value`` is included in full."""
    key_expanded = _expand_key(key)
    parts = [key_expanded, key, value]
    if tags:
        parts.append(tags)
    return " ".join(parts)


async def memory_set(
    namespace: str,
    key: str,
    value: str,
    scope: str = "user",
    user_id: str = "default",
    project: str | None = None,
    tags: str = "",
    tags_search: str = "",
    expiration_days: int = 0,
    metadata: dict | None = None,
    owner: str | None = None,
    if_match: str | None = None,
    actor_is_admin: bool = False,
    partition: ProjectPartition | None = None,
) -> tuple[str, bool, str]:
    """Store or update a memory with its embedding.

    Returns ``(key, created, version)`` — ``created=False`` means this write
    overwrote a live value; ``version`` is the content hash of what is
    now stored, for a caller that intends to read-modify-write it later.

    ``if_match`` (MEM-4) makes the write conditional: it proceeds only if the
    stored value still hashes to that version, else ``VersionConflict`` is
    raised carrying the current value. Pass ``""`` to assert the row does not
    exist yet. Omit it for today's unconditional behavior.

    Why the second element exists (MEM-1): memory identity is
    ``(namespace, key, scope, user_id, project)``, which deliberately contains
    no session dimension — the work outlives the session that wrote it. The
    consequence is that two sessions in one project writing the same key
    silently destroy each other's value, and until now both got a byte-
    identical "stored" response, so the loser could not tell it had just
    erased someone. Same shape as an unguarded bulk delete: a destructive
    outcome with no signal. The caller surfaces this so an overwrite is at
    least *visible*; it is not prevented, because overwriting your own key is
    the normal case.
    """
    namespace, key, scope, user_id, project = _normalize_key_fields(
        namespace, key, scope, user_id, project
    )
    pool = await get_pool()
    search_text = _build_search_text(key, value, tags)
    embedding = await embed(search_text)

    # 0 = never expires
    expires_at = None
    if expiration_days and expiration_days > 0:
        expires_at = datetime.now(timezone.utc) + timedelta(days=expiration_days)

    metadata_json = json.dumps(metadata) if metadata else None

    # OWN-1. Ownership is enforced for scope=project ONLY, which is exactly the
    # rule as stated: project memory belongs to its writer, shared is
    # everyone's. Deliberately NOT extended to the protocol scopes (inbox,
    # presence, seat) — mail and registry rows are written and amended by
    # parties other than their author BY DESIGN (acks, resolves, releases), so
    # an ownership gate there would break messaging fleet-wide to fix a problem
    # those scopes do not have.
    enforce_owner = scope == "project" and not actor_is_admin and (
        partition is None or partition.writer_only
    )

    dual_write = partition is not None and len(partition.write_partitions) == 2
    async with pool.acquire() as conn:
        # The if_match check and the write MUST be one transaction, with the
        # row locked — otherwise the guard has the very race it exists to
        # close (two writers both read a matching version, both proceed, one
        # is lost). SELECT ... FOR UPDATE serialises concurrent conditional
        # writers on the same key; the row is held only for this statement
        # pair, never across a client's think-time.
        async with conn.transaction():
            # A hidden row counts as an empty slot. Lock its prior status
            # because the upsert replaces metadata even on a reclaim.
            if partition and not partition.writer_only:
                await lock_project_write(conn, namespace, key, project, user_id)
                existing = await conn.fetchrow(
                    f"""
                    SELECT owner, metadata->>'status' AS lifecycle_status,
                           CASE WHEN $6::boolean THEN value END AS value,
                           (expires_at IS NOT NULL AND expires_at <= NOW()) AS expired
                    FROM memories
                    WHERE namespace = $1 AND key = $2 AND scope = $3
                      AND project IS NOT DISTINCT FROM $5
                      AND {partition.predicate("$7", "$8")}
                      AND (expires_at IS NULL OR expires_at > NOW() OR user_id = $4)
                    ORDER BY ({LIVE_PROJECT_ROW}) DESC, expired, {newest_project_row("$4")}
                    LIMIT 1 FOR UPDATE
                    """,
                    namespace, key, scope, user_id, project, if_match is not None,
                    partition.readers, partition.writer,
                )
            else:
                existing = await conn.fetchrow(
                    """
                    SELECT owner, metadata->>'status' AS lifecycle_status,
                           CASE WHEN $6::boolean THEN value END AS value
                    FROM memories
                    WHERE namespace = $1 AND key = $2 AND scope = $3
                      AND user_id IS NOT DISTINCT FROM $4
                      AND project IS NOT DISTINCT FROM $5
                    FOR UPDATE
                    """,
                    namespace, key, scope, user_id, project, bool(if_match),
                )
            drained = (
                existing is not None
                and (existing["lifecycle_status"] in HIDDEN_STATUSES
                     or (partition and not partition.writer_only and existing["expired"]))
            )
            if enforce_owner and existing is not None:
                existing_owner = existing["owner"]
                # A NULL owner is a row that predates the column (12,525 of
                # them at the time of writing). It is allowed through rather
                # than locked away: refusing would make the legacy corpus
                # permanently unwritable by anyone, to protect authorship
                # nobody recorded. The upsert stamps `owner` on the way past,
                # so the corpus becomes protected as it is touched instead of
                # needing a migration.
                #
                # A drained row also passes: supersede retires what readers
                # retrieve but used to leave the UNIQUE slot held by a
                # foreign owner — store then 409'd forever while get returned
                # nothing (measured mediaStudio startup/next, 2026-08-28).
                # Hard-delete ownership is unchanged (MEM-8); only the write
                # reclaim path opens.
                if (
                    existing_owner is not None
                    and existing_owner != owner
                    and not drained
                ):
                    raise OwnershipConflict(existing_owner, owner)
            if if_match == "":
                # MUST-NOT-EXIST is a different problem from must-match, and
                # the row lock above cannot solve it: SELECT ... FOR UPDATE has
                # nothing to lock when the row does not exist yet. Two writers
                # racing on a fresh key both read "absent", both pass, and the
                # second one's upsert takes the DO UPDATE branch straight over
                # the first's content — with both responses reporting success
                # and if_match_applied=true. Projalpha lost real content to
                # exactly this on 2026-07-26; it survived review because every
                # test of it was sequential, where the loser reads a committed
                # row and correctly 409s.
                #
                # So absence is asserted by the UNIQUE INDEX instead of by a
                # read. DO NOTHING makes the database the arbiter: the insert
                # either wins outright or affects no row, and there is no
                # window between the check and the write because they are the
                # same statement.
                #
                # SUPERSEDE-BRICKS-KEY-1: a drained row is not a live occupant.
                # Reclaim it via upsert and report created=True — the caller
                # asked for a fresh key, and default reads already treated the
                # slot as empty.
                if partition and not partition.writer_only and existing is not None and not drained:
                    raise VersionConflict(existing["value"], compute_version(existing["value"]))
                if not drained:
                    row = await _insert_if_absent(
                        conn, namespace, key, value, scope, user_id, project, tags,
                        tags_search, embedding, search_text, expires_at,
                        metadata_json, owner, return_created_at=dual_write,
                    )
                    if row is None:
                        current = await conn.fetchval(
                            """
                            SELECT value FROM memories
                            WHERE namespace = $1 AND key = $2 AND scope = $3
                              AND user_id IS NOT DISTINCT FROM $4
                              AND project IS NOT DISTINCT FROM $5
                            """,
                            namespace, key, scope, user_id, project,
                        )
                        raise VersionConflict(current, compute_version(current))
            elif if_match is not None:
                current = existing["value"] if existing is not None else None
                if compute_version(current) != if_match:
                    raise VersionConflict(current, compute_version(current))
            if if_match != "" or drained:
                row = await _upsert_memory(
                    conn, namespace, key, value, scope, user_id, project, tags,
                    tags_search, embedding, search_text, expires_at,
                    metadata_json, owner, refresh_created=partition is not None,
                    return_created_at=dual_write,
                )
            if dual_write:
                # Use the stored timestamp so equal-age reads prefer the person copy.
                await _upsert_memory(
                    conn, namespace, key, value, scope, partition.writer, project,
                    tags, tags_search, embedding, search_text, expires_at,
                    metadata_json, owner, refresh_created=True, created_at=row["created_at"],
                )
            if if_match == "":
                return key, True, compute_version(value)
        if scope == "project" and partition is None:
            # MEM-6: a project write SUPERSEDES any other writer's live row on
            # the same logical key. Project memory belongs to the PROJECT
            # (owner directive 2026-08-13); the writer principal is provenance,
            # not a partition gate — but the partition is physically real
            # (UNIQUE includes user_id), so without this, a second provider
            # writing `startup/next` creates a TWIN, not an update, and both
            # rows rank in search with nothing marking which is current.
            # Measured that day: seven projects split, five of them on
            # exactly the handoff keys.
            #
            # Server-side deliberately: every client inherits it — HA, grok,
            # codex, cursor — not just the CC bridge. Reuses the ec6518a
            # supersede lifecycle verbatim: the twin is KEPT, value and writer
            # untouched, retrievable via include_superseded; it merely drains
            # from default reads. Nothing is deleted, so provenance survives
            # by construction, and a write RACE between two providers resolves
            # by ordering — the later write's stamp wins — which is the same
            # latest-wins semantics single-writer upserts already have.
            #
            # Outside the if_match/owner transaction on purpose: the upsert is
            # already committed and correct on its own; a crash between it and
            # this stamp leaves only the pre-MEM-6 state (a visible twin),
            # never a lost write.
            stamp = {
                "status": "superseded",
                "superseded_at": datetime.now(timezone.utc).isoformat(),
                "superseded_by_principal": owner,
                "superseded_by_user_id": user_id,
                "superseded_reason": (
                    "a newer write of this project key by another writer "
                    "(MEM-6 cross-writer collapse)"
                ),
                "superseded_by_key": key,
            }
            await conn.execute(
                """
                UPDATE memories
                SET metadata = COALESCE(metadata, '{}'::jsonb) || $6::jsonb
                WHERE namespace = $1 AND key = $2 AND scope = $3
                  AND project IS NOT DISTINCT FROM $4
                  AND user_id IS DISTINCT FROM $5
                  AND COALESCE(metadata->>'status', '') NOT IN ('superseded', 'deletion_requested')
                """,
                namespace, key, scope, project, user_id, json.dumps(stamp),
            )
    created = existing is None if partition and not partition.writer_only else bool(row["created"])
    return key, drained or created, compute_version(value)


async def _insert_if_absent(
    conn, namespace, key, value, scope, user_id, project, tags, tags_search,
    embedding, search_text, expires_at, metadata_json, owner, *, return_created_at=False,
):
    """Insert only if the key is unused. Returns the row, or None if taken.

    ON CONFLICT DO NOTHING is a compare-and-swap against the UNIQUE index —
    the same primitive the seat registry uses to hand out addresses without
    locks. It is the only way to assert absence race-free, because there is no
    row to lock until one exists.

    NULLS NOT DISTINCT on that index is what makes this reliable for rows with
    a NULL user_id or project: without it those rows would never collide and
    every concurrent create would "win".
    """
    returning = "id, created_at" if return_created_at else "id"
    return await conn.fetchrow(
        f"""
            INSERT INTO memories (namespace, key, value, scope, user_id, project, tags, tags_search, embedding, search_text, expires_at, metadata, owner, written_at)
            VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9, $10, $11, $12::jsonb, $13, NOW())
            ON CONFLICT (namespace, key, scope, user_id, project) DO NOTHING
            RETURNING {returning}
            """,
        namespace, key, value, scope, user_id, project, tags, tags_search,
        embedding, search_text, expires_at, metadata_json, owner,
    )


async def _upsert_memory(
    conn, namespace, key, value, scope, user_id, project, tags, tags_search,
    embedding, search_text, expires_at, metadata_json, owner, *, refresh_created=False,
    return_created_at=False, created_at=None,
):
    """The upsert itself. Returns a row with a ``created`` flag.

    ``xmax = 0`` is the standard way to tell an INSERT from an upsert's UPDATE
    branch: on a freshly inserted row the deleting-transaction id is zero, on
    an updated row it carries the conflicting transaction. It costs nothing
    extra — no second query, no race window.
    """
    refreshed_at = "clock_timestamp()" if refresh_created else "NOW()"
    refresh = "TRUE OR " if refresh_created else ""
    timestamp_column, timestamp_value, timestamp_args = "", "", ()
    if created_at is not None:
        timestamp_column, timestamp_value, timestamp_args = ", created_at", ", $15", (created_at,)
        refreshed_at = "EXCLUDED.created_at"
    returning = ", created_at" if return_created_at else ""
    return await conn.fetchrow(
        f"""
            INSERT INTO memories (namespace, key, value, scope, user_id, project, tags, tags_search, embedding, search_text, expires_at, metadata, owner, written_at{timestamp_column})
            VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9, $10, $11, $12::jsonb, $13, NOW(){timestamp_value})
            ON CONFLICT (namespace, key, scope, user_id, project) DO UPDATE SET
                value = EXCLUDED.value,
                tags = EXCLUDED.tags,
                tags_search = EXCLUDED.tags_search,
                embedding = EXCLUDED.embedding,
                search_text = EXCLUDED.search_text,
                expires_at = EXCLUDED.expires_at,
                metadata = EXCLUDED.metadata,
                owner = EXCLUDED.owner,
                written_at = EXCLUDED.written_at,
                created_at = CASE
                    WHEN {refresh}memories.metadata->>'status' = ANY($14::text[]) THEN {refreshed_at}
                    ELSE memories.created_at
                END,
                last_used_at = NOW()
            RETURNING (xmax = 0) AS created{returning}
            """,
            namespace,
            key,
            value,
            scope,
            user_id,
            project,
            tags,
            tags_search,
            embedding,
            search_text,
            expires_at,
            metadata_json,
            owner,
            HIDDEN_STATUSES,
            *timestamp_args,
        )


async def memory_get(
    namespace: str,
    key: str,
    scope: str = "user",
    user_id: str = "default",
    project: str | None = None,
    authz: Decision | None = None,
    partition: ProjectPartition | None = None,
    role_credential=None,
    role_address: str | None = None,
) -> MemoryItem | None:
    """Retrieve a memory by exact key within a namespace.

    ``user_id="*"`` collapses across writers — honored ONLY for
    ``scope=project``, under exactly the MEM-5 search rule: the ``project``
    column already does the scoping, permission is enforced at the NAMESPACE
    level, and any writer's row was always readable by naming that writer
    explicitly, so the wildcard grants nothing new. For every other scope the
    wildcard is treated as a literal (there ``user_id`` is a person or a
    host, and spanning it would be a disclosure).

    Why GET needs this when search already had it (MEM-6, measured
    2026-08-13): exact-key reads are how handoffs work — ``startup/next``,
    ``wip/current`` — and an exact read of the caller's own partition
    silently misses a peer provider's row. Seven projects held split memory,
    five of them on exactly those keys: two providers handing off to
    themselves in parallel, neither able to see the other.

    Collapse rule: superseded rows are skipped (they drained from default
    reads by design); among live rows, newest ``created_at`` wins. With the
    write path auto-superseding cross-writer twins, at most one live row
    exists per logical key going forward — the tiebreak only ever decides
    among LEGACY twins, and that ambiguity retires organically as keys are
    rewritten. (``created_at``/``last_used_at`` deliberately do NOT rank
    authority in general: overwriting a live row preserves ``created_at``,
    and reads bump ``last_used_at``. See
    decision/mem-6-design-write-supersedes-read-collapses.)
    """
    namespace, key, scope, user_id, project = _normalize_key_fields(
        namespace, key, scope, user_id, project
    )
    all_writers = user_id == "*" and scope == "project"
    check_inbox = authz and authz.checking and scope == INBOX_SCOPE
    sender_column = ", metadata->>'from_principal' AS sender" if check_inbox else ""
    pool = await get_pool()
    async with pool.acquire() as conn:
        if partition or all_writers:
            filter_sql = ""
            partition_args = ()
            if partition:
                filter_sql = f"AND {partition.predicate('$5', '$6')}"
                partition_args = (partition.readers, partition.writer, partition.destination)
            order_by = newest_project_row("$7") if partition else "created_at DESC, user_id"
            row = await conn.fetchrow(
                f"""
                SELECT namespace, key, value, scope, user_id, project, tags,
                       tags_search, created_at
                FROM memories
                WHERE namespace = $1 AND key = $2 AND scope = $3
                  AND project IS NOT DISTINCT FROM $4
                  {filter_sql}
                  AND {LIVE_PROJECT_ROW}
                ORDER BY {order_by}
                LIMIT 1
                """,
                namespace, key, scope, project, *partition_args,
            )
            if row:
                user_id = row["user_id"]
        else:
            row = await conn.fetchrow(
                f"""
                SELECT namespace, key, value, scope, user_id, project, tags, tags_search, created_at, metadata{sender_column}
                FROM memories
                WHERE namespace = $1 AND key = $2 AND scope = $3
                  AND user_id IS NOT DISTINCT FROM $4
                  AND project IS NOT DISTINCT FROM $5
                  AND (expires_at IS NULL OR expires_at > NOW())
                  -- MEM-8: superseded rows stay reachable by exact key
                  -- (history), but a deletion-flagged row is content whose
                  -- exposure must END at flag time — no default read path
                  -- may serve it while it awaits the purge review.
                  AND COALESCE(metadata->>'status', '') <> 'deletion_requested'
                """,
                namespace,
                key,
                scope,
                user_id,
                project,
            )
        role_only = False
        if check_inbox:
            sender_allowed = row and authz.name and row["sender"] == authz.name
            if sender_allowed:
                await _observe_inbox_sender(conn, authz, user_id, _inbox_metadata(row["metadata"]))
            allowed = sender_allowed or (row and user_id in await held_addresses(conn, authz, [user_id]))
        else:
            allowed = row is not None
        if (not allowed and scope == INBOX_SCOPE and namespace == INBOX_NAMESPACE
                and role_credential and role_credential.kind == "session"):
            try:
                async with conn.transaction(isolation="repeatable_read", readonly=True), project_alias.snapshot(conn):
                    _, history_rows = await role_mail.eligible_mail(
                        conn, authz.principal if authz else None, role_credential, namespace,
                        message_id=key, address=role_address.lower() if role_address else role_address, limit=2,
                    )
                    if len(history_rows) == 1:
                        match = history_rows[0]
                        if project is None or canonical_project(match["project"]) == canonical_project(project):
                            row = match
                            user_id = row["user_id"]
                            role_only = allowed = True
            except HTTPException as exc:
                if exc.status_code != 403 or exc.detail != {"code": "role_binding_required"}:
                    raise
        if check_inbox and not allowed:
            authz.refuse("inbox_party_required", key, site="inbox.get")
        if row:
            if not settings.standby_mode and not role_only:
                await conn.execute(
                    """UPDATE memories SET last_used_at = NOW()
                       WHERE namespace = $1 AND key = $2 AND scope = $3
                         AND user_id IS NOT DISTINCT FROM $4
                         AND project IS NOT DISTINCT FROM $5""",
                    namespace,
                    key,
                    scope,
                    user_id,
                    project,
                )
            item = dict(row)
            metadata = item.pop("metadata", None)
            if scope == INBOX_SCOPE and namespace == INBOX_NAMESPACE:
                md = _inbox_metadata(metadata)
                item["owner_message"] = inbox_owner_message(md)
                if md.get("from_child_key_id"):
                    item.update(_sender_fields(md), from_=md.get("from"))
                elif any(display_address(md.get(field)) != md.get(field)
                         for field in ("from", "from_principal")):
                    item.update(from_=md.get("from"), from_principal=md.get("from_principal"))
            # MEM-4: hand back the version so a caller that intends to
            # read-modify-write this value can pass it as if_match.
            item["version"] = compute_version(item.get("value"))
            return MemoryItem(**item)
    return None


def _project_read_source(partition, namespaces, project, readers, writer, person):
    """Choose one row per logical key before ranking, counting or limiting."""
    return f"""(
        SELECT DISTINCT ON (namespace, key) *
        FROM memories
        WHERE namespace = ANY({namespaces}::text[])
          AND scope = 'project' AND project IS NOT DISTINCT FROM {project}
          AND {partition.predicate(readers, writer)}
          AND {LIVE_PROJECT_ROW}
        ORDER BY namespace, key, {newest_project_row(person)}
    ) AS project_rows"""


async def memory_search(
    namespaces: list[str],
    query: str,
    scope: str = "user",
    user_id: str = "default",
    project: str | None = None,
    limit: int = 5,
    include_superseded: bool = False,
    partition: ProjectPartition | None = None,
) -> list[MemoryItem]:
    """Hybrid vector + trigram search, scoped to namespace(s) and user.

    Superseded rows are EXCLUDED by default (MEM-3): a corrected note that
    still ranks in search is still giving instructions — measured 2026-08-10
    beating its own correction at every startup-sweep limit. History is not
    gone: ``include_superseded=True`` returns them, marked, for audit reads.

    ``user_id="*"`` spans every writer in the partition. It is honored ONLY for
    ``scope=project``, where the ``project`` column already does the scoping and
    the ``user_id`` predicate is pure exclusion: a note written by one principal
    is otherwise invisible to a peer searching the same project, which made
    shared project memory unreachable for every agent but its author (MEM-5).

    It grants nothing new — permission is enforced at the NAMESPACE level, and
    any writer's rows were already readable by naming that writer explicitly.
    For every other scope the wildcard is ignored and treated as a literal,
    because there ``user_id`` identifies a PERSON (scope=user) or a HOST
    (scope=machine) and spanning it would be a disclosure, not a fix.
    """
    _, _, scope, user_id, project = _normalize_key_fields(
        scope=scope, user_id=user_id, project=project
    )
    all_writers = user_id == "*" and scope == "project"
    namespaces = [ns.lower() for ns in namespaces]
    pool = await get_pool()
    query_embedding = await embed(query)

    async with pool.acquire() as conn:
        source = "memories"
        partition_args = ()
        vector_score = "1 - (embedding <=> $1)"
        if partition:
            vector_score = "COALESCE(1 - (embedding <=> $1), 0)"
            source = _project_read_source(partition, "$3", "$6", "$13", "$14", "$15")
            partition_args = (partition.readers, partition.writer, partition.person)
            all_writers = True
        rows = await conn.fetch(
            f"""
            WITH vector_results AS (
                SELECT
                    namespace, key, value, scope, user_id, project, tags, tags_search,
                    created_at,
                    metadata->>'status' AS lifecycle_status,
                    {vector_score} AS vec_score,
                    similarity(search_text, $2) AS trgm_score
                FROM {source}
                WHERE (expires_at IS NULL OR expires_at > NOW())
                  AND namespace = ANY($3::text[])
                  AND scope = $4
                  AND scope <> 'inbox'
                  AND ($11 OR user_id IS NOT DISTINCT FROM $5)
                  AND project IS NOT DISTINCT FROM $6
                  AND ($12 OR COALESCE(metadata->>'status', '') NOT IN ('superseded', 'deletion_requested'))
                ORDER BY embedding <=> $1
                LIMIT $7 * 3
            )
            SELECT *,
                   vec_score + ($8 * trgm_score) AS combined_score
            FROM vector_results
            WHERE vec_score >= $9 OR trgm_score >= $10
            ORDER BY combined_score DESC
            LIMIT $7
            """,
            query_embedding,
            query,
            namespaces,
            scope,
            user_id,
            project,
            limit,
            settings.trigram_weight,
            settings.vector_threshold,
            settings.trigram_threshold,
            all_writers,
            include_superseded,
            *partition_args,
        )

        results = []
        keys_to_update: dict[tuple[str, str | None], list[str]] = {}
        for row in rows:
            results.append(
                MemoryItem(
                    namespace=row["namespace"],
                    key=row["key"],
                    value=row["value"],
                    scope=row["scope"],
                    user_id=row["user_id"],
                    project=row["project"],
                    tags=row["tags"],
                    tags_search=row["tags_search"],
                    score=round(float(row["combined_score"]), 4),
                    created_at=row["created_at"],
                    status=row["lifecycle_status"],
                )
            )
            if not settings.standby_mode:
                partition_id = row["user_id"] if partition else user_id
                keys_to_update.setdefault((row["namespace"], partition_id), []).append(row["key"])

        for (ns, partition_id), keys in keys_to_update.items():
            await conn.execute(
                """UPDATE memories SET last_used_at = NOW()
                   WHERE namespace = $1 AND key = ANY($2) AND scope = $3
                     AND ($6 OR user_id IS NOT DISTINCT FROM $4)
                     AND project IS NOT DISTINCT FROM $5""",
                ns,
                keys,
                scope,
                partition_id,
                project,
                all_writers and partition is None,
            )

    return results


async def memory_keys(
    namespaces: list[str],
    prefix: str = "",
    scope: str = "user",
    user_id: str = "default",
    project: str | None = None,
    limit: int = 500,
    partition: ProjectPartition | None = None,
) -> tuple[list[dict], int]:
    """Deterministic key enumeration under a prefix (MEM-2).

    The verb between ``memory_get`` (exact match) and ``memory_search``
    (semantic): "list every key under ``wip/``", in key order, ALL matches,
    no embedding involved. Semantic search cannot establish ABSENCE — eight
    differently-phrased searches returning nothing is evidence, not proof —
    and the live case this exists for is "an agent was shut down mid-job:
    did it store anything?", which previously took direct SQL.

    Returns ``(entries, total)``. ``total`` is the full match count so a
    truncated listing can SAY it is truncated — a capped enumeration that
    looks complete would be the exact failure this verb exists to end.

    Deliberate choices:
    - Values are NOT returned (only their length). This is an index;
      ``memory_get`` is for reading. Keeps an unbounded-prefix listing from
      hauling the whole partition into a context window.
    - Superseded rows ARE listed, marked via ``status`` — a census that hides
      corrected rows could not prove a write happened, which is the question.
    - ``user_id="*"`` spans writers under exactly the search rule (MEM-5):
      honored only for ``scope=project``, ignored elsewhere.
    - Empty prefix lists the whole partition — that IS the absence check.
    """
    _, _, scope, user_id, project = _normalize_key_fields(
        scope=scope, user_id=user_id, project=project
    )
    all_writers = user_id == "*" and scope == "project"
    namespaces = [ns.lower() for ns in namespaces]
    # LIKE-escape the prefix so 'wip_' means those four characters, not
    # "wip followed by anything" — a prefix is a literal, never a pattern.
    escaped = (
        prefix.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
    )
    pool = await get_pool()
    async with pool.acquire() as conn:
        source = "memories"
        partition_args = ()
        if partition:
            source = _project_read_source(partition, "$1", "$4", "$8", "$9", "$10")
            partition_args = (partition.readers, partition.writer, partition.person)
            all_writers = True
        rows = await conn.fetch(
            rf"""
            SELECT namespace, key, scope, user_id, project, tags, created_at,
                   last_used_at, length(value) AS value_chars,
                   metadata->>'status' AS lifecycle_status,
                   -- OWN-2: who may WRITE this row, which is not what
                   -- `user_id` says. `user_id` is the PARTITION; ownership is
                   -- by principal, recorded server-side in `owner` (and
                   -- `custodian` when an estate was transferred). Without
                   -- these the listing reads "claude-code" on a row only
                   -- `owner` may write, and the reader finds out at the 409
                   -- — after deciding what to do.
                   owner, custodian,
                   count(*) OVER () AS total
            FROM {source}
            WHERE (expires_at IS NULL OR expires_at > NOW())
              AND namespace = ANY($1::text[])
              AND scope = $2
              AND scope <> 'inbox'
              AND ($5 OR user_id IS NOT DISTINCT FROM $3)
              AND project IS NOT DISTINCT FROM $4
              AND key LIKE $6 ESCAPE '\'
            ORDER BY key, namespace, user_id
            LIMIT $7
            """,
            namespaces,
            scope,
            user_id,
            project,
            all_writers,
            f"{escaped}%",
            limit,
            *partition_args,
        )
    total = rows[0]["total"] if rows else 0
    entries = [
        {
            "namespace": r["namespace"],
            "key": r["key"],
            "scope": r["scope"],
            "user_id": r["user_id"],
            "project": r["project"],
            "tags": r["tags"],
            "created_at": r["created_at"],
            "last_used_at": r["last_used_at"],
            "value_chars": r["value_chars"],
            "status": r["lifecycle_status"],
            # OWN-2. NULL owner is NOT unknown-authorship: it is a row that
            # predates the column, which the write gate deliberately lets
            # ANY writer through. Renderers must say that rather than leave a
            # blank, or absence reads as ambiguity again.
            "owner": r["owner"],
            "custodian": r["custodian"],
        }
        for r in rows
    ]
    return entries, total


async def memory_forget(
    namespace: str,
    key: str,
    scope: str = "user",
    user_id: str = "default",
    project: str | None = None,
    actor_principal: str | None = None,
    actor_is_admin: bool = False,
    *,
    partition: ProjectPartition | None = None,
) -> bool:
    """Hard-delete a memory. Returns True if found and deleted.

    MEM-8 destruction gate: only the row's controller (custodian, falling back
    to owner) or an admin may delete. The check and the delete are one
    transaction with the row locked — a gate that releases the row before the
    delete has the race it exists to close (same discipline as OWN-1 and
    if_match).

    Two deliberate pass-throughs, both documented rather than silent:
    - ``owner IS NULL`` rows predate attribution; locking them away would make
      the legacy corpus undeletable by everyone to protect authorship nobody
      recorded (mirrors OWN-1's NULL rule).
    - ``actor_principal is None`` is legacy/anonymous auth mode — there is no
      identity to gate on, so behavior is unchanged there. The gate is only as
      strong as require_auth, which is the posture that makes every other gate
      real too.
    """
    namespace, key, scope, user_id, project = _normalize_key_fields(
        namespace, key, scope, user_id, project
    )
    pool = await get_pool()
    async with pool.acquire() as conn:
        async with conn.transaction():
            targets = [user_id] if partition is None else await project_mutation_targets(
                conn, partition, namespace, key, project,
            )
            deleted = False
            for user_id in targets:
                if actor_principal is not None and not actor_is_admin:
                    row = await conn.fetchrow(
                        """SELECT owner, custodian FROM memories
                           WHERE namespace = $1 AND key = $2 AND scope = $3
                             AND user_id IS NOT DISTINCT FROM $4
                             AND project IS NOT DISTINCT FROM $5
                           FOR UPDATE""",
                        namespace, key, scope, user_id, project,
                    )
                    if row is not None:
                        controller = row["custodian"] or row["owner"]
                        if controller is not None and controller != actor_principal:
                            raise ForgetDenied(controller, actor_principal)
                result = await conn.execute(
                    """DELETE FROM memories
                       WHERE namespace = $1 AND key = $2 AND scope = $3
                         AND user_id IS NOT DISTINCT FROM $4
                         AND project IS NOT DISTINCT FROM $5""",
                    namespace,
                    key,
                    scope,
                    user_id,
                    project,
                )
                deleted |= result == "DELETE 1"
    return deleted


async def memory_flag_deletion(
    namespace: str,
    key: str,
    scope: str,
    user_id: str,
    project: str | None,
    actor_principal: str | None,
    reason: str,
    *,
    partition: ProjectPartition | None = None,
) -> dict | None:
    """MEM-8 verb 2: request physical destruction of a row you may not delete.

    Any namespace writer may flag; the flag hides the row from default reads
    IMMEDIATELY (supersede semantics — for a leaked credential the exposure
    window closes at flag time) and enqueues it for an admin/librarian to
    review and execute or reject. The row's prior lifecycle status is
    preserved in the stamp so a rejection can restore it exactly.

    Reaches the four data scopes (project/shared/user/machine); protocol
    scopes are rejected at the router like every other data verb. Rows
    already flagged are not re-stamped (first reason wins; the queue is the
    place to argue).
    """
    scope = (scope or "").lower()
    if scope not in ("project", "shared", "user", "machine"):
        raise ValueError(
            "flag_deletion reaches data scopes only "
            "(project/shared/user/machine)"
        )
    namespace, key, scope, user_id, project = _normalize_key_fields(
        namespace, key, scope, user_id, project
    )
    if not (reason or "").strip():
        raise ValueError(
            "flag_deletion requires a reason — the reviewer who executes "
            "the destruction acts on it"
        )
    pool = await get_pool()
    async with pool.acquire() as conn:
        async with conn.transaction():
            targets = [user_id] if partition is None else await project_mutation_targets(
                conn, partition, namespace, key, project,
            )
            base_stamp = {
                "status": "deletion_requested",
                "deletion_flagged_at": datetime.now(timezone.utc).isoformat(),
                "deletion_flagged_by_principal": actor_principal,
                "deletion_reason": reason.strip(),
            }
            first_row = None
            for user_id in targets:
                prior = await conn.fetchval(
                    """SELECT metadata->>'status' FROM memories
                       WHERE namespace = $1 AND key = $2 AND scope = $3
                         AND user_id IS NOT DISTINCT FROM $4
                         AND project IS NOT DISTINCT FROM $5
                       FOR UPDATE""",
                    namespace, key, scope, user_id, project,
                )
                stamp = base_stamp.copy()
                if prior:
                    stamp["deletion_prior_status"] = prior
                row = await conn.fetchrow(
                    """
                    UPDATE memories
                    SET metadata = COALESCE(metadata, '{}'::jsonb) || $6::jsonb
                    WHERE namespace = $1 AND key = $2 AND scope = $3
                      AND user_id IS NOT DISTINCT FROM $4
                      AND project IS NOT DISTINCT FROM $5
                      AND COALESCE(metadata->>'status', '') <> 'deletion_requested'
                    RETURNING namespace, key, scope, user_id, project, owner
                    """,
                    namespace, key, scope, user_id, project, json.dumps(stamp),
                )
                first_row = first_row or row
    return dict(first_row) if first_row else None


async def deletion_queue_list(limit: int = 200) -> list[dict]:
    """Rows awaiting the librarian's destruction review, oldest flag first."""
    pool = await get_pool()
    async with pool.acquire() as conn:
        rows = await conn.fetch(
            """
            SELECT namespace, key, scope, user_id, project, owner, custodian,
                   metadata->>'deletion_flagged_at' AS flagged_at,
                   metadata->>'deletion_flagged_by_principal' AS flagged_by,
                   metadata->>'deletion_reason' AS reason
            FROM memories
            WHERE scope <> 'working' AND metadata->>'status' = 'deletion_requested'
            ORDER BY metadata->>'deletion_flagged_at' NULLS LAST
            LIMIT $1
            """,
            limit,
        )
    return [dict(r) for r in rows]


async def deletion_queue_reject(
    namespace: str,
    key: str,
    scope: str,
    user_id: str,
    project: str | None,
    actor_principal: str | None,
    reason: str,
) -> dict | None:
    """Admin declines a deletion request: restore the row's prior status.

    The flag stamps stay in metadata (renamed to ``deletion_rejected_*``) so
    the request and its outcome remain readable — the queue is an audit
    surface, not a scratchpad.
    """
    namespace, key, scope, user_id, project = _normalize_key_fields(
        namespace, key, scope, user_id, project
    )
    if not (reason or "").strip():
        raise ValueError("rejecting a deletion request requires a reason")
    pool = await get_pool()
    async with pool.acquire() as conn:
        async with conn.transaction():
            md_raw = await conn.fetchval(
                """SELECT metadata FROM memories
                   WHERE namespace = $1 AND key = $2 AND scope = $3
                     AND user_id IS NOT DISTINCT FROM $4
                     AND project IS NOT DISTINCT FROM $5
                     AND metadata->>'status' = 'deletion_requested'
                   FOR UPDATE""",
                namespace, key, scope, user_id, project,
            )
            if md_raw is None:
                return None
            md = json.loads(md_raw) if isinstance(md_raw, str) else dict(md_raw)
            prior = md.pop("deletion_prior_status", None)
            if prior:
                md["status"] = prior
            else:
                md.pop("status", None)
            md["deletion_rejected_at"] = datetime.now(timezone.utc).isoformat()
            md["deletion_rejected_by_principal"] = actor_principal
            md["deletion_rejected_reason"] = reason.strip()
            row = await conn.fetchrow(
                """
                UPDATE memories SET metadata = $6::jsonb
                WHERE namespace = $1 AND key = $2 AND scope = $3
                  AND user_id IS NOT DISTINCT FROM $4
                  AND project IS NOT DISTINCT FROM $5
                RETURNING namespace, key, scope, user_id, project
                """,
                namespace, key, scope, user_id, project, json.dumps(md),
            )
    return dict(row) if row else None


async def estate_transfer(
    from_principal: str,
    to_principal: str,
    namespace: str | None = None,
    project: str | None = None,
    dry_run: bool = False,
) -> int:
    """MEM-8 verb 4: reassign a departed principal's destruction rights.

    Sets ``custodian`` on every data-scope row the departed principal
    controls (custodian = from, or custodian unset and owner = from).
    ``owner`` is NEVER touched — attribution is immutable by construction;
    a transferred row reads ``owner=<author>, custodian=<heir>``.

    Admin-only (enforced at the router). Excludes internal working rows and
    protocol scopes: inbox/presence/seat rows are addressing state where user_id
    means destination, not authorship — an estate has no claim there.
    Correction needs no transfer (supersede is already open to successors);
    this moves only the right to destroy, which is why it is a deliberate
    owner-level act and not something a peer can infer.
    """
    from_p = (from_principal or "").strip().lower()
    to_p = (to_principal or "").strip().lower()
    if not from_p or not to_p:
        raise ValueError("estate_transfer requires from_principal and to_principal")
    if from_p == to_p:
        raise ValueError("estate_transfer from and to are the same principal")
    where = """
        (custodian = $1 OR (custodian IS NULL AND owner = $1))
        AND scope IN ('project', 'shared', 'user', 'machine')
        AND ($3::text IS NULL OR namespace = $3)
        AND ($4::text IS NULL OR project = $4)
    """
    pool = await get_pool()
    async with pool.acquire() as conn:
        if dry_run:
            # $2 (the heir) appears in a tautology so the prepared statement
            # can type it — the count must bind identically to the update.
            return await conn.fetchval(
                f"SELECT COUNT(*) FROM memories WHERE {where} AND $2::text IS NOT NULL",
                from_p, to_p, namespace, project,
            )
        result = await conn.execute(
            f"UPDATE memories SET custodian = $2 WHERE {where}",
            from_p, to_p, namespace, project,
        )
    try:
        return int(result.split()[-1])
    except (ValueError, IndexError):
        return 0


async def partition_siblings(
    namespaces: list[str],
    key: str,
    project: str | None,
    exclude_user_id: str | None = None,
) -> list[tuple[str, str | None]]:
    """Other writers holding this project key and the lifecycle status of each row.

    Project memory is partitioned per writer, so the same key can exist once
    per principal — and every verb that resolves by key sees only one
    partition. This helper is what lets those verbs be HONEST about it: a get
    or forget that misses can say "exists under writer X" instead of "not
    found", and a store can say "you just forked a duplicate" instead of
    "stored". Measured 2026-08-10 (projdelta): all three verbs reported a
    cross-writer collision as a clean slate, and the cleanup stalled on it.
    """
    _, key, scope, exclude, project = _normalize_key_fields(
        key=key, scope="project", user_id=exclude_user_id or "", project=project
    )
    pool = await get_pool()
    async with pool.acquire() as conn:
        rows = await conn.fetch(
            """
            SELECT user_id, metadata->>'status' AS lifecycle_status FROM memories
            WHERE namespace = ANY($1::text[]) AND key = $2 AND scope = 'project'
              AND project IS NOT DISTINCT FROM $3
              AND user_id IS DISTINCT FROM $4
              AND (expires_at IS NULL OR expires_at > NOW())
            ORDER BY user_id
            """,
            [ns.lower() for ns in namespaces],
            key,
            project,
            exclude or None,
        )
    return [(r["user_id"], r["lifecycle_status"]) for r in rows]


async def memory_supersede(
    namespaces: list[str],
    key: str,
    project: str | None,
    target_user_id: str,
    actor_principal: str | None,
    reason: str,
    replacement_key: str | None = None,
    scope: str = "project",
    *,
    partition: ProjectPartition | None = None,
    connection: asyncpg.Connection | None = None,
) -> dict | None:
    """Mark ANOTHER writer's project row as superseded — correction, not deletion.

    MEM-3, built the day it bit (2026-08-10): a departed agent's project notes
    went stale, the successor could neither edit them (owner-enforced) nor
    delete them (partition-scoped), and its correction rows ranked BELOW the
    stale text in the searches every startup sweep runs. Agents trust project
    notes precisely because agents wrote them, so a stale row left retrievable
    is an instruction to the next reader.

    The design line: **corrections change what readers retrieve, not what
    history recorded.** The row is kept verbatim — value untouched, writer
    untouched, retrievable via include_superseded — and gains lifecycle
    metadata naming who superseded it, when, why, and what replaces it. That
    is the before/after audit trail. Default search stops returning it, which
    is the channel that actually misleads (corrections-beside-stale measured
    losing at startup limits).

    Permission: the caller needs READ on the row's namespace, nothing more.
    This is deliberate and narrower than it looks — scope is limited to
    'project' and 'shared' (user/machine scopes are personal and keep their
    privacy), the content is untouched, the action is fully attributed to the
    authenticated principal, and OWN-1's ownership gate still protects the
    row's VALUE. A project's members were always allowed to disagree with a
    note; this makes the disagreement machine-readable instead of a losing
    race in vector space. Copies the inbox lifecycle pattern (same table,
    metadata status, no schema migration; NULL status reads as live, so it
    is back-compatible).

    scope='shared' added for MEM-7 (2026-08-15): the shared lesson corpus is
    the retirement verb's primary curation target (882 rows, 0 ever
    superseded — because the verb could not reach them). Same contract as
    project: kept verbatim, attributed, reversible, drained from default
    search only. Shared rows carry no project, so the project filter is
    forced NULL there rather than trusting the caller's resolved project.
    """
    scope = (scope or "project").lower()
    if scope not in ("project", "shared"):
        raise ValueError(
            "supersede reaches scope 'project' or 'shared' only — "
            "user/machine scopes are personal"
        )
    if scope == "shared":
        project = None
    _, key, _, target, project = _normalize_key_fields(
        key=key, scope=scope, user_id=target_user_id, project=project
    )
    if not (reason or "").strip():
        raise ValueError("supersede requires a reason — it becomes the audit trail")
    stamp = {
        "status": "superseded",
        "superseded_at": datetime.now(timezone.utc).isoformat(),
        "superseded_by_principal": actor_principal,
        "superseded_reason": reason.strip(),
    }
    if replacement_key:
        stamp["superseded_by_key"] = replacement_key.strip()
    connection_context = (
        (await get_pool()).acquire() if connection is None else contextlib.nullcontext(connection)
    )
    async with connection_context as conn:
        async with (conn.transaction() if partition else contextlib.nullcontext()):
            targets = [target] if partition is None else await project_mutation_targets(
                conn, partition, namespaces[0].lower(), key, project,
            )
            first_row = None
            for target in targets:
                row = await conn.fetchrow(
                    """
                    UPDATE memories
                    SET metadata = COALESCE(metadata, '{}'::jsonb) || $6::jsonb
                    WHERE namespace = ANY($1::text[]) AND key = $2 AND scope = $7
                      AND user_id IS NOT DISTINCT FROM $3
                      AND project IS NOT DISTINCT FROM $4
                      AND COALESCE(metadata->>'status', '') <> $5
                    RETURNING namespace, key, user_id, project
                    """,
                    [ns.lower() for ns in namespaces],
                    key,
                    target,
                    project,
                    "superseded",
                    json.dumps(stamp),
                    scope,
                )
                first_row = first_row or row
    return dict(first_row) if first_row else None


async def supersede_stamp(
    *,
    namespaces: list[str],
    key: str,
    project: str | None,
    target_user_id: str | None,
    scope: str = "project",
) -> dict | None:
    """MEM-9: the lifecycle stamp on a row that is ALREADY superseded.

    ``memory_supersede`` guards on ``status <> 'superseded'``, so a second
    attempt matches nothing and comes back as None — indistinguishable from a
    row that never existed. Measured 2026-08-22 18:30Z: two seats retried a
    supersede the store had already performed and both read the answer as
    "permission refused / row not found". The work was done; the reply said it
    was not.

    This exists only to tell those two cases apart, so the caller is told what
    actually happened rather than being handed the vocabulary of a miss.
    Returns None when there is genuinely no such row.
    """
    scope = (scope or "project").lower()
    if scope == "shared":
        project = None
    _, key, _, target, project = _normalize_key_fields(
        key=key, scope=scope, user_id=target_user_id, project=project
    )
    pool = await get_pool()
    async with pool.acquire() as conn:
        row = await conn.fetchrow(
            """
            SELECT metadata FROM memories
            WHERE namespace = ANY($1::text[]) AND key = $2 AND scope = $5
              AND user_id IS NOT DISTINCT FROM $3
              AND project IS NOT DISTINCT FROM $4
              AND metadata->>'status' = 'superseded'
            """,
            [ns.lower() for ns in namespaces], key, target, project, scope,
        )
    if not row:
        return None
    md = row["metadata"]
    if isinstance(md, str):
        md = json.loads(md)
    md = md or {}
    return {
        "superseded_at": md.get("superseded_at"),
        "superseded_by_principal": md.get("superseded_by_principal"),
        "superseded_reason": md.get("superseded_reason"),
        "superseded_by_key": md.get("superseded_by_key"),
    }


# --- Inbox operations ----------------------------------------------------
#
# Inbox messages are ordinary rows in the `memories` table with:
#   namespace = 'claude-code'
#   scope     = 'inbox'
#   user_id   = <to address>   — e.g. 'engram', 'machine:hosta'
#   key       = 'inbox/<uuid>' — unique per message
#   metadata  = {kind: 'inbox', from, subject, thread_id, read_by[], archived}
#
# This reuses the existing table, indexes, and auth — no schema migration.

def _inbox_metadata(metadata: str | dict | None) -> dict:
    return (json.loads(metadata) if isinstance(metadata, str) else metadata) or {}


def inbox_owner_message(metadata: dict) -> bool:
    """Verify the author using provenance from the inbox send path."""
    from server.auth import owner_relay_names

    owner = (settings.owner_principal_name or "").strip().lower()
    sender = (metadata.get("from_principal") or "").strip().lower()
    author = (metadata.get("relayed_from") or "").strip().lower()
    if not owner or not sender or metadata.get("kind") != "inbox":
        return False
    if not author:
        return sender == owner
    return (
        author == owner
        and metadata.get("authority") is True
        and (sender == owner or sender in owner_relay_names())
    )


def _sender_fields(metadata: dict) -> dict:
    return {field: metadata.get(field) for field in SenderBinding.model_fields}


def _row_to_inbox_message(row: dict) -> InboxMessage:
    md = _inbox_metadata(row.get("metadata"))
    created_at = row["created_at"]
    age_hours = None
    is_stale = False
    if created_at is not None:
        delta = datetime.now(timezone.utc) - created_at
        age_hours = round(delta.total_seconds() / 3600.0, 1)
        is_stale = age_hours >= INBOX_STALE_AFTER_HOURS
    return InboxMessage(
        id=row["key"],
        to=row["user_id"],
        from_=md.get("from"),
        **_sender_fields(md),
        authority=bool(md.get("authority", False)),
        owner_message=inbox_owner_message(md),
        relayed_from=md.get("relayed_from"),
        # MSG-10 stored `machine` but never surfaced it, so a five-box fleet
        # still could not see which box a message came from — the same
        # dropped-at-the-last-step shape that item was written to fix, one layer
        # later. Mapped here with the model fields rather than left for a third
        # pass over the same two functions.
        machine=md.get("machine"),
        model=md.get("model"),
        model_source=md.get("model_source"),
        from_lane=md.get("from_lane"),
        in_reply_to=md.get("in_reply_to"),
        intent=md.get("intent"),
        subject=md.get("subject", ""),
        body=row["value"],
        thread_id=md.get("thread_id"),
        participants=md.get("participants") or [],
        read_by=md.get("read_by", []) or [],
        archived=bool(md.get("archived", False)),
        created_at=created_at,
        status=md.get("status") or INBOX_OPEN,
        resolved_by=md.get("resolved_by"),
        resolved_at=md.get("resolved_at"),
        supersedes=md.get("supersedes"),
        superseded_by=md.get("superseded_by"),
        is_stale=is_stale,
        age_hours=age_hours,
    )


async def inbox_send(
    to: str,
    body: str,
    subject: str = "",
    from_: str | None = None,
    thread_id: str | None = None,
    supersedes: str | None = None,
    from_principal: str | None = None,
    authority: bool = False,
    intent: str | None = None,
    participants: list[str] | None = None,
    machine: str | None = None,
    model: str | None = None,
    model_source: str | None = None,
    from_lane: str | None = None,
    from_project: str | None = None,
    in_reply_to: str | None = None,
    huddle_lifecycle: bool = False,
    sender_binding: dict | None = None,
    relayed_from: str | None = None,
    authz: Decision | None = None,
    message_id: str | None = None,
) -> str:
    """Create an inbox message. Returns the generated message id (memory key).

    When ``supersedes`` names a prior message, that message is marked
    ``superseded`` (with ``superseded_by`` pointing here) so the stale one drops
    out of the default inbox view — the sender knows when they're revising.
    """
    to = to.lower()
    body = _strip_toolcall_trailer(body)
    subject = _strip_toolcall_trailer(subject)
    msg_id = message_id or f"inbox/{uuid.uuid4()}"
    metadata = {
        "kind": "inbox",
        "from": from_,
        # Authenticated sender and legacy admin/relay authority. `from` is a display label.
        "from_principal": from_principal,
        "authority": bool(authority),
        # RELAY-1: the author, when an admin-token relay sent this for them.
        # Router-gated (admin only) and already lowercased; None on direct
        # mail. Envelope truth the render layer leads with, so a body line
        # claiming otherwise is inert.
        "relayed_from": relayed_from,
        # MSG-10: which BOX this was sent from. Every client has always
        # stamped X-Engram-Machine from its hostname and only `/memory/set`
        # ever read it, so mail could not be attributed to a machine after the
        # fact — the field was on the wire and dropped at the last step, the
        # same shape as the render that discarded `created_at`.
        #
        # Client-supplied, so it is provenance and NOT proof: unlike
        # `from_principal` it is not derived from the token and a caller could
        # set it to anything. Useful for "where did this come from", never for
        # a trust decision.
        "machine": machine,
        # MODEL-RECORD-1: which MODEL produced this message. Memory rows have
        # carried it since ea7fc76 while mail did not, so the surface where a
        # claim gets ACTED on was the one that could not say what produced it.
        #
        # Like `machine` and unlike `from_principal`, this is client-supplied
        # provenance, not proof — the bridge reads it from the harness's own
        # record rather than asking the agent, but nothing server-side verifies
        # it. Good for "what wrote this", never for a trust decision.
        #
        # `model_source` is stored even when the model is unknown, so a reader
        # can tell "that harness records nothing" from "this predates the stamp".
        "model": model,
        "model_source": model_source,
        # LANE-5: sender's immortal lane, bridge-stamped like listen_set —
        # what a reply targets so it outlives the sender's seat.
        "from_lane": from_lane,
        # O2: sender's project, derived from the X-Engram-Project provenance
        # header at the router (every client sends it already) — what a
        # CROSS-project reply targets, per reply-to-channel.
        "from_project": from_project,
        # Step 12: the message this one ANSWERS (reply-path stamped). What
        # makes "a reply to that ask" recoverable instead of guessed from
        # thread neighborhood.
        "in_reply_to": in_reply_to,
        # 10d audit trail: relay-declared room-lifecycle letter (kickoff/
        # close/add-participant) — the class the fan-out refusal exempts.
        "huddle_lifecycle": huddle_lifecycle or None,
        "intent": intent,
        "subject": subject,
        "thread_id": thread_id,
        "read_by": [],
        "archived": False,
        "status": INBOX_OPEN,
        "supersedes": supersedes,
        # HUD-1: the full membership of a fan-out conversation, so a reply can
        # reach the whole group rather than only the sender. Absent (None) on
        # ordinary 1:1 mail — the presence of this key is what marks a thread
        # as multi-party, so it must NOT be defaulted to an empty list here.
        "participants": participants or None,
        **(sender_binding or {}),
    }
    # Minimal embedding — we never semantic-search inbox, but the column is NOT NULL.
    search_text = f"{subject} {body}"
    embedding = await embed(search_text)

    pool = await get_pool()
    async with pool.acquire() as conn, conn.transaction():
        if settings.session_keys == "on":
            seats = [to.partition("@")[0]]
            if sender_binding and sender_binding.get("from_child_key_id"):
                seats.append(sender_binding["from_seat"])
            await lock_names(conn, "seat", seats)
            await clear_stale_role_mail_heads(conn, INBOX_NAMESPACE, seats)
            recipient = await role_mail.recipient_assignment(conn, INBOX_NAMESPACE, to)
            if recipient:
                metadata["recipient_role_occupancy_id"] = str(recipient)
            if sender_binding and sender_binding.get("from_child_key_id"):
                sender_occupancy = await role_mail.sender_assignment(conn, INBOX_NAMESPACE, sender_binding)
                if sender_occupancy:
                    metadata["sender_role_occupancy_id"] = str(sender_occupancy)
        elif authz and authz.checking:
            await lock_names(conn, "seat", [to.partition("@")[0]])
        if supersedes and authz and authz.checking:
            sender = await conn.fetchrow(
                """
                SELECT metadata->>'from_principal' AS principal, metadata->>'from_child_key_id' AS child
                FROM memories WHERE namespace = $1 AND scope = $2 AND key = $3
                FOR UPDATE
                """,
                INBOX_NAMESPACE, INBOX_SCOPE, supersedes,
            )
            if sender:
                authz.observe_sender(sender["principal"], sender["child"])
            if not sender or not authz.name or sender["principal"] != authz.name:
                authz.refuse("inbox_sender_required", supersedes, site="inbox.supersede")
        await conn.execute(
            """
            INSERT INTO memories
                (namespace, key, value, scope, user_id, tags, tags_search,
                 embedding, search_text, expires_at, metadata)
            VALUES ($1, $2, $3, $4, $5, '', '', $6, $7, NULL, $8::jsonb)
            ON CONFLICT (namespace, key, scope, user_id, project) DO NOTHING
            """,
            INBOX_NAMESPACE,
            msg_id,
            body,
            INBOX_SCOPE,
            to,
            embedding,
            search_text,
            json.dumps(metadata),
        )
        if supersedes:
            await conn.execute(
                """
                UPDATE memories
                SET metadata = COALESCE(metadata, '{}'::jsonb) || jsonb_build_object(
                    'status', $1::text,
                    'superseded_by', $2::text
                )
                WHERE namespace = $3 AND scope = $4 AND key = $5
                """,
                INBOX_SUPERSEDED,
                msg_id,
                INBOX_NAMESPACE,
                INBOX_SCOPE,
                supersedes,
            )
    return msg_id


def _inbox_read_by_sql(parameter: int, *, scoped: bool) -> str:
    if scoped:
        return f"metadata->'read_labels_by_principal'->${parameter}::text"
    return "metadata->'read_by'"


async def inbox_unread_by_sender(
    listen_set: list[str],
    reader_identity: str,
    *, scoped_reader: str | None = None,
    expand_addresses: bool = True,
    connection=None,
) -> list[dict]:
    """Per-sender count of DIRECT mail this reader has not read.

    Answers exactly one question, for a badge on a session card: "does this
    agent have something for me that I have not read yet?"

    DIRECT ONLY — group traffic is excluded on purpose, two ways:

      * rows carrying a ``participants`` set (engram's native fan-out), and
      * rows whose ``thread_id`` is a ``huddle/...`` relay thread.

    Both are excluded because "unread" does not mean one clean thing in a
    multi-party thread: a message addressed to five agents is not waiting on
    any particular one, so counting it against a single card would misreport
    a group conversation as a personal obligation.

    Why this lives on the server rather than in each client: "unread" is a
    definition, not a datum. Assembled per-surface it would quietly come to
    mean three different things — which is the shape of most of the liveness
    bugs found on 2026-07-26/27, where a field with more than one author
    disagreed with itself. One query, one meaning.

    NOTE the reader is the HUMAN here, so this count is only truthful if the
    surface displaying it ACKS what it shows. A client that renders mail
    without acking will show a monotonically climbing badge against a
    correspondent the user is fully current with — the same failure an agent
    hit at 56 unread while having read every message by another path.
    """
    listen_set = [addr.lower() for addr in listen_set]
    if expand_addresses:
        listen_set += await expand_listen_set(listen_set)
    if not listen_set or not reader_identity:
        return []
    read_by = _inbox_read_by_sql(6, scoped=scoped_reader is not None)
    reader_args = (scoped_reader,) if scoped_reader is not None else ()
    pool = await get_pool()
    async with (contextlib.nullcontext(connection) if connection else pool.acquire()) as conn:
        rows = await conn.fetch(
            f"""
            SELECT COALESCE(metadata->>'from', '(unknown)') AS sender,
                   count(*) AS unread,
                   max(created_at) AS latest
            FROM memories
            WHERE namespace = $1
              AND scope = $2
              AND user_id = ANY($3::text[])
              AND COALESCE((metadata->>'archived')::bool, false) = false
              AND COALESCE(metadata->>'status', $4) = $4
              AND NOT COALESCE({read_by}, '[]'::jsonb) ? $5::text
              -- jsonb_array_length() ERRORS on a non-array, and `participants`
              -- is absent on most rows and has been seen carrying a scalar.
              -- Type-check before measuring: a malformed row must fall through
              -- as "not a group", never take the whole query down with it.
              AND COALESCE(
                    CASE WHEN jsonb_typeof(metadata->'participants') = 'array'
                         THEN jsonb_array_length(metadata->'participants')
                         ELSE 0 END, 0) = 0
              AND COALESCE(metadata->>'thread_id', '') NOT LIKE 'huddle/%'
            GROUP BY 1
            ORDER BY max(created_at) DESC
            """,
            INBOX_NAMESPACE, INBOX_SCOPE, listen_set, INBOX_OPEN,
            reader_identity.lower(), *reader_args,
        )
    return [
        {
            "from": r["sender"],
            "unread": r["unread"],
            "latest": r["latest"],
        }
        for r in rows
    ]


# Step 12: ask-class intents — the letters whose life ends only answered or
# declined (O5). Everything else dies by being read.
ASK_INTENTS = frozenset(
    {"action", "proceed", "escalate", "authority-directive"})


def _speaker(from_lane: str | None, from_: str | None) -> str:
    """The truthful speaker of a LETTER: the bridge-stamped lane (LANE-5,
    the sender's own routing declaration) over the self-asserted label.
    Never valid on relay-carried rows — those are excluded upstream."""
    return ((from_lane or "").strip().lower()
            or (from_ or "").strip().lower())


def _is_meeting_thread(thread_id: str | None) -> bool:
    """huddle/* threads are MEETING traffic (O6): every row wears the
    relay's stamp, speakers live in body prose, and Band D removes these
    rows from the inbox entirely. The discriminator never applies."""
    return bool(thread_id and thread_id.startswith("huddle/"))


async def _mark_handled(conn, messages: list[InboxMessage]) -> None:
    """Step 12: annotate ask-class LETTERS with the structural handled
    verdict. A STORE query on in_reply_to — never a pass over the viewer's
    own list window (the answer lives in the ASKER's inbox, which the
    recipient listing the ask does not see) and never read_by.
    """
    asks = [
        m for m in messages
        if (m.intent or "").strip().lower() in ASK_INTENTS
        and not _is_meeting_thread(m.thread_id)
    ]
    if not asks:
        return
    # Resolved/superseded asks are handled by lifecycle, no query needed.
    open_asks: dict[str, InboxMessage] = {}
    for m in asks:
        if m.status in ("resolved", "superseded"):
            m.handled, m.handled_via = True, m.status
        else:
            open_asks[m.id] = m
    if not open_asks:
        return
    # Answer-class replies TO these asks, wherever they were delivered.
    # LOCK 1: empty intent is NOT a handling event — a default-wake
    # "got it" must not mark the ask handled; only an explicit answer-class
    # reply (or resolve/supersede above) does. The bridge defaults replies
    # to ask-class parents to intent=action, so the common answer counts
    # by mechanics, not discipline.
    rows = await conn.fetch(
        """
        SELECT metadata->>'in_reply_to' AS parent,
               metadata->>'from_lane' AS from_lane,
               metadata->>'from' AS from_
        FROM memories
        WHERE namespace = $1 AND scope = $2
          AND metadata->>'in_reply_to' = ANY($3::text[])
          AND lower(COALESCE(metadata->>'intent', '')) = ANY($4::text[])
        """,
        INBOX_NAMESPACE, INBOX_SCOPE, list(open_asks),
        list(ASK_INTENTS),
    )
    for r in rows:
        ask = open_asks.get(r["parent"])
        if ask is None:
            continue
        if (_speaker(r["from_lane"], r["from_"])
                != _speaker(ask.from_lane, ask.from_)):
            ask.handled, ask.handled_via = True, "replied"
    remaining = [m for m in open_asks.values() if m.handled is None]
    if not remaining:
        return
    # Legacy fallback, thread-ROOT asks only: answers sent before
    # in_reply_to existed carry only the thread — and only when the ask
    # STARTED the thread does thread membership identify its target. A
    # mid-thread legacy ask stays UNKNOWN (handled=None), never guessed.
    roots = {m.id: m for m in remaining
             if not m.thread_id or m.thread_id == m.id}
    if roots:
        rows = await conn.fetch(
            """
            SELECT metadata->>'thread_id' AS t,
                   metadata->>'from_lane' AS from_lane,
                   metadata->>'from' AS from_, key
            FROM memories
            WHERE namespace = $1 AND scope = $2
              AND metadata->>'thread_id' = ANY($3::text[])
              AND lower(COALESCE(metadata->>'intent', '')) = ANY($4::text[])
            """,
            INBOX_NAMESPACE, INBOX_SCOPE, list(roots), list(ASK_INTENTS),
        )
        for r in rows:
            ask = roots.get(r["t"])
            if ask is None or r["key"] == ask.id:
                continue
            if (_speaker(r["from_lane"], r["from_"])
                    != _speaker(ask.from_lane, ask.from_)):
                ask.handled, ask.handled_via = True, "replied"
        for m in roots.values():
            if m.handled is None:
                m.handled = False  # checkable and unanswered
    # Mid-thread asks that found no in_reply_to answer: if the ask itself
    # postdates the field (it carries in_reply_to or arrived with the field
    # era), False would be honest — but the row cannot attest its era, so
    # UNKNOWN stands for all of them. Facts, never guesses.


async def _mark_delivered(conn, messages, reader_identity: str | None) -> None:
    """Record that these rows were HANDED TO ``reader_identity``. Structural.

    Written only for readers not already listed, so a session re-reading its
    inbox does not rewrite rows on every poll. Best-effort: a failure here
    must never break the read that was actually asked for — an inbox that
    500s because bookkeeping failed is worse than a missing datum.
    """
    if not reader_identity or not messages:
        return
    ids = [m.id for m in messages]
    try:
        async with (conn.transaction() if conn.is_in_transaction() else contextlib.nullcontext()):
            await conn.execute(
                """
                UPDATE memories
                SET metadata = jsonb_set(
                        COALESCE(metadata, '{}'::jsonb), '{delivered_to}',
                        COALESCE(metadata->'delivered_to', '[]'::jsonb) || to_jsonb($2::text),
                        true)
                WHERE key = ANY($1::text[])
                  AND NOT COALESCE(metadata->'delivered_to', '[]'::jsonb) ? $2::text
                """,
                ids, reader_identity,
            )
    except Exception:  # pragma: no cover - bookkeeping never breaks a read
        logger.warning("delivery mark failed for %d row(s)", len(ids), exc_info=True)


async def inbox_list(*args, **kwargs) -> list[InboxMessage]:
    """Waiters and previews need only the bounded message window."""
    messages, *_ = await inbox_list_page(*args, **kwargs, count_hidden=False)
    return messages


# Postgres timestamptz is microsecond resolution. A short forward page
# advances to watermark − 1µs so the next since still sees a row stamped
# AT the watermark after that transaction commits.
WATERMARK_CURSOR_SLACK = timedelta(microseconds=1)
FORWARD_WINDOW_LIMIT = 50


def _delivery_page_sql(match: str, *, n1: str, sh: str, th: str, tp: str,
                       holes: str, seek: str) -> str:
    """UNNEST + LATERAL Limit, range UNION ALL per-hole equality, outer top-N.

    ``match`` is ``FROM memories WHERE ... AND user_id = addr ...``. Indexed
    ``delivery_xid`` comparisons stay on the table column; xid8 bounds arrive
    as text casts. Outer ORDER BY qualifies ``page.delivery_xid`` so Postgres
    cannot resolve the sort to the text output alias.
    """
    cols = "id, key, value, user_id, metadata, created_at, delivery_xid"
    return f"""
            SELECT id, key, value, user_id, metadata, created_at,
                   page.delivery_xid::text AS delivery_xid FROM (
                SELECT mail.*
                FROM unnest($3::text[]) AS addresses(addr)
                CROSS JOIN LATERAL (
                    SELECT * FROM (
                        (
                            SELECT {cols}{match}
                              AND memories.delivery_xid >= {sh}::text::xid8
                              AND memories.delivery_xid < {th}::text::xid8
                              AND NOT (memories.delivery_xid = ANY({tp}::text[]::xid8[]))
                              {seek}
                            ORDER BY memories.delivery_xid ASC, memories.id ASC
                            LIMIT {n1}
                        )
                        UNION ALL
                        (
                            SELECT hole_rows.*
                            FROM unnest({holes}::text[]::xid8[]) AS hole(x)
                            CROSS JOIN LATERAL (
                                SELECT {cols}{match}
                                  AND memories.delivery_xid = hole.x
                                  {seek}
                                ORDER BY memories.delivery_xid ASC, memories.id ASC
                                LIMIT {n1}
                            ) hole_rows
                        )
                    ) branches
                    ORDER BY branches.delivery_xid ASC, branches.id ASC
                    LIMIT {n1}
                ) mail
            ) page
            ORDER BY page.delivery_xid ASC, page.id ASC
            LIMIT {n1}
            """


async def prepare_delivery_addresses(
    listen_set: list[str], *, expand_addresses: bool,
) -> list[str]:
    """Normalize, expand, then lower/strip/dict.fromkeys before UNNEST."""
    addresses = normalize_delivery_addresses(listen_set)
    if expand_addresses and not blocks_alias_expansion():
        addresses += admin_listen_expansion(addresses)
        addresses += await expand_listen_set(addresses)
    return list(dict.fromkeys(
        a.strip().lower() for a in addresses if a and a.strip()
    ))


def forward_page_frontier(
    raw_count: int,
    last_created_at: datetime | None,
    watermark: datetime,
    limit: int,
) -> datetime:
    """Cursor that never skips an unscanned span.

    A full page (WITH TIES may return more than ``limit``) stops at the last
    raw timestamp so the next ``since`` is exclusive of every row already
    scanned, including timestamp ties. A short page has scanned up to the
    watermark; watermark − 1µs still sees a row stamped AT the watermark
    after that transaction commits. Computed from the raw page, before
    self/fyi filtering, so an all-filtered page still advances.
    """
    if raw_count >= limit and last_created_at is not None:
        return last_created_at
    return watermark - WATERMARK_CURSOR_SLACK


async def inbox_list_page(
    listen_set: list[str],
    reader_identity: str | None = None,
    unread_only: bool = True,
    limit: int = 20,
    include_resolved: bool = False,
    newest_first: bool = False,
    unhandled_only: bool = False,
    mark_delivered: bool = False,
    created_after: "datetime | None" = None,
    *,
    expand_addresses: bool = True,
    connection=None,
    scoped_reader: str | None = None,
    sent_to: list[str] | None = None,
    count_hidden: bool = True,
    authz: Decision | None = None,
    created_before: "datetime | None" = None,
    forward_window: bool = False,
    delivery_start: DeliveryPosition | None = None,
    delivery_stop: DeliverySnapshot | None = None,
    delivery_keys: list[str] | None = None,
) -> tuple:
    """List inbox messages addressed to any member of ``listen_set``.

    When ``unread_only`` is True and ``reader_identity`` is given, messages
    already read by that reader are filtered out.

    By default only ``open`` messages are returned — resolved and superseded
    mail has drained and must not wake or trip a fresh session. A NULL/missing
    status is treated as ``open`` (back-compat with pre-lifecycle messages).
    Set ``include_resolved=True`` to see the full history.

    ``newest_first`` flips the sort to ``created_at DESC``. Display callers
    (memory_inbox) want oldest-first reading order and leave this False. The
    ``--follow`` watcher sets it True: it never acks, so its unread set grows
    unbounded, and an oldest-first ``LIMIT`` would truncate genuinely-new mail
    out of the window once the backlog exceeds ``limit`` — the watcher would go
    blind exactly when the inbox is busy. Newest-first keeps new arrivals in
    the window regardless of backlog size (its ``seen`` set dedups the rest).

    ``created_after`` restricts the window to messages strictly newer than
    the cursor. Equal timestamps are ordered by row id in the same direction.

    ``forward_window`` is the held-wait / fallback page: ``created_after <
    created_at < created_before``, earliest ``limit`` rows ascending, WITH
    TIES on the timestamp at both the per-address and global limits. Returns
    ``(messages, hidden_count, frontier)``. The default listing is unchanged.

    ``delivery_start`` / ``delivery_stop`` is the v1 snapshot-difference page:
    XID holes and range, ``LIMIT n+1``, consume n RAW. Returns
    ``(messages, hidden_count, next_position, more, raw_count)``.
    """
    delivery = delivery_start is not None
    if delivery and delivery_stop is None:
        raise ValueError("delivery_start requires delivery_stop")
    listen_set = [addr.lower() for addr in listen_set]
    if not listen_set and not sent_to:
        if delivery:
            _, more, nxt = next_delivery_position(
                start=delivery_start, stop=delivery_stop, raw_rows=[],
                limit=limit, stream=delivery_start.stream or "mail",
                context=delivery_start.context or "",
            )
            return [], 0, nxt, more, 0
        if forward_window:
            if created_before is None:
                raise ValueError("forward_window requires created_before")
            return [], 0, forward_page_frontier(0, None, created_before, limit)
        return [], 0
    # ADMIN-ADDR-1: a reader on the bare shared role also receives the
    # DECLARED broadcast form `admin@fleet`. Done here, server-side, so the
    # new form is deliverable to every already-running admin session without
    # waiting on a bridge sweep (a bridge change lands only at the next
    # session start, and admin sessions on quiet boxes live for weeks).
    if expand_addresses and not blocks_alias_expansion():
        listen_set += admin_listen_expansion(listen_set)
        # PROJECT-RENAME-1: a renamed project's old and new names are one
        # mailbox — same read-time reasoning as the admin expansion above.
        listen_set += await expand_listen_set(listen_set)
    # A row outside its address's newest N cannot be in the global newest N.
    # Each address must contribute only once, even when both routes match.
    extra = [] if (delivery or forward_window) else (sent_to or [])
    addresses = list(dict.fromkeys(
        a.strip().lower() for a in (listen_set + extra) if a and a.strip()
    ))
    display_order = "DESC" if newest_first else "ASC"
    read_by = _inbox_read_by_sql(9, scoped=scoped_reader is not None)
    sender_clause = ""
    scope_args = ()
    if scoped_reader is not None or sent_to:
        former_sender = ""
        if sent_to and scoped_reader and not (authz and authz.session_caller):
            former_sender = f"""OR metadata->>'from_principal' IN (
                SELECT alias FROM ({PRINCIPAL_RENAME_ALIASES_SQL}) names WHERE name = $9::text
            )"""
        sender_clause = f"""AND (addr = ANY($10::text[]) OR metadata->>'from_principal' = $9::text
                                 {former_sender})"""
        scope_args = (scoped_reader, listen_set)
    if forward_window and created_before is None and not delivery:
        raise ValueError("forward_window requires created_before")
    # Keep the cursor a range bound even in a cached generic plan.
    after_clause = ""
    after_args: tuple = ()
    if not delivery:
        after_clause = f"AND created_at > ${9 + len(scope_args)}" if created_after is not None else ""
        after_args = (created_after,) if created_after is not None else ()
        if created_before is not None:
            bound = 9 + len(scope_args) + len(after_args)
            after_clause = (after_clause + " " if after_clause else "") + f"AND created_at < ${bound}"
            after_args += (created_before,)
    match = f"""
                    FROM memories
                    WHERE namespace = $1
                      AND scope = $2
                      AND user_id = addr
                      {sender_clause}
                      AND {INBOX_UNARCHIVED_SQL}
                      AND (
                          $7::bool
                          -- Coalescing the text before comparison makes Postgres
                          -- underestimate open mail and sort whole mailboxes.
                          OR {inbox_open_sql("$8")}
                      )
                      AND (
                          NOT $4::bool
                          OR $5::text IS NULL
                          OR NOT COALESCE({read_by}, '[]'::jsonb) ? $5::text
                      )
                      {after_clause}"""
    # Handled verdicts depend on replies outside this mailbox. Apply the
    # limit to surviving asks only after the batched verdict lookup.
    # Forward/v1 pages limit RAW even for unhandled_only; filter after.
    # unhandled_only matches the legacy listing: ASK-class intents only,
    # never open FYIs.
    if unhandled_only:
        intent_param = 9 + len(scope_args) + len(after_args)
        match += f" AND lower(trim(metadata->>'intent')) = ANY(${intent_param}::text[])"
        after_args += (list(ASK_INTENTS),)
    raw_limit = limit if (forward_window or delivery or not unhandled_only) else None
    args = (
        INBOX_NAMESPACE, INBOX_SCOPE, addresses, unread_only, reader_identity,
        raw_limit, include_resolved, INBOX_OPEN,
        *scope_args, *after_args,
    )
    if delivery:
        binds = delivery_bind_args(delivery_start, delivery_stop)
        n1 = limit + 1
        args = list(args)
        args[5] = n1

        def _bind(value):
            args.append(value)
            return f"${len(args)}"

        if delivery_keys is not None:
            match += f" AND key = ANY({_bind(delivery_keys)}::text[])"
        n1_ph = "$6"
        sh_ph = _bind(binds["sh"])
        th_ph = _bind(binds["th"])
        tp_ph = _bind(binds["tp"])
        holes_ph = _bind(binds["holes"])
        seek = ""
        if binds["has_last"]:
            lx_ph = _bind(binds["lx"])
            lid_ph = _bind(binds["lid"])
            seek = (
                f"AND (memories.delivery_xid, memories.id) > "
                f"({lx_ph}::text::xid8, {lid_ph}::bigint)"
            )
        window_sql = _delivery_page_sql(
            match, n1=n1_ph, sh=sh_ph, th=th_ph, tp=tp_ph,
            holes=holes_ph, seek=seek,
        )
        args = tuple(args)
    elif forward_window:
        inner_order = "ORDER BY created_at ASC FETCH FIRST $6 ROWS WITH TIES"
        window_sql = f"""
            SELECT key, value, user_id, metadata, created_at FROM (
                SELECT mail.*
                FROM unnest($3::text[]) AS addresses(addr)
                CROSS JOIN LATERAL (
                    SELECT id, key, value, user_id, metadata, created_at{match}
                    {inner_order}
                ) mail
                ORDER BY created_at ASC
                FETCH FIRST $6 ROWS WITH TIES
            ) page
            ORDER BY created_at ASC, id ASC
            """
    else:
        window_sql = f"""
            SELECT key, value, user_id, metadata, created_at FROM (
                SELECT mail.*
                FROM unnest($3::text[]) AS addresses(addr)
                CROSS JOIN LATERAL (
                    SELECT id, key, value, user_id, metadata, created_at{match}
                    ORDER BY created_at DESC, id DESC
                    LIMIT $6
                ) mail
                ORDER BY created_at DESC, id DESC
                LIMIT $6
            ) recent
            ORDER BY created_at {display_order}, id {display_order}
            """
    pool = await get_pool()
    async with (contextlib.nullcontext(connection) if connection else pool.acquire()) as conn:
        rows = await conn.fetch(window_sql, *args)
        frontier = None
        delivery_next = None
        delivery_more = False
        if delivery:
            consumed, delivery_more, delivery_next = next_delivery_position(
                start=delivery_start, stop=delivery_stop, raw_rows=rows,
                limit=limit, stream=delivery_start.stream or "mail",
                context=delivery_start.context or "",
            )
            rows = consumed
        elif forward_window:
            last_ts = rows[-1]["created_at"] if rows else None
            frontier = forward_page_frontier(len(rows), last_ts, created_before, limit)
        messages = [_row_to_inbox_message(dict(r)) for r in rows]
        await _mark_handled(conn, messages)
        hidden_count = 0
        if unhandled_only:
            asks = {i.lower() for i in ASK_INTENTS}
            messages = [
                m for m in messages
                if m.handled is not True and m.status == INBOX_OPEN
                and (m.intent or "").strip().lower() in asks
            ]
            if not forward_window and not delivery:
                hidden_count = max(0, len(messages) - limit)
                messages = messages[:limit] if newest_first else messages[hidden_count:]
        elif count_hidden and not forward_window and not delivery and len(messages) == limit:
            hidden_count = await conn.fetchval(
                f"""
                SELECT greatest(count(*) - $6::bigint, 0)
                FROM unnest($3::text[]) AS addresses(addr)
                CROSS JOIN LATERAL (SELECT 1 {match}) mail
                """,
                *args,
            )
        # DELIVERY IS STRUCTURAL. `read_by` is a voluntary ack, so it measures
        # whether an agent remembers to be polite — cursor acked 6/6 inbound
        # over 18h while grok acked essentially none, and BOTH were reading
        # and answering. Keying anything on ack produced a false fleet-wide
        # alarm on 2026-08-20. The server, by contrast, KNOWS when it handed a
        # message to a reader: that is this moment, it needs no cooperation,
        # and it cannot be forgotten.
        # NOTE THE LIMIT HONESTLY: delivered means the bytes went into a tool
        # result for that reader. Whether the model attended to them is not
        # observable from here and this field must never be read as "seen".
        if authz and authz.session_caller:
            foreign = [m for m in messages if m.from_principal == authz.name
                       and m.from_child_key_id != str(authz.principal["key_id"])]
            if foreign:
                held = await held_addresses(conn, authz, [m.to for m in foreign], bound_only=True)
                if any(m.to not in held for m in foreign):
                    authz.observe_session("session_sender_mismatch")
        if mark_delivered:
            await _mark_delivered(conn, messages, reader_identity)
    if delivery:
        return messages, hidden_count, delivery_next, delivery_more, len(rows)
    if forward_window:
        return messages, hidden_count, frontier
    return messages, hidden_count


# --- Presence / liveness roster (MSG-4) ----------------------------------
#
# Presence rows reuse the memories table exactly as inbox does — zero schema
# migration:
#   namespace = 'claude-code'          (PRESENCE_NAMESPACE)
#   scope     = 'presence'
#   user_id   = <bare project name>    — the roster grouping key
#   key       = 'presence/<identity>'  — one row per live identity (upserted)
#   metadata  = {provider, state, overlays, channels, last_seen}
#
# State is SELF-REPORTED by the harness (the worker POSTs its transitions);
# engram never scrapes. last_seen staleness is the only server-side signal:
# a session that dies mid-run stops heartbeating and goes stale.

PRESENCE_NAMESPACE = INBOX_NAMESPACE
PRESENCE_SCOPE = "presence"
# Seat-registry constants live here, beside inbox/presence, so the heartbeat
# can refresh a seat row without importing session_registry (which imports
# THIS module — the reverse direction would be circular).
SEAT_SCOPE = "seat"
SEAT_USER_ID = "global"
# LANE-4 death certificates (testimony from the thing that performed the
# kill). Defined HERE, one layer below session_registry, so both the register
# and the roster read one constant without an import cycle (session_registry
# imports from this module, never the reverse).
DEATH_SCOPE = "death"
# WATCH-RENDER-1: the watch-claim constants, moved down here for the SAME
# reason as the two blocks above — the roster has to read a seat's claim
# state, and watch_claim imports THIS module, so the reverse direction would
# be circular. watch_claim re-exports them, so its own callers are unchanged
# and there is still exactly one definition of each.
WATCH_SCOPE = "watch"
WATCH_USER_ID = "global"
# 3 missed ~45s beats. Reviewer-ratified bounds: floor 90 (a hung server
# should not displace everyone), ceiling 180 (a human-noticeable silence).
WATCH_EXPIRY_SECONDS = 150
PRESENCE_STALE_AFTER_SECONDS = 600  # 10 min without a heartbeat → stale

# SEAT-4 retention horizon: a presence row silent this long is dropped from
# the default roster. It is NOT a liveness test and must not be confused with
# one — MSG-8 measured that a busy agent head-down in a long tool call is
# silent in exactly the way a dead one is, which is why no SHORT staleness
# window may ever mark a session dead.
#
# That argument bounds how short a horizon can be. It does not forbid one.
# No tool call runs for two days, so at this scale "silent" and "gone" stop
# being distinguishable in any way that matters, and the cost of the two
# errors is wildly asymmetric: hiding a two-day-silent session that somehow
# lives costs one `include_stale=True`; showing sixteen corpses cost the owner
# the ability to use his own huddle picker at all, because the live sessions
# he needed were buried under dead ones still advertising "running".
#
# Hidden, never deleted — the rows stay queryable, same doctrine as inbox mail.
PRESENCE_RETENTION_SECONDS = 172800  # 48h silent → off the default roster


# Seat-collision detection (grew out of ROST-1): a session nonce is fresh for
# this many seconds. Window ≈ 2.5× the bridge heartbeat interval (120s) — a
# bridge restart mid-session can look like a collision for at most this long.
#
# ⚠️ WHAT THIS CANNOT SEE, stated because the omission is not obvious and a
# peer reasoned from the assumption that it was covered (2026-08-01). Detection
# needs BOTH sessions in the nonce map, and a nonce only lands there via
# `presence_update` — i.e. via the bridge heartbeat, which rides TOOL CALLS.
# The bridge has no background beat, and `_claim_seat` is reachable only from
# that same heartbeat and from `memory_take_seat`.
#
# So SEAT ALLOCATION IS LAZY: a session claims on its FIRST ENGRAM TOOL CALL,
# not at startup. A second session in the same folder that is idle, or busy
# with work that never touches engram, never heartbeats — so it never enters
# the map, and a collision involving it is STRUCTURALLY UNDETECTABLE. Measured
# by Projalpha: this is not a settling window a session passes through, it is
# a state a session can occupy for its entire life.
#
# The detector is therefore sound for what it reports and silent — not
# reassuring — about the lazy case. Do not read "no collision" as "one session
# here". See SEAT-15.
SEAT_COLLISION_WINDOW_SECONDS = 300
# Identities where multiple simultaneous sessions are legitimate role-sharing
# by design (per the two-axis doctrine): never flagged as collisions.
SEAT_EXEMPT_IDENTITIES = {"admin"}


def short_watch_host(host: str | None) -> str | None:
    """X-Engram-Machine is the first DNS label (client.py). Watch keys and
    status must use the same form: a FQDN listen-set host and the short
    header are one box. Without this, claim keyed the FQDN suffix while
    status filtered on the short name, so the box read unheld while claim
    said held (WATCH-RECLAIM-1)."""
    h = (host or "").strip().lower()
    if not h:
        return None
    return h.split(".", 1)[0] or None


def watch_host_of(seat: str, listen_set: list[str] | None,
                  host: str | None = None) -> str | None:
    """The box a SHARED-role watcher serves, read from what it listens on.

    WATCH-ADMIN-SEAT-1: `admin` is one seat name worn on every box, so a
    watch claim keyed by seat alone let ONE box's watcher hold the wake
    stream for the whole fleet; every other admin deferred forever while
    reading COVERED (measured 2026-10-14: admin@hostb deaf behind
    admin@hosta's claim). The listen set already names the box
    (`machine:<host>`, `<seat>@<host>`) and every deployed bridge sends it,
    so the host is derived server-side — no bridge sweep. `<seat>@fleet` is a
    fleet-wide address, never a host. The explicit `host` field is a
    fallback only: what the watcher HEARS decides. Lives here, not in
    watch_claim, because the rosters fold per-box claims and cannot import
    that module (cycle).
    """
    for a in listen_set or []:
        a = (a or "").strip().lower()
        if a.startswith("machine:") and a[8:]:
            return short_watch_host(a[8:])
    for a in listen_set or []:
        a = (a or "").strip().lower()
        if a.startswith(seat + "@"):
            h = a[len(seat) + 1:]
            if h and h != "fleet":
                return short_watch_host(h)
    return short_watch_host(host)


def _beat_age(w: dict) -> float:
    """Seconds since a folded watch entry's last beat; +inf when unknown."""
    lb = w.get("last_beat")
    if not lb:
        return float("inf")
    try:
        t = datetime.fromisoformat(str(lb).replace("Z", "+00:00"))
        if t.tzinfo is None:
            t = t.replace(tzinfo=timezone.utc)
        return (datetime.now(timezone.utc) - t).total_seconds()
    except ValueError:
        return float("inf")


def fold_shared_watches(watch_by_seat: dict[str, dict],
                        metas: dict[str, dict]) -> dict[str, dict]:
    """Roster view of a shared role's per-box watch claims.

    Claims for a shared role are keyed `<seat>@<host>` (one per box) and, for
    watchers that claimed before WATCH-ADMIN-SEAT-1 deployed, `<seat>`. The
    roster has ONE entry for the role, so it gets the fold: `by_host` maps
    each box to its own state, and the role-level `state` is `claimed` only
    when every box with a claim is claimed — an expired claim must remain visible
    alongside fresh claims, which is the bug this replaces. ``metas``
    maps the same keys to the claim metadata (for a pre-fix row's host).
    """
    for seat in SEAT_EXEMPT_IDENTITIES:
        by_host: dict[str, dict] = {}
        for k in [k for k in watch_by_seat
                  if k == seat or k.startswith(seat + "@")]:
            w = watch_by_seat.pop(k)
            h = (k.split("@", 1)[1] if "@" in k else
                 watch_host_of(seat, (metas.get(k) or {}).get("listen_set"),
                               (metas.get(k) or {}).get("host"))) or "unknown"
            # A claim silent past the presence-stale window belongs to a box
            # whose admin session is gone (wrapped, rebooted): no live admin
            # there to own the stream. Counting it pinned the role at `expired`
            # forever after one box wrapped (measured 2026-10-14 23:27Z).
            if w["state"] != "claimed" and _beat_age(w) > PRESENCE_STALE_AFTER_SECONDS:
                continue
            # A box's lingering pre-fix row (expired) must not mask its
            # new per-host one (claimed).
            if h not in by_host or w["state"] == "claimed":
                by_host[h] = w
        if by_host:
            states = {w["state"] for w in by_host.values()}
            watch_by_seat[seat] = {
                "state": "claimed" if states == {"claimed"} else "expired",
                "by_host": by_host,
            }
    return watch_by_seat

# MSG-5/SEAT-7: a watcher beat is fresh for this long. Window ≈ 6.6× the
# watcher's 45s poll interval, so a slow poll or one dropped request never
# reads as a dead ear.
WATCHER_STALE_AFTER_SECONDS = 300


def _fresh_sessions(
    md: dict, now: datetime, superseded: set[str] | None = None
) -> dict:
    """Return the still-fresh entries of a presence row's nonce map.

    SEAT-12: a nonce that has been DISPLACED from its seat is not a rival, it
    is a corpse. Without that distinction the detector fired on every restart
    — the dead predecessor stayed inside the freshness window for five minutes
    and got counted as a second live session, so a session that had merely
    been restarted was reported as a seat collision. The code carried a
    comment conceding it, because until SEAT-9 recorded `superseded_nonces`
    nothing could tell a corpse from a rival.
    """
    superseded = superseded or set()
    fresh = {}
    for nonce, info in (md.get("sessions") or {}).items():
        if nonce in superseded:
            continue
        try:
            seen = datetime.fromisoformat(info.get("last_seen"))
        except (TypeError, ValueError):
            continue
        if (now - seen).total_seconds() < SEAT_COLLISION_WINDOW_SECONDS:
            fresh[nonce] = info
    return fresh


def _superseded_from_seat(md: dict | str | None) -> set[str]:
    """The displaced-nonce set recorded on a seat row by SEAT-9's one-way door."""
    if not md:
        return set()
    if isinstance(md, str):
        try:
            md = json.loads(md)
        except (TypeError, ValueError):
            return set()
    raw = md.get("superseded_nonces") or []
    return {n for n in raw if isinstance(n, str)}


async def presence_update(
    identity: str,
    project: str,
    state: str,
    provider: str | None = None,
    overlays: list[str] | None = None,
    channels: list[str] | None = None,
    session_nonce: str | None = None,
    host: str | None = None,
    activity: bool = True,
) -> dict | None:
    """Upsert this identity's presence row (self-reported heartbeat).

    Returns a collision dict ({"live_sessions": n, "providers": [...]}) when
    more than one live session (distinct fresh nonces) is heartbeating this
    identity and the identity is not an exempt shared role — the "two bodies,
    one seat" misconfiguration. None otherwise.

    First insert embeds a small search text (column is NOT NULL); subsequent
    heartbeats update only value/metadata — no re-embedding on every beat.
    """
    identity = identity.lower()
    project = project.lower()
    if not provider or not provider.strip():
        provider = "unknown"
    key = f"presence/{identity}"
    pool = await get_pool()
    async with pool.acquire() as conn, conn.transaction():
        # SEAT-8: refresh and lock the seat before locking presence, in the same
        # order as release and death certification. A heartbeat must merge
        # into the nonce map after any preceding retirement has committed.
        seat_row = await conn.fetchrow(
            """
            UPDATE memories SET last_used_at = NOW()
            WHERE namespace = $1 AND scope = $2 AND user_id = $3
              AND project = $4 AND key = $5
            RETURNING metadata
            """,
            PRESENCE_NAMESPACE, SEAT_SCOPE, SEAT_USER_ID,
            project, f"seat/{identity}",
        )
        prior = await conn.fetchrow(
            """
            SELECT metadata FROM memories
            WHERE namespace = $1 AND scope = $2 AND user_id = $3 AND key = $4
            FOR UPDATE
            """,
            PRESENCE_NAMESPACE, PRESENCE_SCOPE, project, key,
        )
        now = datetime.now(timezone.utc)
        prior_md = {}
        if prior and prior["metadata"]:
            prior_md = prior["metadata"]
            if isinstance(prior_md, str):
                prior_md = json.loads(prior_md)
        # SEAT-12: nonces this identity's seat has already displaced are
        # corpses, not rivals. Read them here so the collision check below
        # cannot count a restarted session's dead predecessor as a second live
        # session — the false positive that fired on EVERY restart.
        staged_md = seat_row["metadata"] if seat_row is not None else None
        superseded = _superseded_from_seat(seat_row["metadata"] if seat_row else None)
        # Merge this beat into the pruned nonce map. Legacy clients (no nonce)
        # don't participate in collision tracking but keep normal presence.
        sessions = _fresh_sessions(prior_md, now, superseded)
        # T2 (succession ≠ collision): SEAT-12 filters displaced nonces on
        # READ, but this insert ran unconditionally — so a displaced
        # predecessor's own dying-tail beat re-added itself to the map, and
        # a clean succession oscillated into a 2-live collision flag for as
        # long as the old bridge kept beating (measured live 2026-08-18:
        # the successor obeyed the banner and minted an ordinal to escape a
        # corpse). A displaced nonce is a corpse at the WRITE door too.
        if session_nonce and session_nonce not in superseded:
            sessions[session_nonce] = {
                "last_seen": now.isoformat(),
                "provider": provider,
                "state": state,
                # PRES-2: host rides the per-session entry too — the shared
                # admin role is ONE row for potentially several boxes, so a
                # single top-level host would be "last beater wins"; the nonce
                # map is where multi-box truth lives (hosts_seen on the roster).
                "host": host,
            }
        metadata = {
            "kind": "presence",
            "provider": provider,
            "state": state,
            "overlays": overlays or [],
            # Step 18 (#channels rip): subscriptions are no longer persisted.
            # The PARAM stays accepted — deployed bridges still send it — but
            # the stored value is always empty; the wire FIELD survives so
            # deployed roster readers keep parsing (removing a served field is
            # the WIRE-1 breakage class).
            "channels": [],
            "last_seen": now.isoformat(),
            # PRES-2: a host never changes for a live session, so a legacy
            # beat (no host) must not wipe one a newer client recorded —
            # carry forward rather than overwrite-with-None (MSG-9 rule).
            # EXCEPT shared exempt roles (admin): one row, many boxes — a
            # dead session's stamp carried forward becomes a live lie
            # (measured in the wild 2026-08-17, ~30min after being flagged:
            # a dead hostb codex session's host survived on beats from a
            # hostless MacBook desktop). For shared rows, hosts_seen (per
            # live nonce) is the ONLY honest host source; the row level
            # stays None so it can never outlive its session.
            "host": (None if identity in SEAT_EXEMPT_IDENTITIES
                     else host or prior_md.get("host")),
            "sessions": sessions,
            # LAST-SPOKE-IS-THE-WATCHER-1. `last_used_at` is written by BOTH
            # this beat and the watcher's (presence_watcher_beat refreshes it
            # deliberately, so a session head-down on long work is not aged
            # out). The consequence is that the column a reader takes for
            # AGENT activity also reports WATCHER liveness, and the two are
            # indistinguishable afterwards.
            #
            # That cost something real on 2026-09-22: five agents whose last
            # turn had failed ten hours earlier all read "spoke seconds ago",
            # and I used it to tell the owner his stalled team was fine. He
            # disproved it from a screenshot of the agent's own failed turn.
            #
            # This field is written ONLY here — on a real tool call, by the
            # agent's own bridge. The watcher's beat merges a single key with
            # jsonb_set and cannot touch it. So it answers the question the
            # other column only appears to: when did this AGENT last act.
            #
            # AGENT-ACTIVE-1 (same day): the watcher was not the only forger.
            # The BRIDGE's own keep-alive timer beats here every 120s, so an
            # idle agent — even one out of allowance — read "active 1 min ago"
            # forever. Only a beat riding a real tool call (activity=True)
            # stamps it; a timer beat carries the prior value forward.
            "agent_last_active": (now.isoformat() if activity
                                  else prior_md.get("agent_last_active")),
        }
        # MSG-9: this write REPLACES metadata wholesale, so any field owned by
        # another writer must be carried forward explicitly or it is destroyed.
        #
        # `watcher_last_seen` is written by the WATCHER (presence_watcher_beat,
        # which merges with jsonb_set and so never had the reciprocal problem).
        # Because this beat rides TOOL CALLS while the watcher polls on its own
        # timer, an ACTIVE session overwrote the field far more often than the
        # watcher restored it — so `watcher_alive` read null for exactly the
        # sessions doing the most work, and a busy session advertised itself as
        # NOT LISTENING. That is the inversion MSG-5 exists to prevent, and it
        # matters because watcher liveness is the ONE death signal that does not
        # degrade when a session is head-down (SEAT-4/MSG-8).
        #
        # GENERATIONAL GUARD (2026-07-27, after a power outage falsified the
        # first version within four hours): carry it forward only WITHIN A
        # GENERATION. `watcher_last_seen` describes the process that armed that
        # watcher. It survives on a row the NEXT generation reclaims through
        # SEAT-9 continuity, so after a restart the dead generation's evidence
        # was being attributed to the live one — a fact about process N served
        # as a fact about process N+1.
        #
        # The generational fact is the NONCE, not a clock. A timestamp
        # comparison ("is the watcher beat older than this beat") would work in
        # the window observed and depends on clocks being sane across a boot —
        # which is the one moment they least are, and the exact moment this
        # fires. A nonce absent from the prior map is a process we have not
        # seen before: a new generation, whose watcher has said nothing yet.
        #
        # Dropping the field yields None (NO BASIS), never False (dead) — the
        # three-valued discipline holds, and the new generation's own watcher
        # restores truth on its next poll. Only a LIVE session's beat can clear
        # it, so a genuine corpse (no beats at all) keeps its last watcher beat
        # on the row, correctly attributed, for consumers to judge.
        #
        # Legacy clients send no nonce and cannot be generation-checked; they
        # keep the unconditional carry-forward, i.e. today's behaviour.
        prior_sessions = prior_md.get("sessions") or {}
        new_generation = bool(session_nonce) and session_nonce not in prior_sessions
        watcher_seen = prior_md.get("watcher_last_seen")
        if watcher_seen and not new_generation:
            metadata["watcher_last_seen"] = watcher_seen
        # REVOCATION, and note it is by OMISSION: `metadata` is built fresh, so
        # a prior `farewell_at` is dropped unless deliberately carried forward,
        # and a heartbeat is the strongest possible evidence of life. Stated
        # explicitly because it currently works by construction, and the next
        # person to "fix" this by carrying the whole prior dict forward would
        # silently resurrect every farewell the session had already disproved.
        value = f"{identity} [{provider}] {state} on {project}"
        # Heartbeat timestamp rides last_used_at (no updated_at column).
        updated = await conn.execute(
            """
            UPDATE memories
            SET value = $1, metadata = $2::jsonb, last_used_at = NOW()
            WHERE namespace = $3 AND scope = $4 AND user_id = $5 AND key = $6
            """,
            value, json.dumps(metadata),
            PRESENCE_NAMESPACE, PRESENCE_SCOPE, project, key,
        )
        if updated == "UPDATE 0":
            embedding = await embed(value)
            await conn.execute(
                """
                INSERT INTO memories
                    (namespace, key, value, scope, user_id, tags, tags_search,
                     embedding, search_text, expires_at, metadata)
                VALUES ($1, $2, $3, $4, $5, '', '', $6, $7, NULL, $8::jsonb)
                ON CONFLICT (namespace, key, scope, user_id, project) DO UPDATE
                    SET value = EXCLUDED.value, metadata = EXCLUDED.metadata,
                        last_used_at = NOW()
                """,
                PRESENCE_NAMESPACE, key, value, PRESENCE_SCOPE, project,
                embedding, value, json.dumps(metadata),
            )
    if staged_md is not None:
        from server.request_logging import report_observed_seat
        report_observed_seat(identity, metadata=staged_md)
    if len(sessions) > 1 and identity not in SEAT_EXEMPT_IDENTITIES:
        providers = sorted({(i.get("provider") or "unknown") for i in sessions.values()})
        return {"live_sessions": len(sessions), "providers": providers}
    return None


async def presence_watcher_beat(identity: str, project: str) -> bool:
    """Record that this identity's inbox WATCHER is alive (MSG-5, SEAT-7).

    A session's liveness and its ability to HEAR are different properties. The
    bridge heartbeat rides tool calls, so it proves activity; the watcher polls
    on its own timer and lives exactly as long as the session, so it proves
    existence — and it is the only process whose presence means mail will
    actually wake somebody. A session that never armed one is fully addressable
    and permanently silent, which today is indistinguishable from "not read
    yet."

    Deliberately a NARROW write, not a second presence_update:

    * It must not join the nonce map. The watcher shares its session's
      identity, so a nonce here would read as a second live session and
      false-flag the very seat collision SEAT-3 exists to detect.
    * It must not write state/provider/overlays/channels. Those are the
      session's to report; a watcher beat carrying a default would silently
      revert an ``awaiting-input`` session to ``running``.
    * It must not INSERT. No presence row means the session has never
      heartbeated, and inventing one from a watcher would conjure a session
      that does not exist. Returns False in that case.

    It DOES refresh ``last_used_at`` on both presence and seat rows, which is
    the SEAT-7 fix: liveness stops being a proxy for tool activity, so a
    session working uninterrupted for hours no longer ages into reclaimable
    while it is alive and listening.
    """
    identity = identity.lower()
    project = project.lower()
    now = datetime.now(timezone.utc)
    key = f"presence/{identity}"
    pool = await get_pool()
    async with pool.acquire() as conn:
        # jsonb_set merges into the existing metadata, so everything the
        # session reported survives untouched.
        # REVOCATION (2026-08-01): a beat here is evidence of life, and any
        # evidence of life VOIDS a farewell — hence the `- 'farewell_at'`.
        #
        # Without it a wrong farewell is silent AND permanent: the session it
        # libelled cannot correct the record, because being unheard is the
        # premise of the mistake.
        #
        # ⚠️ HOW FAR THIS ACTUALLY GETS — corrected 2026-08-01 after Projalpha
        # read the code rather than this comment, which had claimed revocation
        # heals "the moment a re-armed watcher or the session itself speaks".
        # VERIFIED, and BOTH of those speakers are absent in the case that
        # matters most:
        #   · The watcher cannot re-arm. It sends the farewell and exits on the
        #     same branch (inbox_wait.py), and arming happens at session start —
        #     which, by hypothesis, did not happen.
        #   · An IDLE session never speaks. The bridge has no background beat
        #     at all (no create_task, no timer); every heartbeat rides a tool
        #     call. A session that is alive and idle emits nothing.
        # So revocation reliably heals only a session that goes on to DO WORK —
        # which is the population LEAST likely to be falsely declared dead,
        # because a busy session's process is plainly there.
        #
        # Partial mitigation, stated as a fact and not a defence: when the
        # watcher is harness-managed, its exit is itself reported to the
        # session, which typically provokes the tool call that heals the row.
        # That covers harness-armed sessions and NOT a bare-shell watcher, so
        # it narrows the gap without closing it.
        #
        # This comment previously described the property we wanted. Prose one
        # layer above what the code does is the exact failure our own huddle
        # doc committed, and an unmitigated residual DOCUMENTED AS MITIGATED is
        # worse than a small residual honestly labelled. See SEAT-13.
        updated = await conn.execute(
            """
            UPDATE memories
            SET metadata = jsonb_set(
                    COALESCE(metadata, '{}'::jsonb) - 'farewell_at',
                    '{watcher_last_seen}', to_jsonb($1::text), true
                ),
                last_used_at = NOW()
            WHERE namespace = $2 AND scope = $3 AND user_id = $4 AND key = $5
            """,
            now.isoformat(),
            PRESENCE_NAMESPACE, PRESENCE_SCOPE, project, key,
        )
        if updated == "UPDATE 0":
            return False
        seat_row = await conn.fetchrow(
            """
            UPDATE memories SET last_used_at = NOW()
            WHERE namespace = $1 AND scope = $2 AND user_id = $3
              AND project = $4 AND key = $5
            RETURNING metadata
            """,
            PRESENCE_NAMESPACE, SEAT_SCOPE, SEAT_USER_ID,
            canonical_project(project) if settings.inbox_authz_mode != "off" else project,
            f"seat/{identity}",
        )
        staged_md = seat_row["metadata"] if seat_row is not None else None
    if staged_md is not None:
        from server.request_logging import report_observed_seat
        report_observed_seat(identity, metadata=staged_md)
    return True


async def presence_farewell(identity: str, project: str,
                            authz: Decision | None = None,
                            session_nonce: str | None = None) -> bool:
    """Record that a watcher OBSERVED this session's process exit.

    Narrow, like presence_watcher_beat, and for the same reasons: merges with
    jsonb_set so nothing the session reported is clobbered, and REFUSES TO
    INSERT — no presence row means no session ever heartbeated here, and
    conjuring one from a farewell would invent a session in order to declare
    it dead.

    Deliberately does NOT touch last_used_at. A farewell is news about the
    session, not evidence that anything is alive at this address; refreshing
    the clock would extend the very lease the farewell exists to shorten.

    Keyed by SESSION, not only by name (SEND-ADVISORY-STALE-1): the stamp
    records which incarnation died. If the seat already names a different
    occupant, this goodbye is about a predecessor and must not libel the
    successor.

    ⚠️ The asymmetry is the whole design. A farewell RECEIVED is evidence of
    death. A farewell NOT received is evidence of NOTHING — a watcher that was
    killed itself sends nothing, and so does a machine that lost power. Any
    code that reads absence as a signal has rebuilt the 600-second window under
    a better name.
    """
    refuse_mutation(authz.principal if authz else None)
    identity = identity.lower()
    project = project.lower()
    reported = (session_nonce or "").strip() or None
    now = datetime.now(timezone.utc)
    pool = await get_pool()
    checking = bool(authz and authz.checking)
    async with pool.acquire() as conn, (conn.transaction() if checking else contextlib.nullcontext()):
        if checking:
            await lock_names(conn, "seat", [identity])
        seat_row = await conn.fetchrow(
            """
            SELECT metadata FROM memories
            WHERE namespace = $1 AND scope = $2 AND project = $3 AND key = $4
            """,
            INBOX_NAMESPACE, SEAT_SCOPE, canonical_project(project), f"seat/{identity}",
        )
        if seat_row is None:
            seat_row = await conn.fetchrow(
                """
                SELECT metadata FROM memories
                WHERE namespace = $1 AND scope = $2 AND project = $3 AND key = $4
                """,
                INBOX_NAMESPACE, SEAT_SCOPE, project, f"seat/{identity}",
            )
        if authz and authz.checking and not authz.admin:
            smd = seat_row["metadata"] if seat_row else None
            if isinstance(smd, str):
                smd = json.loads(smd)
            owner = (smd or {}).get("claimant_principal")
            if not authz.name or owner != authz.name:
                authz.refuse("seat_claimant_required", identity, site="farewell.claimant")
        presence = await conn.fetchrow(
            """
            SELECT metadata FROM memories
            WHERE namespace = $1 AND scope = $2 AND user_id = $3 AND key = $4
            """,
            PRESENCE_NAMESPACE, PRESENCE_SCOPE, project, f"presence/{identity}",
        )
        if presence is None:
            return False
        pmd = presence["metadata"] or {}
        if isinstance(pmd, str):
            pmd = json.loads(pmd)
        if not reported:
            sessions = pmd.get("sessions") or {}
            if isinstance(sessions, dict) and len(sessions) == 1:
                reported = next(iter(sessions))
        smd = seat_row["metadata"] if seat_row else None
        if isinstance(smd, str):
            smd = json.loads(smd)
        seat_nonce = ((smd or {}).get("session_nonce") or "").strip() or None
        if seat_nonce and reported and seat_nonce != reported:
            return False
        # Merge only the farewell keys. Never write back the blob we read —
        # a heartbeat can update `sessions`/`last_seen` between the occupant
        # check and this UPDATE (SEND-ADVISORY-STALE-1 F1).
        if reported:
            updated = await conn.execute(
                """
                UPDATE memories
                SET metadata = COALESCE(metadata, '{}'::jsonb)
                    || jsonb_build_object(
                           'farewell_at', $1::text,
                           'farewell_nonce', $2::text)
                WHERE namespace = $3 AND scope = $4 AND user_id = $5 AND key = $6
                """,
                now.isoformat(), reported,
                PRESENCE_NAMESPACE, PRESENCE_SCOPE, project,
                f"presence/{identity}",
            )
        else:
            updated = await conn.execute(
                """
                UPDATE memories
                SET metadata = (COALESCE(metadata, '{}'::jsonb) - 'farewell_nonce')
                    || jsonb_build_object('farewell_at', $1::text)
                WHERE namespace = $2 AND scope = $3 AND user_id = $4 AND key = $5
                """,
                now.isoformat(),
                PRESENCE_NAMESPACE, PRESENCE_SCOPE, project,
                f"presence/{identity}",
            )
    return updated != "UPDATE 0"


def _watcher_state(md: dict, now: datetime) -> tuple[bool | None, datetime | None]:
    """Three-valued listening state for a presence row.

    Follows the same discipline Projalpha applies to its process-ancestry
    field, so the two sources answer with one vocabulary:

      True   a watcher beat within the freshness window — mail will wake it.
      False  a watcher HAS beaten for this identity before and has since gone
             quiet. Silence is only evidence once there was a signal to lose.
      None   no watcher has ever beaten here — no basis. An older watcher
             build, or a session that never armed one. NEVER coerce None to
             False: absent is not dead, and that conflation is what let a live
             session's address be taken in the first place.
    """
    raw = md.get("watcher_last_seen")
    if not raw:
        return None, None
    try:
        seen = datetime.fromisoformat(raw)
    except (TypeError, ValueError):
        return None, None
    return (now - seen).total_seconds() < WATCHER_STALE_AFTER_SECONDS, seen


async def _death_by_seat(conn, project: str | None) -> dict[str, dict]:
    """Latest LANE-4 death certificate per seat name, for a project (or all).

    Indexed by the SEAT the cert names — the roster is keyed by identity, so
    that is the only join it has. A reused name's OLD holder's cert is made
    harmless not here but by the life-after rule in `_death_for`: any beat at
    that name after died_at voids it (same rule the address register applies,
    REG-DEATH-1). Latest died_at wins when a name has several certs.
    """
    rows = await conn.fetch(
        """
        SELECT metadata FROM memories
        WHERE namespace = $1 AND scope = $2 AND user_id = $3
          AND ($4::text IS NULL OR project = $4)
        """,
        PRESENCE_NAMESPACE, DEATH_SCOPE, SEAT_USER_ID,
        project.lower() if project else None,
    )
    out: dict[str, dict] = {}
    for r in rows:
        md = r["metadata"] or {}
        if isinstance(md, str):
            md = json.loads(md)
        seat = (md.get("seat") or "").strip().lower()
        if not seat:
            continue
        prior = out.get(seat)
        if not prior or (md.get("died_at") or "") > (prior.get("died_at") or ""):
            out[seat] = {
                "died_at": md.get("died_at"),
                "cause": md.get("cause"),
                "graceful": md.get("graceful"),
                "certified_by": md.get("certified_by"),
                "session_nonce": md.get("session_nonce"),
            }
    return out


def _as_aware(value) -> datetime | None:
    """Parse a datetime or ISO string; None if missing or unparseable."""
    if value is None:
        return None
    if isinstance(value, datetime):
        t = value
    else:
        try:
            t = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
        except (TypeError, ValueError):
            return None
    if t.tzinfo is None:
        t = t.replace(tzinfo=timezone.utc)
    return t


def watch_claim_is_fresh(metadata: dict, now: datetime) -> bool:
    last_beat = _as_aware(metadata.get("last_beat"))
    return last_beat is not None and last_beat >= now - timedelta(seconds=WATCH_EXPIRY_SECONDS)


def watch_coverage(metadata: dict | None, now: datetime) -> str:
    """Classify wake coverage from a claim and its independent reader observation."""
    md = metadata or {}
    fresh_after = now - timedelta(seconds=WATCH_EXPIRY_SECONDS)
    if not watch_claim_is_fresh(md, now):
        return "uncovered"
    observed_at = _as_aware(md.get("reader_observed_at"))
    attached = md.get("reader_attached")
    if observed_at is None or min(observed_at, now) < fresh_after or not isinstance(attached, bool):
        return "unknown"
    return "covered" if attached else "uncovered"


def _death_for(ident: str, death_by_seat: dict[str, dict],
               *evidence_of_life) -> dict | None:
    """The certificate for this identity, unless something LIVED after it.

    Life-after-death voids the cert (not bare liveness — a beat BEFORE
    died_at is the session that then died). Each arg in evidence_of_life is
    a datetime or None: the presence row's last beat, the watcher's last
    beat. An unparseable died_at keeps the cert (facts kept, never dropped
    for shape).
    """
    death = death_by_seat.get(ident)
    if not death:
        return None
    try:
        died = datetime.fromisoformat(str(death.get("died_at")))
        if died.tzinfo is None:
            died = died.replace(tzinfo=timezone.utc)
    except (TypeError, ValueError):
        return death
    for t in evidence_of_life:
        if t is not None and t > died:
            return None
    return death


async def roster_directory(policy: Decision, team_addresses: list[str]) -> tuple[list[dict], list[dict]]:
    from server.auth import is_owner_relay
    from server.services.session_registry import SEAT_LIVE_SECONDS, _cert_is_for_this_occupant

    pool = await get_pool()
    async with pool.acquire() as conn, conn.transaction(isolation="repeatable_read", readonly=True):
        seats = await conn.fetch(
            """
            SELECT key, metadata, created_at, last_used_at
            FROM memories
            WHERE namespace = $1 AND scope = $2 AND user_id = $3
              AND last_used_at >= NOW() - make_interval(secs => $4)
            """,
            PRESENCE_NAMESPACE, SEAT_SCOPE, SEAT_USER_ID, SEAT_LIVE_SECONDS,
        )
        seated = set()
        seated_principal_ids = set()
        for seat in seats:
            metadata = seat["metadata"] or {}
            if isinstance(metadata, str):
                metadata = json.loads(metadata)
            if _cert_is_for_this_occupant(seat, exact_nonce=True):
                if _as_aware(metadata["death_certified_at"]) >= seat["last_used_at"]:
                    continue
            if claimant_id := metadata.get("claimant_principal_id"):
                seated_principal_ids.add(claimant_id)
            else:
                seated.add(metadata.get("claimant_principal") or seat["key"].removeprefix("seat/"))

        candidates = await conn.fetch(
            """
            SELECT role AS address, 'role' AS kind, holder FROM address_roles
            UNION ALL
            SELECT name, 'mailbox', name FROM principals
            WHERE active AND NOT is_admin AND name <> ALL($1::text[])
              AND id::text <> ALL($3::text[])
            UNION ALL
            SELECT team.address, 'team',
                   COALESCE(role.holder, split_part(team.address, '@', 1))
            FROM unnest($2::text[]) AS team(address)
            LEFT JOIN address_roles role ON role.role = split_part(team.address, '@', 1)
            ORDER BY address, kind
            """,
            sorted(seated | settings.service_sender_names), team_addresses, sorted(seated_principal_ids),
        )
        addresses = [row["address"] for row in candidates]
        if policy.mode == "enforce" or is_owner_relay(policy.principal):
            allowed = await held_addresses(conn, policy, addresses)
        else:
            allowed = set(addresses)

        visible = dict.fromkeys((row["address"], row["holder"]) for row in candidates)
        activity = await conn.fetch(
            """
            SELECT candidate.address, candidate.holder, mail.latest AS last_mail_at,
                   signal.latest AS last_read_at,
                   COALESCE(mail.latest >= NOW() - INTERVAL '30 days', false)
                       OR signal.live AS has_mailbox
            FROM unnest($1::text[], $2::text[]) AS candidate(address, holder)
            CROSS JOIN LATERAL (
                SELECT max(created_at) AS latest FROM memories
                WHERE namespace = $3 AND scope = $4 AND user_id = candidate.address
            ) mail
            CROSS JOIN LATERAL (
                SELECT max(last_polled_at) AS latest,
                       COALESCE(bool_or(revoked_at IS NULL), false) AS live
                FROM mail_signal
                WHERE address = candidate.address AND principal = candidate.holder
            ) signal
            """,
            [address for address, _ in visible], [holder for _, holder in visible],
            INBOX_NAMESPACE, INBOX_SCOPE,
        )

    by_mailbox = {(row["address"], row["holder"]): row for row in activity}
    team = {}
    directory = []
    for candidate in candidates:
        row = by_mailbox.get((candidate["address"], candidate["holder"]))
        if candidate["kind"] == "mailbox" and (row is None or not row["has_mailbox"]):
            continue
        entry = {
            "address": display_address(candidate["address"]),
            "holder": display_address(candidate["holder"]),
            "last_mail_at": row["last_mail_at"] if row and candidate["address"] in allowed else None,
        }
        if candidate["kind"] == "team":
            team[candidate["address"]] = entry
        else:
            directory.append({
                **entry,
                "kind": candidate["kind"],
                "last_read_at": row["last_read_at"] if row and candidate["address"] in allowed else None,
            })
    shown_team = {entry["address"] for entry in team.values()}
    team_holders = {entry["holder"] for entry in team.values()}
    return [team[address] for address in team_addresses], [
        entry for entry in directory
        if entry["address"] not in shown_team
        and (entry["kind"] != "mailbox" or entry["holder"] not in team_holders)
    ]


async def roster_list(
    project: str | None = None,
    channel: str | None = None,
    include_done: bool = False,
    include_expired: bool = False,
) -> list[dict]:
    """Who is on a project (or channel, or the whole box) and in what state.

    Returns entry dicts sorted freshest-first. Staleness is annotated, never
    deleted — a stale 'running' entry means the session likely died mid-run.
    """
    pool = await get_pool()
    async with pool.acquire() as conn:
        rows = await conn.fetch(
            """
            SELECT key, value, user_id, metadata, last_used_at
            FROM memories
            WHERE namespace = $1 AND scope = $2
              AND ($3::text IS NULL OR user_id = $3)
            ORDER BY last_used_at DESC
            """,
            PRESENCE_NAMESPACE, PRESENCE_SCOPE,
            project.lower() if project else None,
        )
        # SEAT-12: same displaced-nonce exclusion the heartbeat applies, so the
        # roster and the presence response cannot disagree about whether an
        # identity is colliding. One query for every seat in scope rather than
        # one per entry.
        seat_rows = await conn.fetch(
            """
            SELECT key, project, metadata, metadata->>'assigned_by' AS assigned_by,
                   metadata->>'claimant_principal' AS claimant_principal
            FROM memories
            WHERE namespace = $1 AND scope = $2 AND user_id = $3
              AND ($4::text IS NULL OR project = $4)
            """,
            PRESENCE_NAMESPACE, SEAT_SCOPE, SEAT_USER_ID,
            project.lower() if project else None,
        )
        # Dead-shows-dead (2026-08-21): the spawner's certificate is the ONE
        # death signal this roster's own docstring says to trust ("whatever
        # spawned the session observes a termination rather than inferring
        # one") — and until now the roster never read it. AB had been posting
        # certs for every stop; the list still said "running".
        death_by_seat = await _death_by_seat(conn, project)
        # WATCH-RENDER-1 (2026-08-23): the watch CLAIM, batched like every
        # other signal here. A BEAT and a CLAIM are two different facts and
        # this roster carried only the first — so a seat whose wake stream
        # nobody owns rendered identically to a covered one. The retired
        # arm-your-own watcher beats without ever claiming, which is exactly
        # that case: measured on a live hub-spawned Cursor seat that read
        # "watcher beat recently" here while its own status line read NOT
        # COVERED, at the same instant. Two surfaces, two confident answers,
        # one wrong — and two agents reached opposite conclusions from them
        # inside twenty minutes.
        #
        # This query reports claim ownership for the roster.
        watch_rows = await conn.fetch(
            """
            SELECT substr(key, 7) AS seat,
                   metadata,
                   (metadata->>'last_beat')::timestamptz
                       >= NOW() - make_interval(secs => $4) AS fresh
            FROM memories
            WHERE namespace = $1 AND scope = $2 AND user_id = $3
              AND key LIKE 'watch/%'
            """,
            PRESENCE_NAMESPACE, WATCH_SCOPE, WATCH_USER_ID,
            WATCH_EXPIRY_SECONDS,
        )
    assignments = {
        (r["project"], r["key"].removeprefix("seat/")): r["assigned_by"]
        for r in seat_rows if r["assigned_by"]
    }
    superseded_by_ident = {
        r["key"].removeprefix("seat/"): _superseded_from_seat(r["metadata"])
        for r in seat_rows
    }
    claimants = {
        (r["project"], r["key"].removeprefix("seat/")): r["claimant_principal"]
        for r in seat_rows if r["claimant_principal"]
    }
    assistants = set(settings.assistant_names)
    # Claim ownership for the roster: claimed = a holder
    # beating inside the window; expired = a holder that went silent past it;
    # ABSENT = unheld, supplied at the point of use so "no row" and "stale
    # row" stay distinguishable. `unheld` is never a death verdict — a
    # session can legitimately run unheld (store unreachable at arm time).
    watch_by_seat: dict[str, dict] = {}
    watch_metas: dict[str, dict] = {}
    for wr in watch_rows:
        wmd = wr["metadata"]
        if isinstance(wmd, str):
            wmd = json.loads(wmd)
        wmd = wmd or {}
        watch_by_seat[wr["seat"]] = {
            "state": "claimed" if wr["fresh"] else "expired",
            "armed_by": wmd.get("armed_by"),
            "last_beat": wmd.get("last_beat"),
        }
        watch_metas[wr["seat"]] = wmd
    fold_shared_watches(watch_by_seat, watch_metas)
    now = datetime.now(timezone.utc)
    entries = []
    for r in rows:
        md = r["metadata"] or {}
        if isinstance(md, str):
            md = json.loads(md)
        # No default. A row whose metadata says nothing about state is a row
        # that told us nothing — the old `or "running"` manufactured a claim
        # for exactly the sessions that had never made one.
        ident = r["key"].removeprefix("presence/")
        claimant = claimants.get((r["user_id"], ident))
        assistant = (claimant or ident.partition("@")[0]) in assistants
        state = "assistant" if assistant else md.get("state")
        if state == "done" and not include_done:
            continue
        # Step 18 (#channels rip): the channel filter keys on data no longer
        # served (channels is always [] below), so it matches NOTHING —
        # honest-inert rather than matching stale pre-rip rows only.
        if channel:
            continue
        last_seen = r["last_used_at"] or now
        age = (now - last_seen).total_seconds()
        # SEAT-4 retention horizon. Rows are HIDDEN, never deleted — pass
        # include_expired to get them back. A roster whose job is "who can I
        # talk to right now" is actively harmful when two days of corpses bury
        # the handful of live sessions: the owner could not reach the start
        # button in his own huddle picker, which is a roster consumer.
        if age >= PRESENCE_RETENTION_SECONDS and not (include_expired or assistant):
            continue
        fresh = _fresh_sessions(md, now, superseded_by_ident.get(ident))
        # Legacy presence without nonces still counts as one. A release or
        # certificate that removed the last tracked nonce establishes zero.
        live = len(fresh)
        if live == 0 and not md.get("retired_sessions"):
            live = 1
        watcher_alive, watcher_seen = _watcher_state(md, now)
        # FACTS, NEVER VERDICTS (decision/roster-should-report-facts-not-
        # judgments, 2026-07-27; `state` dropped from the payload 2026-08-01).
        # Every signal available here is a heuristic — a busy agent and a dead
        # one are both silent (MSG-8), and a machine cannot write its own
        # goodbye — so any verdict computed from this row has a failure mode;
        # the shipped `presumed-dead` override was falsified by a power cut the
        # same day it landed. The roster serves what it can attest: the address
        # exists, when the session last spoke, when its watcher last beat.
        # Consumers judge — and the consumer that judges WELL is whatever
        # spawned the session, because it observes a termination rather than
        # inferring one from silence.
        entries.append({
            "identity": ident,
            "assigned_by": assignments.get((r["user_id"], ident)),
            "project": r["user_id"],
            # Back-compat shim — see RosterEntry.state. A pre-2026-08-01 bridge
            # subscripts this directly and KeyErrors without it, which broke
            # `memory_roster` for every session already running at deploy time.
            # "unknown" rather than the old invented "running" default.
            "state": state or "unknown",
            "provider": md.get("provider"),
            "overlays": md.get("overlays") or [],
            # Step 18: served inert — field kept for deployed readers (WIRE-1),
            # value pinned empty regardless of what a pre-rip row stored.
            "channels": [],
            "last_seen": last_seen,
            "age_seconds": round(age, 1),
            "is_stale": not assistant and age >= PRESENCE_STALE_AFTER_SECONDS,
            "live_sessions": live,
            "collision": not assistant and live > 1 and ident not in SEAT_EXEMPT_IDENTITIES,
            "providers_seen": sorted({(i.get("provider") or "unknown") for i in fresh.values()}) if fresh else [],
            # PRES-2: the machine axis, from the beats themselves. `host` is
            # the row-level value (last beater for shared roles); hosts_seen
            # is the honest multi-box set from live sessions.
            "host": md.get("host"),
            "hosts_seen": sorted({i.get("host") for i in fresh.values() if i.get("host")}) if fresh else [],
            "watcher_alive": watcher_alive,
            "watcher_last_seen": watcher_seen,
            # LAST-SPOKE-IS-THE-WATCHER-1: the honest sibling of `last_seen`.
            # `last_seen` / `last_used_at` is refreshed by the WATCHER as well
            # as the agent, so a dead session reads "spoke seconds ago" for as
            # long as its watcher keeps beating — which is how a reader (me,
            # 2026-09-22) told the owner a team that had not acted in ten
            # hours was fine. This one is stamped only on a real tool call by
            # the agent's own bridge. None means no basis, never "dead".
            "agent_last_active": md.get("agent_last_active"),
            # WATCH-RENDER-1: whether a watcher OWNS this seat's wake stream,
            # which `watcher_alive` does not say — it reports one beat, and a
            # watcher can beat forever without ever claiming.
            "watch": watch_by_seat.get(ident, {"state": "unheld"}),
            # A fact, served like every other: "a watcher observed this
            # session's process exit at T". Absent means no such observation
            # was ever made, which is NOT a claim that the session is alive.
            "farewell_at": None if assistant else md.get("farewell_at"),
            # LANE-4 testimony: the spawner certified this session dead at
            # died_at (who/why/graceful carried). None = no certificate, or a
            # certificate VOIDED by a beat after its died_at (a reused name).
            # Never a verdict from silence — a cert is an observation by the
            # process that performed the kill.
            "death": None if assistant else _death_for(ident, death_by_seat, last_seen, watcher_seen),
        })
    return entries


async def recipient_liveness(addresses: list[str]) -> dict[str, dict]:
    """Return presence facts and current death certificates for recipients.

    Used to warn a sender at the moment of the mistake: a message whose whole
    purpose is coordination (``intent=action|proceed|escalate``) sent to a
    session that stopped heartbeating two days ago cannot achieve that
    purpose, even though delivery succeeds. A peer spent a turn
    dividing work with a counterparty that had been dead 42 hours; the roster
    would have said so in one call, and the call was never made. Putting the
    answer in the send response removes the need to remember to ask.

    Heartbeat advisories deliberately skip ``intent=fyi``. Sending to a
    not-yet-running session is legitimate and frequent — queued mail is a
    feature. A direct send still warns on a certified exit, even for FYI.

    ABSENT IS NOT DEAD, enforced here by omission: an address with neither
    presence nor a current death certificate does not appear in the result.
    A brand-new session that has never heartbeated must not be flagged for
    that silence. If the spawner stopped it before its first heartbeat,
    the result contains only the explicit death certificate.
    """
    addresses = [a.lower() for a in addresses if a]
    if not addresses:
        return {}
    keys = [f"presence/{a}" for a in addresses]
    pool = await get_pool()
    async with pool.acquire() as conn:
        # Two kinds of row can speak for an address. A SEAT address
        # (`proj-claude-5`) has exactly one: `presence/<addr>`. A PROJECT
        # address (`proj`) is a group address — every seat on the project
        # listens on it — so every presence row whose user_id is that
        # project speaks for it. Before 2026-08-21 only the first kind was
        # consulted, and a project whose bare name had ONCE been used as a
        # seat identity (legacy / env-set seats did this) was judged by that
        # one corpse: `engram` read "239h dead, do not expect a reply" on
        # every cross-project reply while a live seat was listening on it.
        rows = await conn.fetch(
            """
            SELECT key, user_id, metadata, last_used_at
            FROM memories
            WHERE namespace = $1 AND scope = $2
              AND (key = ANY($3::text[]) OR user_id = ANY($4::text[]))
            """,
            PRESENCE_NAMESPACE, PRESENCE_SCOPE, keys, addresses,
        )
        death_rows = await conn.fetch(
            """
            SELECT project, metadata FROM memories
            WHERE namespace = $1 AND scope = $2 AND user_id = $3
              AND lower(metadata->>'seat') = ANY($4::text[])
            """,
            PRESENCE_NAMESPACE, DEATH_SCOPE, SEAT_USER_ID, addresses,
        )
        seat_names = {a for a in addresses}
        seat_names.update(r["key"].removeprefix("presence/") for r in rows)
        seat_rows = await conn.fetch(
            """
            SELECT key, metadata, last_used_at FROM memories
            WHERE namespace = $1 AND scope = $2 AND user_id = $3
              AND key = ANY($4::text[])
            """,
            PRESENCE_NAMESPACE, SEAT_SCOPE, SEAT_USER_ID,
            [f"seat/{n}" for n in seat_names],
        )
    death_by_seat: dict[str, dict] = {}
    for r in death_rows:
        dmd = r["metadata"] or {}
        if isinstance(dmd, str):
            dmd = json.loads(dmd)
        seat = (dmd.get("seat") or "").strip().lower()
        prior = death_by_seat.get(seat)
        if seat and (not prior or (dmd.get("died_at") or "") > (prior.get("died_at") or "")):
            death_by_seat[seat] = {
                "project": r["project"], "lane": dmd.get("lane"),
                "died_at": dmd.get("died_at"), "cause": dmd.get("cause"),
                "graceful": dmd.get("graceful"),
                "certified_by": dmd.get("certified_by"),
                "session_nonce": dmd.get("session_nonce"),
            }
    claim_by_seat: dict[str, dict] = {}
    for r in seat_rows:
        smd = r["metadata"] or {}
        if isinstance(smd, str):
            smd = json.loads(smd)
        name = r["key"].removeprefix("seat/")
        claim_by_seat[name] = {
            "claimed_at": _as_aware(smd.get("claimed_at")) or r["last_used_at"],
            "session_nonce": (smd.get("session_nonce") or "").strip() or None,
        }
    now = datetime.now(timezone.utc)
    # Freshest listener per address wins. `state=done` rows are retired
    # sessions and never speak for a group address (a seat address is still
    # judged by its own row, done or not — that is what was asked about).
    best: dict[str, tuple[datetime, dict, str]] = {}
    for r in rows:
        md = r["metadata"] or {}
        if isinstance(md, str):
            md = json.loads(md)
        ident = r["key"].removeprefix("presence/")
        last_seen = r["last_used_at"] or now
        speaks_for = []
        if ident in addresses:
            speaks_for.append(ident)
        proj = (r["user_id"] or "").lower()
        if proj in addresses and proj != ident and md.get("state") != "done":
            speaks_for.append(proj)
        for addr in speaks_for:
            cur = best.get(addr)
            if cur is None or last_seen > cur[0]:
                best[addr] = (last_seen, md, ident)

    def current_death(ident, claim, *beats):
        death = _death_for(ident, death_by_seat, *beats, claim.get("claimed_at"))
        nonce = claim.get("session_nonce")
        if (death and nonce and death.get("session_nonce")
                and death["session_nonce"] != nonce):
            return None
        return death

    out: dict[str, dict] = {}
    for seat in death_by_seat.keys() - best.keys():
        death = current_death(seat, claim_by_seat.get(seat, {}))
        if death:
            out[seat] = {"death": death}
    for addr, (last_seen, md, ident) in best.items():
        age = (now - last_seen).total_seconds()
        watcher_alive, watcher_seen = _watcher_state(md, now)
        claim = claim_by_seat.get(ident) or claim_by_seat.get(addr)
        claim_at = claim["claimed_at"] if claim else None
        claim_nonce = claim["session_nonce"] if claim else None
        farewell_at = md.get("farewell_at")
        farewell_nonce = (md.get("farewell_nonce") or "").strip() or None
        # SEND-ADVISORY-STALE-1: predecessor exit on the NAME is void once a
        # newer occupant has claimed, even before that occupant's first beat.
        if claim_at is not None:
            fa = _as_aware(farewell_at)
            if fa is not None and fa < claim_at:
                farewell_at = None
                farewell_nonce = None
            if farewell_nonce and claim_nonce and farewell_nonce != claim_nonce:
                farewell_at = None
            if watcher_seen is not None and watcher_seen < claim_at:
                watcher_alive, watcher_seen = None, None
            if last_seen < claim_at:
                last_seen = claim_at
                age = (now - last_seen).total_seconds()
        death = current_death(ident, claim or {}, last_seen, watcher_seen)
        sessions = md.get("sessions") or {}
        holder_changed = bool(
            claim_nonce
            and (not isinstance(sessions, dict) or claim_nonce not in sessions)
        )
        # Facts only, same discipline as the roster. The caller composing a
        # warning gets watcher_alive and age and decides what they mean — the
        # store attests, it does not judge. (`state` was dropped here too on
        # 2026-08-01: no caller read it, and it only ever said "running".)
        out[addr] = {
            # Which row spoke: the address itself, or (for a project
            # address) its freshest listening seat. Same as addr for seats.
            "listener": ident,
            "age_seconds": round(age, 1),
            "is_stale": age >= PRESENCE_STALE_AFTER_SECONDS,
            "watcher_alive": watcher_alive,
            # An OBSERVED exit, when one exists. This is the only signal here
            # that does not have to wait out a window: staleness needs 10
            # minutes and a silent watcher 5, and a seat abandoned inside those
            # warns about nothing. A watcher that saw the process go reports it
            # on its next poll.
            "farewell_at": farewell_at,
            # Same certificate the roster serves, at the moment of the send.
            "death": death,
            "holder_changed": holder_changed,
        }
    return out


async def send_cost_facts(
    recipients: list[str], sender: str | None, intent: str | None,
    sent_ids: list[str], thread_id: str | None = None,
) -> list[str]:
    """Receipt lines that show a sender what its message cost — SEND-COST-1.

    Owner, 2026-09-22: a PM "might be helpful if they understood the cost —
    message sent to 7 agents". Two facts, both read from what the store
    already holds, neither blocking the send:

    1. Wake coverage for the seats this message addresses. A lane
       (`proj-codex`) or project address can fan out to several seats.
       `fyi` wakes nobody (MSG-3).
    2. For each seat recipient: whether that agent has ACTED since this
       sender's previous message to it arrived. If not, this one queues
       behind the last — the overnight RETC PM sent 89 follow-ups before the
       worker had answered, and was never told.

    Deliberately a FACT on the receipt, not a held wake. Holding mail until
    the reader "picks it up" would deafen a reader that gets the whole message
    in its wake and never opens its inbox (WAKE-BODY-1). `agent_last_active`
    is honest only on AGENT-ACTIVE-1 bridges; an old bridge's timer still
    over-reports, which errs toward NOT flagging — the safe direction.
    """
    recips: list[str] = []
    shared: dict[str, str] = {}
    for recipient in recipients:
        if not recipient:
            continue
        address = recipient.strip().lower()
        seat, _, host = address.partition("@")
        if seat in SEAT_EXEMPT_IDENTITIES and host and host != "fleet":
            shared[f"{seat}@{short_watch_host(host)}"] = address
        else:
            recips.append(seat)
    if not recips and not shared:
        return []
    # A ROOM post is addressed to the owner; the room's relay then wakes its
    # members by @-name, which the store never sees. Counting here would say
    # "Woke 0" about a post that may wake the whole room — say who decides.
    owner = (settings.owner_principal_name or "").strip().lower()
    if (not shared and owner and recips == [owner]
            and (thread_id or "").startswith("huddle/")):
        return ["Room post — the room relay wakes whoever it @-names; "
                "engram cannot count that."]
    me = (sender or "").strip().lower().split("@", 1)[0]
    now = datetime.now(timezone.utc)
    fresh_after = now - timedelta(seconds=PRESENCE_STALE_AFTER_SECONDS)
    waking = (intent or "").lower() != "fyi"
    await project_alias_refresh()
    await address_roles.refresh()
    targets_by_address = {}
    for addr in recips:
        holder = address_roles.holder(addr)
        targets_by_address[addr] = {addr, holder} if holder else {addr}
    direct_targets = set().union(*targets_by_address.values())

    pool = await get_pool()
    async with pool.acquire() as conn:
        # The presence read also carries the watch claims. Ordinary sends
        # still make one read here, and qualified roles need no separate read.
        rows = await conn.fetch(
            """
            WITH presence AS (
                SELECT key, user_id, metadata, scope FROM memories
                WHERE namespace = $1 AND scope = $2 AND last_used_at >= $3
            )
            SELECT * FROM presence
            UNION ALL
            SELECT key, user_id, metadata, scope FROM memories
            WHERE namespace = $1 AND $4
              AND (
                (scope = $5 AND user_id = $6 AND (
                    key IN (SELECT 'watch/' || substr(key, 10) FROM presence)
                    OR key = ANY($7::text[])
                    OR split_part(key, '.', 1) = ANY($8::text[])
                    OR split_part(key, '@', 1) = ANY($12::text[])
                ))
                OR (scope = $9 AND user_id = $10 AND key = ANY($11::text[]))
              )
            """,
            PRESENCE_NAMESPACE, PRESENCE_SCOPE, fresh_after, waking,
            WATCH_SCOPE, WATCH_USER_ID,
            [f"watch/{seat}" for seat in direct_targets | {k.partition("@")[0] for k in shared}],
            [f"watch/{address}" for address in shared],
            SEAT_SCOPE, SEAT_USER_ID, [f"seat/{seat}" for seat in direct_targets],
            [f"watch/{seat}" for seat in direct_targets & SEAT_EXEMPT_IDENTITIES],
        )
        live: dict[str, dict] = {}
        claims: dict[str, set[str]] = {}
        direct_seats: set[str] = set()
        for r in rows:
            md = r["metadata"] or {}
            if isinstance(md, str):
                md = json.loads(md)
            key = r["key"]
            if r["scope"] == WATCH_SCOPE:
                ident = key.removeprefix("watch/")
                seat, _, host = ident.partition("@")
                coverage = watch_coverage(md, now)
                claims.setdefault(seat, set()).add(coverage)
                if seat in SEAT_EXEMPT_IDENTITIES:
                    host = short_watch_host(host) or watch_host_of(
                        seat, md.get("listen_set"), md.get("host"))
                    if host:
                        claims.setdefault(f"{seat}@{host}", set()).add(coverage)
                continue
            if r["scope"] == SEAT_SCOPE:
                direct_seats.add(key.removeprefix("seat/"))
                continue
            if md.get("state") == "done" or md.get("farewell_at"):
                continue
            live[key.removeprefix("presence/")] = {
                "project": (r["user_id"] or "").lower(),
                "agent_last_active": md.get("agent_last_active"),
            }
        candidates: set[str] = set()
        for addr, targets in targets_by_address.items():
            # PROJECT-RENAME-1: a session started under a renamed project's
            # old name still listens there (read-time expansion), so it counts.
            fam = set(project_alias_family(addr)) or {addr}
            fam |= targets
            candidates.update((targets & (direct_seats | claims.keys())) - {me})
            for ident, info in live.items():
                if ident == me:
                    continue
                if (ident in targets or info["project"] in fam
                        or re.fullmatch(re.escape(addr) + r"-\d+", ident)):
                    candidates.add(ident)
        out: list[str] = []
        if not waking:
            out.append("Woke 0 agents (fyi) — delivered for their next turn.")
        else:
            relayed = set()
            if settings.assistant_names:
                from server.services.mail_signal import waking_assistants

                relayed = await waking_assistants(
                    conn, recips + [addr.partition("@")[0] for addr in shared],
                    me, settings.assistant_names,
                )
            by_coverage: dict[str, list[str]] = {"covered": [], "unknown": [], "uncovered": []}
            for seat in candidates | shared.keys():
                observed = claims.get(seat) or {watch_coverage(None, now)}
                state = next(state for state in by_coverage if state in observed)
                by_coverage[state].append(display_address(shared.get(seat, seat)))
            covered = by_coverage["covered"]
            count = len(covered)
            out.append(
                f"Woke {count} agent{'s' if count != 1 else ''}"
                + (f": {', '.join(sorted(covered))}." if 0 < count <= 8 else ".")
            )
            if by_coverage["uncovered"]:
                out.append(f"queued, no reader: {len(by_coverage['uncovered'])}")
            if by_coverage["unknown"]:
                out.append(f"heartbeat only (reader unknown): {len(by_coverage['unknown'])}")
            if relayed:
                out.append(f"Assistant relay: {', '.join(sorted(map(display_address, relayed)))}.")
        if not me:
            return out
        for addr in recips:
            info = live.get(addr)
            if not info or not info.get("agent_last_active"):
                continue
            prev = await conn.fetchrow(
                """
                SELECT created_at FROM memories
                WHERE namespace = $1 AND scope = $2 AND user_id = $3
                  AND split_part(lower(metadata->>'from'), '@', 1) = $4
                  AND NOT (key = ANY($5::text[]))
                ORDER BY created_at DESC LIMIT 1
                """,
                INBOX_NAMESPACE, INBOX_SCOPE, addr, me, sent_ids,
            )
            if prev is None:
                continue
            try:
                acted = datetime.fromisoformat(info["agent_last_active"])
            except ValueError:
                continue
            if acted < prev["created_at"]:
                mins = int((now - prev["created_at"]).total_seconds() // 60)
                out.append(
                    f"{display_address(addr)} has not acted since your previous message "
                    f"({mins} min ago) — this one queues behind it. Sending "
                    "more will not reach it sooner."
                )
    return out


async def reply_thread_of(in_reply_to: str | None) -> str | None:
    """REPLY-THREAD-1: the thread a reply belongs to — the parent's thread,
    or the parent's own id when it started none. Mirrors what the bridge's
    memory_reply computes client-side, so a client that sends only
    `in_reply_to` (the emergency Telegram bot, measured 2026-10-14: the
    owner's reply landed with thread_id=null) still threads. None when the
    parent is unknown."""
    if not in_reply_to:
        return None
    pool = await get_pool()
    async with pool.acquire() as conn:
        row = await conn.fetchrow(
            "SELECT metadata FROM memories"
            " WHERE namespace = $1 AND scope = $2 AND key = $3 LIMIT 1",
            INBOX_NAMESPACE, INBOX_SCOPE, in_reply_to,
        )
    if row is None:
        return None
    md = row["metadata"] or {}
    if isinstance(md, str):
        md = json.loads(md)
    return md.get("thread_id") or in_reply_to


async def reply_seat_retarget(in_reply_to: str | None, to: str) -> str | None:
    """REPLY-TARGET-1: the seat a lane-addressed reply should go to, or None.

    LANE-5 routes every reply to the sender's LANE (``retc-codex``) so it
    survives the sender's death. But every seat of that provider on the
    project listens on the lane, so a reply meant for ONE agent wakes ALL of
    them. Measured 2026-09-22 overnight: 147 replies went to a lane, 94 of
    117 checked were read by all four Codex seats — 353 of 1,444 waking
    deliveries were this fan-out and nothing else.

    So: when a reply targets the parent sender's lane and that sender's own
    seat is still LIVE, deliver to the seat. When the seat is gone (stale,
    farewelled, certified dead) or has no presence row at all, keep the lane —
    that is exactly the case LANE-5 exists for. Server-side on purpose: every
    running bridge is fixed by one deploy, with no fleet sweep.

    Returns the seat address to use, or None to leave ``to`` unchanged.
    """
    if not in_reply_to or not to:
        return None
    pool = await get_pool()
    async with pool.acquire() as conn:
        row = await conn.fetchrow(
            "SELECT metadata FROM memories"
            " WHERE namespace = $1 AND scope = $2 AND key = $3 LIMIT 1",
            INBOX_NAMESPACE, INBOX_SCOPE, in_reply_to,
        )
    if row is None:
        return None
    md = row["metadata"] or {}
    if isinstance(md, str):
        md = json.loads(md)
    lane = (md.get("from_lane") or "").strip().lower()
    target = to.strip().lower()
    # Only a reply aimed at the parent's lane is retargeted. Anything else —
    # a channel, a project, an explicit seat — is the caller's choice.
    if not lane or target.split("@", 1)[0] != lane:
        return None
    seat = (md.get("from") or "").strip().lower().split("@", 1)[0]
    if not seat or seat == lane:
        return None
    info = (await recipient_liveness([seat])).get(seat)
    # ABSENT IS NOT LIVE here: with no presence row we cannot show the seat
    # is listening, and the lane is the safe (pre-fix) behaviour.
    if (info is None or info.get("death") or info["is_stale"]
            or info.get("farewell_at")):
        return None
    return seat


async def inbox_unread_count(
    listen_set: list[str],
    reader_identity: str | None,
    *, scoped_reader: str | None = None,
    expand_addresses: bool = True,
    connection=None,
) -> int:
    """How many open messages this reader has not acked. A COUNT, not a page.

    Deliberately mirrors ``inbox_list``'s unread predicate exactly — same
    archived/status/read_by clauses — so the number and the listing can never
    describe different sets. It does NOT reuse
    ``inbox_unread_by_sender``: that one excludes group traffic on purpose
    (a fan-out message is not a personal obligation, so it must not sit on a
    per-sender badge), whereas the banner answers "is there mail here at all",
    for which huddle and fan-out mail plainly counts.

    Exists because the banner used to report ``len(msgs)`` from a list fetched
    with ``LIMIT preview_limit + 1``, so its "unread" was structurally
    incapable of exceeding 6 — a page size wearing a count's clothes. A
    session sitting on 130 open messages was told it had 6, and 6 is small
    enough to look like a real answer rather than an obvious truncation.
    Reported by a peer who saw three different numbers for one mailbox
    (banner 6, listing 20, digest 130) and concluded it could trust none of
    them.
    """
    listen_set = [addr.lower() for addr in listen_set]
    if expand_addresses:
        listen_set += await expand_listen_set(listen_set)
    if not listen_set:
        return 0
    read_by = _inbox_read_by_sql(6, scoped=scoped_reader is not None)
    reader_args = (scoped_reader,) if scoped_reader is not None else ()
    pool = await get_pool()
    async with (contextlib.nullcontext(connection) if connection else pool.acquire()) as conn:
        return await conn.fetchval(
            f"""
            SELECT count(*)
            FROM memories
            WHERE namespace = $1
              AND scope = $2
              AND user_id = ANY($3::text[])
              AND COALESCE((metadata->>'archived')::bool, false) = false
              AND COALESCE(metadata->>'status', $4) = $4
              AND (
                  $5::text IS NULL
                  OR NOT COALESCE({read_by}, '[]'::jsonb) ? $5::text
              )
            """,
            INBOX_NAMESPACE, INBOX_SCOPE, listen_set, INBOX_OPEN,
            reader_identity.lower() if reader_identity else None, *reader_args,
        )


async def inbox_banner(
    listen_set: list[str],
    reader_identity: str | None,
    preview_limit: int = 5,
    *, scoped_reader: str | None = None,
    expand_addresses: bool = True,
    connection=None,
) -> dict | None:
    """Return ``{unread_count, shown, preview}`` if there is unread mail.

    ``unread_count`` is the TRUE total; ``shown`` is how many of them the
    preview lists. Keeping both means a caller can say "6 of 130" instead of
    silently presenting the window size as the total.
    """
    listen_set = [addr.lower() for addr in listen_set]
    if not listen_set:
        return None
    total = await inbox_unread_count(
        listen_set, reader_identity, scoped_reader=scoped_reader, expand_addresses=expand_addresses,
        connection=connection,
    )
    if not total:
        return None
    msgs = await inbox_list(
        listen_set=listen_set,
        reader_identity=reader_identity,
        unread_only=True,
        limit=preview_limit,
        newest_first=True,
        scoped_reader=scoped_reader,
        expand_addresses=expand_addresses,
        connection=connection,
    )
    preview = []
    for m in msgs[:preview_limit]:
        sender = m.from_ or "unknown"
        subject = m.subject or (m.body[:60] + ("…" if len(m.body) > 60 else ""))
        stale = f" ⚠️ STALE ({int(m.age_hours // 24)}d — verify)" if m.is_stale else ""
        preview.append(f"{sender} → {m.to}: {subject}{stale}")
    return {"unread_count": total, "shown": len(preview), "preview": preview}


async def _inbox_action(conn, row, action: str, label: str | None,
                        authz: Decision | None, holder: bool) -> None:
    """Update a row already locked by the caller."""
    principal = authz.name if authz else None
    metadata = row["metadata"]
    if isinstance(metadata, str):
        metadata = json.loads(metadata)
    metadata = metadata or {}
    patch = {}
    if label:
        patch["read_by"] = list(dict.fromkeys([*(metadata.get("read_by") or []), label]))
    if principal:
        patch["read_by_principals"] = list(dict.fromkeys([
            *(metadata.get("read_by_principals") or []), principal,
        ]))
        labels = dict(metadata.get("read_labels_by_principal") or {})
        if label:
            labels[principal] = list(dict.fromkeys([*labels.get(principal, []), label]))
            patch["read_labels_by_principal"] = labels
        if holder:
            patch["recipient_read_principals"] = list(dict.fromkeys([
                *(metadata.get("recipient_read_principals") or []), principal,
            ]))
    if action == "archive":
        patch["archived"] = True
        if principal:
            patch["archived_by_principal"] = principal
        if label:
            patch["archived_by"] = label
    elif action == "resolve":
        patch.update(status=INBOX_RESOLVED,
                     resolved_at=datetime.now(timezone.utc).isoformat())
        if principal:
            patch["resolved_by_principal"] = principal
        if label:
            patch["resolved_by"] = label
    await conn.execute(
        """
        UPDATE memories SET metadata = COALESCE(metadata, '{}'::jsonb) || $2::jsonb
        WHERE id = $1
        """,
        row["id"], json.dumps(patch),
    )


async def _observe_inbox_sender(conn, authz, recipient, metadata):
    if (authz.session_caller and metadata.get("from_principal") == authz.name
            and recipient not in await held_addresses(conn, authz, [recipient], bound_only=True)):
        authz.observe_sender(metadata.get("from_principal"), metadata.get("from_child_key_id"))


async def _change_inbox(message_id: str, action: str, label: str | None,
                        authz: Decision | None) -> bool:
    pool = await get_pool()
    async with pool.acquire() as conn, conn.transaction():
        row = await conn.fetchrow(
            """
            SELECT id, user_id, metadata, metadata->>'from_principal' AS sender
            FROM memories WHERE namespace = $1 AND scope = $2 AND key = $3
            FOR UPDATE
            """,
            INBOX_NAMESPACE, INBOX_SCOPE, message_id,
        )
        if not row:
            if authz and authz.checking:
                authz.refuse("inbox_party_required", message_id, site="inbox.missing")
            return False
        holder = False
        if authz and authz.checking:
            holder = row["user_id"] in await held_addresses(conn, authz, [row["user_id"]])
            await _observe_inbox_sender(conn, authz, row["user_id"], _inbox_metadata(row["metadata"]))
            if not holder and (not authz.name or row["sender"] != authz.name):
                authz.refuse("inbox_party_required", message_id, site="inbox.party")
        await _inbox_action(conn, row, action, label, authz, holder)
    return True


async def inbox_ack(message_id: str, reader_identity: str,
                    authz: Decision | None = None) -> bool:
    """Record a read by the authenticated sender or recipient address holder."""
    if not authz or not authz.checking:
        return await _legacy_inbox_ack(message_id, reader_identity)
    return await _change_inbox(message_id, "ack", reader_identity, authz)


async def inbox_archive(message_id: str, reader_identity: str | None = None,
                        authz: Decision | None = None) -> bool:
    """Archive mail as the authenticated sender or recipient address holder."""
    if not authz or not authz.checking:
        return await _legacy_inbox_archive(message_id, reader_identity)
    return await _change_inbox(message_id, "archive", reader_identity, authz)


async def inbox_resolve(message_id: str, resolver_identity: str | None = None,
                        authz: Decision | None = None) -> bool:
    """Resolve mail as the authenticated sender or recipient address holder."""
    if not authz or not authz.checking:
        return await _legacy_inbox_resolve(message_id, resolver_identity)
    return await _change_inbox(message_id, "resolve", resolver_identity, authz)


async def inbox_resolve_thread(
    thread_id: str,
    listen_set: list[str],
    resolver_identity: str | None = None,
    authz: Decision | None = None,
) -> int:
    """Resolve open copies only at recipient addresses the caller holds."""
    if not authz or not authz.checking:
        return await _legacy_inbox_resolve_thread(thread_id, listen_set, resolver_identity)
    listen_set = [a.lower() for a in listen_set if a]
    listen_set += await expand_listen_set(listen_set)
    if not thread_id or not listen_set:
        return 0
    pool = await get_pool()
    async with pool.acquire() as conn, conn.transaction():
        selected = set(listen_set)
        held = set()
        if authz and authz.checking:
            held = await held_addresses(conn, authz, listen_set)
            if selected - held:
                if not held:
                    authz.refuse("inbox_address_not_held", thread_id, site="thread.unheld")
                if authz.refuse("inbox_address_not_held", thread_id, site="thread.filter", partial=True):
                    selected = held
        rows = await conn.fetch(
            """
            SELECT id, user_id, metadata FROM memories
            WHERE namespace = $1 AND scope = $2
              AND user_id = ANY($3::text[])
              AND COALESCE(NULLIF(metadata->>'thread_id', ''), key) = $4
              AND COALESCE(metadata->>'status', $5) = $5
            ORDER BY id
            FOR UPDATE
            """,
            INBOX_NAMESPACE, INBOX_SCOPE, list(selected), thread_id, INBOX_OPEN,
        )
        for row in rows:
            await _inbox_action(conn, row, "resolve", resolver_identity, authz,
                                row["user_id"] in held)
    return len(rows)


async def _legacy_inbox_ack(message_id: str, reader_identity: str) -> bool:
    """Retain the original SQL path when authorization is disabled."""
    pool = await get_pool()
    async with pool.acquire() as conn:
        return await _legacy_append_read(conn, message_id, reader_identity)


async def _legacy_append_read(conn, message_id: str, reader_identity: str) -> bool:
    result = await conn.execute(
        """
        UPDATE memories
        SET metadata = jsonb_set(
            COALESCE(metadata, '{}'::jsonb),
            '{read_by}',
            CASE
                WHEN metadata->'read_by' IS NULL THEN jsonb_build_array($1::text)
                WHEN metadata->'read_by' ? $1::text THEN metadata->'read_by'
                ELSE metadata->'read_by' || to_jsonb($1::text)
            END
        )
        WHERE namespace = $2 AND scope = $3 AND key = $4
        """,
        reader_identity,
        INBOX_NAMESPACE,
        INBOX_SCOPE,
        message_id,
    )
    return result.endswith(" 1")


async def _legacy_inbox_archive(message_id: str, reader_identity: str | None = None) -> bool:
    """Retain the original SQL path when authorization is disabled."""
    pool = await get_pool()
    async with pool.acquire() as conn:
        async with conn.transaction():
            result = await conn.execute(
                """
                UPDATE memories
                SET metadata = jsonb_set(
                    COALESCE(metadata, '{}'::jsonb),
                    '{archived}',
                    'true'::jsonb
                )
                WHERE namespace = $1 AND scope = $2 AND key = $3
                """,
                INBOX_NAMESPACE,
                INBOX_SCOPE,
                message_id,
            )
            if reader_identity and result.endswith(" 1"):
                await _legacy_append_read(conn, message_id, reader_identity)
    return result.endswith(" 1")


async def _legacy_inbox_resolve(message_id: str, resolver_identity: str | None = None) -> bool:
    """Retain the original SQL path when authorization is disabled."""
    resolved_at = datetime.now(timezone.utc).isoformat()
    pool = await get_pool()
    async with pool.acquire() as conn:
        result = await conn.execute(
            """
            UPDATE memories
            SET metadata = COALESCE(metadata, '{}'::jsonb)
                || jsonb_build_object('status', $1::text, 'resolved_at', $2::text)
                || CASE WHEN $3::text IS NULL THEN '{}'::jsonb
                        ELSE jsonb_build_object('resolved_by', $3::text) END
                || CASE
                       WHEN $3::text IS NULL THEN '{}'::jsonb
                       WHEN COALESCE(metadata->'read_by', '[]'::jsonb) ? $3::text
                           THEN '{}'::jsonb
                       ELSE jsonb_build_object(
                           'read_by',
                           COALESCE(metadata->'read_by', '[]'::jsonb) || to_jsonb($3::text)
                       )
                   END
            WHERE namespace = $4 AND scope = $5 AND key = $6
            """,
            INBOX_RESOLVED,
            resolved_at,
            resolver_identity,
            INBOX_NAMESPACE,
            INBOX_SCOPE,
            message_id,
        )
    return result.endswith(" 1")


async def _legacy_inbox_resolve_thread(
    thread_id: str,
    listen_set: list[str],
    resolver_identity: str | None = None,
) -> int:
    """Retain the original SQL path when authorization is disabled."""
    listen_set = [a.lower() for a in listen_set if a]
    listen_set = listen_set + await expand_listen_set(listen_set)
    if not thread_id or not listen_set:
        return 0
    resolved_at = datetime.now(timezone.utc).isoformat()
    pool = await get_pool()
    async with pool.acquire() as conn:
        rows = await conn.fetch(
            """
            UPDATE memories
            SET metadata = COALESCE(metadata, '{}'::jsonb)
                || jsonb_build_object('status', $1::text, 'resolved_at', $2::text)
                || CASE WHEN $3::text IS NULL THEN '{}'::jsonb
                        ELSE jsonb_build_object('resolved_by', $3::text) END
                || CASE
                       WHEN $3::text IS NULL THEN '{}'::jsonb
                       WHEN COALESCE(metadata->'read_by', '[]'::jsonb) ? $3::text
                           THEN '{}'::jsonb
                       ELSE jsonb_build_object(
                           'read_by',
                           COALESCE(metadata->'read_by', '[]'::jsonb) || to_jsonb($3::text)
                       )
                   END
            WHERE namespace = $4 AND scope = $5
              AND user_id = ANY($6::text[])
              AND COALESCE(NULLIF(metadata->>'thread_id', ''), key) = $7
              AND COALESCE(metadata->>'status', $8) = $8
            RETURNING key
            """,
            INBOX_RESOLVED,
            resolved_at,
            resolver_identity,
            INBOX_NAMESPACE,
            INBOX_SCOPE,
            listen_set,
            thread_id,
            INBOX_OPEN,
        )
    return len(rows)



async def inbox_autoresolve_stale(
    older_than_hours: int = INBOX_STALE_AFTER_HOURS,
    resolver: str = INBOX_STALE_SWEEP_ACTOR,
    batch_size: int = 1000,
) -> int:
    """Auto-resolve open inbox messages that a recipient has READ and that are
    older than ``older_than_hours``. Returns the number resolved.

    This drains the read-but-never-resolved tail that otherwise accumulates
    without bound: resolve is manual and optional, one-way FYIs never get a
    reply to close them, and dormant recipients never return to resolve their
    own mail — so relying on per-agent discipline leaves the pile growing.

    Safe by construction. It only touches messages that are ALREADY read (so it
    never hides undelivered mail — the "not going through" case), are past the
    staleness threshold, and are not archived. Resolve is reversible and stays
    retrievable via ``include_resolved`` — nothing is deleted. The ``resolver``
    marker (``system:stale-sweep``) keeps policy drains distinct from human ones.
    """
    read_key = "recipient_read_principals" if settings.inbox_authz_mode == "enforce" else "read_by"
    pool = await get_pool()
    async with pool.acquire() as conn:
        result = await conn.execute(
            f"""
            UPDATE memories
            SET metadata = COALESCE(metadata, '{{}}'::jsonb)
                || jsonb_build_object(
                       'status', $1::text,
                       'resolved_at', to_jsonb(now()),
                       'resolved_by', $2::text
                   )
            WHERE key IN (
                SELECT key FROM memories
                WHERE namespace = $3 AND scope = $4
                  AND COALESCE(metadata->>'status', $5) = $5
                  AND COALESCE((metadata->>'archived')::bool, false) = false
                  AND jsonb_array_length(COALESCE(metadata->'{read_key}', '[]'::jsonb)) > 0
                  AND created_at < now() - make_interval(hours => $6)
                ORDER BY created_at ASC
                LIMIT $7
            )
              AND namespace = $3 AND scope = $4
            """,
            INBOX_RESOLVED,
            resolver,
            INBOX_NAMESPACE,
            INBOX_SCOPE,
            INBOX_OPEN,
            older_than_hours,
            batch_size,
        )
    # asyncpg returns a command tag like "UPDATE 138"
    return int(result.split()[-1]) if result.startswith("UPDATE") else 0


async def inbox_counts(
    listen_set: list[str],
    reader_identity: str | None = None,
    *, expand_addresses: bool = True,
    connection=None,
) -> dict:
    """Return a status digest for a listen_set: ``{open, resolved, superseded,
    stale}``. ``stale`` is the subset of ``open`` past the staleness threshold.
    Resolved/superseded counts are reassurance ("handled, not lost") for the
    inbox digest. NULL/missing status counts as ``open``.
    """
    listen_set = [addr.lower() for addr in listen_set]
    if expand_addresses:
        listen_set += await expand_listen_set(listen_set)
    if not listen_set:
        return {"open": 0, "resolved": 0, "superseded": 0, "stale": 0}
    pool = await get_pool()
    async with (contextlib.nullcontext(connection) if connection else pool.acquire()) as conn:
        row = await conn.fetchrow(
            """
            SELECT
              COUNT(*) FILTER (WHERE status = $4) AS open,
              COUNT(*) FILTER (WHERE status = $5) AS resolved,
              COUNT(*) FILTER (WHERE status = $6) AS superseded,
              COUNT(*) FILTER (
                  WHERE status = $4
                    AND created_at < (now() - ($7::int * interval '1 hour'))
              ) AS stale
            FROM (
                SELECT COALESCE(metadata->>'status', $4) AS status, created_at
                FROM memories
                WHERE namespace = $1
                  AND scope = $2
                  AND user_id = ANY($3::text[])
                  AND COALESCE((metadata->>'archived')::bool, false) = false
            ) s
            """,
            INBOX_NAMESPACE,
            INBOX_SCOPE,
            listen_set,
            INBOX_OPEN,
            INBOX_RESOLVED,
            INBOX_SUPERSEDED,
            INBOX_STALE_AFTER_HOURS,
        )
    return {
        "open": row["open"],
        "resolved": row["resolved"],
        "superseded": row["superseded"],
        "stale": row["stale"],
    }


# --- Band D 10a: the wake primitive (O6 — a wake is not a letter) ---------
#
# Ephemeral wake rows: scope='wake', TTL'd via expires_at so the existing
# cleanup deletes them. NEVER served by memory_inbox (different scope),
# never park a name (R8 keys on inbox scope), never counted by digests,
# climb, or sweep. The room transcript remains the only record of what was
# said; this row only says "wake up and look".

WAKE_SCOPE = "wake"
WAKE_TTL_SECONDS = 300  # survives a watcher poll gap; dies before it means anything


async def wake_send(
    to: str | list[str],
    ref: str,
    note: str = "",
    from_: str | None = None,
    from_principal: str | None = None,
    relayed_from: str | None = None,
    sender_binding: dict | None = None,
) -> list[str]:
    """Record ephemeral wake rows for each target address. Returns ids."""
    relayed_from = (relayed_from or "").strip().lower() or None
    targets = [t.strip().lower() for t in
               (to if isinstance(to, list) else [to]) if t and t.strip()]
    now = datetime.now(timezone.utc)
    expires = now + timedelta(seconds=WAKE_TTL_SECONDS)
    ids: list[str] = []
    pool = await get_pool()
    async with pool.acquire() as conn:
        for t in targets:
            wid = f"wake/{uuid.uuid4()}"
            await conn.execute(
                """
                INSERT INTO memories
                    (namespace, key, value, scope, user_id, tags, tags_search,
                     embedding, search_text, expires_at, metadata)
                VALUES ($1, $2, $3, $4, $5, '', '', NULL, '', $6, $7::jsonb)
                """,
                INBOX_NAMESPACE, wid, note[:280], WAKE_SCOPE, t, expires,
                json.dumps({"kind": "wake", "ref": (ref or "")[:256],
                            "from": from_,
                            # Server-derived, unspoofable (amendment 4):
                            # the authenticated principal; `from` stays the
                            # self-asserted label, same split as mail.
                            "from_principal": from_principal,
                            # RELAY-1: declared author of the relayed
                            # utterance (the relay shares the service
                            # principal, so this is provenance, not proof
                            # — see WakeRequest).
                            "relayed_from": relayed_from,
                            "created_at": now.isoformat(),
                            **(sender_binding or {})}),
            )
            ids.append(wid)
    return ids


# REMOTE-AGENT-1(i): how long an open transaction may hold back the long-poll.
# Longer than any real send; an idle-in-transaction session must not stall
# every wake on the server.
COMMIT_WATERMARK_MAX_HOLD_SECONDS = 30


async def commit_watermark(connection=None) -> datetime:
    """The newest instant a `since` cursor may safely advance to.

    created_at defaults to now(), the TRANSACTION START, but a row becomes
    visible only at commit. A reader that advanced its cursor to the newest
    created_at it had seen could pass a row whose transaction started earlier
    and committed later, and never see it (reproduced 2026-12-11,
    tests/test_wait_commit_order.py). Rows stamped at or after the start of
    the oldest transaction still open could be overtaken that way, so the
    long-poll holds them back until that transaction ends. Transactions open
    longer than COMMIT_WATERMARK_MAX_HOLD_SECONDS are ignored.
    """
    pool = await get_pool()
    async with (contextlib.nullcontext(connection) if connection else pool.acquire()) as conn:
        return await conn.fetchval(
            """
            SELECT LEAST(now(), COALESCE(min(xact_start), now()))
            FROM pg_stat_activity
            WHERE datname = current_database()
              AND pid <> pg_backend_pid()
              AND xact_start IS NOT NULL
              AND xact_start > now() - make_interval(secs => $1)
            """,
            COMMIT_WATERMARK_MAX_HOLD_SECONDS,
        )


async def wake_list_fresh(
    listen_set: list[str],
    since: "datetime | None" = None,
    reader_identity: str | None = None,
    *, expand_addresses: bool = True,
    connection=None,
    created_before: "datetime | None" = None,
    forward_window: bool = False,
    delivery_start: DeliveryPosition | None = None,
    delivery_stop: DeliverySnapshot | None = None,
    delivery_keys: list[str] | None = None,
):
    """Unexpired wake rows for the listen_set, newest first.

    Self-echo excluded the same way mail wakes are: your own wake must not
    wake you. `since` is the caller's cursor (arm time / last event).

    ``forward_window`` is the held-wait page: earliest 50 ascending, WITH
    TIES on the timestamp, ``since < created_at < created_before``. Returns
    ``(events, frontier)`` computed from the raw page before self-echo
    filtering. The default listing is unchanged.

    ``delivery_start`` / ``delivery_stop`` is the v1 snapshot-difference page.
    Returns ``(events, next_position, more, raw_count)`` from the RAW page (self-echo
    is filtered after the cursor advances).
    """
    delivery = delivery_start is not None
    if delivery and delivery_stop is None:
        raise ValueError("delivery_start requires delivery_stop")
    listen = [a.strip().lower() for a in listen_set if a and a.strip()]
    if expand_addresses:
        listen += await expand_listen_set(listen)
    listen = list(dict.fromkeys(a.strip().lower() for a in listen if a and a.strip()))
    if not listen:
        if delivery:
            _, more, nxt = next_delivery_position(
                start=delivery_start, stop=delivery_stop, raw_rows=[],
                limit=FORWARD_WINDOW_LIMIT, stream=delivery_start.stream or "wake",
                context=delivery_start.context or "",
            )
            return [], nxt, more, 0
        if forward_window:
            if created_before is None:
                raise ValueError("forward_window requires created_before")
            return [], forward_page_frontier(0, None, created_before, FORWARD_WINDOW_LIMIT)
        return []
    # Self-echo, both forms (amendment 6, completed): mail filters on the
    # reader identity AND its bare name — a speaker stamps from_=<seat>
    # while its watcher reads as <seat>@<host>, so the exact-string set
    # alone would self-wake every huddle speaker.
    own = set()
    if reader_identity:
        r = reader_identity.strip().lower()
        own.update({r, r.split("@", 1)[0]})
    # IDLE-CPU-1: the cursor goes into the SQL (same reasoning as
    # inbox_list's created_after) — rows newer than `since` are a prefix of
    # the DESC order, so the LIMIT window keeps exactly what the Python check
    # below used to keep. That check stays as belt-and-braces.
    if delivery:
        binds = delivery_bind_args(delivery_start, delivery_stop)
        n1 = FORWARD_WINDOW_LIMIT + 1
        args = [INBOX_NAMESPACE, WAKE_SCOPE, listen, n1]

        def _bind(value):
            args.append(value)
            return f"${len(args)}"

        n1_ph = "$4"
        sh_ph = _bind(binds["sh"])
        th_ph = _bind(binds["th"])
        tp_ph = _bind(binds["tp"])
        holes_ph = _bind(binds["holes"])
        seek = ""
        if binds["has_last"]:
            lx_ph = _bind(binds["lx"])
            lid_ph = _bind(binds["lid"])
            seek = (
                f"AND (memories.delivery_xid, memories.id) > "
                f"({lx_ph}::text::xid8, {lid_ph}::bigint)"
            )
        match = f"""
                    FROM memories
                    WHERE namespace = $1 AND scope = $2
                      AND user_id = addr
                      AND expires_at > NOW()"""
        if delivery_keys is not None:
            match += f" AND key = ANY({_bind(delivery_keys)}::text[])"
        sql = _delivery_page_sql(
            match, n1=n1_ph, sh=sh_ph, th=th_ph, tp=tp_ph,
            holes=holes_ph, seek=seek,
        )
        sql_args = tuple(args)
    elif forward_window:
        if created_before is None:
            raise ValueError("forward_window requires created_before")
        bound_sql = ""
        bound_args: tuple = ()
        n = 4
        if since is not None:
            bound_sql += f"AND created_at > ${n} "
            bound_args += (since,)
            n += 1
        bound_sql += f"AND created_at < ${n}"
        bound_args += (created_before,)
        sql = f"""
            SELECT key, value, user_id, metadata, created_at FROM (
                SELECT mail.*
                FROM unnest($3::text[]) AS addresses(addr)
                CROSS JOIN LATERAL (
                    SELECT id, key, value, user_id, metadata, created_at
                    FROM memories
                    WHERE namespace = $1 AND scope = $2
                      AND user_id = addr
                      AND expires_at > NOW()
                      {bound_sql}
                    ORDER BY created_at ASC
                    FETCH FIRST {FORWARD_WINDOW_LIMIT} ROWS WITH TIES
                ) mail
                ORDER BY created_at ASC
                FETCH FIRST {FORWARD_WINDOW_LIMIT} ROWS WITH TIES
            ) page
            ORDER BY created_at ASC, id ASC
            """
        sql_args = (INBOX_NAMESPACE, WAKE_SCOPE, listen, *bound_args)
    else:
        since_clause = "AND created_at > $4" if since else ""
        since_args = (since,) if since else ()
        sql = f"""
            SELECT key, value, user_id, metadata, created_at FROM memories
            WHERE namespace = $1 AND scope = $2
              AND user_id = ANY($3::text[])
              AND expires_at > NOW()  -- amendment 3: served only inside TTL;
                  -- physical DELETE is the hourly cleanup's business
              {since_clause}
            ORDER BY created_at DESC LIMIT 50
            """
        sql_args = (INBOX_NAMESPACE, WAKE_SCOPE, listen, *since_args)
    pool = await get_pool()
    async with (contextlib.nullcontext(connection) if connection else pool.acquire()) as conn:
        rows = await conn.fetch(sql, *sql_args)
    frontier = None
    delivery_next = None
    delivery_more = False
    if delivery:
        consumed, delivery_more, delivery_next = next_delivery_position(
            start=delivery_start, stop=delivery_stop, raw_rows=rows,
            limit=FORWARD_WINDOW_LIMIT, stream=delivery_start.stream or "wake",
            context=delivery_start.context or "",
        )
        rows = consumed
    elif forward_window:
        last_ts = rows[-1]["created_at"] if rows else None
        frontier = forward_page_frontier(
            len(rows), last_ts, created_before, FORWARD_WINDOW_LIMIT)
    out = []
    for r in rows:
        md = r["metadata"]
        if isinstance(md, str):
            md = json.loads(md)
        md = md or {}
        if since and r["created_at"] and r["created_at"] <= since:
            continue
        if (md.get("from") or "").strip().lower() in own:
            continue
        # RELAY-1: a relayed wake whose declared author is the reader is
        # its own echo too (the relay's `from_` label and `relayed_from`
        # are both the author today, but the filter must not depend on it).
        if (md.get("relayed_from") or "").strip().lower() in own:
            continue
        out.append({
            "id": r["key"],
            "to": r["user_id"],
            "ref": md.get("ref"),
            "from_": md.get("from"),
            **_sender_fields(md),
            "relayed_from": md.get("relayed_from"),
            "note": r["value"],
            "at": r["created_at"].isoformat() if r["created_at"] else None,
        })
    if delivery:
        return out, delivery_next, delivery_more, len(rows)
    if forward_window:
        return out, frontier
    return out


async def unanswered_asks(min_age_hours: float = 4.0, limit: int = 100) -> list[dict]:
    """ASK-class mail that NOBODY HAS EVER READ, oldest first.

    THE STORE'S HALF OF A TWO-PARTY ANSWER. engram can say what has not been
    read; it CANNOT say whether anyone is home — a heartbeat outlives an exit
    and never observes one, so a busy session and a dead one look identical
    from here. The spawner (Projalpha) knows, because it performs the turns.
    Facts here, verdict there — the 2026-07-27 ownership split.

    THE PREDICATE IS "NEVER ACKED **AND** NEVER REPLIED TO", and getting here
    cost a retracted finding worth recording.

    First attempt used `read_by = []` alone and produced 197 "unread" asks at
    agent addresses. WRONG, and the owner called it from lived experience:
    agents read mail and answer it without ever calling ack. Measured — of 159
    never-acked asks at one grok address, 159 had a REPLY IN THREAD. One
    hundred percent. Same everywhere else (11/11, 4/4). So `read_by` does not
    measure delivery; it measures ACK DISCIPLINE, which is near-zero
    fleet-wide and harmless, because the reply IS the acknowledgement.

    A reply proves someone saw it, whatever the ack state says. Requiring both
    conditions drops the fleet-wide population from 197 to 15 — and all 15 are
    addressed to the OWNER, none to an agent. Agent-to-agent messaging is not
    the problem.

    `status = open` is deliberately NOT the trigger either: 93% of action-class
    mail is still open because resolution barely happens, so an alarm keyed on
    it fires on nearly everything and is tuned out within a day.

    Deliberately NOT filtered to tree-shaped addresses. Channels are the mode
    we tell everyone to prefer, and they are exempt from BOTH the sweep (root
    is skipped) and the climb (a root has no ancestor to climb to) — so the
    safest address to send to is the one with the weakest follow-up in the
    system. That gap is the whole reason this function exists.
    """
    pool = await get_pool()
    cutoff_seconds = max(0.0, float(min_age_hours)) * 3600.0
    async with pool.acquire() as conn:
        rows = await conn.fetch(
            """
            SELECT key, user_id, metadata, created_at,
                   EXTRACT(EPOCH FROM (NOW() - created_at)) AS age_s
            FROM memories
            WHERE namespace = $1 AND scope = $2
              AND COALESCE((metadata->>'archived')::bool, false) = false
              AND COALESCE(metadata->>'status', $3) = $3
              AND metadata->>'intent' = ANY($4::text[])
              AND jsonb_array_length(COALESCE(metadata->'read_by', '[]'::jsonb)) = 0
              AND NOT EXISTS (
                  SELECT 1 FROM memories r
                  WHERE r.namespace = memories.namespace
                    AND r.scope = memories.scope
                    AND r.metadata->>'thread_id' = memories.metadata->>'thread_id'
                    AND r.metadata->>'thread_id' IS NOT NULL
                    AND r.created_at > memories.created_at
              )
              AND EXTRACT(EPOCH FROM (NOW() - created_at)) >= $5
            ORDER BY created_at
            LIMIT $6
            """,
            INBOX_NAMESPACE, INBOX_SCOPE, INBOX_OPEN,
            list(ASK_INTENTS), cutoff_seconds, int(limit),
        )
    out = []
    for r in rows:
        md = r["metadata"] or {}
        if isinstance(md, str):
            md = json.loads(md)
        out.append({
            "id": r["key"],
            "address": r["user_id"],
            "subject": md.get("subject") or "",
            "intent": md.get("intent"),
            "from": md.get("from"),
            "age_hours": round(float(r["age_s"]) / 3600.0, 1),
            "created_at": r["created_at"].isoformat(),
            # Stated as a FACT, never a verdict. None = no watcher has ever
            # beaten for this address, which is not the same as "dead".
            # BOTH held: nobody acked it AND nobody replied in its
            # thread. Either alone is not evidence of anything.
            "unacked_and_unanswered": True,
        })
    return out
