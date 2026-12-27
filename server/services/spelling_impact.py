"""Offline comparison of current inbox authorization and the registry projection."""

import json
from collections import Counter, defaultdict

from server.config import settings
from server.services import inbox_authz, project_alias
from server.services.memory_service import inbox_open_counts_by_address
from server.services.session_registry import LANE_CURSOR_SCOPE, PROJECT_REGISTRY_SCOPE
from server.services.spelling import normalize_spelling

# Project the existing source tuples onto normalized spellings and principal
# identities, then apply the same mail-block and live/durable join as the inbox.
_PROJECTED_SEATS_SQL = """
    WITH live AS (
        SELECT *, NULL::text AS nonce, NULL::text AS child_id
        FROM jsonb_to_recordset($1::jsonb) AS rows(
            key text, project text, host text, provider text, claimant text
        )
    ), durable AS (
        SELECT * FROM jsonb_to_recordset($2::jsonb) AS rows(
            seat text, project text, host text, claimant text, mail_blocked boolean
        )
    )
""" + inbox_authz.PROJECTED_SEAT_ROUTES_SQL


def _family(address):
    return (normalize_spelling(address) or address).partition("@")[0]


def _address_inventory(rows, open_mail, signals):
    addresses = set()
    families = defaultdict(list)
    hosts = defaultdict(set)
    for row in rows:
        raw = row["raw"]
        family = _family(raw)
        families[family].append(row)
        addresses.update((raw, raw.partition("@")[0]))
        normal = normalize_spelling(raw)
        if normal is not None:
            addresses.update((normal, family))
        for host in (row["host"], raw.partition("@")[2]):
            if host:
                hosts[family].add(host)

    # Include stored variants and host qualifications that already carry
    # traffic, even if no remaining source row contains that exact spelling.
    for address in set(open_mail) | set(signals):
        family = _family(address)
        if family in families or address in addresses:
            addresses.add(address)
            if host := address.partition("@")[2]:
                hosts[family].add(host)

    observed_host = min((host for group in hosts.values() for host in group), default=None)
    for address in tuple(addresses):
        if "@" in address or not address:
            continue
        family_hosts = hosts[_family(address)] or ({observed_host} if observed_host else ())
        for host in family_hosts:
            qualified = f"{address}@{host}"
            addresses.add(qualified)
            if (normal := normalize_spelling(qualified)) is not None:
                addresses.add(normal)
    return sorted(addresses), families


async def _project_registry(conn, rows, names, namespace):
    reservations = defaultdict(set)
    owners = defaultdict(set)
    blockers = defaultdict(set)
    roles = {}
    live, durable = [], []
    durable_keys = Counter()
    for row in rows:
        if row["invalid"] or row["kind"] == "malformed-seat":
            continue
        kind, full, bare = row["kind"], row["full_key"], row["bare"]
        owner = names.get(row["owner_id"])
        if owner is not None:
            owners[bare].add(owner)
        elif row["raw_holder"] is not None or row["stamped_id"] is not None or kind == "role":
            blockers[bare].add("unresolved-claimant")
        if kind in ("canonical", "alias") and owner is not None:
            reservations[full].add(owner)
        elif kind == "role" and owner is not None:
            roles[full] = owner
        elif kind in ("live-seat", "durable-seat") and row["namespace"] == namespace:
            host = normalize_spelling(row["host"])
            seat = {"project": row["project"], "host": host, "claimant": owner}
            if kind == "live-seat":
                live.append({**seat, "key": f"seat/{full}", "provider": row["provider"]})
            else:
                durable.append({**seat, "seat": full, "mail_blocked": row["blocked"]})
                durable_keys[full, row["project"]] += 1
    for bare, claimants in owners.items():
        if len(claimants) > 1:
            blockers[bare].add("registry-owner-conflict")
    for (full, _), count in durable_keys.items():
        if count > 1:
            blockers[_family(full)].add("duplicate-durable-key")
    seats = await conn.fetch(_PROJECTED_SEATS_SQL, json.dumps(live), json.dumps(durable))
    return owners, blockers, reservations, roles, seats


async def _project_routes(conn, namespace):
    projects = defaultdict(list)
    for row in await conn.fetch(
        """
        SELECT id, project AS project_root, scope,
               CASE WHEN scope = $3 AND starts_with(key, 'cursor/')
                    THEN substr(key, 8) END AS lane
        FROM memories WHERE namespace = $1 AND scope IN ($2, $3)
        ORDER BY id
        """,
        namespace, PROJECT_REGISTRY_SCOPE, LANE_CURSOR_SCOPE,
    ):
        route = {
            "row_ref": f"memories.id={row['id']}",
            "kind": row["scope"],
            "project_root": row["project_root"],
            "lane": row["lane"],
        }
        projects[row["project_root"]].append(route)
        if row["lane"] is not None and row["lane"] != row["project_root"]:
            projects[row["lane"]].append(route)
    return projects


def _decision(holds, evidence, address, principals, candidates, *, blockers=()):
    recipients, owners, eligibility = [], set(), []
    reasons = set(blockers)
    traces = evidence[address]
    for name in sorted(candidates | holds[address]):
        principal = principals.get(name)
        matched, reason = traces.get(name, ((), "unclaimed"))
        if not blockers and name in matched:
            owners.update(matched)
            reasons.add(reason)
        eligible = not blockers and name in holds[address] and principal is not None and principal["active"]
        if eligible:
            recipients.append(name)
        if blockers:
            reason = "projection-blocked"
        elif principal is None:
            reason = "no-principal"
        elif not principal["active"]:
            reason = "inactive-principal"
        eligibility.append({"principal": name, "eligible": eligible, "reason": reason})
    if not blockers and not owners:
        for matched, reason in traces.values():
            owners.update(matched)
            if reason != "unclaimed":
                reasons.add(reason)
    return {
        "owners": sorted(owners),
        "recipients": recipients,
        "claimants": eligibility,
        "reasons": sorted(reasons or {"unclaimed"}),
    }


async def routing_impact(conn, rows) -> dict:
    namespace = settings.primary_namespace
    principals = {row["name"]: row for row in await conn.fetch(
        "SELECT name, id::text AS id, active FROM principals ORDER BY name"
    )}
    names = {row["id"]: row["name"] for row in principals.values()}
    signals = defaultdict(list)
    for row in await conn.fetch(
        "SELECT id, address, principal, revoked_at IS NULL AS active FROM mail_signal ORDER BY id"
    ):
        signals[row["address"]].append({
            "id": row["id"], "principal": row["principal"], "active": row["active"],
        })
    open_mail = await inbox_open_counts_by_address(conn)
    projects = await _project_routes(conn, namespace)
    addresses, families = _address_inventory(rows, open_mail, signals)
    owners, blockers, reservations, roles, seats = await _project_registry(conn, rows, names, namespace)
    normalized = sorted({value for address in addresses if (value := normalize_spelling(address))})
    current_holds, proposed_holds = defaultdict(set), defaultdict(set)
    current_evidence, proposed_evidence = defaultdict(dict), defaultdict(dict)

    # Test all principals, including project/alias listeners with no direct
    # claim on an address. Evaluate address ownership without the global
    # administrator override. Inactive principals are recorded as ineligible.
    async with project_alias.snapshot(conn):
        project_families = {
            key: project_alias.family(key)
            for key in {row["project"] for row in rows} | {a.partition("@")[0] for a in addresses}
        }
        # Even a database with no principals can have unowned or blocked rows.
        for name in principals or ("\x01spelling-audit",):
            trace = {}
            policy = inbox_authz.Decision("spelling-audit", {"name": name}, "enforce")
            held = await inbox_authz.held_addresses(conn, policy, addresses, evidence=trace)
            for address, decision in trace.items():
                current_evidence[address][name] = decision
            for address in held:
                current_holds[address].add(name)
            trace = {}
            projection = inbox_authz.RouteProjection(roles, seats, reservations, normalize_spelling(name))
            held = await inbox_authz.held_addresses(
                conn, policy, normalized, evidence=trace, projection=projection,
            )
            for address in held:
                family_owners = owners[_family(address)]
                if not family_owners or name in family_owners:
                    proposed_holds[address].add(name)
                else:
                    trace[address] = (tuple(family_owners), "registry-reservation")
            for address, decision in trace.items():
                proposed_evidence[address][name] = decision

    result = []
    for address in addresses:
        normal = normalize_spelling(address)
        bare = _family(address)
        sources = families[bare]
        candidates = set(owners[bare])
        candidates.update(row["raw_holder"] for row in sources if row["raw_holder"] is not None)
        candidates.update(names[row["owner_id"]] for row in sources if row["owner_id"] in names)
        # An address can be attributed to a current route whose claimant is
        # missing or whose spelling normalizes into a different family.
        for matched, _ in current_evidence[address].values():
            candidates.update(matched)
        current = _decision(current_holds, current_evidence, address, principals, candidates)
        proposed = _decision(
            proposed_holds, proposed_evidence, normal, principals, candidates,
            blockers=blockers[bare] if normal is not None else {"invalid-spelling"},
        )
        changed = current != proposed
        signal_rows = [
            {
                **signal,
                "changed": signal["active"] and (
                    (signal["principal"] in current["recipients"])
                    != (signal["principal"] in proposed["recipients"])
                ),
            }
            for signal in signals.get(address, ())
        ]
        project_roots = {
            row["project"] for row in sources if row["namespace"] == namespace
        } | {address.partition("@")[0]}
        project_rows = {
            route["row_ref"]: route
            for root in project_roots
            for member in {root, *project_families[root]}
            for route in projects.get(member, ())
        }
        result.append({
            "address": address,
            "normalized_address": normal,
            "registry_owners": sorted(owners[bare]),
            "current": current,
            "proposed": proposed,
            "changed": changed,
            "reason": (" → ".join(", ".join(side["reasons"]) for side in (current, proposed))
                       if changed else None),
            "open_mail": open_mail.get(address, 0),
            "signals": signal_rows,
            "sources": [
                {"kind": row["kind"], "row_ref": row["row_ref"], "namespace": row["namespace"],
                 "project_root": row["project"], "lane": row["lane"]}
                for row in sources
            ],
            "project_routes": sorted(project_rows.values(), key=lambda route: route["row_ref"]),
        })
    return {
        "namespace": namespace,
        "counts": {
            "addresses": len(result),
            "changed": sum(row["changed"] for row in result),
            "open_mail": sum(row["open_mail"] for row in result),
            "signal_registrations": sum(len(row["signals"]) for row in result),
            "changed_signals": sum(signal["changed"] for row in result for signal in row["signals"]),
        },
        "addresses": result,
    }
