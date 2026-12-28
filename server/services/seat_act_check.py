"""SEAT-ACT-CHECK-1 — read-only detection of a different principal acting on a seat.

Until SESSION-WATCH-ISOLATION-1 ships, /session/watch/* and /memory/presence
can be called by a principal that is not the seat's recorded claimant. The
ROUTE records evidence when the request happens; this module's scanner only
compares logged columns. It is not a fix. Never infer a provider from a seat
name.
"""
from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass, field
from datetime import datetime, timezone

from server.config import settings
from server.db import get_pool
from server.request_logging import set_resolved_seat
from server.services.memory_service import (
    INBOX_NAMESPACE,
    SEAT_USER_ID,
    inbox_send,
)
from server.services.session_registry import SEAT_SCOPE

logger = logging.getLogger(__name__)

WATCH_AND_PRESENCE_PATHS = (
    "/session/watch/claim",
    "/session/watch/beat",
    "/session/watch/release",
    "/session/watch/status",
    "/memory/presence",
)

SYSTEM_SENDER = "system:seat-act-check"
# request_log rows are single-statement autocommit inserts, so a lower id
# cannot commit more than SCAN_LAG_SECONDS late. The scanner therefore only
# reads rows older than this lag, in id order.
SCAN_LAG_SECONDS = 120
PAGE_SIZE = 1000
MAX_PAGES_PER_TICK = 8
ACQUIRE_TIMEOUT_SECONDS = 5
STATEMENT_TIMEOUT_MS = 5000
NOTIFY_HIT_LIMIT = 20


@dataclass
class SeatActHit:
    id: int
    created_at: datetime
    path: str
    principal: str | None
    seat: str | None
    claimant: str | None
    status: int
    actor_principal_id: str | None = None
    seat_claimant_principal_id: str | None = None

    def as_dict(self) -> dict:
        created = self.created_at
        if isinstance(created, datetime):
            created = created.isoformat()
        return {
            "id": self.id,
            "created_at": created,
            "path": self.path,
            "principal": self.principal,
            "seat": self.seat,
            "claimant": self.claimant,
            "status": self.status,
            "actor_principal_id": self.actor_principal_id,
            "seat_claimant_principal_id": self.seat_claimant_principal_id,
        }


@dataclass
class SeatActCheckResult:
    hits: list[SeatActHit] = field(default_factory=list)
    scanned: int = 0
    no_seat: int = 0
    header_only: int = 0
    same_principal: int = 0
    missing_evidence: int = 0
    high_water: int = 0


_health: dict = {
    "last_run_at": None,
    "last_hits": 0,
    "total_hits": 0,
    "blind": {
        "header_only": 0,
        "no_seat": 0,
        "same_principal": 0,
        "missing_evidence": 0,
    },
}
_pending: SeatActCheckResult | None = None


def notify_configured(address: str | None = None) -> bool:
    raw = (settings.seat_act_check_notify if address is None else address) or ""
    return "@" in raw.strip()


def health_snapshot() -> dict:
    interval = settings.seat_act_check_interval_seconds
    return {
        "last_run_at": _health["last_run_at"],
        "last_hits": _health["last_hits"],
        "total_hits": _health["total_hits"],
        "interval_seconds": interval,
        "blind": dict(_health["blind"]),
        "notify_configured": notify_configured(),
        "enabled": interval > 0,
    }


def reset_health() -> None:
    """Test helper — process-global counters otherwise leak across cases."""
    global _pending
    _health["last_run_at"] = None
    _health["last_hits"] = 0
    _health["total_hits"] = 0
    _health["blind"] = {
        "header_only": 0, "no_seat": 0, "same_principal": 0, "missing_evidence": 0,
    }
    _pending = None


def pending_batch() -> SeatActCheckResult | None:
    return _pending


async def load_seat_act_evidence(seat: str | None) -> tuple[str, str | None] | None:
    """Load the seat row the route named. None if it does not exist."""
    name = (seat or "").strip()
    if not name:
        return None
    pool = await get_pool()
    async with pool.acquire() as conn:
        row = await conn.fetchrow(
            """
            SELECT key, metadata->>'claimant_principal_id' AS claimant_id
            FROM memories
            WHERE namespace = $1 AND scope = $2 AND user_id = $3
              AND key = $4
            LIMIT 1
            """,
            INBOX_NAMESPACE, SEAT_SCOPE, SEAT_USER_ID, f"seat/{name}",
        )
    if row is None:
        return None
    canonical = row["key"].removeprefix("seat/")
    claimant = row["claimant_id"] or None
    return canonical, claimant


async def stamp_seat_act_evidence(request, seat: str | None) -> None:
    """Record resolved-seat evidence only when a seat row was loaded."""
    found = await load_seat_act_evidence(seat)
    if found is None:
        return
    canonical, claimant_id = found
    set_resolved_seat(request, canonical, claimant_principal_id=claimant_id)


def _classify(row) -> str:
    source = row["seat_source"]
    actor = row["actor_principal_id"]
    claimant = row["seat_claimant_principal_id"]
    admin = row["actor_is_admin"]
    if source == "resolved" and actor is not None and claimant is not None and admin is False:
        if actor != claimant:
            return "hit"
        return "same_principal"
    if source == "resolved" and actor is not None and claimant is not None and admin is True:
        if actor == claimant:
            return "same_principal"
        return "admin"
    if source == "header":
        return "header_only"
    if not row["seat"]:
        return "no_seat"
    return "missing_evidence"


async def check_cross_principal_seat_acts(
    conn,
    since_id: int,
    *,
    page_size: int | None = None,
) -> SeatActCheckResult:
    """Compare logged actor vs logged claimant. No join to live seat rows.

    Assumption: request_log rows are single-statement autocommit inserts, so a
    lower id cannot commit more than SCAN_LAG_SECONDS late.
    """
    result = SeatActCheckResult(high_water=since_id)
    if page_size is None:
        page_size = PAGE_SIZE
    rows = await conn.fetch(
        """
        SELECT id, created_at, path, principal, seat, status,
               seat_source, seat_claimant_principal_id, actor_principal_id,
               actor_is_admin
        FROM request_log
        WHERE id > $1
          AND created_at < NOW() - make_interval(secs => $2)
          AND path = ANY($3::text[])
        ORDER BY id
        LIMIT $4
        """,
        since_id,
        SCAN_LAG_SECONDS,
        list(WATCH_AND_PRESENCE_PATHS),
        page_size,
    )
    result.scanned = len(rows)
    if rows:
        result.high_water = rows[-1]["id"]
    hits: list[SeatActHit] = []
    for row in rows:
        kind = _classify(row)
        if kind == "hit":
            hits.append(
                SeatActHit(
                    id=row["id"],
                    created_at=row["created_at"],
                    path=row["path"],
                    principal=row["principal"],
                    seat=row["seat"],
                    claimant=str(row["seat_claimant_principal_id"]),
                    status=row["status"],
                    actor_principal_id=(
                        str(row["actor_principal_id"])
                        if row["actor_principal_id"] is not None else None
                    ),
                    seat_claimant_principal_id=(
                        str(row["seat_claimant_principal_id"])
                        if row["seat_claimant_principal_id"] is not None else None
                    ),
                )
            )
        elif kind == "header_only":
            result.header_only += 1
        elif kind == "no_seat":
            result.no_seat += 1
        elif kind == "same_principal":
            result.same_principal += 1
        elif kind == "missing_evidence":
            result.missing_evidence += 1
    result.hits = hits
    return result


async def max_request_log_id(conn) -> int:
    value = await conn.fetchval("SELECT COALESCE(MAX(id), 0) FROM request_log")
    return int(value or 0)


def _record_health(result: SeatActCheckResult) -> None:
    _health["last_run_at"] = datetime.now(timezone.utc).isoformat(timespec="seconds")
    _health["last_hits"] = len(result.hits)
    _health["total_hits"] = int(_health["total_hits"]) + len(result.hits)
    _health["blind"] = {
        "header_only": result.header_only,
        "no_seat": result.no_seat,
        "same_principal": result.same_principal,
        "missing_evidence": result.missing_evidence,
    }


def _merge_pending(new: SeatActCheckResult) -> None:
    global _pending
    if _pending is None:
        _pending = SeatActCheckResult(
            hits=list(new.hits),
            scanned=new.scanned,
            no_seat=new.no_seat,
            header_only=new.header_only,
            same_principal=new.same_principal,
            missing_evidence=new.missing_evidence,
            high_water=new.high_water,
        )
        return
    seen = {hit.id for hit in _pending.hits}
    for hit in new.hits:
        if hit.id not in seen:
            _pending.hits.append(hit)
            seen.add(hit.id)
    _pending.scanned += new.scanned
    _pending.no_seat += new.no_seat
    _pending.header_only += new.header_only
    _pending.same_principal += new.same_principal
    _pending.missing_evidence += new.missing_evidence
    _pending.high_water = max(_pending.high_water, new.high_water)


def _hit_body(result: SeatActCheckResult) -> str:
    total = len(result.hits)
    lines = [
        f"hits={total} scanned={result.scanned}",
        "blind: "
        f"header_only={result.header_only} no_seat={result.no_seat} "
        f"same_principal={result.same_principal} "
        f"missing_evidence={result.missing_evidence}",
        f"showing={min(total, NOTIFY_HIT_LIMIT)} of {total}",
        "",
    ]
    for hit in result.hits[:NOTIFY_HIT_LIMIT]:
        created = hit.created_at
        if isinstance(created, datetime):
            created = created.isoformat()
        lines.append(
            f"id={hit.id} created_at={created} path={hit.path} "
            f"principal={hit.principal} seat={hit.seat} "
            f"claimant={hit.claimant} status={hit.status}"
        )
    return "\n".join(lines)


async def notify_hits(result: SeatActCheckResult) -> str | None:
    """One inbox message per batch, via the existing inbox_send path."""
    if not notify_configured() or not result.hits:
        return None
    to = settings.seat_act_check_notify.strip()
    n = len(result.hits)
    return await inbox_send(
        to=to,
        body=_hit_body(result),
        subject=f"SEAT-ACT-CHECK hit: {n} rows",
        from_=SYSTEM_SENDER,
        from_principal=SYSTEM_SENDER,
        intent="action",
    )


async def _with_scan_connection(handler):
    pool = await get_pool()
    async with pool.acquire(timeout=ACQUIRE_TIMEOUT_SECONDS) as conn:
        async with conn.transaction(readonly=True):
            await conn.execute(f"SET LOCAL statement_timeout = {int(STATEMENT_TIMEOUT_MS)}")
            return await handler(conn)


async def _scan_pages(since_id: int) -> SeatActCheckResult:
    combined = SeatActCheckResult(high_water=since_id)

    async def page(conn):
        return await check_cross_principal_seat_acts(conn, combined.high_water)

    for _ in range(MAX_PAGES_PER_TICK):
        chunk = await _with_scan_connection(page)
        combined.scanned += chunk.scanned
        combined.no_seat += chunk.no_seat
        combined.header_only += chunk.header_only
        combined.same_principal += chunk.same_principal
        combined.missing_evidence += chunk.missing_evidence
        combined.hits.extend(chunk.hits)
        if chunk.high_water > combined.high_water:
            combined.high_water = chunk.high_water
        if chunk.scanned < PAGE_SIZE:
            break
    return combined


async def _retry_pending() -> None:
    global _pending
    if _pending is None or not _pending.hits:
        return
    await notify_hits(_pending)
    _pending = None


async def apply_seat_act_check(since_id: int) -> SeatActCheckResult:
    global _pending
    try:
        await _retry_pending()
    except Exception:
        logger.exception("Seat-act check notify retry failed")
    result = await _scan_pages(since_id)
    _record_health(result)
    if notify_configured() and result.hits:
        _merge_pending(result)
        try:
            await notify_hits(_pending)
            _pending = None
        except Exception:
            logger.exception("Seat-act check notify failed; will retry")
    return result


def _warn_if_unconfigured() -> None:
    if settings.seat_act_check_interval_seconds > 0 and not notify_configured():
        logger.warning(
            "Seat-act check is enabled with no valid notify address "
            "(set ENGRAM_SEAT_ACT_CHECK_NOTIFY to a mailbox with @)"
        )


async def seat_act_check_loop() -> None:
    """High-water is in-memory. Interval 0 disables. Failures are logged."""
    if settings.seat_act_check_interval_seconds <= 0:
        logger.info("Seat-act check disabled (interval_seconds=0)")
        return
    _warn_if_unconfigured()
    high_water = None
    try:
        while True:
            interval = settings.seat_act_check_interval_seconds
            if interval <= 0:
                logger.info("Seat-act check disabled (interval_seconds=0)")
                return
            try:
                if high_water is None:
                    async def read_max(conn):
                        return await max_request_log_id(conn)
                    high_water = await _with_scan_connection(read_max)
                    logger.info(
                        "Seat-act check started (interval=%ss, from id=%s)",
                        interval, high_water,
                    )
                else:
                    result = await apply_seat_act_check(high_water)
                    high_water = result.high_water
            except asyncio.CancelledError:
                logger.info("Seat-act check cancelled")
                return
            except Exception:
                logger.exception("Error during seat-act check")
            try:
                await asyncio.sleep(interval)
            except asyncio.CancelledError:
                logger.info("Seat-act check cancelled")
                return
    except asyncio.CancelledError:
        logger.info("Seat-act check cancelled")
        return
