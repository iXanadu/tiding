"""Authorization decisions and refusal telemetry for inbox and seats."""

import logging
from collections import Counter, OrderedDict, defaultdict, deque
from contextlib import asynccontextmanager
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from threading import Lock
from time import monotonic

from fastapi import HTTPException

from server.config import settings
from server.services import project_alias, seat_homes

logger = logging.getLogger(__name__)
REPORT_LIMIT = 200
_PARTIAL_WARNING_INTERVAL = 600
_COUNTING_SINCE = datetime.now(timezone.utc).isoformat()
_counts: Counter[tuple[str, str, str]] = Counter()
_site_counts: Counter[tuple[str, str, str, bool]] = Counter()
_recent: dict[tuple[str, str, str], deque[dict]] = defaultdict(lambda: deque(maxlen=REPORT_LIMIT))
_partial_warning_deadlines: OrderedDict[tuple[str | None, str | None, str], float] = OrderedDict()
_report_lock = Lock()


@dataclass
class Decision:
    endpoint: str
    principal: dict | None
    mode: str
    session_key: str | None = field(default=None, kw_only=True)
    reported: bool = False
    restriction: str | None = None
    _session_reasons: set[str] = field(default_factory=set, init=False, repr=False, compare=False)
    _report_record: dict | None = field(default=None, init=False, repr=False, compare=False)

    @property
    def checking(self) -> bool:
        return self.mode != "off"

    @property
    def name(self) -> str | None:
        return (self.principal or {}).get("name")

    @property
    def admin(self) -> bool:
        return bool((self.principal or {}).get("is_admin"))

    def refuse(self, reason: str, target_id: str | None = None, *,
               site: str = "unspecified", partial: bool = False, count_only: bool = False) -> bool:
        """Return whether to apply the restriction, raising for a full refusal."""
        if self.mode == "off":
            return False
        if self.mode == "enforce":
            if not partial:
                raise HTTPException(403, detail={"code": reason})
            self.restriction = self.restriction or reason
            self._record_refusal(reason, target_id, site=site, partial=True, count_only=count_only)
            return True
        if not self.reported:
            self.reported = True
            self._record_refusal(reason, target_id, site=site, partial=partial, count_only=count_only)
        return False

    def _record_refusal(self, reason: str, target_id: str | None, *,
                        site: str, partial: bool, count_only: bool = False) -> None:
        enforcing = self.mode == "enforce"
        count_key = (self.endpoint, reason, self.name or "")
        with _report_lock:
            _counts[count_key] += 1
            _site_counts[self.endpoint, reason, site, partial] += 1
            if count_only or (enforcing and not _partial_warning_due((self.name, target_id, reason))):
                return
            record = ReportRecord(
                at=datetime.now(timezone.utc).isoformat(),
                principal=self.name,
                endpoint=self.endpoint,
                reason=reason,
                target_id=target_id,
                site=site,
                partial=partial,
            )
            payload = asdict(record)
            _recent[count_key].append(payload)
            if not enforcing:
                self._report_record = payload
        if enforcing:
            logger.warning("inbox_authz_refused_partial %s", record)
        else:
            logger.warning("inbox_authz_would_refuse %s", record)

    @property
    def session_report_enabled(self) -> bool:
        return self.checking and settings.session_keys_enabled_for(self.principal, self.session_key)

    @property
    def session_caller(self) -> bool:
        return self.session_report_enabled and (self.principal or {}).get("key_kind") == "session"

    def observe_session(self, reason: str) -> None:
        if self.session_report_enabled and reason not in self._session_reasons:
            self._session_reasons.add(reason)
            with _report_lock:
                _counts[self.endpoint, reason, self.name or ""] += 1

    def observe_sender(self, sender: str | None, child_key_id: str | None) -> None:
        if self.session_caller and sender == self.name and child_key_id != str(self.principal["key_id"]):
            self.observe_session("session_sender_mismatch")

    def record_seat_mail_block(self, seat: str) -> None:
        """Annotate the one would-refuse record after the marked claim succeeds."""
        with _report_lock:
            if self._report_record is not None:
                self._report_record["mail_blocked_seat"] = seat


@dataclass(frozen=True)
class ReportRecord:
    at: str
    principal: str | None
    endpoint: str
    reason: str
    target_id: str | None
    site: str
    partial: bool


def _partial_warning_due(key: tuple[str | None, str | None, str]) -> bool:
    now = monotonic()
    while _partial_warning_deadlines and next(iter(_partial_warning_deadlines.values())) <= now:
        _partial_warning_deadlines.popitem(last=False)
    if key in _partial_warning_deadlines:
        return False
    _partial_warning_deadlines[key] = now + _PARTIAL_WARNING_INTERVAL
    return True


def decision(endpoint: str, principal: dict | None, *, session_key: str | None = None) -> Decision:
    return Decision(endpoint, principal, settings.inbox_authz_mode, session_key=session_key)


def report_snapshot() -> dict:
    with _report_lock:
        totals = Counter()
        counts_by_principal = []
        for (endpoint, reason, principal), count in sorted(_counts.items()):
            totals[(endpoint, reason)] += count
            counts_by_principal.append({"endpoint": endpoint, "reason": reason,
                                        "principal": principal or None, "count": count})
        records = (record.copy() for bucket in _recent.values() for record in bucket)
        return {
            "session_keys": {
                "enabled": settings.session_keys == "on",
                "scope": sorted(settings.session_key_selectors) if settings.session_keys == "on" else [],
            },
            "counting_since": _COUNTING_SINCE,
            "counts": [
                {"endpoint": endpoint, "reason": reason, "count": count}
                for (endpoint, reason), count in sorted(totals.items())
            ],
            "counts_by_principal": counts_by_principal,
            "counts_by_site": [
                {"endpoint": endpoint, "reason": reason, "site": site,
                 "partial": partial, "count": count}
                for (endpoint, reason, site, partial), count in sorted(_site_counts.items())
            ],
            "recent": sorted(records, key=lambda record: record["at"], reverse=True),
            "recent_limit": REPORT_LIMIT,
        }


async def report_mail_blocked_seats() -> list[dict]:
    from server.db import get_pool

    pool = await get_pool()
    async with pool.acquire() as conn:
        rows = await conn.fetch(
            """
            SELECT namespace, seat, project FROM seat_claimants
            WHERE mail_blocked ORDER BY namespace, project, seat
            """,
        )
    return [dict(row) for row in rows]


PRINCIPAL_ADDRESSES_SQL = """
SELECT name AS address, name FROM principals
UNION ALL
SELECT lower(a.alias) AS address, p.name FROM principal_aliases a
JOIN principals p ON p.id = a.principal_id
"""


async def principal_addresses(conn, addresses: list[str]) -> dict[str, set[str]]:
    """Find reserved principal names and aliases, including inactive principals."""
    rows = await conn.fetch(
        f"SELECT * FROM ({PRINCIPAL_ADDRESSES_SQL}) names WHERE address = ANY($1::text[])",
        addresses,
    )
    reserved = {}
    for row in rows:
        reserved.setdefault(row["address"], set()).add(row["name"])
    return reserved


PRINCIPAL_RENAME_ALIASES_SQL = f"""
SELECT p.name, a.alias
FROM principals p JOIN principal_aliases a ON a.principal_id = p.id
WHERE a.source = 'rename'
  AND NOT EXISTS (
      SELECT 1 FROM principals other WHERE other.name = a.alias AND other.id <> p.id
  )
  AND NOT EXISTS (
      SELECT 1 FROM principal_aliases other
      WHERE lower(other.alias) = a.alias AND other.principal_id <> p.id
  )
  AND NOT EXISTS (SELECT 1 FROM address_roles WHERE role = a.alias AND holder <> p.name)
"""


def expand_principal_listen_set(principal: dict | None, addresses: list[str]) -> list[str]:
    from server.services.principal_service import is_smoke_marked
    if is_smoke_marked(principal):
        return addresses
    aliases = (principal or {}).get("rename_aliases")
    if not aliases:
        return addresses
    qualified = [address.partition("@") for address in addresses]
    extra = [
        alias + sep + host for base, sep, host in qualified if base == principal["name"]
        for alias in aliases
    ]
    return list(dict.fromkeys(addresses + extra))


# Both paths apply the same durable mail block to the live claimant. Keep the
# request-path probes against the indexed source tables so each branch can
# plan independently. The audit joins its projected inputs instead.
_MAIL_BLOCKED_SQL = """(COALESCE(h.mail_blocked, false) OR (h.claimant IS NOT NULL AND
                h.claimant IS DISTINCT FROM {claimant}))"""
_LIVE_MAIL_BLOCKED_SQL = _MAIL_BLOCKED_SQL.format(claimant="metadata->>'claimant_principal'")
_PROJECTED_MAIL_BLOCKED_SQL = _MAIL_BLOCKED_SQL.format(claimant="m.claimant")
_SEAT_TUPLE_SQL = "h.seat = substr(m.key, 6) AND h.project = m.project"

CURRENT_SEAT_ROUTES_SQL = f"""
        SELECT substr(m.key, 6) AS seat, m.project, metadata->>'host' AS host,
               metadata->>'provider' AS provider,
               metadata->>'claimant_principal' AS claimant, true AS active,
               metadata->>'session_nonce' AS nonce, metadata->>'session_credential_id' AS child_id,
               {_LIVE_MAIL_BLOCKED_SQL} AS mail_blocked
        FROM memories m LEFT JOIN seat_claimants h
          ON h.namespace = m.namespace AND {_SEAT_TUPLE_SQL}
        WHERE m.namespace = $1 AND m.scope = 'seat'
          AND (m.key = ANY($2::text[]) OR metadata->>'claimant_principal' = $3)
        UNION ALL
        SELECT h.seat, h.project, h.host, NULL, h.claimant, false, NULL, NULL, h.mail_blocked
        FROM seat_claimants h
        WHERE h.namespace = $1 AND h.seat = ANY($4::text[])
          AND NOT EXISTS (
              SELECT 1 FROM memories m WHERE m.namespace = h.namespace
                AND m.scope = 'seat' AND m.key = 'seat/' || h.seat
                AND m.project = h.project
          )
        """

PROJECTED_SEAT_ROUTES_SQL = f"""
    SELECT substr(m.key, 6) AS seat, m.project, m.host, m.provider, m.claimant,
           true AS active, m.nonce, m.child_id,
           {_PROJECTED_MAIL_BLOCKED_SQL} AS mail_blocked
    FROM live m LEFT JOIN durable h
      ON {_SEAT_TUPLE_SQL}
    UNION ALL
    SELECT h.seat, h.project, h.host, NULL, h.claimant, false, NULL, NULL, h.mail_blocked
    FROM durable h
    WHERE NOT EXISTS (
        SELECT 1 FROM live m WHERE m.key = 'seat/' || h.seat AND m.project = h.project
    )
"""


@dataclass
class RouteProjection:
    roles: dict
    seats: list
    reservations: dict
    canonical_name: str | None
    exact_families: set[str]


async def held_addresses(
    conn, policy: Decision, addresses: list[str], *, bound_only=False, evidence=None,
    projection: RouteProjection | None = None,
) -> set[str]:
    """Authorize exactly the addresses the server can associate with this principal."""
    if policy.admin:
        return set(addresses)
    if not policy.name or not addresses:
        return set()
    from server.auth import is_owner_relay

    if is_owner_relay(policy.principal):
        owner = settings.owner_principal_name.strip().lower()
        held = {a for a in addresses if a.partition("@")[0] == owner}
        if evidence is not None:
            evidence.update({a: ((policy.name,), "owner-relay") for a in held})
        return held

    bound_seat = policy.principal.get("bound_seat") if bound_only else None
    if bound_only and not bound_seat:
        return set()
    if projection is not None:
        return await _resolve_routes(
            conn, policy.name, addresses, projection.roles, projection.seats,
            bound_only=bound_only, evidence=evidence, projection=projection,
        )
    namespace = settings.primary_namespace
    bare = list({a.partition("@")[0] for a in addresses})
    roles = {row["role"]: row["holder"] for row in await conn.fetch(
        "SELECT role, holder FROM address_roles WHERE role = ANY($1::text[])", bare,
    )}
    seats = await conn.fetch(
        CURRENT_SEAT_ROUTES_SQL,
        namespace, [f"seat/{a}" for a in bare], policy.name, bare,
    )
    if bound_only:
        seats = [row for row in seats if row["active"] and row["seat"] == bound_seat
                 and row["project"] == policy.principal["bound_project"]
                 and row["nonce"] == policy.principal["bound_nonce"]
                 and row["child_id"] == str(policy.principal["key_id"])]
    return await _resolve_routes(
        conn, policy.name, addresses, roles, seats, bound_only=bound_only, evidence=evidence,
    )


async def _resolve_routes(
    conn, name, addresses, roles, seats, *, bound_only=False, evidence=None, projection=None,
):
    """One route decision for live inbox checks and projected spelling inputs."""
    families = {seat["project"]: project_alias.family(seat["project"]) for seat in seats
                if seat["claimant"] == name}
    words = {address.partition("@")[0] for address in addresses}
    words.update(addresses)
    words.update(seat["seat"] for seat in seats)
    for seat in seats:
        if seat["claimant"] == name:
            words.update(families[seat["project"]])
            if seat["host"]:
                words.add(seat["host"].lower())
    if projection is None:
        reserved = await principal_addresses(conn, list(words))
        canonical_name = name
    else:
        reserved = projection.reservations
        canonical_name = projection.canonical_name
    projects = await seat_homes.known_projects(conn)
    homes = await seat_homes.stored_homes(conn, words - reserved.keys())

    exact_seats = {}
    shared = set()
    exact_only = set()
    for seat in seats:
        seat_name = seat["seat"]
        project = seat["project"]
        home_name = seat_name.partition("@")[0] if projection is not None else seat_name
        if seat_name in reserved or seat_homes.home_refusal(home_name, project, homes, projects):
            continue
        exact_seats.setdefault(seat_name, []).append(seat)
        if seat["claimant"] != name:
            continue
        host = (seat["host"] or "").lower()
        family = families[project]
        if host in reserved or any(
            member in reserved or seat_homes.home_refusal(member, project, {}, projects)
            for member in family
        ):
            exact_only.add((seat_name, project))
            continue
        if not seat["active"]:
            continue
        channels = set(family)
        if seat["provider"]:
            lane = seat_homes.lane_provider(seat["provider"])
            channels.update(f"{member}-{lane}" for member in family)
        channels = {channel for channel in channels
                    if channel not in reserved and not seat_homes.home_refusal(channel, project, homes, projects)}
        shared.update(channels)
        if host:
            shared.update(f"{channel}@{host}" for channel in channels)
            shared.add(f"machine:{host}")

    holds = set()
    for address in addresses:
        base, _, host = address.partition("@")
        exact_family = projection is not None and address in projection.exact_families
        route_base = address if exact_family else base
        seat_key = address if projection is not None and address in exact_seats else route_base
        holders, reason = (), "unclaimed"
        if bound_only and base not in exact_seats:
            if address in shared:
                holders, reason = (name,), "shared"
        elif route_base in roles:
            holders, reason = (roles[route_base],), "role"
        elif route_base == canonical_name or route_base in reserved or address in reserved:
            holders = {name} if route_base == canonical_name else reserved.get(route_base, reserved.get(address))
            reason = "name-or-alias" if len(holders) == 1 else "ambiguous-name-or-alias"
        elif seat_key in exact_seats:
            rows = exact_seats[seat_key]
            active = [row for row in rows if row["active"]]
            candidates = active or rows
            if len(candidates) != 1:
                reason = "ambiguous-live-seat" if active else "ambiguous-durable-seat"
            else:
                row = candidates[0]
                holders = (row["claimant"],) if row["claimant"] is not None else ()
                if row["mail_blocked"]:
                    reason = "mail-blocked"
                elif not holders:
                    reason = "unowned-seat"
                elif host and (
                    host != (row["host"] or "").lower()
                    or (seat_key, row["project"]) in exact_only
                ):
                    reason = "seat-host-unavailable"
                else:
                    reason = "live-seat" if row["active"] else "durable-seat"
        elif not exact_family and address in shared:
            holders, reason = (name,), "shared"
        if len(holders) == 1 and name in holders and reason in (
            "role", "name-or-alias", "live-seat", "durable-seat", "shared",
        ):
            holds.add(address)
        if evidence is not None:
            evidence[address] = (holders, reason)
    return holds


async def lock_names(conn, kind: str, names, *, session=False, replace=None, try_lock=False) -> bool:
    """Acquire advisory locks, optionally replacing a previous session lock.

    try_lock=True uses pg_try_advisory_* and returns False on the first miss
    (no wait). Blocking mode always returns True after acquiring.
    """
    if try_lock:
        lock = "pg_try_advisory_lock" if session else "pg_try_advisory_xact_lock"
    else:
        lock = "pg_advisory_lock" if session else "pg_advisory_xact_lock"
    lock_id = "hashtextextended(${}, 0)"
    key = "inbox-authz:{}:{}".format
    for name in sorted(set(names)):
        if try_lock:
            got = await conn.fetchval(f"SELECT {lock}({lock_id.format(1)})", key(kind, name))
            if not got:
                return False
            continue
        if replace is None:
            await conn.execute(f"SELECT {lock}({lock_id.format(1)})", key(kind, name))
        else:
            # Release the skipped candidate before waiting for the next one.
            await conn.execute(
                f"""
                WITH released AS MATERIALIZED (
                    SELECT pg_advisory_unlock({lock_id.format(2)})
                )
                SELECT {lock}({lock_id.format(1)}) FROM released
                """,
                key(kind, name), key(kind, replace),
            )
    return True


@asynccontextmanager
async def seat_attempt(conn, authz: Decision | None, names):
    """Rollback a skipped attempt so it releases its candidate locks immediately."""
    keep = False

    def keep_changes():
        nonlocal keep
        keep = True

    if not authz or not authz.checking:
        yield keep_changes
        return
    savepoint = conn.transaction()
    await savepoint.start()
    try:
        await lock_names(conn, "seat", names)
        yield keep_changes
    except BaseException:
        await savepoint.rollback()
        raise
    else:
        if keep:
            await savepoint.commit()
        else:
            await savepoint.rollback()


async def lock_seat_candidate(conn, seat, previous):
    """Change the allocation probe's seat lock without retaining skipped locks."""
    if previous != seat:
        await lock_names(conn, "seat", [seat], session=True, replace=previous)
    # After the final probe, the pool resets session locks when the connection
    # is returned, after the claim transaction has committed or rolled back.


async def session_report(policy: Decision, request, *, seat_proof=True,
                         project=None, listen_set=(), reader=None) -> None:
    if not policy.session_report_enabled:
        return
    principal = policy.principal or {}
    if principal.get("key_kind") == "machine":
        if seat_proof and principal.get("type") == "agent" and not policy.admin:
            from server.auth import is_owner_relay
            if not is_owner_relay(principal):
                policy.observe_session("session_credential_missing")
        return
    if not policy.session_caller:
        return
    projects = (project, request.headers.get("x-engram-project"))
    if any(value and project_alias.canonical(value) != principal["bound_project"]
           for value in projects):
        policy.observe_session("session_project_mismatch")
    addresses = {a.strip().lower() for a in (*listen_set, reader) if a and a.strip()}
    if addresses:
        from server.db import get_pool

        pool = await get_pool()
        async with pool.acquire() as conn:
            held = await held_addresses(conn, policy, sorted(addresses), bound_only=True)
        if addresses - held:
            policy.observe_session("session_seat_mismatch")


@asynccontextmanager
async def inbox_read_scope(policy: Decision, addresses: list[str], *, admin_expansion=False):
    """Bind each enforce-mode mailbox read to one authorization snapshot."""
    from server.db import get_pool

    from server.services.principal_service import is_smoke_marked
    renamed = expand_principal_listen_set(policy.principal, addresses)
    aliases = (policy.principal or {}).get("listen_aliases")
    smoke_reader = is_smoke_marked(policy.principal)
    if aliases and addresses and not smoke_reader:
        renamed = list(dict.fromkeys(renamed + [
            policy.name + sep + host
            for base, sep, host in (address.partition("@") for address in addresses)
            if base in aliases
        ]))
    if not policy.checking or not addresses:
        yield renamed, [], None
        return
    from server.services.identity import admin_listen_expansion
    from server.services.project_alias import expand_listen_set

    expanded = renamed
    if not smoke_reader:
        expanded = renamed + (admin_listen_expansion(addresses) if admin_expansion else [])
        expanded += await expand_listen_set(expanded, policy.principal)
    pool = await get_pool()
    async with pool.acquire() as conn, conn.transaction(isolation="repeatable_read"):
        held = await held_addresses(conn, policy, expanded)
        refused = [a for a in dict.fromkeys(addresses) if a not in held]
        if refused:
            policy.refuse("inbox_address_not_held", refused[0], site="inbox.read", partial=True)
        if policy.mode == "enforce":
            yield [a for a in dict.fromkeys(expanded) if a in held], refused, conn
            return
    yield renamed, [], None
