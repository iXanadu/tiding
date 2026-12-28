#!/usr/bin/env python3
"""Inventory legacy project working-state versions without emitting values."""

import argparse
import asyncio
import json
from operator import itemgetter
from pathlib import Path
import sys

import asyncpg

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from server.config import settings
from server.services import project_alias
from server.services.memory_service import compute_version
from server.services.project_partition import (
    EFFECTIVE_PERSON_SQL, LEGACY_WRITER_FAMILY, working_key_predicate,
)


def _source(row) -> dict:
    return {
        "row_id": row["id"],
        "namespace": row["namespace"],
        "project": row["project"],
        "partition": row["user_id"],
        "writer": row["owner"],
        "version": compute_version(row["value"]),
        **{
            field: row[field].isoformat() if row[field] is not None else None
            for field in ("created_at", "written_at", "expires_at")
        },
        "status": row["status"],
        "expired": row["expired"],
    }


async def report(conn) -> list[dict]:
    """Read one snapshot. Role assignments and audited mappings arrive later."""
    async with conn.transaction(isolation="repeatable_read", readonly=True):
        people = dict(await conn.fetch(f"SELECT name, {EFFECTIVE_PERSON_SQL} FROM principals"))
        person_partitions = set(people.values())
        rows = await conn.fetch(
            f"""
            SELECT id, namespace, project, key, user_id, owner, value, tags,
                   metadata, created_at, written_at, expires_at,
                   COALESCE(metadata->>'status', 'live') AS status,
                   expires_at IS NOT NULL AND expires_at <= NOW() AS expired,
                   {working_key_predicate(families=(LEGACY_WRITER_FAMILY,), normalize=False)}
                       AS writer_only
            FROM memories
            WHERE scope = 'project' AND {working_key_predicate()}
            ORDER BY namespace, project, key, user_id, id
            """
        )
        async with project_alias.snapshot(conn):
            return _inventory(rows, people, person_partitions)


def _inventory(rows, people, person_partitions) -> list[dict]:
    # Pair physical copies only when they occupy the exact same legacy bucket.
    # Aliases describe their canonical destination, not a shared write origin.
    bucket = itemgetter("namespace", "project", "key")
    payload = itemgetter("value", "tags", "metadata", "expires_at")
    write = itemgetter("created_at", "written_at", "owner")
    writers = {(bucket(r), r["user_id"]): r for r in rows}
    mirrors = {}
    for row in rows:
        owner = row["owner"]
        person = people.get(owner)
        if row["writer_only"] or person is None or owner == person:
            continue
        if row["user_id"] == person:
            twin = writers.get((bucket(row), owner))
            if twin is not None and twin["owner"] == owner:
                mirrors[row["id"]] = twin
                mirrors[twin["id"]] = row

    inventory = []
    for row in rows:
        partition = row["user_id"]
        candidates = {p for p in (people.get(partition), people.get(row["owner"])) if p is not None}
        if partition in person_partitions:
            candidates.add(partition)
        person = next(iter(candidates)) if len(candidates) == 1 else None
        ambiguous = len(candidates) > 1
        twin = mirrors.get(row["id"])
        agreement = "not_expected" if row["writer_only"] else "missing"
        sources = [_source(row)]
        if twin is not None:
            agreement = "match" if payload(row) == payload(twin) else "different"
            common_origin = (
                agreement == "match" and row["written_at"] is not None and write(row) == write(twin)
            )
            if common_origin:
                if row["user_id"] == row["owner"]:
                    continue
                sources.append(_source(twin))
        inventory.append({
            "namespace": settings.canonical_namespace(row["namespace"]),
            "project": project_alias.canonical(row["project"]),
            "person": person,
            "person_candidates": sorted(candidates),
            "key": row["key"],
            "proposed_lane": None,
            "assignment": "ambiguous" if ambiguous else "missing",
            "person_resolution": "ambiguous" if ambiguous else ("resolved" if person else "missing"),
            "copy_agreement": agreement,
            "sources": sources,
        })
    return inventory


async def run() -> list[dict]:
    conn = await asyncpg.connect(settings.dsn)
    try:
        return await report(conn)
    finally:
        await conn.close()


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--json", action="store_true", help="emit a single JSON array")
    args = parser.parse_args()
    rows = asyncio.run(run())
    if args.json:
        print(json.dumps(rows, indent=2))
    else:
        for row in rows:
            print(json.dumps(row))


if __name__ == "__main__":
    main()
