#!/usr/bin/env python3
"""Report pre-cutover session ownership evidence from a read-only snapshot.

Run from the directory containing the database configuration. Use
--session-keys, --session-keys-scope and --project-alias to evaluate a
proposed policy against the same stored evidence.

All death_scope records on this schema are legacy diagnostics. Trusted close
events require the generation-keyed writer introduced at cutover. Credential
counts cover the global key table, with projection matches in the selected
namespace. Nonce counts are reported without exposing nonce strings.
"""

import argparse
import asyncio
from collections import Counter, defaultdict
import json
from pathlib import Path
import sys

import asyncpg

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from server.config import settings


SEATS = """
SELECT id, project, substr(key, 6) AS seat,
       nullif(metadata->>'session_key', '') AS slot,
       nullif(metadata->>'session_nonce', '') AS nonce,
       nullif(metadata->>'claimant_principal_id', '') AS holder_id,
       nullif(metadata->>'claimant_principal', '') AS holder_name,
       nullif(metadata->>'session_parent_key_id', '') AS parent_id,
       nullif(metadata->>'session_credential_id', '') AS child_id,
       coalesce(metadata->>'death_certified' = 'true', false) AS legacy_death,
       nullif(metadata->>'death_certified_nonce', '') AS death_nonce,
       nullif(metadata->>'death_certified_at', '') IS NOT NULL AS death_dated,
       ARRAY(SELECT DISTINCT nonce
             FROM jsonb_array_elements_text(
                 CASE WHEN jsonb_typeof(metadata->'superseded_nonces') = 'array'
                      THEN metadata->'superseded_nonces' ELSE '[]'::jsonb END
             ) AS history(nonce)
             WHERE nonce <> '') AS superseded
FROM memories
WHERE namespace = $1 AND scope = 'seat' AND user_id = 'global' AND key LIKE 'seat/%'
"""

CLAIMANTS = """
SELECT c.project, c.seat, c.claimant,
       EXISTS (
           SELECT 1 FROM memories m
           LEFT JOIN seat_homes h ON (h.namespace, h.seat) = (m.namespace, m.user_id)
           WHERE m.scope = 'inbox'
             AND (m.namespace, m.user_id, coalesce(m.project, h.project)) =
                 (c.namespace, c.seat, c.project)
             AND CASE WHEN pg_input_is_valid(m.metadata->>'archived', 'boolean') IS NOT FALSE
                      THEN COALESCE((m.metadata->>'archived')::bool, false) = false
                      ELSE false END
             AND coalesce(m.metadata->>'status', 'open') = 'open'
       ) AS parked
FROM seat_claimants c
WHERE c.namespace = $1
"""

MALFORMED_MAIL = """
SELECT m.id, coalesce(m.project, h.project) AS project, m.user_id AS seat, c.claimant
FROM memories m
LEFT JOIN seat_homes h ON (h.namespace, h.seat) = (m.namespace, m.user_id)
LEFT JOIN seat_claimants c ON (c.namespace, c.seat, c.project) =
    (m.namespace, m.user_id, coalesce(m.project, h.project))
WHERE m.namespace = $1 AND m.scope = 'inbox'
  AND NOT pg_input_is_valid(m.metadata->>'archived', 'boolean')
"""

PRESENCE = """
SELECT id, user_id AS project, substr(key, 10) AS seat,
       ARRAY(SELECT jsonb_object_keys(
           CASE WHEN jsonb_typeof(metadata->'sessions') = 'object'
                THEN metadata->'sessions' ELSE '{}'::jsonb END
       )) AS nonces
FROM memories
WHERE namespace = $1 AND scope = 'presence' AND key LIKE 'presence/%'
"""

DEATH = """
SELECT id, project, nullif(metadata->>'seat', '') AS seat,
       nullif(metadata->>'session_key', '') AS slot,
       nullif(metadata->>'session_nonce', '') AS nonce,
       nullif(metadata->>'died_at', '') IS NOT NULL AS dated
FROM memories WHERE namespace = $1 AND scope = 'death'
"""

KEYS = """
SELECT id::text, principal_id::text, name, kind, active, parent_key_id::text,
       bound_project AS project, bound_seat AS seat, bound_session_key AS slot,
       bound_nonce AS nonce, claimed_at IS NOT NULL AS claimed
FROM principal_keys WHERE kind IN ('machine', 'session')
"""

SNAPSHOT = {
    "seats": SEATS,
    "claimants": CLAIMANTS,
    "malformed_mail": MALFORMED_MAIL,
    "presence": PRESENCE,
    "death": DEATH,
}


def validate_timeouts(statement_timeout_ms, lock_timeout_ms):
    for flag, value in (("statement", statement_timeout_ms), ("lock", lock_timeout_ms)):
        if not 0 < value <= 2_147_483_647:
            raise ValueError(f"--{flag}-timeout-ms must be between 1 and 2147483647")


async def fetch_snapshot(conn, namespace, statement_timeout_ms, lock_timeout_ms):
    validate_timeouts(statement_timeout_ms, lock_timeout_ms)
    async with conn.transaction(isolation="repeatable_read", readonly=True):
        await conn.execute(
            "SELECT set_config('statement_timeout', $1, true), "
            "set_config('lock_timeout', $2, true)",
            f"{statement_timeout_ms}ms", f"{lock_timeout_ms}ms",
        )
        snapshot = {
            name: [dict(row) for row in await conn.fetch(query, namespace)]
            for name, query in SNAPSHOT.items()
        }
        snapshot["keys"] = [dict(row) for row in await conn.fetch(KEYS)]
        snapshot["principals"] = [
            dict(row) for row in await conn.fetch("SELECT id::text, name FROM principals")
        ]
        snapshot["aliases"] = [
            dict(row) for row in await conn.fetch("SELECT old_name, new_name FROM project_aliases")
        ]
    return snapshot


def canonical_project(project, aliases):
    name = (project or "").strip().lower()
    seen = set()
    while name in aliases:
        if name in seen:
            return None, True
        seen.add(name)
        name = aliases[name]
    return name or None, False


def occupant_tuple(row):
    return row["project"], row["seat"], row["slot"], row["nonce"]


def holder_status(row, ids, names):
    holder, name = row["holder_id"], row["holder_name"]
    named = names.get(name)
    if holder:
        if holder not in ids or (named and named != holder):
            return "unresolved", "holder_id_unresolved_or_conflicting"
        return holder, "holder_id_resolves"
    if named:
        return named, "name_only_holder_resolves"
    if name:
        return "unresolved", "holder_name_unresolved"
    return None, "unknown_holder"


def binding_status(row, parent, child, holder):
    if not row["parent_id"] and not row["child_id"]:
        return "unbound"
    if parent is None:
        return "parent_absent_or_malformed"
    if holder != parent["principal_id"] or not row["nonce"]:
        return "binding_mismatch_or_holder_unresolved"
    if not row["child_id"]:
        return "parent_marker_only"
    if child is None:
        return "child_absent_or_malformed"
    if (occupant_tuple(child) != occupant_tuple(row)
            or child["parent_key_id"] != parent["id"]
            or child["principal_id"] != parent["principal_id"]):
        return "binding_mismatch_or_holder_unresolved"
    if not child["claimed"]:
        return "referenced_pending_child"
    return "exact_active_claimed_child" if child["active"] else "exact_inactive_child"


def report(snapshot, namespace, policy, alias_overrides=None):
    aliases = {row["old_name"]: row["new_name"] for row in snapshot["aliases"]}
    for old, new in (alias_overrides or {}).items():
        if new:
            aliases[old] = new
        else:
            aliases.pop(old, None)
    names = {row["name"]: row["id"] for row in snapshot["principals"]}
    ids = {principal_id: name for name, principal_id in names.items()}
    parents = {row["id"]: row for row in snapshot["keys"] if row["kind"] == "machine"}
    children = {row["id"]: row for row in snapshot["keys"] if row["kind"] == "session"}
    seats = defaultdict(list)
    exact = defaultdict(list)
    candidates = defaultdict(list)
    stored_slots = defaultdict(list)
    reservations = defaultdict(list)
    rows = []

    def emit(table, ref, row, holder, disposition, categories, **details):
        result = {
            "table": table, "ref": ref, "namespace": namespace, "project": row["project"],
            "seat": row["seat"], "slot": row.get("slot"), "holder": holder,
            "disposition": disposition, "categories": sorted(categories), **details,
        }
        rows.append(result)
        return result

    for seat in snapshot["seats"]:
        project, address, slot, nonce = occupant_tuple(seat)
        seats[project, address].append(seat)
        if all((project, address, slot, nonce)):
            exact[occupant_tuple(seat)].append(seat)
        holder, identity = holder_status(seat, ids, names)
        parent = parents.get(seat["parent_id"])
        binding = binding_status(seat, parent, children.get(seat["child_id"]), holder)
        canonical, alias_cycle = canonical_project(project, aliases)
        categories = {identity, binding}
        if parent is not None and not parent["active"]:
            categories.add("parent_inactive")
        if not nonce:
            categories.add("nonce_missing")
        if seat["legacy_death"]:
            categories.add("legacy_death_stamp")
            if nonce and seat["death_nonce"] == nonce:
                categories.add("exact_nonce_death_stamp")
            if not seat["death_nonce"] or not seat["death_dated"]:
                categories.add("legacy_death_stamp_requires_recovery")
        if seat["superseded"]:
            categories.add("superseded_nonces")

        # A slot or other incarnation-specific evidence makes this an
        # occupancy candidate. Claimant names can survive on parked seats.
        occupied = any((slot, nonce, seat["parent_id"], seat["child_id"],
                        seat["superseded"], seat["legacy_death"]))
        if not project:
            categories.add("missing_stored_project")
        if not slot:
            categories.add("no_current_slot_recorded")
        if project and canonical is None:
            categories.add("alias_unresolved")
        if alias_cycle:
            categories.add("alias_cycle")
        if not occupied and project and address:
            disposition = "parked_projection_only"
        elif not all((canonical, address, slot)):
            disposition = "quarantine_activation_blocked"
        # A current name match lacks independent evidence of the original
        # account. Review it and unknown holders before admitting a generation.
        elif identity != "holder_id_resolves" or binding in (
            "binding_mismatch_or_holder_unresolved", "referenced_pending_child"
        ):
            disposition = "quarantine"
        else:
            disposition = "held"

        in_scope = None
        if parent is not None and slot:
            in_scope = policy.session_keys_enabled_for({
                "name": ids[parent["principal_id"]], "key_name": parent["name"],
            }, slot)
        if occupied and binding != "unbound":
            if policy.session_keys == "off" or in_scope is False:
                categories.add("out_of_scope_bound_generation")
                if disposition == "held":
                    disposition = "held_out_of_scope"
            if disposition == "held" and (
                parent is None or not parent["active"] or binding != "exact_active_claimed_child"
            ):
                disposition = "held_binding_review"

        evidence = emit(
            "memories", seat["id"], seat, holder, disposition, categories,
            canonical_project=canonical, parent_key_id=parent["id"] if parent else None,
            selector_match=in_scope, superseded_nonce_count=len(seat["superseded"]),
        )
        for kind, value in (("seat", address), ("slot", slot)):
            if canonical and value:
                candidates[canonical, kind, value].append(evidence)
        if slot:
            stored_slots[project, slot].append(evidence)
        if canonical and slot:
            for known in set(seat["superseded"]) | ({nonce} if nonce else set()):
                reservations[canonical, slot, known].append(evidence)
        elif nonce or seat["superseded"]:
            evidence["categories"].append("unbounded_nonce_history")

    group_counts = Counter(dict.fromkeys((
        "duplicate_held_seat", "duplicate_held_slot", "alias_collapsed_seat",
        "alias_cycle_projects",
        "alias_collapsed_slot", "shared_stored_slot", "alias_unresolved_projects",
        "shared_nonce_reservation",
    ), 0))
    for (_, kind, _), members in candidates.items():
        if len(members) < 2:
            continue
        duplicate = f"duplicate_held_{kind}"
        collapsed = f"alias_collapsed_{kind}"
        group_counts[duplicate] += 1
        alias_collision = len({row["project"] for row in members}) > 1
        group_counts[collapsed] += alias_collision
        for row in members:
            row["categories"].append(duplicate)
            if alias_collision:
                row["categories"].append(collapsed)
            if row["disposition"] != "quarantine_activation_blocked":
                row["disposition"] = "quarantine"
    for members in stored_slots.values():
        if len(members) > 1:
            group_counts["shared_stored_slot"] += 1
            for row in members:
                row["categories"].append("shared_stored_slot")
    for members in reservations.values():
        if len(members) > 1:
            group_counts["shared_nonce_reservation"] += 1
            for row in members:
                if "shared_nonce_reservation" not in row["categories"]:
                    row["categories"].append("shared_nonce_reservation")
    group_counts["alias_unresolved_projects"] = len({
        row["project"] for row in rows if "alias_unresolved" in row["categories"]
    })

    group_counts["alias_cycle_projects"] = len({
        row["project"] for row in rows if "alias_cycle" in row["categories"]
    })

    for row in snapshot["claimants"]:
        if (row["project"], row["seat"]) in seats:
            continue
        categories = {"claimant_only"}
        if row["parked"]:
            categories.add("claimant_only_parked_by_mail")
        name = row["claimant"]
        emit("seat_claimants", [row["project"], row["seat"]], row,
             names.get(name, "unresolved") if name else None,
             "mailbox_fence_only" if row["parked"] else "history_only", categories)

    for row in snapshot["malformed_mail"]:
        name = row["claimant"]
        emit("memories", row["id"], row, names.get(name, "unresolved") if name else None,
             "diagnostic_only", {"malformed_mail_archived"})

    for row in snapshot["presence"]:
        place = row["project"], row["seat"]
        categories = {"presence"}
        if place not in seats:
            categories.add("presence_only")
        matching = {
            seat["nonce"] for seat in seats.get(place, ())
            if seat["nonce"]
        }
        nonces = set(row["nonces"]) - {""}
        unmatched = nonces - matching
        if nonces:
            categories.add("heartbeat_nonces")
        if unmatched:
            categories.add("heartbeat_nonces_without_projection")
        emit("memories", row["id"], row, None, "observation_only", categories,
             heartbeat_nonce_count=len(nonces), unmatched_heartbeat_nonce_count=len(unmatched))

    for row in snapshot["death"]:
        categories = {"legacy_death_certificate", "diagnostic_death_certificate"}
        matches = exact.get(occupant_tuple(row), ())
        holder = None
        if len(matches) == 1:
            holder, _ = holder_status(matches[0], ids, names)
            categories.add("legacy_certificate_matches_current_tuple")
        if not row["nonce"] or not row["dated"]:
            categories.add("legacy_certificate_requires_recovery")
        emit("memories", row["id"], row, holder, "diagnostic_only", categories)

    for child in children.values():
        matches = exact.get(occupant_tuple(child), ())
        attached = any(row["child_id"] == child["id"] for row in matches)
        if child["claimed"] and not attached:
            categories = {"orphan_claimed_child"}
            if child["active"]:
                categories.add("active_claimed_without_exact_projection")
            emit("principal_keys", child["id"], child, child["principal_id"],
                 "binding_review", categories)
        elif not child["claimed"] and child["active"]:
            emit("principal_keys", child["id"], child, child["principal_id"],
                 "pending_no_ownership", {"active_pending_child"})

    counts = Counter(dict.fromkeys(CATEGORIES, 0))
    for row in rows:
        row["categories"].sort()
        counts.update(row["categories"])
    rows.sort(key=lambda row: (row["table"], str(row["ref"])))
    return {
        "namespace": namespace, "counts": dict(counts), "group_counts": dict(group_counts),
        "disposition_counts": dict(Counter(row["disposition"] for row in rows)),
        "nonce_counts": {
            field: sum(row.get(field, 0) for row in rows)
            for field in ("heartbeat_nonce_count", "unmatched_heartbeat_nonce_count",
                          "superseded_nonce_count")
        },
        "rows": rows,
    }


CATEGORIES = """
active_claimed_without_exact_projection active_pending_child alias_cycle alias_collapsed_seat
alias_collapsed_slot alias_unresolved binding_mismatch_or_holder_unresolved
child_absent_or_malformed claimant_only claimant_only_parked_by_mail
diagnostic_death_certificate duplicate_held_seat duplicate_held_slot
exact_active_claimed_child exact_inactive_child exact_nonce_death_stamp heartbeat_nonces
heartbeat_nonces_without_projection holder_id_resolves holder_id_unresolved_or_conflicting
holder_name_unresolved legacy_certificate_matches_current_tuple
legacy_certificate_requires_recovery legacy_death_certificate legacy_death_stamp
legacy_death_stamp_requires_recovery malformed_mail_archived missing_stored_project name_only_holder_resolves
no_current_slot_recorded nonce_missing orphan_claimed_child out_of_scope_bound_generation
parent_absent_or_malformed parent_inactive parent_marker_only presence presence_only
referenced_pending_child shared_nonce_reservation shared_stored_slot superseded_nonces
trusted_death_certificate unbound unbounded_nonce_history unknown_holder
""".split()


def format_text(result):
    header = [f"Session occupancy census for {result['namespace']!r}"]
    for label in ("counts", "group_counts", "disposition_counts", "nonce_counts"):
        header.append(label.replace("_", " ").capitalize())
        header.extend(f"  {name}: {count}" for name, count in sorted(result[label].items()))
    header.append(f"Evidence rows ({len(result['rows'])})")
    for row in result["rows"]:
        header.append("  " + "  ".join(f"{key}={json.dumps(value)}" for key, value in row.items()))
    return "\n".join(header)


async def run(args, policy, alias_overrides):
    conn = await asyncpg.connect(
        host=settings.db_host, port=settings.db_port, database=settings.db_name,
        user=settings.db_user, password=settings.db_password or None,
    )
    try:
        snapshot = await fetch_snapshot(conn, args.namespace, args.statement_timeout_ms,
                                        args.lock_timeout_ms)
    finally:
        await conn.close()
    return report(snapshot, args.namespace, policy, alias_overrides)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--namespace", default=settings.primary_namespace)
    parser.add_argument("--json", action="store_true", help="emit a single JSON document")
    parser.add_argument("--statement-timeout-ms", type=int, default=60_000)
    parser.add_argument("--lock-timeout-ms", type=int, default=5_000)
    parser.add_argument("--session-keys", choices=("off", "on"), default=settings.session_keys,
                        help="evaluate a proposed setting instead of the configured setting")
    parser.add_argument("--session-keys-scope", default=settings.session_keys_scope,
                        help="evaluate proposed selectors instead of the configured selectors")
    parser.add_argument("--project-alias", action="append", default=[], metavar="OLD=NEW",
                        help="overlay a proposed alias (OLD= removes an existing alias)")
    args = parser.parse_args()
    try:
        validate_timeouts(args.statement_timeout_ms, args.lock_timeout_ms)
    except ValueError as exc:
        parser.exit(3, f"{exc}\n")

    alias_overrides = {}
    for entry in args.project_alias:
        old, sep, new = entry.strip().lower().partition("=")
        if not sep or not old.strip() or "=" in new:
            parser.error("--project-alias must be OLD=NEW or OLD=")
        alias_overrides[old.strip()] = new.strip()
    policy = settings.model_copy(update={
        "session_keys": args.session_keys, "session_keys_scope": args.session_keys_scope,
    })
    result = asyncio.run(run(args, policy, alias_overrides))
    print(json.dumps(result, indent=2) if args.json else format_text(result))


if __name__ == "__main__":
    main()
