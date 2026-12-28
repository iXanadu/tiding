#!/usr/bin/env python3
"""Validate an owner-reviewed mapping of legacy grants and envelopes.

Use role-mail-approval-page.py to review the JSON manifest. Apply requires
an owner decision record bound to the exact manifest. The default validates
the recorded evidence and reports the manifest hash and row outcomes.
"""

import argparse
import asyncio
from datetime import datetime
import json
from pathlib import Path
import sys
from uuid import UUID

import asyncpg

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from scripts.role_mail_manifest import load_approval, load_manifest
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


async def apply_entry(conn, entry, checked, digest, operator, approval, decision):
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
            "approval_decision": decision,
            "project": project, "occupancy": str(occupancy), "role": entry["role"],
            "evidence": entry["evidence_ref"], "envelopes_added": added,
            "envelope_evidence": [message["evidence_ref"] for message in entry.get("messages", [])],
        }, None)


async def run(args):
    try:
        manifest = load_manifest(args.manifest)
        approval = None
        if args.apply is not None:
            if args.apply != manifest.digest or not args.approval or not (args.operator or "").strip():
                raise ValueError("Apply requires the exact manifest digest, owner approval record and operator.")
            if contains_raw_token(args.operator):
                raise ValueError("Use operator attribution without credential material.")
            approval = load_approval(args.approval, manifest)
    except ValueError as exc:
        raise SystemExit(str(exc)) from None

    outcomes = {}
    selected = []
    for entry in manifest.entries:
        if approval is not None and entry.decision_code not in approval.yes:
            outcomes[entry.number] = {"entry": entry.number, "status": "not_approved"}
        elif entry.data.get("certificate_id") is None:
            outcomes[entry.number] = {"entry": entry.number, "status": "certificate_required"}
        else:
            selected.append(entry)

    if selected:
        outcomes.update(await backfill(selected, manifest.digest, args.operator, approval))
    results = [outcomes[entry.number] for entry in manifest.entries]
    print(json.dumps({"manifest_sha256": manifest.digest, "results": results}, indent=2))
    return int(any(item["status"] in ("invalid", "certificate_required") for item in results))


async def backfill(entries, digest, operator, approval):
    conn = await asyncpg.connect(
        host=settings.db_host, port=settings.db_port, user=settings.db_user,
        password=settings.db_password, database=settings.db_name,
    )
    outcomes = {}
    try:
        async with conn.transaction(readonly=approval is None):
            if approval is not None:
                await project_alias.lock_role_project_rewrite(conn)
            async with project_alias.snapshot(conn):
                if approval is not None:
                    for project in sorted({project_alias.canonical(entry.data["project"]) for entry in entries}):
                        await session_credentials.lock_project(conn, project)
                    await lock_names(conn, "seat", [entry.data["seat"] for entry in entries])
                for entry in entries:
                    try:
                        async with conn.transaction():
                            checked = await validate(conn, entry.data)
                            if approval is not None:
                                await apply_entry(
                                    conn, entry.data, checked, digest, operator, approval.reference, entry.decision_code,
                                )
                    except (KeyError, TypeError, ValueError):
                        outcomes[entry.number] = {"entry": entry.number, "status": "invalid"}
                    else:
                        outcomes[entry.number] = {
                            "id": entry.data["id"], "status": "applied" if approval is not None else "eligible",
                        }
    finally:
        await conn.close()
    return outcomes


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("manifest", type=Path)
    parser.add_argument("--apply", metavar="APPROVED_MANIFEST_SHA256")
    parser.add_argument("--approval", type=Path, metavar="APPROVAL_JSON", help="Recorded owner decisions")
    parser.add_argument("--operator", help="Operator attribution for the audit")
    return asyncio.run(run(parser.parse_args()))


if __name__ == "__main__":
    raise SystemExit(main())
