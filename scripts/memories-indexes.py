#!/usr/bin/env python3
"""Apply memories indexes CONCURRENTLY. The only supported operator entry point.

Does not create schema. Idempotent. Polls pg_try_advisory_lock (autocommit).
Drops an invalid or mismatched index, recreates it, retries once.
"""

import asyncio
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import asyncpg

from server.config import settings
from server.db import apply_memories_indexes

SCHEMA_MISSING = "start the server once to create the schema, then re-run"


async def main() -> None:
    conn = await asyncpg.connect(dsn=settings.dsn)
    try:
        if await conn.fetchval("SELECT to_regclass('public.memories')") is None:
            print(SCHEMA_MISSING, file=sys.stderr)
            raise SystemExit(1)
        await apply_memories_indexes(conn)
    finally:
        await conn.close()


if __name__ == "__main__":
    asyncio.run(main())
