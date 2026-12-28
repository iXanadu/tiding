import json
import logging
from datetime import datetime, timedelta, timezone

from server.db import get_pool
from server.models import MemoryListItem, NamespaceStats
from server.services.memory_service import INBOX_NAMESPACE, INBOX_SCOPE, inbox_owner_message

logger = logging.getLogger(__name__)


async def list_memories(
    namespaces: list[str] | None = None,
    scope: str | None = None,
    user_id: str | None = None,
    key_prefix: str | None = None,
    search: str | None = None,
    machine: str | None = None,
    created_after: datetime | None = None,
    created_before: datetime | None = None,
    offset: int = 0,
    limit: int = 50,
    sort_by: str = "key",
    sort_order: str = "asc",
    include_value: bool = False,
    value_max_length: int = 200,
) -> tuple[int, list[MemoryListItem]]:
    pool = await get_pool()

    # Broad administrative reads and mutations omit internal working rows.
    conditions: list[str] = ["scope <> 'working'"]
    params: list = []
    idx = 1

    if namespaces:
        conditions.append(f"namespace = ANY(${idx}::text[])")
        params.append(namespaces)
        idx += 1
    if scope is not None:
        conditions.append(f"scope = ${idx}")
        params.append(scope)
        idx += 1
    if user_id is not None:
        conditions.append(f"user_id = ${idx}")
        params.append(user_id)
        idx += 1
    if key_prefix is not None:
        conditions.append(f"key LIKE ${idx}")
        params.append(key_prefix + "%")
        idx += 1
    if search is not None:
        conditions.append(f"search_text ILIKE ${idx}")
        params.append(f"%{search}%")
        idx += 1
    if machine is not None:
        conditions.append(f"metadata->>'machine' = ${idx}")
        params.append(machine)
        idx += 1
    if created_after is not None:
        conditions.append(f"created_at >= ${idx}")
        params.append(created_after)
        idx += 1
    if created_before is not None:
        conditions.append(f"created_at < ${idx}")
        params.append(created_before)
        idx += 1

    where = " AND ".join(conditions) if conditions else "TRUE"

    allowed_sort = {"key": "key", "created_at": "created_at", "last_used_at": "last_used_at"}
    sort_col = allowed_sort.get(sort_by, "key")
    direction = "DESC" if sort_order.lower() == "desc" else "ASC"

    async with pool.acquire() as conn:
        total = await conn.fetchval(
            f"SELECT COUNT(*) FROM memories WHERE {where}", *params
        )

        value_expr = f"LEFT(value, {int(value_max_length)})" if include_value else "NULL"
        rows = await conn.fetch(
            f"""
            SELECT namespace, key, {value_expr} AS value, scope, user_id, project, tags,
                   created_at, last_used_at, expires_at, metadata, owner
            FROM memories
            WHERE {where}
            ORDER BY {sort_col} {direction}
            LIMIT ${idx} OFFSET ${idx + 1}
            """,
            *params,
            limit,
            offset,
        )

    items = []
    for r in rows:
        metadata = json.loads(r["metadata"]) if r["metadata"] else None
        owner_message = None
        if r["scope"] == INBOX_SCOPE and r["namespace"] == INBOX_NAMESPACE:
            owner_message = inbox_owner_message(metadata or {})
        items.append(MemoryListItem(
            namespace=r["namespace"],
            key=r["key"],
            value=r["value"],
            scope=r["scope"],
            user_id=r["user_id"],
            project=r["project"],
            tags=r["tags"],
            created_at=r["created_at"],
            last_used_at=r["last_used_at"],
            expires_at=r["expires_at"],
            metadata=metadata,
            owner=r["owner"],
            owner_message=owner_message,
        ))
    return total, items


async def list_machines() -> list[str]:
    pool = await get_pool()
    async with pool.acquire() as conn:
        rows = await conn.fetch(
            "SELECT DISTINCT metadata->>'machine' AS machine FROM memories "
            "WHERE scope <> 'working' AND metadata->>'machine' IS NOT NULL ORDER BY machine"
        )
    return [r["machine"] for r in rows]


async def list_namespaces() -> list[str]:
    pool = await get_pool()
    async with pool.acquire() as conn:
        rows = await conn.fetch(
            "SELECT DISTINCT namespace FROM memories WHERE scope <> 'working' ORDER BY namespace"
        )
    return [r["namespace"] for r in rows]


async def update_memory(
    namespace: str,
    key: str,
    scope: str,
    user_id: str,
    new_namespace: str | None = None,
    new_scope: str | None = None,
    new_user_id: str | None = None,
    new_key: str | None = None,
    new_tags: str | None = None,
) -> bool:
    pool = await get_pool()

    sets: list[str] = []
    params: list = []
    idx = 1

    if new_namespace is not None:
        sets.append(f"namespace = ${idx}")
        params.append(new_namespace)
        idx += 1
    if new_scope is not None:
        sets.append(f"scope = ${idx}")
        params.append(new_scope)
        idx += 1
    if new_user_id is not None:
        sets.append(f"user_id = ${idx}")
        params.append(new_user_id)
        idx += 1
    if new_key is not None:
        sets.append(f"key = ${idx}")
        params.append(new_key)
        idx += 1
    if new_tags is not None:
        sets.append(f"tags = ${idx}")
        params.append(new_tags)
        idx += 1

    if not sets:
        return False

    set_clause = ", ".join(sets)

    # WHERE clause uses the original identity
    where = f"namespace = ${idx} AND key = ${idx + 1} AND scope = ${idx + 2} AND user_id = ${idx + 3}"
    params.extend([namespace, key, scope, user_id])

    async with pool.acquire() as conn:
        result = await conn.execute(
            f"UPDATE memories SET {set_clause} WHERE {where}",
            *params,
        )

    return result != "UPDATE 0"


async def get_stats(
    namespace: str | None = None,
    by_scope: bool = False,
) -> list[NamespaceStats]:
    pool = await get_pool()

    group_cols = ["namespace"]
    if by_scope:
        group_cols.append("scope")

    group_clause = ", ".join(group_cols)

    conditions = ["scope <> 'working'"]
    params: list = []
    if namespace is not None:
        conditions.append("namespace = $1")
        params.append(namespace)

    where = " AND ".join(conditions)

    async with pool.acquire() as conn:
        rows = await conn.fetch(
            f"""
            SELECT {group_clause},
                   COUNT(*) AS count,
                   MIN(created_at) AS oldest,
                   MAX(created_at) AS newest,
                   COUNT(*) FILTER (
                       WHERE expires_at IS NOT NULL AND expires_at <= NOW()
                   ) AS expired_count
            FROM memories
            WHERE {where}
            GROUP BY {group_clause}
            ORDER BY {group_clause}
            """,
            *params,
        )

    return [
        NamespaceStats(
            namespace=r["namespace"],
            scope=r["scope"] if by_scope else None,
            count=r["count"],
            oldest=r["oldest"],
            newest=r["newest"],
            expired_count=r["expired_count"],
        )
        for r in rows
    ]


async def bulk_delete(
    namespace: str,
    key_prefix: str,
    scope: str | None = None,
    user_id: str | None = None,
    older_than_days: int | None = None,
    dry_run: bool = False,
) -> tuple[int, list[str]]:
    """Delete rows matching a key prefix. Returns (count, sample_keys).

    With ``dry_run=True`` NOTHING is deleted: the same predicate is used for a
    SELECT so the caller sees exactly what a real run would remove, plus a
    sample of the keys. The dry run and the delete share one WHERE clause on
    purpose — a preview built from a different predicate than the delete is a
    preview that can lie, which is the failure mode this whole feature exists
    to prevent (2026-07-23: 1733 rows destroyed by a call the caller believed
    was a preview).
    """
    pool = await get_pool()

    # Escape LIKE metacharacters so key_prefix is a literal prefix, not a
    # pattern — otherwise key_prefix="%" (or "_") turns the "prefix" guard into
    # a namespace-wide wipe.
    escaped_prefix = key_prefix.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
    conditions = ["scope <> 'working'", "namespace = $1", "key LIKE $2 ESCAPE '\\'"]
    params: list = [namespace, escaped_prefix + "%"]
    idx = 3

    if scope is not None:
        conditions.append(f"scope = ${idx}")
        params.append(scope)
        idx += 1
    if user_id is not None:
        conditions.append(f"user_id = ${idx}")
        params.append(user_id)
        idx += 1
    if older_than_days is not None:
        cutoff = datetime.now(timezone.utc) - timedelta(days=older_than_days)
        conditions.append(f"created_at < ${idx}")
        params.append(cutoff)
        idx += 1

    where = " AND ".join(conditions)

    async with pool.acquire() as conn:
        if dry_run:
            rows = await conn.fetch(
                f"SELECT key FROM memories WHERE {where} ORDER BY key LIMIT 10", *params
            )
            matched = await conn.fetchval(
                f"SELECT count(*) FROM memories WHERE {where}", *params
            )
            return int(matched or 0), [r["key"] for r in rows]

        sample = await conn.fetch(
            f"SELECT key FROM memories WHERE {where} ORDER BY key LIMIT 10", *params
        )
        sample_keys = [r["key"] for r in sample]
        result = await conn.execute(f"DELETE FROM memories WHERE {where}", *params)

    # result is like "DELETE 5"
    return int(result.split()[-1]), sample_keys


async def cleanup_expired(batch_size: int = 500) -> int:
    pool = await get_pool()
    total_deleted = 0

    async with pool.acquire() as conn:
        while True:
            result = await conn.execute(
                """
                DELETE FROM memories WHERE id IN (
                    SELECT id FROM memories
                    WHERE scope <> 'working' AND expires_at IS NOT NULL AND expires_at <= NOW()
                    LIMIT $1
                )
                """,
                batch_size,
            )
            count = int(result.split()[-1])
            total_deleted += count
            if count < batch_size:
                break

    if total_deleted > 0:
        logger.info(f"Cleaned up {total_deleted} expired memories")
    return total_deleted
