#!/usr/bin/env python3
"""Read-only principal spelling audit. Requires no schema install."""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
from dataclasses import asdict
from pathlib import Path

import asyncpg

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from server.config import settings
from server.services.spelling_cutover import cutover_reviews
from server.services.spelling import (
    DEFAULT_AUDIT_TIMEOUT_MS,
    DEFAULT_LOCK_TIMEOUT_MS,
    DEFAULT_STATEMENT_TIMEOUT_MS,
    InvalidAuditTimeout,
    format_audit_text,
    run_audit,
    validate_timeouts,
)


async def connect_and_audit(
    statement_timeout_ms: int, lock_timeout_ms: int, audit_timeout_ms: int,
) -> dict:
    conn = await asyncpg.connect(settings.dsn)
    try:
        return await run_audit(
            conn,
            statement_timeout_ms=statement_timeout_ms,
            lock_timeout_ms=lock_timeout_ms,
            audit_timeout_ms=audit_timeout_ms,
        )
    finally:
        await conn.close()


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--cutover-review", action="store_true",
        help="emit private per-family cutover blockers and disposition digests as JSON",
    )
    parser.add_argument("--json", action="store_true", help="emit machine-readable output")
    parser.add_argument(
        "--statement-timeout-ms",
        type=int,
        default=DEFAULT_STATEMENT_TIMEOUT_MS,
        help="PostgreSQL statement_timeout for the audit connection (default 60000)",
    )
    parser.add_argument(
        "--lock-timeout-ms",
        type=int,
        default=DEFAULT_LOCK_TIMEOUT_MS,
        help="PostgreSQL lock_timeout for the audit connection (default 5000)",
    )
    parser.add_argument(
        "--audit-timeout-ms",
        type=int,
        default=DEFAULT_AUDIT_TIMEOUT_MS,
        help="client deadline for the whole audit transaction (default 120000)",
    )
    args = parser.parse_args()
    timeouts = (args.statement_timeout_ms, args.lock_timeout_ms, args.audit_timeout_ms)
    try:
        validate_timeouts(*timeouts)
    except InvalidAuditTimeout as exc:
        print(exc, file=sys.stderr)
        sys.exit(exc.exit_code)
    report = asyncio.run(connect_and_audit(*timeouts))
    if args.cutover_review:
        print(json.dumps([asdict(family) for family in cutover_reviews(report)],
                         ensure_ascii=True, indent=2))
    elif args.json:
        output = json.dumps(report, ensure_ascii=True, indent=2, default=str)
        print(output.replace("\x7f", r"\u007f"))
    else:
        sys.stdout.write(format_audit_text(report))


if __name__ == "__main__":
    main()
