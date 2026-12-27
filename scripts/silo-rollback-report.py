#!/usr/bin/env python3
"""Inspect person-mode project rows and optionally retire redundant copies."""

import argparse
import asyncio
from datetime import datetime, timezone
import json
from pathlib import Path
import sys

import asyncpg

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from server.config import settings
from server.services.memory_service import HIDDEN_STATUSES, memory_supersede


async def report(conn, since: datetime, *, retire: bool = False) -> None:
    async with conn.transaction(readonly=not retire):
        if retire:
            # Keep the comparison and retirement stable against concurrent
            # writes to either copy, including writers using principal mode.
            await conn.execute("SET LOCAL lock_timeout = '5s'")
            await conn.execute("LOCK TABLE memories IN EXCLUSIVE MODE")
        rows = await conn.fetch(
            """
            SELECT p.namespace, p.key, p.project, p.user_id, p.written_at,
                   p.metadata->>'status' AS status,
                   p.expires_at IS NOT NULL AND p.expires_at <= NOW() AS expired,
                   CASE
                     WHEN t.id IS NOT NULL THEN
                       CASE WHEN ROW(p.value, p.tags, p.metadata, p.expires_at)
                                 IS NOT DISTINCT FROM
                                 ROW(t.value, t.tags, t.metadata, t.expires_at)
                            THEN 'twin present and equal'
                            ELSE 'twin present and different' END
                     WHEN EXISTS (
                       SELECT 1 FROM audit_log a
                       WHERE a.action = 'memory.forget' AND a.created_at >= p.written_at
                         AND LOWER(a.detail::jsonb->>'namespace') = p.namespace
                         AND LOWER(a.detail::jsonb->>'key') = p.key
                         AND LOWER(a.detail::jsonb->>'scope') = p.scope
                         AND LOWER(a.detail::jsonb->>'project') IS NOT DISTINCT FROM p.project
                         AND LOWER(a.detail::jsonb->>'user_id') = p.owner
                         AND a.detail::jsonb->>'deleted' = 'true'
                     ) THEN 'person row is a forget leftover (twin gone)'
                     ELSE 'twin missing'
                   END AS twin_state
            FROM memories p
            LEFT JOIN memories t
              ON t.namespace = p.namespace AND t.key = p.key AND t.scope = p.scope
             AND t.project IS NOT DISTINCT FROM p.project
             AND t.user_id = p.owner AND t.id <> p.id
            WHERE p.scope = 'project' AND p.written_at >= $1
              AND EXISTS (SELECT 1 FROM principals WHERE person = p.user_id)
            ORDER BY p.written_at, p.namespace, p.project, p.key, p.user_id
            """,
            since,
        )
        results = []
        for row in rows:
            result = {
                field: row[field]
                for field in ("namespace", "key", "project", "user_id", "twin_state")
            }
            result["written_at"] = row["written_at"].isoformat()
            if retire:
                eligible = (
                    row["twin_state"] == "twin present and equal"
                    and row["status"] not in HIDDEN_STATUSES
                    and not row["expired"]
                )
                if eligible:
                    await memory_supersede(
                        namespaces=[row["namespace"]], key=row["key"], project=row["project"],
                        target_user_id=row["user_id"], actor_principal=None,
                        reason="Person-mode rollback: equivalent writer twin retained",
                        connection=conn,
                    )
                result["action"] = "superseded" if eligible else "untouched"
            results.append(result)
    for result in results:
        print(json.dumps(result))


def parse_since(value: str) -> datetime:
    try:
        since = datetime.fromisoformat(value)
    except ValueError as exc:
        raise argparse.ArgumentTypeError("expected an ISO 8601 timestamp") from exc
    return since.replace(tzinfo=timezone.utc) if since.tzinfo is None else since


async def run(since: datetime, retire: bool) -> None:
    conn = await asyncpg.connect(settings.dsn)
    try:
        await report(conn, since, retire=retire)
    finally:
        await conn.close()


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--since", required=True, type=parse_since,
                        help="earliest write time (ISO 8601, UTC if no offset)")
    parser.add_argument("--retire", action="store_true", help="supersede redundant person rows")
    args = parser.parse_args()
    asyncio.run(run(args.since, args.retire))


if __name__ == "__main__":
    main()
