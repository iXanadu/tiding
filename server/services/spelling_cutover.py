"""Fail-closed review of the spelling inventory for the drained migration."""

from __future__ import annotations

import hashlib
import json
from collections import defaultdict
from collections.abc import Mapping
from dataclasses import dataclass

from server.services.spelling import audit_snapshot, spelling_family_key


@dataclass(frozen=True)
class FamilyReview:
    key: str
    blockers: tuple[str, ...]
    review_digest: str
    row_refs: tuple[str, ...]


class CutoverBlocked(RuntimeError):
    """Private cutover report. Public logs can use the aggregate error text."""

    def __init__(self, unresolved: list[FamilyReview], unapproved: list[str]):
        super().__init__(
            f"spelling cutover blocked by {len(unresolved)} unresolved families "
            f"and {len(unapproved)} missing, changed, or stale dispositions"
        )
        self.unresolved = unresolved
        self.unapproved = unapproved


def _review_key(row: dict) -> str:
    # Invalid values have no normalized family. Keep their exact raw value in
    # a separate review namespace so they cannot merge with a valid key.
    return row["family_key"] or f"invalid:{row['spelling']!r}"


def cutover_reviews(report: dict) -> list[FamilyReview]:
    """Return structural blockers and delivery changes by reviewed family."""
    evidence = defaultdict(list)
    blockers = defaultdict(set)
    for row in report["rows"]:
        key = _review_key(row)
        evidence[key].append(row)
        flags = (
            ("malformed-spelling", row["invalid"] or row["malformed_seat_key"]),
            ("unresolved-holder", row["family_unresolved_holders"] or row["holder_problem"]),
            ("multiple-owners", row["family_owners"] > 1),
            ("normalized-duplicate", row["normalized_duplicate"] or row["duplicate_seat_route"]),
            ("ambiguous-live-seat", row["ambiguous_live_seat"]),
            ("source-policy", row["source_policy_violation"]),
            ("seat-missing-project", row["kind"] == "live-seat" and row["project"] is None),
        )
        blockers[key].update(label for label, applies in flags if applies)

    routes = defaultdict(list)
    for route in report["routing_impact"]["addresses"]:
        if route["changed"]:
            normal = route["normalized_address"]
            key = route.get("family_key") or spelling_family_key(normal) or f"invalid:{route['address']!r}"
            routes[key].append(route)

    result = []
    for key in sorted(evidence.keys() | routes.keys()):
        reasons = tuple(sorted(blockers[key]))
        if not reasons and not routes[key]:
            continue
        rows = sorted(evidence[key], key=lambda row: (row["kind"], row["row_ref"]))
        snapshot = json.dumps(
            {
                "rows": [{field: value for field, value in row.items() if field != "kind_total"}
                         for row in rows],
                "routes": sorted(routes[key], key=lambda route: route["address"]),
            },
            ensure_ascii=True, sort_keys=True, separators=(",", ":"), default=str,
        )
        result.append(FamilyReview(
            key, reasons, hashlib.sha256(snapshot.encode("ascii")).hexdigest(),
            tuple(row["row_ref"] for row in rows),
        ))
    return result


async def require_cutover_dispositions(
    conn, dispositions: Mapping[str, str],
) -> dict:
    """Rerun the audit under the caller's drained migration locks.

    Structural blockers must be remediated by the operator. A disposition
    approves an exact post-remediation delivery change. It can never waive
    unknown ownership, commit an ambiguous projection, or choose a survivor.
    """
    report = await audit_snapshot(conn)
    reviews = cutover_reviews(report)
    unresolved = [family for family in reviews if family.blockers]
    required = {family.key: family.review_digest for family in reviews if not family.blockers}
    unapproved = sorted(
        key for key in required.keys() | dispositions.keys()
        if required.get(key) != dispositions.get(key)
    )
    if unresolved or unapproved:
        raise CutoverBlocked(unresolved, unapproved)
    return report

# Source and route tables participate in the same drained snapshot as the
# projection. These locks are never taken by a running application worker.
_MIGRATION_LOCKS = """
LOCK TABLE public.address_role_history, public.address_roles, public.mail_signal,
    public.memories, public.principal_aliases, public.principal_keys, public.principals,
    public.project_aliases, public.seat_claimants, public.seat_homes
IN ACCESS EXCLUSIVE MODE
"""

_STRUCTURED_SCHEMA = """
ALTER TABLE public.address_roles ADD COLUMN holder_id uuid REFERENCES public.principals(id);
ALTER TABLE public.memories ADD COLUMN claimant_id uuid REFERENCES public.principals(id);
ALTER TABLE public.seat_claimants ADD COLUMN claimant_id uuid REFERENCES public.principals(id);

CREATE UNIQUE INDEX spelling_canonical_full_idx ON public.principals
    ((public.normalize_spelling(name) COLLATE "C"));
CREATE UNIQUE INDEX spelling_alias_source_idx ON public.principal_aliases
    ((public.normalize_spelling(alias) COLLATE "C"), source);
CREATE UNIQUE INDEX spelling_role_full_idx ON public.address_roles
    ((public.normalize_spelling(role) COLLATE "C"));
CREATE UNIQUE INDEX spelling_live_seat_full_idx ON public.memories (
    namespace, (public.normalize_spelling(substr(key, 6)) COLLATE "C"), project
) WHERE scope = 'seat';
CREATE INDEX spelling_live_seat_owner_idx ON public.memories (namespace, claimant_id)
    WHERE scope = 'seat';
CREATE UNIQUE INDEX spelling_durable_seat_full_idx ON public.seat_claimants (
    namespace, (public.normalize_spelling(seat) COLLATE "C"), project
);
"""

_BACKFILL_OWNERS = """
UPDATE public.address_roles r SET holder_id = p.id FROM public.principals p
    WHERE public.normalize_spelling(r.holder) COLLATE "C" = public.normalize_spelling(p.name);
UPDATE public.seat_claimants s SET claimant_id = p.id FROM public.principals p
    WHERE public.normalize_spelling(s.claimant) COLLATE "C" = public.normalize_spelling(p.name);
UPDATE public.memories m SET claimant_id = p.id FROM public.principals p
    WHERE m.scope = 'seat'
      AND (m.metadata->>'claimant_principal_id' = p.id::text OR (
          m.metadata->>'claimant_principal_id' IS NULL
          AND public.normalize_spelling(m.metadata->>'claimant_principal') COLLATE "C"
            = public.normalize_spelling(p.name)));
ALTER TABLE public.address_roles ALTER COLUMN holder_id SET NOT NULL;

-- Backfill both the durable reservation and the independent mail marker.
-- An existing durable block and owner are retained, including when a live
-- row is an unowned marker.
INSERT INTO public.seat_claimants (namespace, seat, project, claimant, claimant_id, host, mail_blocked)
SELECT m.namespace, substr(m.key, 6), m.project, p.name, m.claimant_id,
       m.metadata->>'host', coalesce(m.metadata->>'inherited_mail_blocked' = 'true', false)
FROM public.memories m
LEFT JOIN public.principals p ON p.id = m.claimant_id
WHERE m.scope = 'seat' AND (m.claimant_id IS NOT NULL OR m.metadata->>'inherited_mail_blocked' = 'true')
  AND NOT EXISTS (
    SELECT 1 FROM public.seat_claimants d
    WHERE d.namespace = m.namespace AND d.project = m.project AND d.seat <> substr(m.key, 6)
      AND public.normalize_spelling(d.seat) COLLATE "C" = public.normalize_spelling(substr(m.key, 6))
  )
ON CONFLICT (namespace, seat, project) DO UPDATE SET
    claimant = coalesce(seat_claimants.claimant, EXCLUDED.claimant),
    claimant_id = coalesce(seat_claimants.claimant_id, EXCLUDED.claimant_id),
    host = coalesce(seat_claimants.host, EXCLUDED.host),
    mail_blocked = seat_claimants.mail_blocked OR EXCLUDED.mail_blocked;

UPDATE public.seat_claimants d SET
    claimant = coalesce(d.claimant, p.name),
    claimant_id = coalesce(d.claimant_id, m.claimant_id),
    host = coalesce(d.host, m.metadata->>'host'),
    mail_blocked = d.mail_blocked OR coalesce(m.metadata->>'inherited_mail_blocked' = 'true', false)
FROM public.memories m LEFT JOIN public.principals p ON p.id = m.claimant_id
WHERE m.scope = 'seat' AND m.namespace = d.namespace AND m.project = d.project
  AND d.seat <> substr(m.key, 6)
  AND public.normalize_spelling(d.seat) COLLATE "C" = public.normalize_spelling(substr(m.key, 6));
"""

_SOURCE_PROJECTION = """
WITH unnormalized(kind, source_id, raw, principal_id) AS (
    SELECT 'canonical', id::text, name, id FROM public.principals
    UNION ALL
    SELECT 'alias', id::text, alias, principal_id FROM public.principal_aliases
    UNION ALL
    SELECT 'role', public.normalize_spelling(role), role, holder_id FROM public.address_roles
    UNION ALL
    SELECT 'live-seat', id::text, substr(key, 6), claimant_id
        FROM public.memories WHERE scope = 'seat' AND claimant_id IS NOT NULL
    UNION ALL
    SELECT 'durable-seat', jsonb_build_array(namespace, project, seat)::text, seat, claimant_id
        FROM public.seat_claimants WHERE claimant_id IS NOT NULL
), normalized AS (
    SELECT kind, source_id, public.normalize_spelling(raw) AS full_spelling, principal_id
    FROM unnormalized
)
SELECT kind, source_id, full_spelling, public.spelling_family_key(full_spelling) AS spelling, principal_id
FROM normalized
"""

_PUBLIC_FUNCTIONS = (
    "prepare_spellings(text[], text[])",
    "finish_spellings()",
    "prelock_spelling_credentials(uuid[])",
    "lock_inbox_names(text, text[])",
    "handover(text, uuid, uuid, text)",
    "transfer_alias(text, text, uuid, uuid)",
)
_PROTECTED_TABLES = (
    "spelling_registry", "spelling_claims", "spelling_preparation", "spelling_role_handover",
    "seat_claimants",
)
_SOURCE_TABLES = (
    "principals", "principal_aliases", "address_roles", "memories", "seat_homes", "project_aliases",
)


_RUNTIME_ANCESTORS = """
WITH RECURSIVE memberships(oid) AS (
    SELECT oid FROM pg_roles WHERE rolname = $1
    UNION
    SELECT m.roleid FROM pg_auth_members m JOIN memberships r ON r.oid = m.member
)
"""


async def _check_runtime_role(conn, runtime: str) -> None:
    allowed = await conn.fetchval(_RUNTIME_ANCESTORS + """
        SELECT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = $1)
            AND NOT EXISTS (
                SELECT 1 FROM pg_roles WHERE oid IN (SELECT oid FROM memberships)
                   AND (rolname IN (current_user, session_user) OR rolsuper OR rolcreaterole)
            )
    """, runtime)
    if not allowed:
        raise RuntimeError("the runtime role must be distinct from the schema owner and maintenance login")


async def _validate_privileges(conn, runtime: str) -> None:
    if not await conn.fetchval(_RUNTIME_ANCESTORS + """
        SELECT count(*) = cardinality($2::text[]) AND coalesce(bool_and(
            t.tableowner = current_user
              AND t.tableowner::regrole NOT IN (SELECT oid FROM memberships)
              AND NOT has_table_privilege($1, format('%I.%I', t.schemaname, t.tablename),
                                          'INSERT,UPDATE,DELETE,TRUNCATE')
              AND NOT has_any_column_privilege($1, format('%I.%I', t.schemaname, t.tablename),
                                               'INSERT,UPDATE')
        ), false)
        FROM pg_catalog.pg_tables t
        WHERE t.schemaname = 'public' AND t.tablename = ANY($2::text[])
    """, runtime, list(_PROTECTED_TABLES)):
        raise RuntimeError("protected spelling table ownership or runtime privileges are invalid")
    if await conn.fetchval(_RUNTIME_ANCESTORS + """
        SELECT EXISTS (
            SELECT 1 FROM pg_catalog.pg_tables t
            WHERE t.schemaname = 'public' AND t.tablename = ANY($2::text[])
              AND (t.tableowner::regrole IN (SELECT oid FROM memberships)
                OR has_table_privilege($1, format('%I.%I', t.schemaname, t.tablename), 'TRUNCATE'))
        )
    """, runtime, list(_SOURCE_TABLES)):
        raise RuntimeError("runtime can bypass the spelling source triggers")
    if not await conn.fetchval("""
        SELECT count(*) = cardinality($1::text[]) AND coalesce(bool_and(
            p.prosecdef AND p.proowner = current_user::regrole AND p.proconfig = ARRAY['search_path=pg_catalog']
        ), false)
        FROM pg_proc p JOIN pg_namespace n ON n.oid = p.pronamespace
        WHERE n.nspname = 'public' AND p.proname = ANY($1::text[])
    """, ["prepare_spellings", "finish_spellings", "handover", "transfer_alias",
          "project_memory_spelling", "project_identity_spelling", "guard_route_spelling",
          "prelock_spelling_credentials", "revoke_displaced_session_key"]):
        raise RuntimeError("protected spelling writers must use the expected definer and search path")


async def migrate_spellings(conn, runtime: str, dispositions: Mapping[str, str]) -> None:
    """Rehearse the drained install on a disposable restore as its schema owner.

    The current runtime does not activate the projection. Complete writer
    conversion before deploying the migration and granting runtime writes.
    """
    from server.db import SCHEMA_SQL, _render_migrate_sql

    async with conn.transaction():
        await conn.execute("SET LOCAL search_path TO pg_catalog, public")
        await _check_runtime_role(conn, runtime)
        if await conn.fetchval("SELECT to_regclass('public.spelling_registry') IS NOT NULL"):
            await _validate_privileges(conn, runtime)
            return
        # The existing installer uses unqualified CREATE FUNCTION and CREATE
        # TABLE, so put its intended target schema first for this block.
        await conn.execute("SET LOCAL search_path TO public, pg_catalog")
        fresh = not await conn.fetchval("SELECT to_regclass('public.memories') IS NOT NULL")
        if fresh:
            await conn.execute(SCHEMA_SQL)
        await conn.execute(_MIGRATION_LOCKS)
        await require_cutover_dispositions(conn, dispositions)
        if not fresh:
            await conn.execute(SCHEMA_SQL)
        await conn.execute(_render_migrate_sql())
        await _install_spelling_projection(conn)

        role = await conn.fetchval("SELECT quote_ident($1)", runtime)
        await conn.execute(f"""
            REVOKE INSERT, UPDATE, DELETE, TRUNCATE ON public.seat_claimants FROM PUBLIC, {role};
            GRANT SELECT ON public.seat_claimants, public.spelling_registry,
                public.spelling_claims TO {role};
        """)
        for routine in _PUBLIC_FUNCTIONS:
            await conn.execute(f"GRANT EXECUTE ON FUNCTION public.{routine} TO {role}")
        await _validate_privileges(conn, runtime)


async def _install_spelling_projection(conn) -> None:
    """Install under the owner, after draining and reconciling the legacy sources."""
    from server.services import spelling_protocol

    await conn.execute(spelling_protocol.SCHEMA_SQL)
    await conn.execute(_STRUCTURED_SCHEMA)
    await conn.execute(_BACKFILL_OWNERS)
    await conn.execute(f"""
        INSERT INTO public.spelling_registry (spelling, principal_id)
        SELECT DISTINCT spelling, principal_id FROM ({_SOURCE_PROJECTION}) sources;
        INSERT INTO public.spelling_claims (kind, source_id, full_spelling, spelling, principal_id)
        {_SOURCE_PROJECTION};
    """)
    if await conn.fetchval(f"""
        WITH expected AS ({_SOURCE_PROJECTION}), diff AS (
            (SELECT * FROM expected EXCEPT SELECT * FROM public.spelling_claims)
            UNION ALL
            (SELECT * FROM public.spelling_claims EXCEPT SELECT * FROM expected)
        )
        SELECT EXISTS (SELECT 1 FROM diff)
    """):
        raise RuntimeError("spelling projection differs from sources")
    await conn.execute(spelling_protocol.IDENTITY_TRIGGER_SQL)
    await conn.execute(spelling_protocol.SEAT_TRIGGER_SQL)
