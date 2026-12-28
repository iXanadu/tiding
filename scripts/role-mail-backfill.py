#!/usr/bin/env python3
"""Validate an owner-reviewed mapping of legacy grants and envelopes.

The JSON manifest contains occupancies with id, project, person, role, seat,
session_key, nonce, granted_at, certificate_id, certificate_revision and
evidence_ref. Include host to validate qualified deliveries. Optional
messages list objects with row_id, direction and evidence_ref. IDs are durable database IDs. Each reference must identify the
trusted launcher record or owner's explicit mapping. Apply requires approval
of the exact manifest digest. The default only validates and reports counts.
"""

import argparse
import asyncio
from datetime import datetime
from hashlib import sha256
import json
from pathlib import Path
import sys
from uuid import UUID

import asyncpg

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from server.config import settings
from server.services import project_alias, session_credentials
from server.services.audit_service import write_audit
from server.services.inbox_authz import lock_names
from server.services.role_mail import ROLES
from server.token_format import contains_raw_token


def timestamp(value):
    parsed = datetime.fromisoformat(value)
    if parsed.utcoffset() is None:
        raise ValueError("Use timezone-aware grant and death times.")
    return parsed


async def validate(conn, entry):
    namespace = settings.primary_namespace
    project = project_alias.canonical(entry["project"])
    seat, slot, nonce = entry["seat"], entry["session_key"], entry["nonce"]
    routes = [seat]
    if entry.get("host"):
        routes.append(f"{seat}@{entry['host']}")
    grant, death = (timestamp(entry[field]) for field in ("granted_at", "certificate_revision"))
    if (not all((project, seat, slot, nonce, entry["person"], entry["evidence_ref"]))
            or entry["role"] not in ROLES or death < grant):
        raise ValueError("Incomplete or invalid assignment.")
    occupied = await conn.fetch(
        """
        SELECT id FROM role_mail_occupancies WHERE namespace = $1 AND project = ANY($2::text[])
          AND session_key = $3 AND nonce = $4 AND seat = $5
        """,
        namespace, project_alias.family(project), slot, nonce, seat,
    )
    occupancy = UUID(entry["id"])
    if any(row["id"] != occupancy for row in occupied):
        raise ValueError("Conflicting durable assignment.")
    family = project_alias.family(project)
    certificate = await conn.fetchrow(
        """
        SELECT metadata, metadata->>'died_at' AS died_at, metadata->>'certified_by' AS certifier
        FROM memories WHERE id = $1 AND namespace = $2 AND scope = 'death'
          AND project = ANY($3::text[]) AND metadata->>'seat' = $4
          AND metadata->>'session_key' = $5 AND metadata->>'session_nonce' = $6
        """,
        entry["certificate_id"], namespace, family, seat, slot, nonce,
    )
    if not certificate or not certificate["certifier"] or timestamp(certificate["died_at"]) != death:
        raise ValueError("Missing exact death evidence.")
    if await conn.fetchval(
        """
        SELECT EXISTS (
            SELECT 1 FROM memories WHERE namespace = $1 AND scope = 'seat'
              AND project = ANY($2::text[]) AND key = 'seat/' || $3
              AND metadata->>'session_nonce' = $4
              AND (metadata->>'death_certified_nonce' IS DISTINCT FROM $4
                   OR metadata->>'death_certified' IS DISTINCT FROM 'true')
        )
        """,
        namespace, family, seat, nonce,
    ):
        raise ValueError("The occupancy is still live.")
    for message in entry.get("messages", []):
        direction = message["direction"]
        if direction not in ("to", "from") or not message["evidence_ref"]:
            raise ValueError("Each envelope requires direction and evidence.")
        exists = await conn.fetchval(
            """
            SELECT EXISTS (
                SELECT 1 FROM memories
                WHERE id = $1 AND namespace = $2 AND scope = 'inbox'
                  AND ($3 = 'from' OR user_id = ANY($4::text[]))
                  AND ($3 = 'to' OR created_at BETWEEN $5 AND $6)
            )
            """,
            message["row_id"], namespace, direction, routes, grant, death,
        )
        conflict = await conn.fetchval(
            """
            SELECT EXISTS (SELECT 1 FROM role_mail_legacy_evidence
                           WHERE message_id = $1 AND direction = $2 AND occupancy_id <> $3)
            """,
            message["row_id"], direction, occupancy,
        )
        if not exists or conflict:
            raise ValueError("Missing or mismatched envelope.")
    return occupancy, namespace, project, grant, death, certificate["metadata"]


async def apply_entry(conn, entry, checked, digest, operator, approval):
    occupancy, namespace, project, grant, death, certificate = checked
    args = (
        occupancy, namespace, project, entry["person"], entry["role"], entry["seat"],
        entry["session_key"], entry["nonce"], grant, entry["certificate_id"], death,
    )
    inserted = await conn.fetchval(
        """
        INSERT INTO role_mail_occupancies
            (id, namespace, project, person, role, seat, session_key, nonce, granted_at,
             certificate_id, certificate_revision, certificate_evidence)
        VALUES ($1,$2,$3,$4,$5,$6,$7,$8,$9,$10,$11,$12::jsonb)
        ON CONFLICT (id) DO NOTHING RETURNING id
        """,
        *args, certificate,
    )
    if not inserted:
        same = await conn.fetchval(
            """
            SELECT EXISTS (
                SELECT 1 FROM role_mail_occupancies
                WHERE (id, namespace, project, person, role, seat, session_key, nonce, granted_at,
                       certificate_id, certificate_revision) = ($1,$2,$3,$4,$5,$6,$7,$8,$9,$10,$11)
            )
            """,
            *args,
        )
        if not same:
            raise ValueError("Existing mapping conflicts with this manifest.")
    added = 0
    for message in entry.get("messages", []):
        added += bool(await conn.fetchval(
            """
            INSERT INTO role_mail_legacy_evidence (occupancy_id, message_id, direction, message_key)
            SELECT $1, id, $3, key FROM memories WHERE id = $2
            ON CONFLICT DO NOTHING RETURNING message_id
            """,
            occupancy, message["row_id"], message["direction"],
        ))
    if inserted or added:
        await write_audit(conn, "role_mail.backfill", None, {
            "operator": operator, "approval": approval, "manifest_sha256": digest,
            "project": project, "occupancy": str(occupancy), "role": entry["role"],
            "evidence": entry["evidence_ref"], "envelopes_added": added,
            "envelope_evidence": [message["evidence_ref"] for message in entry.get("messages", [])],
        }, None)


async def run(args):
    raw = args.manifest.read_bytes()
    digest = sha256(raw).hexdigest()
    if contains_raw_token(raw.decode()) or any(
        contains_raw_token(value) for value in (args.operator, args.approval) if value
    ):
        raise SystemExit("Use evidence references without credential material.")
    entries = json.loads(raw)
    if not isinstance(entries, list) or any(not isinstance(entry, dict) for entry in entries):
        raise SystemExit("The manifest must be a JSON list of occupancy objects.")
    if args.apply and (args.apply != digest or not args.approval or not args.operator):
        raise SystemExit("Apply requires the exact manifest digest, owner approval reference and operator.")
    conn = await asyncpg.connect(
        host=settings.db_host, port=settings.db_port, user=settings.db_user,
        password=settings.db_password, database=settings.db_name,
    )
    outcomes = []
    try:
        async with conn.transaction(readonly=not args.apply):
            if args.apply:
                await project_alias.lock_role_project_rewrite(conn)
            async with project_alias.snapshot(conn):
                if args.apply:
                    for project in sorted({project_alias.canonical(entry["project"]) for entry in entries}):
                        await session_credentials.lock_project(conn, project)
                    await lock_names(conn, "seat", [entry["seat"] for entry in entries])
                for index, entry in enumerate(entries, 1):
                    try:
                        async with conn.transaction():
                            checked = await validate(conn, entry)
                            if args.apply:
                                await apply_entry(conn, entry, checked, digest, args.operator, args.approval)
                    except (KeyError, TypeError, ValueError):
                        outcomes.append({"entry": index, "status": "invalid"})
                    else:
                        outcomes.append({"id": entry["id"], "status": "applied" if args.apply else "eligible"})
    finally:
        await conn.close()
    print(json.dumps({"manifest_sha256": digest, "results": outcomes}, indent=2))
    return int(any(item["status"] == "invalid" for item in outcomes))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("manifest", type=Path)
    parser.add_argument("--apply", metavar="APPROVED_MANIFEST_SHA256")
    parser.add_argument("--approval", help="Owner approval reference")
    parser.add_argument("--operator", help="Operator attribution for the audit")
    return asyncio.run(run(parser.parse_args()))


if __name__ == "__main__":
    raise SystemExit(main())
