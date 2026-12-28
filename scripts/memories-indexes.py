#!/usr/bin/env python3
"""Apply memories indexes CONCURRENTLY. The only supported operator entry point.

Idempotent. Holds pg_advisory_lock so concurrent runs serialize. Drops an
invalid or mismatched index, recreates it, retries once.
"""

import asyncio
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import asyncpg

from server.config import settings
from server.db import SCHEMA_SQL, _render_migrate_sql, apply_memories_indexes


async def main() -> None:
    conn = await asyncpg.connect(dsn=settings.dsn)
    try:
        if await conn.fetchval("SELECT to_regclass('public.memories')") is None:
            await conn.execute(SCHEMA_SQL)
            await conn.execute(_render_migrate_sql())
        await apply_memories_indexes(conn)
    finally:
        await conn.close()


if __name__ == "__main__":
    asyncio.run(main())
