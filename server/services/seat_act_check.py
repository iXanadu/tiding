"""SEAT-ACT-CHECK-1 — read-only detection of a different principal acting on a seat.

Until SESSION-WATCH-ISOLATION-1 ships, /session/watch/* and /memory/presence
can be called by a principal that is not the seat's recorded claimant. This
module is the ONE place that decision is made: the scheduled loop and its
tests both call ``check_cross_principal_seat_acts``. It is not a fix.

Blind spots (counted, never treated as hits):
- no seat on the request_log row (older clients, or a route that did not
  resolve one);
- the seat row is gone by the time we look;
- principal == claimant, which is BLIND because seats of one provider share
  a principal. This check never infers a provider from a seat name.
"""
from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass, field
from datetime import datetime, timezone

from server.config import settings
from server.db import get_pool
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


@dataclass
class SeatActHit:
    id: int
    created_at: datetime
    path: str
    principal: str | None
    seat: str | None
    claimant: str | None
    status: int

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
        }


@dataclass
class SeatActCheckResult:
    hits: list[SeatActHit] = field(default_factory=list)
    scanned: int = 0
    no_seat: int = 0
    seat_gone: int = 0
    same_principal: int = 0
    high_water: int = 0


_health: dict = {
    "last_run_at": None,
    "last_hits": 0,
    "total_hits": 0,
    "blind": {"no_seat": 0, "seat_gone": 0, "same_principal": 0},
}


def health_snapshot() -> dict:
    interval = settings.seat_act_check_interval_seconds
    enabled = interval > 0
    snap = {
        "last_run_at": _health["last_run_at"],
        "last_hits": _health["last_hits"],
        "total_hits": _health["total_hits"],
        "interval_seconds": interval,
        "blind": dict(_health["blind"]),
    }
    if not enabled:
        snap["enabled"] = False
    else:
        snap["enabled"] = True
    return snap


def reset_health() -> None:
    """Test helper — process-global counters otherwise leak across cases."""
    _health["last_run_at"] = None
    _health["last_hits"] = 0
    _health["total_hits"] = 0
    _health["blind"] = {"no_seat": 0, "seat_gone": 0, "same_principal": 0}


async def check_cross_principal_seat_acts(conn, since_id: int) -> SeatActCheckResult:
    """Compare each logged watch/presence principal to the seat's claimant.

    Read-only. A HIT is a row whose principal is not the claimant and is not
    an is_admin principal. Same-principal rows are counted as BLIND.
    """
    result = SeatActCheckResult(high_water=since_id)
    async with conn.transaction(readonly=True):
        rows = await conn.fetch(
            """
            SELECT r.id, r.created_at, r.path, r.principal, r.seat, r.status,
                   s.id IS NOT NULL AS seat_exists,
                   s.metadata->>'claimant_principal' AS claimant,
                   COALESCE(p.is_admin, false) AS is_admin
            FROM request_log r
            LEFT JOIN memories s
              ON s.namespace = $2
             AND s.scope = $3
             AND s.user_id = $4
             AND r.seat IS NOT NULL
             AND s.key = 'seat/' || r.seat
            LEFT JOIN principals p ON p.name = r.principal
            WHERE r.id > $1
              AND r.path = ANY($5::text[])
            ORDER BY r.id
            """,
            since_id,
            INBOX_NAMESPACE,
            SEAT_SCOPE,
            SEAT_USER_ID,
            list(WATCH_AND_PRESENCE_PATHS),
        )
    result.scanned = len(rows)
    if rows:
        result.high_water = rows[-1]["id"]
    hits: list[SeatActHit] = []
    for row in rows:
        if not row["seat"]:
            result.no_seat += 1
            continue
        if not row["seat_exists"]:
            result.seat_gone += 1
            continue
        if row["principal"] == row["claimant"]:
            result.same_principal += 1
            continue
        if row["is_admin"]:
            continue
        hits.append(
            SeatActHit(
                id=row["id"],
                created_at=row["created_at"],
                path=row["path"],
                principal=row["principal"],
                seat=row["seat"],
                claimant=row["claimant"],
                status=row["status"],
            )
        )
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
        "no_seat": result.no_seat,
        "seat_gone": result.seat_gone,
        "same_principal": result.same_principal,
    }


def _hit_body(result: SeatActCheckResult) -> str:
    lines = [
        f"hits={len(result.hits)} scanned={result.scanned}",
        "blind: "
        f"no_seat={result.no_seat} seat_gone={result.seat_gone} "
        f"same_principal={result.same_principal}",
        "",
    ]
    for hit in result.hits:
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
    to = (settings.seat_act_check_notify or "").strip()
    if not to or not result.hits:
        return None
    n = len(result.hits)
    return await inbox_send(
        to=to,
        body=_hit_body(result),
        subject=f"SEAT-ACT-CHECK hit: {n} rows",
        from_=SYSTEM_SENDER,
        from_principal=SYSTEM_SENDER,
        intent="action",
    )


async def apply_seat_act_check(since_id: int) -> SeatActCheckResult:
    pool = await get_pool()
    async with pool.acquire() as conn:
        result = await check_cross_principal_seat_acts(conn, since_id)
    _record_health(result)
    if result.hits:
        await notify_hits(result)
    return result


async def seat_act_check_loop() -> None:
    """High-water is in-memory. Interval 0 disables. Failures are logged."""
    if settings.seat_act_check_interval_seconds <= 0:
        logger.info("Seat-act check disabled (interval_seconds=0)")
        return
    try:
        pool = await get_pool()
        async with pool.acquire() as conn:
            high_water = await max_request_log_id(conn)
        logger.info(
            "Seat-act check started (interval=%ss, from id=%s)",
            settings.seat_act_check_interval_seconds, high_water,
        )
        while True:
            interval = settings.seat_act_check_interval_seconds
            if interval <= 0:
                logger.info("Seat-act check disabled (interval_seconds=0)")
                return
            await asyncio.sleep(interval)
            try:
                result = await apply_seat_act_check(high_water)
                high_water = result.high_water
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.exception("Error during seat-act check")
    except asyncio.CancelledError:
        logger.info("Seat-act check cancelled")
