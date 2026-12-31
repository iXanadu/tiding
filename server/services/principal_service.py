"""Principal management service: CRUD, token/password hashing, alias resolution."""

import asyncio
import hashlib
import json
import re
import time
from collections.abc import Collection
from dataclasses import dataclass, field
from uuid import UUID

import asyncpg
import bcrypt

from server.config import settings
from server.db import get_pool
from server.services.audit_service import write_audit
from server.services.inbox_authz import PRINCIPAL_RENAME_ALIASES_SQL
from server.services.session_credentials import set_revocation_actor, usable_child
from server.token_format import PRINCIPAL_TOKEN_PREFIX, generate_raw_token


# --- Hashing helpers ---

def _bcrypt_input(plaintext: str) -> bytes:
    """bcrypt silently truncates input at 72 bytes — pre-hash anything longer
    so the full secret participates. Inputs ≤72 bytes pass through unchanged,
    which keeps every existing stored hash valid."""
    raw = plaintext.encode()
    if len(raw) > 72:
        return hashlib.sha256(raw).hexdigest().encode()
    return raw


def _token_lookup(raw_token: str) -> str:
    """Deterministic indexed lookup key for a token (SHA-256 hex). The token
    itself is high-entropy, so the digest is not reversible/bruteforceable;
    bcrypt remains the stored verifier."""
    return hashlib.sha256(raw_token.encode()).hexdigest()


def _hash_password_sync(plaintext: str) -> str:
    return bcrypt.hashpw(_bcrypt_input(plaintext), bcrypt.gensalt()).decode()


async def _hash_password(plaintext: str) -> str:
    return await asyncio.to_thread(_hash_password_sync, plaintext)


def _check_password_sync(plaintext: str, hashed: str) -> bool:
    return bcrypt.checkpw(_bcrypt_input(plaintext), hashed.encode())


async def _check_password(plaintext: str, hashed: str) -> bool:
    return await asyncio.to_thread(_check_password_sync, plaintext, hashed)


async def _hash_token(raw_token: str) -> str:
    return await asyncio.to_thread(
        lambda: bcrypt.hashpw(_bcrypt_input(raw_token), bcrypt.gensalt()).decode()
    )


async def generate_token() -> tuple[str, str]:
    """Return (raw_token, bcrypt_hash). The raw token is shown once at creation."""
    raw = generate_raw_token(PRINCIPAL_TOKEN_PREFIX)
    return raw, await _hash_token(raw)


_HAS_TOKEN = """EXISTS (
    SELECT 1 FROM principal_keys k WHERE k.principal_id = p.id AND k.active
) AS has_token"""


class KeyConflictError(Exception):
    pass


class TokenConflictError(Exception):
    pass


class KeyNotFoundError(Exception):
    pass


class AliasConflictError(Exception):
    pass


class OwnerRequired(Exception):
    pass


class SmokeFrozenError(Exception):
    pass


class SmokeConflictError(Exception):
    pass


SMOKE_NAME_RE = re.compile(r"^release-smoke-[0-9a-f]{32}$")
SMOKE_TTL = "2 hours"
SMOKE_SWEEPER = {"name": "system:smoke-sweep"}
_SMOKE_LIVE_SQL = """(
    (p.smoke_created_by IS NULL AND p.smoke_expires_at IS NULL)
    OR (p.smoke_created_by IS NOT NULL AND p.smoke_expires_at IS NOT NULL
        AND clock_timestamp() < p.smoke_expires_at)
)"""


async def lock_address_spelling(conn, canonical: str) -> None:
    # Take the table lock before checking reservations so a concurrent rename
    # cannot insert an alias between the check and the write.
    await conn.execute("LOCK TABLE principal_aliases IN ROW EXCLUSIVE MODE")
    await conn.execute(
        "SELECT pg_advisory_xact_lock(hashtextextended($1, 0))", f"principal-alias/{canonical}",
    )


_lock_alias_spelling = lock_address_spelling


def _protected_alias_overrides(actor: dict | None) -> set[str]:
    from server.auth import owner_relay_names

    owner = settings.owner_principal_name.strip().lower()
    if owner and (actor is None or actor.get("name") == owner):
        return {owner} | owner_relay_names()
    return set()


# --- Row → dict helper ---

def _row_has(row, key) -> bool:
    try:
        return key in row
    except TypeError:
        return False


def _principal_dict(row) -> dict:
    created_by = row["smoke_created_by"] if _row_has(row, "smoke_created_by") else None
    expires_at = row["smoke_expires_at"] if _row_has(row, "smoke_expires_at") else None
    return {
        "id": str(row["id"]),
        "name": row["name"],
        "type": row["type"],
        "person": row["person"] if "person" in row else None,
        "is_admin": row["is_admin"],
        "assign_roles": row.get("assign_roles", False),
        "is_key_admin": row["is_key_admin"],
        "provision_smoke": bool(row["provision_smoke"]) if _row_has(row, "provision_smoke") else False,
        "has_token": row["has_token"],
        "has_password": row["password_hash"] is not None,
        "read_namespaces": list(row["read_namespaces"]),
        "write_namespaces": list(row["write_namespaces"]),
        "active": row["active"],
        "created_at": row["created_at"],
        # AUDIT-2: surfaced, not just stored. A forensic column no endpoint
        # returns answers nobody's question.
        "updated_at": row["updated_at"] if "updated_at" in row else None,
        "smoke_created_by": str(created_by) if created_by else None,
        "smoke_expires_at": expires_at,
    }


def smoke_project_for(principal_id) -> str:
    return f"release-smoke-{UUID(str(principal_id)).hex}"


def smoke_seat_for(principal_id) -> str:
    return f"{smoke_project_for(principal_id)}-smoke-2"


def is_smoke_marked(row) -> bool:
    if row is None:
        return False
    created = row["smoke_created_by"] if _row_has(row, "smoke_created_by") else None
    expires = row["smoke_expires_at"] if _row_has(row, "smoke_expires_at") else None
    return created is not None and expires is not None


def is_smoke_partial(row) -> bool:
    if row is None:
        return False
    created = row["smoke_created_by"] if _row_has(row, "smoke_created_by") else None
    expires = row["smoke_expires_at"] if _row_has(row, "smoke_expires_at") else None
    return (created is None) != (expires is None)


def smoke_binding(principal: dict | None) -> dict | None:
    if not principal or not is_smoke_marked(principal):
        return None
    project = smoke_project_for(principal["id"])
    return {"project": project, "session_key": project, "seat": smoke_seat_for(principal["id"])}


def _owner_machine_actor(actor: dict | None) -> bool:
    owner = (settings.owner_principal_name or "").strip().lower()
    if not owner or not actor:
        return False
    if (actor.get("name") or "").strip().lower() != owner:
        return False
    if actor.get("key_kind") != "machine":
        return False
    return bool(actor.get("is_admin"))


# --- Principal CRUD ---

async def create_principal(
    name: str,
    type: str,
    is_admin: bool = False,
    password: str | None = None,
    token: str | None = None,
    read_namespaces: list[str] | None = None,
    write_namespaces: list[str] | None = None,
    actor: dict | None = None,
) -> tuple[dict, str | None]:
    """Create a principal. Returns (principal_dict, raw_token_or_None).

    For agents, a token is auto-generated if none provided.
    """
    name = name.strip().lower()
    pool = await get_pool()

    token_hash = None
    raw_token = None
    if token:
        raw_token = token
        token_hash = await _hash_token(token)
    elif type == "agent":
        raw_token, token_hash = await generate_token()

    token_lookup = _token_lookup(raw_token) if raw_token else None
    password_hash = await _hash_password(password) if password else None

    rns = read_namespaces or []
    wns = write_namespaces or []

    try:
        async with pool.acquire() as conn, conn.transaction():
            await conn.execute("LOCK TABLE principals IN ROW EXCLUSIVE MODE")
            await _lock_alias_spelling(conn, name)
            if await conn.fetchval("""
                SELECT EXISTS(
                    SELECT 1 FROM principal_aliases a JOIN principals p ON p.id = a.principal_id
                    WHERE lower(btrim(a.alias)) = $1
                      AND (a.source = 'rename' OR NOT (p.name = ANY($2::text[])))
                )
            """, name, list(_protected_alias_overrides(actor))):
                raise AliasConflictError
            row = await conn.fetchrow(
                """
                INSERT INTO principals (name, type, is_admin, password_hash,
                                        read_namespaces, write_namespaces)
                VALUES ($1, $2, $3, $4, $5, $6)
                RETURNING *, $7::boolean AS has_token
                """,
                name, type, is_admin, password_hash, rns, wns, raw_token is not None,
            )
            if raw_token is not None:
                await _insert_key(conn, row["id"], "default", token_hash, token_lookup, actor)
    except asyncpg.UniqueViolationError as exc:
        if exc.constraint_name == "idx_principal_keys_lookup":
            raise TokenConflictError("Token already assigned to a key.") from None
        raise
    return _principal_dict(row), raw_token


async def get_principal(name: str) -> dict | None:
    pool = await get_pool()
    async with pool.acquire() as conn:
        row = await conn.fetchrow(f"SELECT p.*, {_HAS_TOKEN} FROM principals p WHERE p.name = $1", name)
    return _principal_dict(row) if row else None


async def get_principal_by_id(principal_id: UUID) -> dict | None:
    pool = await get_pool()
    async with pool.acquire() as conn:
        row = await conn.fetchrow(f"SELECT p.*, {_HAS_TOKEN} FROM principals p WHERE p.id = $1", principal_id)
    return _principal_dict(row) if row else None


# Cache bcrypt verification against a stored hash; read key and principal state on every request.
_VERIFIED_TTL_SECONDS = 300.0
_VERIFIED_MAX = 1024
_verified: dict[str, tuple[str, float]] = {}


def _verified_recently(lookup: str, token_hash: str) -> bool:
    hit = _verified.get(lookup)
    return bool(hit) and hit[0] == token_hash and hit[1] > time.monotonic()


def _remember_verified(lookup: str, token_hash: str) -> None:
    if len(_verified) >= _VERIFIED_MAX:
        _verified.clear()
    _verified[lookup] = (token_hash, time.monotonic() + _VERIFIED_TTL_SECONDS)


def reset_verified_cache() -> None:
    _verified.clear()


@dataclass(frozen=True)
class PrincipalCredential:
    key_id: UUID
    token_hash: str = field(repr=False)
    kind: str = "machine"


async def credential_active_on(conn, credential: PrincipalCredential) -> bool:
    row = await conn.fetchrow(
        f"""
        SELECT p.name, k.kind AS key_kind, parent.name AS parent_key_name, k.bound_session_key
        FROM principal_keys k JOIN principals p ON p.id = k.principal_id
        LEFT JOIN principal_keys parent ON parent.id = k.parent_key_id
          AND parent.principal_id = p.id AND parent.kind = 'machine' AND parent.active
        WHERE k.id = $1 AND k.token_hash = $2 AND k.active AND p.active
          AND {_SMOKE_LIVE_SQL}
          AND (k.kind = 'machine' OR (
              $4::bool AND NOT p.is_admin AND parent.id IS NOT NULL AND {usable_child("$3")}
          ))
        """,
        credential.key_id, credential.token_hash, settings.primary_namespace,
        not settings.standby_mode and settings.session_keys == "on",
    )
    return row is not None and (row["key_kind"] == "machine" or settings.session_keys_enabled_for(dict(row)))


async def is_principal_credential_active(credential: PrincipalCredential) -> bool:
    pool = await get_pool()
    async with pool.acquire() as conn:
        return await credential_active_on(conn, credential)


async def get_principal_by_token(raw_token: str, *, record_usage: bool = True) -> dict | None:
    """Resolve a credential. Optional route checks can skip usage writes and legacy backfill."""
    pool = await get_pool()
    lookup = _token_lookup(raw_token)
    async with pool.acquire() as conn:
        rows = await conn.fetch(
            f"""
            SELECT p.id, p.name, p.type, p.is_admin, p.is_key_admin, p.assign_roles, p.provision_smoke,
                   p.smoke_created_by, p.smoke_expires_at, p.password_hash, p.read_namespaces,
                   p.write_namespaces, p.active, p.created_at, p.updated_at,
                   {_SMOKE_LIVE_SQL} AS smoke_live,
                   k.id AS key_id, k.name AS key_name, k.token_hash AS key_hash,
                   k.token_lookup AS key_lookup, k.active AS key_active, TRUE AS has_token,
                   k.kind AS key_kind, k.bound_project, k.bound_session_key, k.bound_seat,
                   k.bound_nonce, k.parent_key_id,
                   parent.name AS parent_key_name,
                   ARRAY(SELECT alias FROM ({PRINCIPAL_RENAME_ALIASES_SQL}) names
                         WHERE name = p.name ORDER BY alias) AS rename_aliases,
                   ARRAY(
                       SELECT DISTINCT lower(a.alias)
                       FROM principal_aliases a
                       WHERE a.principal_id = p.id
                         AND NOT EXISTS (
                             SELECT 1 FROM principals other
                             WHERE other.name = lower(a.alias) AND other.id <> p.id
                         )
                         AND NOT EXISTS (
                             SELECT 1 FROM principal_aliases other
                             WHERE lower(other.alias) = lower(a.alias)
                               AND other.principal_id <> p.id
                         )
                   ) AS listen_aliases
            FROM (
                WITH indexed AS (
                    SELECT * FROM principal_keys WHERE token_lookup = $1
                )
                SELECT * FROM indexed
                UNION ALL
                SELECT k.* FROM principal_keys k
                WHERE NOT EXISTS (SELECT 1 FROM indexed)
                  AND k.token_lookup IS NULL AND k.active AND k.name = 'default'
            ) k JOIN principals p ON p.id = k.principal_id
            LEFT JOIN principal_keys parent ON parent.id = k.parent_key_id
            WHERE k.token_lookup IS NOT NULL OR p.active
            """,
            lookup,
        )
        if not rows:
            return None
        row = rows[0]
        if row["key_kind"] == "session" and (
            settings.standby_mode or not settings.session_keys_enabled_for(dict(row))
        ):
            return None
        if row["key_lookup"] is None:
            row = await _verify_legacy_key(rows, raw_token)
        elif row["active"] and row["key_active"]:
            stored_hash = row["key_hash"]
            if not _verified_recently(lookup, stored_hash):
                if not await _check_password(raw_token, stored_hash):
                    return None
                _remember_verified(lookup, stored_hash)

        if row is None or not row["active"] or not row["key_active"]:
            return None
        if is_smoke_partial(row) or is_smoke_marked(row):
            from server.db import smoke_columns_match
            if not await smoke_columns_match(conn):
                return None
        if not await _smoke_live_now(conn, row["id"]):
            return None
        credential = PrincipalCredential(row["key_id"], row["key_hash"], row["key_kind"])
        if row["key_kind"] == "session" and not await credential_active_on(conn, credential):
            return None
        if record_usage and not settings.standby_mode:
            try:
                if row["key_lookup"] is None:
                    used = await conn.execute(
                        f"""
                        UPDATE principal_keys k
                        SET token_lookup = $3,
                            last_used_at = GREATEST(k.last_used_at, statement_timestamp())
                        FROM principals p
                        WHERE k.id = $1 AND k.token_hash = $2 AND k.active
                          AND (k.token_lookup IS NULL OR k.token_lookup = $3)
                          AND p.id = k.principal_id AND p.active
                          AND {_SMOKE_LIVE_SQL}
                        """,
                        row["key_id"], row["key_hash"], lookup,
                    )
                else:
                    used = await conn.execute(
                        f"""
                        UPDATE principal_keys k
                        SET last_used_at = GREATEST(k.last_used_at, statement_timestamp())
                        FROM principals p
                        WHERE k.id = $1 AND k.token_hash = $2 AND k.token_lookup = $3
                          AND k.active AND p.id = k.principal_id AND p.active
                          AND {_SMOKE_LIVE_SQL}
                        """,
                        row["key_id"], row["key_hash"], lookup,
                    )
            except asyncpg.UniqueViolationError:
                return None
            if used != "UPDATE 1":
                return None
            if row["key_lookup"] is None:
                _remember_verified(lookup, row["key_hash"])
    return {
        **_principal_dict(row),
        "key_name": row["key_name"],
        "key_kind": row["key_kind"],
        "rename_aliases": row["rename_aliases"],
        "listen_aliases": row["listen_aliases"],
        **({field: row[field] for field in
            ("bound_project", "bound_session_key", "bound_seat", "parent_key_name",
             "bound_nonce", "parent_key_id", "key_id")}
           if row["key_kind"] == "session" else {}),
        "_credential": credential,
    }


async def _verify_legacy_key(rows, raw_token: str):
    match = None
    for row in rows:
        if await _check_password(raw_token, row["key_hash"]):
            if match is not None:
                return None
            match = row
    return match


async def list_principals(
    type: str | None = None,
    active_only: bool = True,
) -> list[dict]:
    pool = await get_pool()
    clauses = []
    params: list = []
    idx = 1

    if active_only:
        clauses.append(f"active = ${idx}")
        params.append(True)
        idx += 1

    if type:
        clauses.append(f"type = ${idx}")
        params.append(type)
        idx += 1

    where = " WHERE " + " AND ".join(clauses) if clauses else ""
    async with pool.acquire() as conn:
        rows = await conn.fetch(f"SELECT p.*, {_HAS_TOKEN} FROM principals p{where} ORDER BY name", *params)
    return [_principal_dict(r) for r in rows]


async def update_principal(
    name: str,
    is_admin: bool | None = None,
    password: str | None = None,
    read_namespaces: list[str] | None = None,
    write_namespaces: list[str] | None = None,
    active: bool | None = None,
    is_key_admin: bool | None = None,
    actor: dict | None = None,
    assign_roles: bool | None = None,
    provision_smoke: bool | None = None,
) -> dict | None:
    pool = await get_pool()
    sets: list[str] = []
    params: list = []
    idx = 1

    if is_admin is not None:
        sets.append(f"is_admin = ${idx}")
        params.append(is_admin)
        idx += 1
    if assign_roles is not None:
        sets.append(f"assign_roles = ${idx}")
        params.append(assign_roles)
        idx += 1
    if is_key_admin is not None:
        sets.append(f"is_key_admin = ${idx}")
        params.append(is_key_admin)
        idx += 1
    if password is not None:
        sets.append(f"password_hash = ${idx}")
        params.append(await _hash_password(password))
        idx += 1
    if read_namespaces is not None:
        sets.append(f"read_namespaces = ${idx}")
        params.append(read_namespaces)
        idx += 1
    if write_namespaces is not None:
        sets.append(f"write_namespaces = ${idx}")
        params.append(write_namespaces)
        idx += 1
    if active is not None:
        sets.append(f"active = ${idx}")
        params.append(active)
        idx += 1
    if provision_smoke is not None:
        sets.append(f"provision_smoke = ${idx}")
        params.append(provision_smoke)
        idx += 1

    if not sets:
        return await get_principal(name)

    # AUDIT-2: stamped here, not at the call sites, so no future mutation can
    # forget it. "When did this token die" must be answerable from the store.
    sets.append("updated_at = NOW()")
    params.append(name)
    sql = (
        f"UPDATE principals p SET {', '.join(sets)} WHERE name = ${idx} "
        f"RETURNING p.*, {_HAS_TOKEN}"
    )
    async with pool.acquire() as conn, conn.transaction():
        current = await conn.fetchrow(
            f"SELECT p.*, {_HAS_TOKEN} FROM principals p WHERE name = $1 FOR NO KEY UPDATE",
            name,
        )
        if current is None:
            return None
        if is_smoke_partial(current):
            raise SmokeFrozenError
        if is_smoke_marked(current):
            if active is False and all(
                value is None for value in (
                    is_admin, is_key_admin, assign_roles, password,
                    read_namespaces, write_namespaces, provision_smoke,
                )
            ):
                return await _retire_marked_row(conn, current, actor, "admin")
            raise SmokeFrozenError
        if provision_smoke is not None and not _owner_machine_actor(actor):
            raise OwnerRequired
        if is_admin or is_key_admin:
            # Wait for delegated writes in _guard_key_target before taking the
            # snapshot used to check keys.
            conflicts = await conn.fetch(
                """
                SELECT name FROM principal_keys
                WHERE principal_id = $1 AND active AND issuer->>'is_admin' IS DISTINCT FROM 'true'
                ORDER BY name
                """,
                current["id"],
            )
            if conflicts:
                names = ", ".join(key["name"] for key in conflicts)
                raise KeyConflictError(
                    f"Before promotion, have a full admin rotate or revoke these keys: {names}."
                )
        elif provision_smoke:
            conflicts = await conn.fetch(
                """
                SELECT name FROM principal_keys
                WHERE principal_id = $1 AND kind = 'machine' AND active
                  AND issuer->>'is_admin' IS DISTINCT FROM 'true'
                ORDER BY name
                """,
                current["id"],
            )
            if conflicts:
                names = ", ".join(key["name"] for key in conflicts)
                raise KeyConflictError(
                    f"Before promotion, have a full admin rotate or revoke these keys: {names}."
                )
        previous_role_permission = current["assign_roles"]
        previous_provision_smoke = current["provision_smoke"]
        row = await conn.fetchrow(sql, *params)
        if row is not None and assign_roles is not None:
            await write_audit(conn, "principal.assign_roles", actor, {
                "target": name, "old": previous_role_permission, "new": assign_roles,
            }, row["id"])
        if row is not None and provision_smoke is not None:
            await write_audit(conn, "principal.provision_smoke", actor, {
                "target": name, "old": previous_provision_smoke, "new": provision_smoke,
                "actor_key": (actor or {}).get("key_name"),
            }, row["id"])
        if row is not None and active is False:
            await set_revocation_actor(conn, (actor or {}).get("name", "operator"), "principal_deactivated")
            await conn.execute(
                "UPDATE principal_keys SET active = false WHERE principal_id = $1 AND kind = 'session' AND active",
                row["id"],
            )
    return _principal_dict(row) if row else None


async def _retire_marked_row(conn, row, actor, reason: str) -> dict:
    if is_smoke_partial(row):
        raise SmokeFrozenError
    if not is_smoke_marked(row) or not row["active"]:
        return None
    updated = await conn.fetchrow(
        f"""
        UPDATE principals p SET active = FALSE, updated_at = NOW()
        WHERE id = $1 AND active = TRUE
        RETURNING p.*, {_HAS_TOKEN}
        """,
        row["id"],
    )
    if updated is None:
        return None
    await set_revocation_actor(conn, (actor or {}).get("name", "operator"), "principal_deactivated")
    await conn.execute(
        "UPDATE principal_keys SET active = false WHERE principal_id = $1 AND active",
        updated["id"],
    )
    await write_audit(conn, "principal.smoke_retire", actor, {
        "actor_id": (actor or {}).get("id"),
        "actor_key": (actor or {}).get("key_name"),
        "target": updated["name"],
        "target_id": str(updated["id"]),
        "creator": str(updated["smoke_created_by"]),
        "expiry": updated["smoke_expires_at"],
        "reason": reason,
    }, updated["id"])
    return _principal_dict(updated)


async def set_person(name: str, person: str | None, actor: dict) -> dict | None:
    pool = await get_pool()
    async with pool.acquire() as conn, conn.transaction():
        if person is not None:
            person = person.strip().lower()
            human = await conn.fetchval(
                "SELECT name FROM principals WHERE name = $1 AND type = 'human' AND active FOR SHARE",
                person,
            )
            if human is None:
                raise ValueError("Person must name an active human principal.")
        current = await conn.fetchrow(
            "SELECT smoke_created_by, smoke_expires_at FROM principals WHERE name = $1 FOR NO KEY UPDATE",
            name,
        )
        if current is None:
            return None
        if is_smoke_partial(current) or is_smoke_marked(current):
            raise SmokeFrozenError
        row = await conn.fetchrow(
            f"""UPDATE principals p SET person = $2, updated_at = NOW()
                WHERE name = $1 RETURNING p.*, {_HAS_TOKEN}""",
            name, person,
        )
        if row is None:
            return None
        await write_audit(conn, "principal.person.set", actor,
                          {"target": name, "person": person}, row["id"])
        return _principal_dict(row)


async def deactivate_principal(name: str, actor: dict | None = None) -> bool:
    pool = await get_pool()
    async with pool.acquire() as conn, conn.transaction():
        current = await conn.fetchrow(
            f"SELECT p.*, {_HAS_TOKEN} FROM principals p WHERE name = $1 AND active = TRUE FOR UPDATE",
            name,
        )
        if current is None:
            return False
        if is_smoke_partial(current):
            raise SmokeFrozenError
        if is_smoke_marked(current):
            return await _retire_marked_row(conn, current, actor, "admin") is not None
        principal_id = await conn.fetchval(
            "UPDATE principals SET active = FALSE, updated_at = NOW() "
            "WHERE name = $1 AND active = TRUE RETURNING id", name,
        )
        if principal_id is not None:
            await set_revocation_actor(conn, (actor or {}).get("name", "operator"), "principal_deactivated")
            await conn.execute(
                "UPDATE principal_keys SET active = false WHERE principal_id = $1 AND kind = 'session' AND active",
                principal_id,
            )
    return principal_id is not None


_KEY_METADATA = "name, created_at, last_used_at, active"


def _issuer(actor):
    if actor is None:
        return json.dumps({"is_admin": True})
    return json.dumps({"id": str(actor["id"]), "is_admin": actor["is_admin"]})


async def _insert_key(conn, principal_id, name, token_hash, token_lookup, actor):
    return await conn.fetchrow(
        f"""
        INSERT INTO principal_keys (principal_id, name, token_hash, token_lookup, issuer)
        VALUES ($1, $2, $3, $4, $5) RETURNING {_KEY_METADATA}
        """,
        principal_id, name, token_hash, token_lookup, _issuer(actor),
    )


async def _audit_key(conn, action, principal, key_name, actor):
    await write_audit(
        conn, action, actor,
        {"target": principal["name"], "key_name": key_name,
         "actor_key": (actor or {}).get("key_name"), "by": "operator"},
        principal["id"],
    )


class KeyTargetForbidden(Exception):
    pass


async def _guard_key_target(conn, principal, actor):
    if not settings.require_auth or not actor or actor.get("is_admin"):
        return
    # Serialize against a concurrent promotion until the key transaction commits.
    ordinary = await conn.fetchval(
        """
        SELECT NOT (is_admin OR is_key_admin OR provision_smoke) FROM principals
        WHERE id = $1 FOR NO KEY UPDATE
        """,
        principal["id"],
    )
    if not ordinary:
        raise KeyTargetForbidden


async def _reject_marked_key_write(conn, principal):
    row = await conn.fetchrow(
        """
        SELECT smoke_created_by, smoke_expires_at FROM principals
        WHERE id = $1 FOR NO KEY UPDATE
        """,
        principal["id"],
    )
    if row is None:
        raise KeyNotFoundError("Principal not found.")
    if is_smoke_partial(row) or is_smoke_marked(row):
        raise SmokeFrozenError


async def list_keys(principal, actor) -> list[dict]:
    pool = await get_pool()
    async with pool.acquire() as conn, conn.transaction():
        await _guard_key_target(conn, principal, actor)
        rows = await conn.fetch(
            f"""
            SELECT {_KEY_METADATA} FROM principal_keys WHERE principal_id = $1
            ORDER BY name, created_at, id
            """,
            principal["id"],
        )
        for name in sorted({row["name"] for row in rows}) or [None]:
            await _audit_key(conn, "principal.key_list", principal, name, actor)
    return [dict(row) for row in rows]


async def _lock_key(conn, principal_id, name):
    # A row lock cannot serialize issue of a name that does not exist yet.
    locked = await conn.fetchval(
        "SELECT pg_try_advisory_xact_lock(hashtextextended($1, 0))",
        f"{principal_id}/{name}",
    )
    if not locked:
        raise KeyConflictError("Another operation is changing this key.")


async def issue_key(principal, name, actor) -> tuple[dict, str]:
    pool = await get_pool()
    try:
        async with pool.acquire() as conn, conn.transaction():
            await _guard_key_target(conn, principal, actor)
            await _lock_key(conn, principal["id"], name)
            await _reject_marked_key_write(conn, principal)
            raw, hashed = await generate_token()
            row = await _insert_key(conn, principal["id"], name, hashed, _token_lookup(raw), actor)
            await _audit_key(conn, "principal.key_issue", principal, name, actor)
    except asyncpg.UniqueViolationError as exc:
        if exc.constraint_name == "idx_principal_keys_active_name":
            raise KeyConflictError("An active key already uses this name.") from None
        raise KeyConflictError("Could not allocate a unique token. Retry the request.") from None
    return dict(row), raw


async def rotate_key(principal, name, actor) -> tuple[dict, str]:
    principal_id = principal["id"]
    pool = await get_pool()
    try:
        async with pool.acquire() as conn, conn.transaction():
            await _guard_key_target(conn, principal, actor)
            await _lock_key(conn, principal_id, name)
            await _reject_marked_key_write(conn, principal)
            await conn.fetchval("SELECT id FROM principals WHERE id = $1 FOR NO KEY UPDATE", principal_id)
            key = await conn.fetchrow(
                """
                SELECT id, active, kind FROM principal_keys WHERE principal_id = $1 AND name = $2
                ORDER BY active DESC LIMIT 1
                """,
                principal_id, name,
            )
            if (key is None and name != "default") or (key is not None and not key["active"]):
                raise KeyNotFoundError("Active key not found.")
            if key is not None and key["kind"] == "session":
                raise KeyConflictError("Session credentials cannot be rotated. Mint a new session credential.")
            raw, hashed = await generate_token()
            if key is None:
                row = await _insert_key(conn, principal_id, name, hashed, _token_lookup(raw), actor)
            else:
                row = await conn.fetchrow(
                    f"""
                    UPDATE principal_keys
                    SET token_hash = $2, token_lookup = $3, last_used_at = NULL, issuer = $4,
                        rotated_at = clock_timestamp()
                    WHERE id = $1 RETURNING {_KEY_METADATA}
                    """,
                    key["id"], hashed, _token_lookup(raw), _issuer(actor),
                )
                await set_revocation_actor(conn, (actor or {}).get("name", "operator"), "parent_rotated")
                await conn.execute(
                    "UPDATE principal_keys SET active = false WHERE parent_key_id = $1 AND active",
                    key["id"],
                )
            if name == "default":
                await conn.execute("UPDATE principals SET updated_at = NOW() WHERE id = $1", principal_id)
            action = "principal.token_regenerate" if name == "default" else "principal.key_rotate"
            await _audit_key(conn, action, principal, name, actor)
    except asyncpg.UniqueViolationError:
        raise KeyConflictError("Could not allocate a unique token. Retry the request.") from None
    return dict(row), raw


async def revoke_key(principal, name, actor) -> dict:
    pool = await get_pool()
    async with pool.acquire() as conn, conn.transaction():
        await _guard_key_target(conn, principal, actor)
        await _lock_key(conn, principal["id"], name)
        await _reject_marked_key_write(conn, principal)
        await conn.fetchval("SELECT id FROM principals WHERE id = $1 FOR NO KEY UPDATE", principal["id"])
        await set_revocation_actor(conn, (actor or {}).get("name", "operator"), "key_revoked")
        row = await conn.fetchrow(
            f"""
            UPDATE principal_keys SET active = FALSE
            WHERE principal_id = $1 AND name = $2 AND active RETURNING id, kind, {_KEY_METADATA}
            """,
            principal["id"], name,
        )
        if row is None:
            raise KeyNotFoundError("Active key not found.")
        if row["kind"] == "machine":
            await set_revocation_actor(conn, (actor or {}).get("name", "operator"), "parent_revoked")
            await conn.execute(
                "UPDATE principal_keys SET active = false WHERE parent_key_id = $1 AND active",
                row["id"],
            )
            await _audit_key(conn, "principal.key_revoke", principal, name, actor)
    return {field: row[field] for field in _KEY_METADATA.split(", ")}


async def _smoke_live_now(conn, principal_id) -> bool:
    live = await conn.fetchval(
        f"SELECT {_SMOKE_LIVE_SQL} FROM principals p WHERE p.id = $1",
        principal_id,
    )
    return bool(live)


async def _lock_smoke_holder(conn, actor, credential):
    from fastapi import HTTPException
    from server.db import smoke_columns_match

    if not await smoke_columns_match(conn):
        raise HTTPException(403, detail="Smoke provisioning is unavailable.")
    row = await conn.fetchrow(
        """
        SELECT p.id, p.name, p.active, p.provision_smoke,
               k.id AS key_id, k.token_hash, k.kind, k.active AS key_active
        FROM principals p JOIN principal_keys k ON k.principal_id = p.id
        WHERE p.id = $1 AND k.id = $2 AND k.token_hash = $3
        FOR SHARE OF p, k
        """,
        actor["id"], credential.key_id, credential.token_hash,
    )
    if row is None or not row["active"] or not row["key_active"]:
        raise HTTPException(401, detail="Invalid or inactive token.")
    if row["kind"] != "machine" or not row["provision_smoke"]:
        raise HTTPException(403, detail="Smoke provisioning is not granted.")
    return row


async def spelling_reserved(conn, name: str) -> bool:
    from server.auth import owner_relay_names

    reserved = {
        (settings.owner_principal_name or "").strip().lower(),
        *owner_relay_names(),
        *settings.assistant_names,
        *settings.team_addresses,
    }
    reserved.discard("")
    if name in reserved:
        return True
    return await conn.fetchval(
        """
        SELECT EXISTS (SELECT 1 FROM principals WHERE name = $1)
            OR EXISTS (
                SELECT 1 FROM principal_aliases
                WHERE lower(btrim(alias)) = $1
            )
            OR EXISTS (
                SELECT 1 FROM project_aliases
                WHERE old_name = $1 OR new_name = $1
            )
            OR EXISTS (
                SELECT 1 FROM address_roles
                WHERE role = $1 OR holder = $1
            )
            OR EXISTS (
                SELECT 1 FROM mail_signal
                WHERE lower(split_part(address, '@', 1)) = $1 AND revoked_at IS NULL
            )
            OR EXISTS (SELECT 1 FROM seat_homes WHERE seat = $1)
            OR EXISTS (
                SELECT 1 FROM memories
                WHERE (
                    scope IN ('seat', 'presence')
                    AND (project = $1 OR user_id = $1
                         OR key = 'seat/' || $1 OR key = 'presence/' || $1)
                ) OR (
                    scope IN ('project-root', 'seat') AND project = $1
                )
            )
        """,
        name,
    )


_smoke_name_conflicts = spelling_reserved


async def create_smoke_principal(req, actor, credential) -> tuple[dict, str]:
    name = req.name
    pool = await get_pool()
    raw_token, token_hash = await generate_token()
    token_lookup = _token_lookup(raw_token)
    try:
        async with pool.acquire() as conn, conn.transaction():
            await _lock_smoke_holder(conn, actor, credential)
            await conn.execute("LOCK TABLE principals IN ROW EXCLUSIVE MODE")
            await lock_address_spelling(conn, name)
            if await conn.fetchval("""
                SELECT EXISTS(
                    SELECT 1 FROM principal_aliases a JOIN principals p ON p.id = a.principal_id
                    WHERE lower(btrim(a.alias)) = $1
                )
            """, name) or await spelling_reserved(conn, name):
                raise SmokeConflictError
            row = await conn.fetchrow(
                f"""
                INSERT INTO principals (
                    name, type, is_admin, is_key_admin, assign_roles, provision_smoke,
                    password_hash, read_namespaces, write_namespaces,
                    created_at, smoke_created_by, smoke_expires_at
                )
                SELECT $1, 'agent', false, false, false, false,
                       NULL, $2, $3, ts, $4, ts + interval '{SMOKE_TTL}'
                FROM (SELECT clock_timestamp() AS ts) t
                RETURNING *, $5::boolean AS has_token
                """,
                name, req.read_namespaces, req.write_namespaces, actor["id"], True,
            )
            await _insert_key(conn, row["id"], "default", token_hash, token_lookup, actor)
            await write_audit(conn, "principal.smoke_create", actor, {
                "actor_id": actor.get("id"),
                "actor_key": actor.get("key_name"),
                "target": name,
                "target_id": str(row["id"]),
                "creator": str(row["smoke_created_by"]),
                "expiry": row["smoke_expires_at"],
                "reason": "provision",
            }, row["id"])
    except asyncpg.UniqueViolationError as exc:
        if exc.constraint_name == "idx_principal_keys_lookup":
            raise TokenConflictError("Token already assigned to a key.") from None
        raise SmokeConflictError from exc
    return _principal_dict(row), raw_token


async def retire_smoke_principal(name: str, actor, credential) -> dict | None:
    pool = await get_pool()
    async with pool.acquire() as conn, conn.transaction():
        await _lock_smoke_holder(conn, actor, credential)
        row = await conn.fetchrow(
            f"SELECT p.*, {_HAS_TOKEN} FROM principals p WHERE p.name = $1 FOR UPDATE",
            name,
        )
        if row is None or not row["active"] or is_smoke_partial(row) or not is_smoke_marked(row):
            return None
        return await _retire_marked_row(conn, row, actor, "holder")


async def sweep_expired_smoke_principals(batch_size: int = 32) -> int:
    pool = await get_pool()
    retired = 0
    async with pool.acquire() as conn:
        while True:
            async with conn.transaction():
                rows = await conn.fetch(
                    f"""
                    SELECT p.*, {_HAS_TOKEN}
                    FROM principals p
                    WHERE p.active
                      AND p.smoke_created_by IS NOT NULL
                      AND p.smoke_expires_at IS NOT NULL
                      AND clock_timestamp() >= p.smoke_expires_at
                    ORDER BY p.smoke_expires_at, p.id
                    FOR UPDATE OF p SKIP LOCKED
                    LIMIT $1
                    """,
                    batch_size,
                )
                if not rows:
                    break
                for row in rows:
                    if await _retire_marked_row(conn, row, SMOKE_SWEEPER, "expired") is not None:
                        retired += 1
            if len(rows) < batch_size:
                break
    return retired


# --- Alias operations ---

class ProtectedAliasError(Exception):
    pass


async def _matching_protected_alias_targets(
    conn, alias: str, principal_names: Collection[str],
) -> set[str]:
    rows = await conn.fetch(
        """
        SELECT p.name, a.alias
        FROM principals p JOIN principal_aliases a ON a.principal_id = p.id
        WHERE p.name = ANY($1::text[])
        """,
        list(principal_names),
    )
    return {row["name"] for row in rows if row["alias"].strip().lower() == alias}


async def protected_alias_targets(
    alias: str, principal_names: Collection[str], *, conn: asyncpg.Connection | None = None,
) -> set[str]:
    if not principal_names:
        return set()
    if conn is not None:
        return await _matching_protected_alias_targets(conn, alias, principal_names)
    pool = await get_pool()
    async with pool.acquire() as conn:
        return await _matching_protected_alias_targets(conn, alias, principal_names)


async def add_alias(
    principal_name: str, alias: str, source: str, *,
    reserved_principals: Collection[str] = (),
    allow_reassignment: bool = True,
    protected_alias_overrides: Collection[str] = (),
) -> dict | None:
    """Add or reassign an alias. Returns alias dict or None if principal not found."""
    pool = await get_pool()
    canonical = alias.strip().lower()
    async with pool.acquire() as conn, conn.transaction():
        await _lock_alias_spelling(conn, canonical)
        if reserved_principals and await _matching_protected_alias_targets(
            conn, canonical, reserved_principals,
        ):
            raise ProtectedAliasError
        principal = await conn.fetchrow(
            "SELECT id, smoke_created_by, smoke_expires_at FROM principals WHERE name = $1",
            principal_name,
        )
        if not principal:
            return None
        if is_smoke_partial(principal) or is_smoke_marked(principal):
            raise SmokeFrozenError
        shadowed = await conn.fetchrow(
            "SELECT smoke_created_by, smoke_expires_at FROM principals WHERE name = $1",
            canonical,
        )
        if is_smoke_partial(shadowed) or is_smoke_marked(shadowed):
            raise SmokeFrozenError
        if await conn.fetchval("""
            SELECT EXISTS(
                SELECT 1 FROM principal_aliases a JOIN principals p ON p.id = a.principal_id
                WHERE lower(btrim(a.alias)) = $1 AND a.principal_id <> $2
                  AND (a.source = 'rename' OR NOT (
                      ($3 AND a.alias = $4 AND a.source = $5) OR p.name = ANY($6::text[])
                  ))
            )
        """, canonical, principal["id"], allow_reassignment, alias, source, list(protected_alias_overrides)):
            raise AliasConflictError
        row = await conn.fetchrow(
            """
            INSERT INTO principal_aliases (principal_id, alias, source)
            VALUES ($1, $2, $3)
            ON CONFLICT (alias, source) DO UPDATE SET principal_id = $1
            RETURNING *
            """,
            principal["id"], alias, source,
        )
    return {
        "id": str(row["id"]),
        "principal_id": str(row["principal_id"]),
        "alias": row["alias"],
        "source": row["source"],
    }


async def remove_alias(
    alias: str,
    source: str | None = None,
    principal_name: str | None = None,
) -> bool:
    """Remove an alias. When principal_name is given, only that principal's
    alias is deletable — the API path names a principal, and deleting some
    OTHER principal's alias through it is a hijack (2026-07-21 audit)."""
    pool = await get_pool()
    if source == "rename" and principal_name:
        canonical = alias.strip().lower()
        async with pool.acquire() as conn, conn.transaction():
            await _lock_alias_spelling(conn, canonical)
            result = await conn.execute("""
                DELETE FROM principal_aliases a USING principals p
                WHERE p.name = $1 AND a.principal_id = p.id AND lower(btrim(a.alias)) = $2
                  AND EXISTS (
                      SELECT 1 FROM principal_aliases r
                      WHERE r.principal_id = p.id AND lower(btrim(r.alias)) = $2
                        AND r.source = 'rename'
                  )
            """, principal_name, canonical)
        return result != "DELETE 0"
    clauses = ["alias = $1"]
    params: list = [alias]
    idx = 2
    if source:
        clauses.append(f"source = ${idx}")
        params.append(source)
        idx += 1
    if principal_name:
        clauses.append(
            f"principal_id = (SELECT id FROM principals WHERE name = ${idx})"
        )
        params.append(principal_name)
        idx += 1
    async with pool.acquire() as conn:
        result = await conn.execute(
            f"DELETE FROM principal_aliases WHERE {' AND '.join(clauses)}", *params
        )
    # asyncpg returns "DELETE N"
    return result != "DELETE 0"


async def resolve_alias(alias: str, source: str | None = None) -> dict | None:
    """Resolve an alias to its active principal."""
    pool = await get_pool()
    async with pool.acquire() as conn:
        if source:
            row = await conn.fetchrow(
                f"""
                SELECT p.*, {_HAS_TOKEN} FROM principals p
                JOIN principal_aliases a ON a.principal_id = p.id
                WHERE a.alias = $1 AND a.source = $2 AND p.active = TRUE
                """,
                alias, source,
            )
        else:
            row = await conn.fetchrow(
                f"""
                SELECT p.*, {_HAS_TOKEN} FROM principals p
                JOIN principal_aliases a ON a.principal_id = p.id
                WHERE a.alias = $1 AND p.active = TRUE
                """,
                alias,
            )
    return _principal_dict(row) if row else None


async def list_aliases(principal_name: str) -> list[dict]:
    pool = await get_pool()
    async with pool.acquire() as conn:
        rows = await conn.fetch(
            """
            SELECT a.* FROM principal_aliases a
            JOIN principals p ON p.id = a.principal_id
            WHERE p.name = $1
            ORDER BY a.source, a.alias
            """,
            principal_name,
        )
    return [
        {
            "id": str(r["id"]),
            "principal_id": str(r["principal_id"]),
            "alias": r["alias"],
            "source": r["source"],
        }
        for r in rows
    ]


# --- Password verification ---

async def verify_password(name: str, password: str) -> dict | None:
    """Verify password for a principal. Returns principal dict or None."""
    pool = await get_pool()
    async with pool.acquire() as conn:
        row = await conn.fetchrow(
            f"SELECT p.*, {_HAS_TOKEN} FROM principals p WHERE p.name = $1 AND p.active",
            name,
        )
    if not row or not row["password_hash"]:
        return None
    if await _check_password(password, row["password_hash"]):
        return _principal_dict(row)
    return None
