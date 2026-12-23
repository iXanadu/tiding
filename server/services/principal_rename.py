"""Plan and apply a principal rename under one database transaction."""

from server.db import get_pool
from server.services import address_roles
from server.services.audit_service import write_audit


class PrincipalNotFound(Exception):
    pass


class Conflict(Exception):
    def __init__(self, code: str):
        super().__init__(code)
        self.code = code


async def rename(old, new, *, dry_run, keep_alias, actor, authorize):
    pool = await get_pool()
    async with pool.acquire() as conn, conn.transaction(
        isolation="repeatable_read" if dry_run else "read_committed", readonly=dry_run,
    ):
        if not dry_run:
            # Reserve both spellings across independent writers, including absent rows.
            await conn.execute("""
                LOCK TABLE principals, principal_aliases, address_roles, address_role_history,
                           mail_signal, memories, seat_claimants IN SHARE ROW EXCLUSIVE MODE
            """)
        await authorize(conn)
        principal_id = await conn.fetchval("SELECT id FROM principals WHERE name = $1", old)
        if principal_id is None:
            raise PrincipalNotFound
        await _check_conflicts(conn, old, new, principal_id, keep_alias)

        grants = await conn.fetch("""
            SELECT name FROM principals
            WHERE $1 = ANY(read_namespaces) OR $1 = ANY(write_namespaces)
            ORDER BY name
        """, old)
        other_grants = [row["name"] for row in grants if row["name"] != old]
        counts = dict(await conn.fetchrow("""
            SELECT
                (SELECT count(*) FROM memories WHERE namespace = $1 OR owner = $1 OR custodian = $1
                    OR (scope = 'seat' AND metadata->>'claimant_principal' = $1)) AS memories,
                (SELECT count(*) FROM memories WHERE scope = 'seat'
                    AND metadata->>'claimant_principal' = $1) AS live_seats,
                (SELECT count(*) FROM seat_claimants WHERE claimant = $1) AS seat_claimants,
                (SELECT count(*) FROM mail_signal WHERE principal = $1
                    OR split_part(address, '@', 1) = $1) AS mail_signal,
                (SELECT count(*) FROM address_roles WHERE holder = $1) AS address_roles,
                (SELECT count(*) FROM address_role_history WHERE ended_at IS NULL
                    AND role IN (SELECT role FROM address_roles WHERE holder = $1))
                    + (SELECT count(*) FROM address_roles WHERE holder = $1) AS address_role_history,
                (SELECT count(*) FROM principal_aliases
                    WHERE principal_id = $3 AND source = 'rename' AND alias = $2)
                    + CASE WHEN $4 AND NOT EXISTS (
                        SELECT 1 FROM principal_aliases
                        WHERE principal_id = $3 AND source = 'rename' AND alias = $1
                    ) THEN 1 ELSE 0 END AS principal_aliases
        """, old, new, principal_id, keep_alias))
        counts.update(principals=1 + len(other_grants), audit_log=1)
        changes = {
            "old_name": old, "new_name": new, "counts": counts,
            "other_principals_with_namespace_grants": other_grants,
        }
        if not dry_run:
            await _apply(conn, old, new, principal_id, keep_alias, actor)
            await write_audit(conn, "principal.rename", actor, changes, principal_id)
    if not dry_run and counts["address_roles"]:
        address_roles.invalidate_cache()
    return {"status": "ok", "dry_run": dry_run, **changes}


async def _check_conflicts(conn, old, new, principal_id, keep_alias):
    if await conn.fetchval("SELECT EXISTS(SELECT 1 FROM principals WHERE name = $1)", new):
        raise Conflict("principal_name_conflict")
    alias_names = [old, new] if keep_alias else [new]
    if await conn.fetchval("""
        SELECT EXISTS(SELECT 1 FROM principal_aliases
                      WHERE principal_id <> $2 AND (
                          lower(btrim(alias)) = ANY($1::text[])
                          OR (split_part(lower(btrim(alias)), '@', 1) = $3
                              AND split_part(btrim(alias), '@', 2) <> '')
                      ))
    """, alias_names, principal_id, new):
        raise Conflict("principal_alias_conflict")
    if await conn.fetchval("""
        SELECT EXISTS(SELECT 1 FROM address_roles
                      WHERE holder <> $2 AND (
                          role = ANY($1::text[])
                          OR (split_part(role, '@', 1) = $3 AND split_part(role, '@', 2) <> '')
                      ))
    """, alias_names, old, new):
        raise Conflict("address_role_conflict")
    if await conn.fetchval("""
        SELECT EXISTS(SELECT 1 FROM principals WHERE id <> $2
                      AND ($1 = ANY(read_namespaces) OR $1 = ANY(write_namespaces)))
    """, new, principal_id):
        raise Conflict("namespace_grant_conflict")
    if await conn.fetchval("""
        SELECT EXISTS(SELECT 1 FROM memories WHERE namespace = $1)
    """, new):
        raise Conflict("memory_namespace_conflict")
    if await conn.fetchval("""
        SELECT EXISTS(
            SELECT 1 FROM seat_claimants
            WHERE claimant <> $2 AND (
                (seat = $1 AND host <> '')
                OR (split_part(seat, '@', 1) = $1 AND split_part(seat, '@', 2) <> '')
            )
            UNION ALL
            SELECT 1 FROM memories
            WHERE scope = 'seat' AND metadata->>'claimant_principal' <> $2 AND (
                (key = 'seat/' || $1 AND metadata->>'host' <> '')
                OR (split_part(key, '@', 1) = 'seat/' || $1 AND split_part(key, '@', 2) <> '')
            )
        )
    """, new, old):
        raise Conflict("seat_claimant_conflict")


async def _apply(conn, old, new, principal_id, keep_alias, actor):
    await conn.execute("""
        UPDATE principals
        SET name = CASE WHEN id = $3 THEN $2 ELSE name END,
            read_namespaces = array_replace(read_namespaces, $1, $2),
            write_namespaces = array_replace(write_namespaces, $1, $2),
            updated_at = NOW()
        WHERE id = $3 OR $1 = ANY(read_namespaces) OR $1 = ANY(write_namespaces)
    """, old, new, principal_id)
    await conn.execute("UPDATE seat_claimants SET claimant = $2 WHERE claimant = $1", old, new)
    await conn.execute("""
        UPDATE memories
        SET metadata = jsonb_set(metadata, '{claimant_principal}', to_jsonb($2::text))
        WHERE scope = 'seat' AND metadata->>'claimant_principal' = $1
    """, old, new)
    await conn.execute("""
        UPDATE memories
        SET namespace = CASE WHEN namespace = $1 THEN $2 ELSE namespace END,
            owner = CASE WHEN owner = $1 THEN $2 ELSE owner END,
            custodian = CASE WHEN custodian = $1 THEN $2 ELSE custodian END
        WHERE namespace = $1 OR owner = $1 OR custodian = $1
    """, old, new)
    await conn.execute("""
        UPDATE mail_signal
        SET principal = CASE WHEN principal = $1 THEN $2 ELSE principal END,
            address = CASE WHEN split_part(address, '@', 1) = $1
                           THEN $2 || substr(address, length($1) + 1) ELSE address END
        WHERE principal = $1 OR split_part(address, '@', 1) = $1
    """, old, new)
    await conn.execute("""
        UPDATE address_role_history SET ended_at = NOW()
        WHERE ended_at IS NULL AND role IN (SELECT role FROM address_roles WHERE holder = $1)
    """, old)
    await conn.execute("""
        WITH moved AS (
            UPDATE address_roles SET holder = $2, assigned_by = $3, assigned_at = NOW()
            WHERE holder = $1 RETURNING role
        )
        INSERT INTO address_role_history (role, holder, assigned_by)
        SELECT role, $2, $3 FROM moved
    """, old, new, actor["name"])
    await conn.execute("""
        DELETE FROM principal_aliases WHERE principal_id = $1 AND alias = $2 AND source = 'rename'
    """, principal_id, new)
    if keep_alias:
        await conn.execute("""
            INSERT INTO principal_aliases (principal_id, alias, source)
            VALUES ($1, $2, 'rename') ON CONFLICT (alias, source) DO NOTHING
        """, principal_id, old)
