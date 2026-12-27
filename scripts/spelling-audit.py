#!/usr/bin/env python3
"""Read-only principal spelling audit. Requires no schema install."""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
from pathlib import Path

import asyncpg

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from server.config import settings
from server.services.spelling import format_audit_text, run_audit


async def connect_and_audit() -> dict:
    conn = await asyncpg.connect(settings.dsn)
    try:
        return await run_audit(conn)
    finally:
        await conn.close()


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--json", action="store_true", help="emit machine-readable output")
    args = parser.parse_args()
    report = asyncio.run(connect_and_audit())
    if args.json:
        print(json.dumps(report, indent=2, default=str))
    else:
        sys.stdout.write(format_audit_text(report))


if __name__ == "__main__":
    main()
