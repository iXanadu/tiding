"""Issue and bind session credentials inside the seat registry's transactions."""

from uuid import uuid4

from fastapi import HTTPException

from server.config import settings
from server.db import get_pool
from server.dependencies import check_namespace_access
from server.services import project_alias
from server.services.audit_service import write_audit
from server.services.inbox_authz import lock_names
from server.services.smoke_gate import refuse_mutation
from server.token_format import SESSION_TOKEN_PREFIX, generate_raw_token


def usable_child(namespace_parameter: str) -> str:
    """An unexpired pending key or a claimed key still holding its exact occupancy."""
    return f"""
        ((k.claimed_at IS NULL AND k.pending_expires_at > clock_timestamp())
         OR (k.claimed_at IS NOT NULL AND EXISTS (
             SELECT 1 FROM memories s
             WHERE s.namespace = {namespace_parameter} AND s.scope = 'seat' AND s.user_id = 'global'
               AND s.project = k.bound_project AND s.key = 'seat/' || k.bound_seat
               AND s.metadata->>'session_key' = k.bound_session_key
               AND s.metadata->>'session_nonce' = k.bound_nonce
               AND s.metadata->>'session_credential_id' = k.id::text
         )))
    """


def refusal(code: str, status: int = 403) -> HTTPException:
    return HTTPException(status, detail={"code": code})


class MintQuotaExceeded(Exception):
    def __init__(self, principal, detail):
        self.principal = principal
        self.detail = detail


async def lock_project(conn, project: str) -> None:
    # A takeover can move between session keys in this project. Serialize the
    # decision with claims and closes of either key, including empty slots.
    await lock_names(conn, "session-credentials", [project])


async def set_revocation_actor(conn, actor: str, reason: str) -> None:
    await conn.execute(
        "SELECT set_config('tiding.session_actor', $1, true),"
        " set_config('tiding.session_reason', $2, true)",
        actor, reason,
    )


async def audit_stale_takeover(conn, principal, seat):
    await write_audit(
        conn, "session_key.takeover", principal,
        {"target": principal["name"], "actor": principal["name"],
         "seat": seat, "reason": "stale_takeover"},
        principal["id"], wall_clock=True,
    )


async def _lock_unmarked_principal(conn, principal_id):
    from server.auth import invalid_token_detail
    from server.services.principal_service import _SMOKE_LIVE_SQL

    current = await conn.fetchrow(
        f"""
        SELECT id, name, is_admin, active, write_namespaces,
               smoke_created_by, smoke_expires_at, {_SMOKE_LIVE_SQL} AS live
        FROM principals p WHERE id = $1 FOR NO KEY UPDATE
        """,
        principal_id,
    )
    if not current or not current["active"] or not current["live"]:
        raise HTTPException(401, detail=invalid_token_detail())
    refuse_mutation(current)
    return current


async def lock_principal(conn, credential, principal, namespace):
    from server.auth import invalid_token_detail, is_owner_relay

    current = await _lock_unmarked_principal(conn, principal["id"])
    if current["is_admin"] or is_owner_relay(dict(current)):
        raise refusal("session_key_privileged_principal")
    check_namespace_access(dict(current), namespace, "write", force=True)
    key = await conn.fetchrow(
        """
        SELECT k.*, parent.name AS parent_key_name
        FROM principal_keys k LEFT JOIN principal_keys parent
          ON parent.id = k.parent_key_id AND parent.principal_id = k.principal_id
         AND parent.kind = 'machine' AND parent.active
        WHERE k.id = $1 AND k.token_hash = $2 AND k.principal_id = $3 AND k.active
        FOR NO KEY UPDATE OF k
        """,
        credential.key_id, credential.token_hash, current["id"],
    )
    if key is None or (key["kind"] == "session" and (
        key["parent_key_name"] is None or not settings.session_keys_enabled_for({
            "name": current["name"], "key_kind": "session", "parent_key_name": key["parent_key_name"],
            "bound_session_key": key["bound_session_key"],
        })
    )):
        raise HTTPException(401, detail=invalid_token_detail())
    return key


async def mint_pending(conn, parent, principal, namespace, project, session_key, nonce=None):
    from server.auth import invalid_token_detail
    from server.services.principal_service import _hash_token, _token_lookup

    await _lock_unmarked_principal(conn, parent["principal_id"])

    if parent["kind"] != "machine":
        raise refusal("session_key_child_ceiling")
    if await conn.fetchval(
        """
        SELECT EXISTS (SELECT 1 FROM principal_keys WHERE parent_key_id = $1
          AND kind = 'session' AND active AND bound_session_key = $2 AND claimed_at IS NOT NULL)
        """,
        parent["id"], session_key,
    ):
        raise refusal("session_key_occupancy_held", 409)
    selectors = settings.session_key_selectors
    principal_name = principal["name"]
    children = await conn.fetchrow(
        f"""
        SELECT count(*) AS principal_count,
               count(*) FILTER (WHERE k.parent_key_id = $1) AS parent_count,
               max(k.name) FILTER (WHERE k.parent_key_id = $1 AND k.bound_session_key = $4)
                   AS replacing
        FROM principal_keys k
        WHERE k.principal_id = $2 AND k.kind = 'session' AND k.active AND {usable_child("$3")}
          AND ($5::bool OR EXISTS (
              SELECT 1 FROM principal_keys parent WHERE parent.id = k.parent_key_id
                AND (
                    ($7::text || '/' || parent.name) = ANY($6::text[])
                    OR ($7 || '#' || k.bound_session_key) = ANY($6::text[])
                    OR ($7 || '/' || parent.name || '#' || k.bound_session_key) = ANY($6::text[])
                )
          ))
        """,
        parent["id"], parent["principal_id"], namespace, session_key,
        not selectors or principal_name in selectors,
        list(selectors), principal_name,
    )
    minted = await conn.fetchval(
        """
        SELECT count(*) FROM audit_log
        WHERE action = 'session_key.mint' AND detail::jsonb->>'parent_key_id' = $1
          AND created_at > statement_timestamp() - interval '1 minute'
          AND ($2::timestamptz IS NULL OR created_at >= $2)
        """,
        str(parent["id"]), parent["rotated_at"],
    )
    key_id = uuid4()
    name = f"s-{key_id.hex}"
    detail = {
        "target": principal["name"], "parent_key_id": str(parent["id"]),
        "parent_key_name": parent["name"], "child_key_name": name,
        "actor": principal["name"],
    }
    replacement = int(children["replacing"] is not None)
    if minted >= settings.session_key_mints_per_minute:
        reason = "rolling_minute"
    elif children["parent_count"] - replacement >= settings.session_keys_per_parent:
        reason = "parent_limit"
    elif children["principal_count"] - replacement >= settings.session_keys_per_principal:
        reason = "principal_limit"
    else:
        reason = None
    if reason:
        raise MintQuotaExceeded(principal, {**detail, "reason": reason})

    # Serialize reservations through the locked principal row across both
    # mint paths. Never hash a request whose quota check already failed.
    raw = generate_raw_token(SESSION_TOKEN_PREFIX)
    hashed = await _hash_token(raw)
    await set_revocation_actor(conn, principal["name"], "pending_replaced")
    await conn.execute(
        """
        UPDATE principal_keys SET active = false
        WHERE parent_key_id = $1 AND bound_session_key = $2
          AND kind = 'session' AND active AND claimed_at IS NULL
        """,
        parent["id"], session_key,
    )
    child = await conn.fetchrow(
        """
        INSERT INTO principal_keys
            (id, principal_id, name, token_hash, token_lookup, kind, issuer, parent_key_id,
             bound_project, bound_session_key, pending_expires_at, bound_nonce)
        SELECT $1, p.id, $3, $4, $5, 'session', '{"is_admin": false}', $6, $7, $8,
               clock_timestamp() + make_interval(secs => $9), $11
        FROM principals p
        WHERE p.id = $2 AND p.active
          AND p.smoke_created_by IS NULL AND p.smoke_expires_at IS NULL
        RETURNING *, $10::text AS parent_key_name
        """,
        key_id, parent["principal_id"], name, hashed, _token_lookup(raw), parent["id"],
        project, session_key, settings.session_key_pending_seconds, parent["name"], nonce,
    )
    if child is None:
        raise HTTPException(401, detail=invalid_token_detail())
    await write_audit(conn, "session_key.mint", principal,
                      {**detail, "reason": "issued"}, principal["id"], wall_clock=True)
    return child, raw


async def audit_quota(exc: MintQuotaExceeded) -> HTTPException:
    pool = await get_pool()
    async with pool.acquire() as conn:
        await write_audit(conn, "session_key.quota_refused", exc.principal,
                          exc.detail, exc.principal["id"], wall_clock=True)
    return refusal("session_key_quota", 429)


_SLOT_CHILD = """
    SELECT id, parent_key_id, principal_id, bound_seat, bound_nonce, bound_session_key
    FROM principal_keys
    WHERE kind = 'session' AND active AND claimed_at IS NOT NULL
      AND bound_project = {project} AND bound_session_key = {slot}
"""


async def slot_claimed_child(conn, project, session_key):
    return await conn.fetchrow(_SLOT_CHILD.format(project="$1", slot="$2"), project, session_key)


async def issue(credential, principal, namespace, project, session_key, nonce=None):
    from server.services.session_registry import prepare_session_mint

    if not settings.session_keys_enabled_for(principal, session_key):
        raise refusal("session_keys_disabled")
    if credential is None:
        raise refusal("session_key_machine_required", 401)
    if principal["key_kind"] == "session":
        raise refusal("session_key_child_ceiling")
    project = project_alias.canonical(project)
    pool = await get_pool()
    try:
        async with pool.acquire() as conn, conn.transaction():
            await lock_project(conn, project)
            parent = await lock_principal(conn, credential, principal, namespace)
            await prepare_session_mint(conn, parent, principal, project, session_key, nonce)
            child, raw = await mint_pending(conn, parent, principal, namespace, project, session_key, nonce)
    except MintQuotaExceeded as exc:
        raise await audit_quota(exc) from None
    return {"key_name": child["name"], "raw_token": raw}


async def bind(conn, child, principal, namespace, seat, nonce):
    from server.auth import invalid_token_detail

    current = await _lock_unmarked_principal(conn, principal["id"])
    if current["id"] != child["principal_id"]:
        raise HTTPException(401, detail=invalid_token_detail())
    bound = await conn.fetchval(
        """
        UPDATE memories
        SET metadata = metadata || jsonb_build_object(
            'session_credential_id', $6::text, 'session_parent_key_id', $7::text
        )
        WHERE namespace = $1 AND scope = 'seat' AND user_id = 'global' AND project = $2
          AND key = 'seat/' || $3 AND metadata->>'session_key' = $4
          AND metadata->>'session_nonce' = $5 AND metadata->>'session_credential_id' IS NULL
        RETURNING id
        """,
        namespace, child["bound_project"], seat, child["bound_session_key"], nonce,
        str(child["id"]), str(child["parent_key_id"]),
    )
    if bound is None:
        raise refusal("session_key_occupancy_held", 409)
    claimed = await conn.fetchval(
        """
        UPDATE principal_keys
        SET bound_seat = $2, bound_nonce = $3, claimed_at = clock_timestamp()
        WHERE id = $1 AND active AND pending_expires_at > clock_timestamp()
        RETURNING id
        """,
        child["id"], seat, nonce,
    )
    if claimed is None:
        raise HTTPException(401, detail=invalid_token_detail())
    await write_audit(
        conn, "session_key.claim_bind", principal,
        {"target": principal["name"], "parent_key_name": child["parent_key_name"],
         "child_key_name": child["name"], "actor": principal["name"], "reason": "claimed",
         "seat": seat},
        principal["id"], wall_clock=True,
    )


async def may_close(conn, row, credential, nonce, namespace):
    child_id = row.get("session_credential_id")
    parent_id = row.get("session_parent_key_id")
    child_caller = credential is not None and credential.kind == "session"
    if not parent_id:
        return not child_caller
    if not credential or not nonce or nonce != row.get("session_nonce"):
        return False
    expected = child_id if child_caller else parent_id
    if str(credential.key_id) != expected:
        return False

    principal = await conn.fetchrow(
        """
        SELECT p.id, p.name, p.is_admin, p.write_namespaces
        FROM principals p JOIN principal_keys k ON k.principal_id = p.id
        WHERE k.id = $1
        """,
        credential.key_id,
    )
    from server.services.principal_service import credential_active_on
    if not principal or not await credential_active_on(conn, credential):
        return False
    check_namespace_access(dict(principal), namespace, "write", force=True)
    return True


async def janitor(batch_size=500):
    pool = await get_pool()
    while True:
        async with pool.acquire() as conn, conn.transaction():
            await set_revocation_actor(conn, "system:session-key-janitor", "expired_or_orphaned")
            deactivated = await conn.fetchval(
                f"""
                WITH batch AS (
                    SELECT k.id FROM principal_keys k
                    WHERE k.kind = 'session' AND k.active
                      AND (NOT COALESCE({usable_child("$2")}, false) OR NOT EXISTS (
                          SELECT 1 FROM principal_keys parent
                          JOIN principals p ON p.id = parent.principal_id
                          WHERE parent.id = k.parent_key_id AND parent.active AND p.active
                      ))
                    ORDER BY k.created_at LIMIT $1 FOR NO KEY UPDATE OF k SKIP LOCKED
                ), deactivated AS (
                    UPDATE principal_keys SET active = false WHERE id IN (SELECT id FROM batch)
                    RETURNING id
                )
                SELECT count(*) FROM deactivated
                """,
                batch_size, settings.primary_namespace,
            )
            pruned = await conn.fetchval(
                """
                WITH batch AS (
                    SELECT id FROM principal_keys
                    WHERE kind = 'session' AND NOT active
                      AND deactivated_at <= clock_timestamp() - make_interval(days => $2)
                    ORDER BY deactivated_at LIMIT $1 FOR UPDATE SKIP LOCKED
                ), pruned AS (
                    DELETE FROM principal_keys WHERE id IN (SELECT id FROM batch)
                    RETURNING id
                )
                SELECT count(*) FROM pruned
                """,
                batch_size, settings.session_key_retention_days,
            )
        if max(deactivated, pruned) < batch_size:
            return
