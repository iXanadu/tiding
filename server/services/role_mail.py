"""Role assignment and read-only mail authorization for exact occupancies."""

import json
from dataclasses import dataclass
from uuid import uuid4

from fastapi import HTTPException

from server.config import settings
from server.db import CURRENT_ROLE_MAIL_HEAD, get_pool
from server.dependencies import check_namespace_access
from server.services import project_alias, session_credentials
from server.services.audit_service import write_audit
from server.services.principal_service import PrincipalCredential, credential_active_on
from server.services.project_partition import EFFECTIVE_PERSON_SQL

ROLES = frozenset({"senior_staff", "product", "pm", "worker"})


@dataclass(frozen=True)
class RoleGrant:
    role: str
    actor: dict
    credential: PrincipalCredential


def require_assigner(principal, credential):
    from server.services.principal_service import smoke_binding

    if smoke_binding(principal) is not None:
        raise session_credentials.refusal("smoke_session_restricted")
    if not principal or not principal.get("assign_roles") or not credential or credential.kind != "machine":
        raise session_credentials.refusal("role_assignment_required")


async def holder_for_grant(actor, credential, role, holder_key_name, nonce, runtime):
    require_assigner(actor, credential)
    check_namespace_access({**actor, "is_admin": False}, settings.primary_namespace, "write", force=True)
    if role not in ROLES or not holder_key_name or not nonce or runtime:
        raise session_credentials.refusal("role_grant_invalid", 422)
    pool = await get_pool()
    async with pool.acquire() as conn:
        holder = await conn.fetchrow(
            """
            SELECT p.id, p.name, p.active, p.is_admin, p.write_namespaces,
                   p.smoke_created_by, p.smoke_expires_at,
                   k.id AS child_id, k.token_hash, k.kind AS key_kind,
                   parent.name AS parent_key_name, k.bound_session_key, k.bound_project,
                   k.bound_seat, k.bound_nonce, k.id AS key_id, k.parent_key_id
            FROM principal_keys k JOIN principals p ON p.id = k.principal_id
            JOIN principal_keys parent ON parent.id = k.parent_key_id
            WHERE k.name = $1 AND k.kind = 'session' AND k.active AND p.active
            """,
            holder_key_name,
        )
    if not holder or not settings.session_keys_enabled_for(dict(holder)):
        raise session_credentials.refusal("role_holder_invalid")
    from server.services.principal_service import is_smoke_marked
    if is_smoke_marked(holder):
        raise session_credentials.refusal("smoke_session_restricted")
    principal = dict(holder)
    principal["id"] = str(holder["id"])
    holder_credential = PrincipalCredential(holder["child_id"], principal.pop("token_hash"), "session")
    return principal, holder_credential, RoleGrant(role, actor, credential)


async def verify_grant(conn, grant, holder, key, namespace, project, slot, nonce):
    actor = await conn.fetchrow(
        """
        SELECT p.id, p.name, p.assign_roles, p.write_namespaces
        FROM principals p JOIN principal_keys k ON k.principal_id = p.id
        WHERE p.id = $1 AND p.active AND k.id = $2 AND k.kind = 'machine'
          AND k.active AND k.token_hash = $3
        FOR SHARE OF p, k
        """,
        grant.actor["id"], grant.credential.key_id, grant.credential.token_hash,
    )
    require_assigner(actor, grant.credential)
    check_namespace_access({**actor, "is_admin": False}, namespace, "write", force=True)
    if (key["bound_project"], key["bound_session_key"], key["bound_nonce"]) != (project, slot, nonce):
        raise session_credentials.refusal("role_holder_invalid")
    if key["claimed_at"] is None and not await conn.fetchval(
        "SELECT $1::timestamptz > clock_timestamp()", key["pending_expires_at"],
    ):
        raise session_credentials.refusal("role_holder_invalid")
    person = await conn.fetchval(
        f"SELECT {EFFECTIVE_PERSON_SQL} FROM principals WHERE id = $1", holder["id"],
    )
    previous = await conn.fetchrow("SELECT * FROM role_mail_occupancies WHERE child_id = $1", key["id"])
    if key["claimed_at"] is not None:
        if not previous or previous["role"] != grant.role or previous["person"] != person:
            raise session_credentials.refusal("role_grant_conflict", 409)
    elif grant.role == "pm" and await conn.fetchval(
        """
        SELECT EXISTS (
            SELECT 1 FROM role_mail_occupancies o
            JOIN principal_keys k ON k.id = o.child_id AND k.active
            JOIN principal_keys parent ON parent.id = k.parent_key_id AND parent.active
            JOIN principals p ON p.id = k.principal_id AND p.active
            JOIN memories s ON s.namespace = o.namespace AND s.scope = 'seat'
                 AND s.user_id = 'global' AND s.project = o.project AND s.key = 'seat/' || o.seat
                 AND s.metadata->>'role_occupancy_id' = o.id::text
            WHERE o.namespace = $1 AND o.project = ANY($2::text[]) AND o.person = $3 AND o.role = 'pm'
              AND o.certificate_id IS NULL
        )
        """,
        namespace, project_alias.family(project), person,
    ):
        raise session_credentials.refusal("role_pm_occupied", 409)
    return person


async def record_grant(conn, grant, person, holder, key, namespace, project, seat, nonce):
    occupancy = uuid4()
    inserted = await conn.fetchval(
        """
        INSERT INTO role_mail_occupancies
            (id, namespace, project, person, role, seat, host, session_key, nonce, child_id,
             parent_id, launcher_id, granted_at)
        SELECT $1, namespace, project, $2, $3, $4, metadata->>'host',
               metadata->>'session_key', $5, $6, $7, $8, clock_timestamp()
        FROM memories WHERE namespace = $9 AND project = $10 AND scope = 'seat'
            AND user_id = 'global' AND key = 'seat/' || $4
            AND metadata->>'session_credential_id' = $6::uuid::text
        RETURNING id
        """,
        occupancy, person, grant.role, seat, nonce, key["id"], key["parent_key_id"],
        grant.actor["id"], namespace, project,
    )
    if inserted is None:
        raise session_credentials.refusal("role_holder_invalid")
    await conn.execute(
        """
        UPDATE memories SET metadata = metadata || jsonb_build_object(
            'assigned_role', $1::text, 'role_person', $2::text, 'role_occupancy_id', $3::uuid::text)
        WHERE namespace = $4 AND project = $5 AND scope = 'seat' AND user_id = 'global'
          AND key = 'seat/' || $6 AND metadata->>'session_credential_id' = $7::uuid::text
        """,
        grant.role, person, occupancy, namespace, project, seat, key["id"],
    )
    durable_head = await conn.fetchval(
        """
        UPDATE seat_claimants SET role_occupancy_id = $1
        WHERE namespace = $2 AND project = $3 AND seat = $4
        RETURNING role_occupancy_id
        """,
        occupancy, namespace, project, seat,
    )
    if durable_head is None:
        raise session_credentials.refusal("role_holder_invalid")
    await write_audit(conn, "role_mail.grant", grant.actor, {
        "target": holder["name"], "project": project, "seat": seat,
        "role": grant.role, "occupancy": str(occupancy),
    }, holder["id"])


async def recipient_assignment(conn, namespace, address):
    seat, _, host = address.partition("@")
    if ":" in seat:
        return None
    rows = await conn.fetch(
        f"""
        SELECT CASE WHEN (o.certificate_id IS NOT NULL OR p.effective_person = o.person)
                          AND {CURRENT_ROLE_MAIL_HEAD}
                    THEN h.role_occupancy_id END AS role_occupancy_id, h.mail_blocked, o.host
        FROM seat_claimants h LEFT JOIN role_mail_occupancies o ON o.id = h.role_occupancy_id
        LEFT JOIN principal_keys k ON k.id = o.child_id
        LEFT JOIN (
            SELECT id, {EFFECTIVE_PERSON_SQL} AS effective_person FROM principals WHERE active
        ) p ON p.id = k.principal_id
        WHERE h.namespace = $1 AND h.seat = $2
        """,
        namespace, seat,
    )
    if len(rows) == 1 and not rows[0]["mail_blocked"] and (not host or host == rows[0]["host"]):
        return rows[0]["role_occupancy_id"]
    return None


async def sender_assignment(conn, namespace, binding):
    return await conn.fetchval(
        f"""
        SELECT o.id FROM role_mail_occupancies o
        JOIN seat_claimants h ON (h.namespace, h.project, h.seat) = (o.namespace, o.project, o.seat)
             AND h.role_occupancy_id = o.id
        JOIN principal_keys k ON k.id = o.child_id AND k.active
        JOIN principal_keys parent ON parent.id = k.parent_key_id AND parent.active
        JOIN (
            SELECT id, {EFFECTIVE_PERSON_SQL} AS effective_person FROM principals WHERE active
        ) p ON p.id = k.principal_id
        WHERE o.namespace = $1 AND o.child_id = $2::text::uuid AND o.seat = $3 AND o.nonce = $4
          AND o.person = p.effective_person AND o.certificate_id IS NULL
          AND {CURRENT_ROLE_MAIL_HEAD}
        """,
        namespace, binding["from_child_key_id"], binding["from_seat"], binding["from_nonce"],
    )


async def death_occupancy(conn, namespace, project, slot, seat, nonce, died_at):
    if not nonce or not slot:
        return None
    rows = await conn.fetch(
        """
        SELECT id, child_id, parent_id FROM role_mail_occupancies
        WHERE namespace = $1 AND project = ANY($2::text[]) AND session_key = $3 AND seat = $4
          AND nonce = $5 AND granted_at <= $6 AND certificate_id IS NULL
        FOR UPDATE
        """,
        namespace, project_alias.family(project), slot, seat, nonce, died_at,
    )
    return rows[0] if len(rows) == 1 else None


async def pin_death(conn, occupancy, certificate_id, died_at, metadata):
    await conn.execute(
        """
        UPDATE role_mail_occupancies
        SET certificate_id = $2, certificate_revision = $3, certificate_evidence = $4::jsonb
        WHERE id = $1 AND certificate_id IS NULL
        """,
        occupancy["id"], certificate_id, died_at, json.dumps(metadata),
    )


async def eligible_mail(
    conn, principal, credential, namespace, *, message_id=None, address=None,
    query=None, since=None, until=None, thread_id=None, counterpart=None, before=None, limit=26,
):
    """The only role expansion, shared by history and exact-message reads."""
    if not principal or not credential or credential.kind != "session":
        raise session_credentials.refusal("role_binding_required")
    if not await credential_active_on(conn, credential):
        raise session_credentials.refusal("role_binding_required")
    check_namespace_access(principal, namespace, "read", force=True)
    current = await conn.fetchrow(
        f"""
        SELECT o.*, p.read_namespaces
        FROM principal_keys k JOIN (
             SELECT id, read_namespaces, {EFFECTIVE_PERSON_SQL} AS effective_person
             FROM principals WHERE active
        ) p ON p.id = k.principal_id
        JOIN role_mail_occupancies o ON o.child_id = k.id
        JOIN memories s ON s.namespace = o.namespace AND s.scope = 'seat' AND s.user_id = 'global'
             AND s.project = k.bound_project AND s.key = 'seat/' || k.bound_seat
             AND s.metadata->>'role_occupancy_id' = o.id::text
             AND s.metadata->>'session_credential_id' = k.id::text
             AND s.metadata->>'session_nonce' = o.nonce
             AND s.metadata->>'session_key' = o.session_key
        WHERE k.id = $1 AND o.namespace = $2 AND o.person = p.effective_person
          AND o.certificate_id IS NULL AND k.claimed_at IS NOT NULL
        """,
        credential.key_id, namespace,
    )
    if not current:
        raise session_credentials.refusal("role_binding_required")
    check_namespace_access(dict(current), namespace, "read", force=True)
    if current["role"] == "worker":
        raise session_credentials.refusal("role_history_disabled")
    family = project_alias.family(current["project"])
    rows = await conn.fetch(
        """
        WITH predecessors AS (
            SELECT * FROM role_mail_occupancies
            WHERE namespace = $1 AND project = ANY($2::text[]) AND person = $3 AND role = $4
              AND certificate_id IS NOT NULL AND certificate_evidence IS NOT NULL
        ), correspondence AS (
            SELECT m.id AS message_id, p.seat, 'to' AS direction, m.metadata->>'from' AS counterpart
            FROM predecessors p JOIN memories m ON m.metadata->>'recipient_role_occupancy_id' = p.id::text
            WHERE m.namespace = $1 AND m.scope = 'inbox' AND ($5::text IS NULL OR m.key = $5)
            UNION ALL
            SELECT m.id, p.seat, 'from', m.user_id
            FROM predecessors p JOIN memories m ON m.metadata->>'sender_role_occupancy_id' = p.id::text
            WHERE m.namespace = $1 AND m.scope = 'inbox' AND ($5::text IS NULL OR m.key = $5)
              AND (m.metadata->>'from_seat', m.metadata->>'from_nonce', m.metadata->>'from_project',
                   m.metadata->>'from_child_key_id') = (p.seat, p.nonce, p.project, p.child_id::text)
              AND m.created_at BETWEEN p.granted_at AND p.certificate_revision
            UNION ALL
            SELECT m.id, p.seat, e.direction,
                   CASE e.direction WHEN 'to' THEN m.metadata->>'from' ELSE m.user_id END
            FROM predecessors p JOIN role_mail_legacy_evidence e ON e.occupancy_id = p.id
            JOIN memories m ON m.id = e.message_id AND m.key = e.message_key
            WHERE m.namespace = $1 AND m.scope = 'inbox' AND ($5::text IS NULL OR m.key = $5)
        ), matches AS (
            SELECT message_id,
                jsonb_agg(DISTINCT jsonb_build_object('seat', seat, 'direction', direction)) AS entries
            FROM correspondence WHERE $9::text IS NULL OR counterpart = $9
            GROUP BY message_id
        )
        SELECT m.*, matches.entries AS role_matches
        FROM matches JOIN memories m ON m.id = matches.message_id
        WHERE m.namespace = $1 AND m.scope = 'inbox'
          AND ($5::text IS NULL OR m.key = $5)
          AND ($6::text IS NULL OR m.user_id = $6)
          AND ($7::text IS NULL OR strpos(lower(COALESCE(m.metadata->>'subject', '') || ' ' || m.value),
                                         lower($7)) > 0)
          AND ($8::text IS NULL OR m.metadata->>'thread_id' = $8)
          AND ($10::timestamptz IS NULL OR m.created_at >= $10)
          AND ($11::timestamptz IS NULL OR m.created_at < $11)
          AND ($12::timestamptz IS NULL OR (m.created_at, m.id) < ($12, $13::bigint))
          AND (m.expires_at IS NULL OR m.expires_at > now())
          AND COALESCE(m.metadata->>'status', '') <> 'deletion_requested'
        ORDER BY m.created_at DESC, m.id DESC LIMIT $14
        """,
        namespace, family, current["person"], current["role"], message_id, address,
        query, thread_id, counterpart, since, until,
        before[0] if before else None, before[1] if before else None, limit,
    )
    return current, rows
