#!/usr/bin/env python3
"""Apply memories indexes CONCURRENTLY. Idempotent. Drops invalid, retries once."""

import asyncio
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import asyncpg

from server.config import settings
from server.db import apply_memories_indexes


async def main() -> None:
    conn = await asyncpg.connect(dsn=settings.dsn)
    try:
        await apply_memories_indexes(conn)
    finally:
        await conn.close()


if __name__ == "__main__":
    asyncio.run(main())
