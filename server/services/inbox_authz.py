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
    reported: bool = False
    restriction: str | None = None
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


def decision(endpoint: str, principal: dict | None) -> Decision:
    return Decision(endpoint, principal, settings.inbox_authz_mode)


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


async def held_addresses(conn, policy: Decision, addresses: list[str]) -> set[str]:
    """Authorize exactly the addresses the server can associate with this principal."""
    if policy.admin:
        return set(addresses)
    if not policy.name or not addresses:
        return set()
    from server.auth import is_owner_relay

    if is_owner_relay(policy.principal):
        owner = settings.owner_principal_name.strip().lower()
        return {a for a in addresses if a.partition("@")[0] == owner}

    namespace = settings.primary_namespace
    bare = list({a.partition("@")[0] for a in addresses})
    roles = {row["role"]: row["holder"] for row in await conn.fetch(
        "SELECT role, holder FROM address_roles WHERE role = ANY($1::text[])", bare,
    )}
    seats = await conn.fetch(
        """
        SELECT substr(m.key, 6) AS seat, m.project, metadata->>'host' AS host,
               metadata->>'provider' AS provider,
               metadata->>'claimant_principal' AS claimant, true AS active,
               (COALESCE(h.mail_blocked, false) OR (h.claimant IS NOT NULL AND
                h.claimant IS DISTINCT FROM metadata->>'claimant_principal')) AS mail_blocked
        FROM memories m LEFT JOIN seat_claimants h
          ON h.namespace = m.namespace AND h.seat = substr(m.key, 6) AND h.project = m.project
        WHERE m.namespace = $1 AND m.scope = 'seat'
          AND (m.key = ANY($2::text[]) OR metadata->>'claimant_principal' = $3)
        UNION ALL
        SELECT h.seat, h.project, h.host, NULL, h.claimant, false, h.mail_blocked
        FROM seat_claimants h
        WHERE h.namespace = $1 AND h.seat = ANY($4::text[])
          AND NOT EXISTS (
              SELECT 1 FROM memories m WHERE m.namespace = h.namespace
                AND m.scope = 'seat' AND m.key = 'seat/' || h.seat
                AND m.project = h.project
          )
        """,
        namespace, [f"seat/{a}" for a in bare], policy.name, bare,
    )
    families = {seat["project"]: project_alias.family(seat["project"]) for seat in seats
                if seat["claimant"] == policy.name}
    words = set(bare).union(addresses, (seat["seat"] for seat in seats))
    for seat in seats:
        if seat["claimant"] == policy.name:
            words.update(families[seat["project"]])
            if seat["host"]:
                words.add(seat["host"].lower())
    reserved = await principal_addresses(conn, list(words))
    projects = await seat_homes.known_projects(conn)
    homes = await seat_homes.stored_homes(conn, words - reserved.keys())

    exact_seats = {}
    shared = set()
    exact_only = set()
    for seat in seats:
        name = seat["seat"]
        project = seat["project"]
        if name in reserved or seat_homes.home_refusal(name, project, homes, projects):
            continue
        exact_seats.setdefault(name, []).append(seat)
        if seat["claimant"] != policy.name:
            continue
        host = (seat["host"] or "").lower()
        family = families[project]
        if host in reserved or any(
            member in reserved or seat_homes.home_refusal(member, project, {}, projects)
            for member in family
        ):
            exact_only.add((name, project))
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
        if base in roles:
            if roles[base] == policy.name:
                holds.add(address)
        elif base == policy.name or base in reserved or address in reserved:
            if base == policy.name or reserved.get(base, reserved.get(address)) == {policy.name}:
                holds.add(address)
        elif base in exact_seats:
            rows = exact_seats[base]
            active = [row for row in rows if row["active"]]
            candidates = active or rows
            if len(candidates) != 1:
                continue
            row = candidates[0]
            if (row["claimant"] == policy.name and not row["mail_blocked"]
                    and (not host or (host == (row["host"] or "").lower()
                                      and (base, row["project"]) not in exact_only))):
                holds.add(address)
        elif address in shared:
            holds.add(address)
    return holds


async def lock_names(conn, kind: str, names) -> None:
    """Acquire deterministic transaction locks for the specific records at issue."""
    for name in sorted(set(names)):
        await conn.execute("SELECT pg_advisory_xact_lock(hashtextextended($1, 0))",
                           f"inbox-authz:{kind}:{name}")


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


@asynccontextmanager
async def inbox_read_scope(policy: Decision, addresses: list[str], *, admin_expansion=False):
    """Bind each enforce-mode mailbox read to one authorization snapshot."""
    if not policy.checking or not addresses:
        yield addresses, [], None
        return
    from server.db import get_pool
    from server.services.identity import admin_listen_expansion
    from server.services.project_alias import expand_listen_set

    expanded = addresses + (admin_listen_expansion(addresses) if admin_expansion else [])
    expanded += await expand_listen_set(expanded)
    pool = await get_pool()
    async with pool.acquire() as conn, conn.transaction(isolation="repeatable_read"):
        held = await held_addresses(conn, policy, expanded)
        refused = [a for a in dict.fromkeys(addresses) if a not in held]
        if refused:
            policy.refuse("inbox_address_not_held", refused[0], site="inbox.read", partial=True)
        if policy.mode == "enforce":
            yield [a for a in dict.fromkeys(expanded) if a in held], refused, conn
            return
    yield addresses, [], None
