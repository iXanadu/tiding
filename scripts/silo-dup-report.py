#!/usr/bin/env python3
"""Report live duplicate project memories for a person."""

import argparse
import asyncio
from collections import Counter
import hashlib
from itertools import groupby
import json
from operator import itemgetter
from pathlib import Path
import sys

import asyncpg

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from server.config import settings
from server.services.project_partition import (
    LIVE_PROJECT_ROW, newest_project_row, person_partitions_sql, working_key_predicate,
)


async def report(conn, person: str) -> dict:
    """Collect duplicate groups in the same order used to select their winners."""
    async with conn.transaction(readonly=True):
        rows = await conn.fetch(
            f"""
            WITH candidates AS (
                SELECT namespace, project, key, user_id, value, written_at, created_at,
                       count(*) OVER (PARTITION BY namespace, project, key) AS copies
                FROM memories
                WHERE scope = 'project'
                  AND (user_id = $1 OR user_id IN (
                      {person_partitions_sql("$1")}
                  ))
                  AND NOT {working_key_predicate()}
                  AND {LIVE_PROJECT_ROW}
            )
            SELECT namespace, project, key, user_id, value, written_at, created_at
            FROM candidates
            WHERE copies > 1
            ORDER BY namespace, project, key, {newest_project_row("$1")}
            """,
            person,
        )

    groups = []
    decision_conflicts = []
    by_prefix = Counter()
    identical_groups = 0
    for (namespace, project, key), candidates in groupby(
        rows, key=itemgetter("namespace", "project", "key")
    ):
        copies = list(candidates)
        identical = all(copy["value"] == copies[0]["value"] for copy in copies)
        prefix, separator, _ = key.partition("/")
        by_prefix[prefix + separator if separator else "(no prefix)"] += 1
        identical_groups += identical
        identity = {"namespace": namespace, "project": project, "key": key}
        groups.append({
            **identity,
            "winner": copies[0]["user_id"],
            "identical_values": identical,
            "copies": [
                {
                    "user_id": copy["user_id"],
                    "timestamp": (copy["written_at"] or copy["created_at"]).isoformat(),
                    "value_length": len(copy["value"]),
                    "value_hash": hashlib.sha256(copy["value"].encode("utf-8")).hexdigest()[:12],
                }
                for copy in copies
            ],
        })
        if not identical and key.startswith("decision/"):
            decision_conflicts.append({
                **identity,
                "copies": [
                    {"user_id": copy["user_id"], "preview": copy["value"][:200]}
                    for copy in copies
                ],
            })

    return {
        "person": person,
        "groups": groups,
        "summary": {
            "total_groups": len(groups),
            "groups_by_prefix": dict(sorted(by_prefix.items())),
            "identical_groups": identical_groups,
            "different_groups": len(groups) - identical_groups,
            "decision_conflicts": len(decision_conflicts),
        },
        "decision_conflicts": decision_conflicts,
    }


def print_report(result: dict) -> None:
    print(f"Project duplicates for {result['person']!r}")
    for group in result["groups"]:
        print(f"\n{group['namespace']!r} / {group['project']!r} / {group['key']!r}")
        values = "identical" if group["identical_values"] else "different"
        print(f"  Winner {group['winner']!r} | {values} values")
        for copy in group["copies"]:
            print(
                f"  {copy['user_id']!r} | {copy['timestamp']} | "
                f"{copy['value_length']} characters | SHA-256 {copy['value_hash']}"
            )

    summary = result["summary"]
    print(f"\nTotal groups: {summary['total_groups']}")
    print(f"Identical values (safe to archive): {summary['identical_groups']}")
    print(f"Different values: {summary['different_groups']}")
    print(f"Differing decision groups: {summary['decision_conflicts']}")
    print("Groups by key prefix")
    for prefix, count in summary["groups_by_prefix"].items():
        print(f"  {prefix!r}: {count}")

    if result["decision_conflicts"]:
        print("\nDecision conflicts for owner review (first 200 characters per copy)")
        for group in result["decision_conflicts"]:
            print(f"  {group['namespace']!r} / {group['project']!r} / {group['key']!r}")
            for copy in group["copies"]:
                print(f"    {copy['user_id']!r}: {copy['preview']!r}")


async def run(person: str) -> dict:
    conn = await asyncpg.connect(settings.dsn)
    try:
        return await report(conn, person)
    finally:
        await conn.close()


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--person", required=True, help="person partition to inspect")
    parser.add_argument("--json", action="store_true", help="emit a single JSON document")
    args = parser.parse_args()
    result = asyncio.run(run(args.person))
    if args.json:
        print(json.dumps(result, indent=2))
    else:
        print_report(result)


if __name__ == "__main__":
    main()
