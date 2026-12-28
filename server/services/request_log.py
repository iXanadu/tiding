"""OBS-REQLOG-1 — the request trail.

Answers "which credential called what, and when". Before this existed nothing
could: an identity question had to be settled by hashing tokens instead of
reading a log, narrowing the public allowlist was a guess rather than a
measurement, and a whole session's worth of questions about whether an
external client was polling us were simply unanswerable.

What is deliberately NOT here: request bodies, and query-string VALUES. The
path is stored with its query stripped, so a token or a search term that a
client put in a URL cannot land in this table. The rows still name principals,
so retention is bounded (``request_log_retention_days``) and pruned by its
own loop (``cleanup_task.request_log_prune_loop``) rather than kept forever.
"""
import asyncio
import logging

from server.db import get_pool, request_log_evidence_columns_ready

logger = logging.getLogger(__name__)

# High-volume, zero-information paths. Health is polled by the service manager
# and every uptime check on the fleet; /static is pinned dashboard assets. They
# would dominate the table and answer nothing anyone asks of it.
SKIP_PREFIXES = ("/health", "/static")


def should_log(path: str) -> bool:
    """False for paths whose volume would drown the signal."""
    return not path.startswith(SKIP_PREFIXES)


async def record_request(
    *,
    principal: str | None,
    auth_source: str | None,
    method: str,
    path: str,
    status: int,
    duration_ms: int,
    principal_key: str | None = None,
    via_public: bool = False,
    machine: str | None = None,
    project: str | None = None,
    seat: str | None = None,
    seat_source: str | None = None,
    seat_claimant_principal_id: str | None = None,
    actor_principal_id: str | None = None,
    actor_is_admin: bool | None = None,
) -> None:
    """Write one request row. Never raises — observability must not be able to
    fail a request that otherwise succeeded."""
    try:
        pool = await get_pool()
        async with pool.acquire() as conn:
            # One transaction: SET LOCAL statement_timeout then INSERT, so a
            # writer cannot outlive the seat-act overlap window (10 minutes).
            async with conn.transaction():
                await conn.execute("SET LOCAL statement_timeout = '5s'")
                if request_log_evidence_columns_ready():
                    await conn.execute(
                        """
                        INSERT INTO request_log
                            (principal, auth_source, method, path, status, duration_ms,
                             via_public, machine, project, principal_key, seat,
                             seat_source, seat_claimant_principal_id, actor_principal_id,
                             actor_is_admin)
                        VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9, $10, $11,
                                $12, $13, $14, $15)
                        """,
                        principal, auth_source, method, path, status, duration_ms,
                        via_public, machine, project, principal_key, seat,
                        seat_source, seat_claimant_principal_id, actor_principal_id,
                        actor_is_admin,
                    )
                else:
                    await conn.execute(
                        """
                        INSERT INTO request_log
                            (principal, auth_source, method, path, status, duration_ms,
                             via_public, machine, project, principal_key, seat)
                        VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9, $10, $11)
                        """,
                        principal, auth_source, method, path, status, duration_ms,
                        via_public, machine, project, principal_key, seat,
                    )
    except Exception:
        # Deliberately swallowed and logged, not re-raised. A failure to
        # RECORD a request must never become a failure OF that request.
        logger.exception("request_log write failed")


LESSON_TREE_KEY = "reference/lesson-tree"


def is_lesson_key(key: str) -> bool:
    return key.startswith("lesson/") or key == LESSON_TREE_KEY


async def record_lesson_reads(principal: str | None, project: str | None,
                              keys: list[str], how: str) -> None:
    """LESSON-TREE-1: log reads of shared lessons. Never raises. `project` is
    the caller's provenance header: recorded, not trusted, like request_log's."""
    keys = [k for k in keys if is_lesson_key(k)]
    if not keys:
        return
    try:
        pool = await get_pool()
        async with pool.acquire() as conn:
            await conn.executemany(
                "INSERT INTO lesson_reads (principal, project, key, how)"
                " VALUES ($1, $2, $3, $4)",
                [(principal, project, k, how) for k in keys],
            )
    except Exception:
        logger.exception("lesson_reads write failed")


async def prune_request_log(retention_days: int, batch_size: int = 20000) -> int:
    """Delete rows older than the retention window. Returns rows removed.

    In batches (WAL-TESTDB-1): the first run on prod faced 2.5M overdue rows,
    and one giant DELETE would hold its locks and land as a single burst of
    archived WAL. Small batches keep each transaction short and spread the
    WAL out; the loop stops when a batch comes back short.
    """
    pool = await get_pool()
    total = 0
    while True:
        async with pool.acquire() as conn:
            result = await conn.execute(
                "DELETE FROM request_log WHERE id IN ("
                "  SELECT id FROM request_log"
                "  WHERE created_at < NOW() - ($1 || ' days')::INTERVAL"
                "  LIMIT $2)",
                str(retention_days), batch_size,
            )
        # asyncpg returns e.g. "DELETE 42"
        try:
            n = int(result.split()[-1])
        except (ValueError, IndexError):
            n = 0
        total += n
        if n < batch_size:
            async with pool.acquire() as conn:
                await conn.execute(
                    "DELETE FROM lesson_reads"
                    " WHERE created_at < NOW() - ($1 || ' days')::INTERVAL",
                    str(retention_days),
                )
            return total
        await asyncio.sleep(0.05)  # let request writes interleave
