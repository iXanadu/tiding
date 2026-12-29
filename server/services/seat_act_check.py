"""SEAT-ACT-CHECK-1 — read-only detection of a different principal acting on a seat.

Until SESSION-WATCH-ISOLATION-1 ships, /session/watch/* and /memory/presence
can be called by a principal that is not the seat's recorded claimant. The
OPERATION reports evidence from the seat row it already loaded; this module's
scanner only compares logged columns. It is not a fix. Never infer a provider
from a seat name.
"""
from __future__ import annotations

import asyncio
import hashlib
import logging
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone

from server.config import settings
from server.db import get_pool, request_log_evidence_columns_ready
from server.services.memory_service import inbox_send

logger = logging.getLogger(__name__)

WATCH_AND_PRESENCE_PATHS = (
    "/session/watch/claim",
    "/session/watch/beat",
    "/session/watch/release",
    "/session/watch/status",
    "/memory/presence",
)

SYSTEM_SENDER = "system:seat-act-check"
# request_log inserts are one autocommit exchange on a dedicated writer
# whose statement_timeout and idle_in_transaction_session_timeout are 5s.
# Two scan arms: a forward frontier that only moves forward, and a replay
# arm over a window that stays fixed until both arms drain.
SCAN_LAG_SECONDS = 120
SCAN_OVERLAP_SECONDS = 600
PAGE_SIZE = 1000
MAX_PAGES_PER_TICK = 8
ACQUIRE_TIMEOUT_SECONDS = 5
STATEMENT_TIMEOUT_MS = 5000
NOTIFY_HIT_LIMIT = 20
NOTIFY_DEADLINE_SECONDS = 10
NOTIFY_ATTEMPTS_PER_TICK = 2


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
    hit_count: int = 0
    scanned: int = 0
    no_seat: int = 0
    header_only: int = 0
    same_principal: int = 0
    missing_evidence: int = 0
    inbox_key: str | None = None
    window_end: datetime | None = None
    last_id: int = 0
    last_created_at: datetime | None = None
    observed: list[tuple[int, datetime]] = field(default_factory=list)
    drained: bool = False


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
_next_batch: SeatActCheckResult | None = None
_cursor: tuple[datetime, int] | None = None
_seed_at: datetime | None = None
_window_end: datetime | None = None
_replay_start: datetime | None = None
_replay_cursor: tuple[datetime, int] | None = None
_forward_drained: bool = False
_replay_drained: bool = False
_seen_ids: dict[int, datetime] = {}
_batch_seq = 0
_clock_override: datetime | None = None


def _clock() -> datetime:
    return _clock_override or datetime.now(timezone.utc)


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
        "evidence_columns": request_log_evidence_columns_ready(),
        "enabled": interval > 0,
        # Farewell records no seat-act evidence in any inbox_authz_mode.
        # Enforce already refuses a non-claimant; watch claim/beat/release
        # and ordinary presence still report evidence.
        "farewell_blind": True,
    }


def reset_health() -> None:
    """Test helper — process-global counters otherwise leak across cases."""
    global _pending, _next_batch, _cursor, _seed_at, _batch_seq, _clock_override
    global _window_end, _replay_start, _replay_cursor
    global _forward_drained, _replay_drained
    _health["last_run_at"] = None
    _health["last_hits"] = 0
    _health["total_hits"] = 0
    _health["blind"] = {
        "header_only": 0, "no_seat": 0, "same_principal": 0, "missing_evidence": 0,
    }
    _pending = None
    _next_batch = None
    _cursor = None
    _seed_at = None
    _window_end = None
    _replay_start = None
    _replay_cursor = None
    _forward_drained = False
    _replay_drained = False
    _clock_override = None
    _seen_ids.clear()
    _batch_seq = 0


def seed_frontier(when: datetime | None = None) -> None:
    """Process-start cursor: rows created before this instant are not scanned."""
    global _cursor, _seed_at, _window_end, _replay_start, _replay_cursor
    global _forward_drained, _replay_drained
    _seed_at = when or _clock()
    _cursor = (_seed_at, 0)
    _window_end = None
    _replay_start = None
    _replay_cursor = None
    _forward_drained = False
    _replay_drained = False


def pending_batch() -> SeatActCheckResult | None:
    return _pending


def next_batch() -> SeatActCheckResult | None:
    return _next_batch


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


def _hit_from_row(row) -> SeatActHit:
    return SeatActHit(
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


def _ingest_rows(result: SeatActCheckResult, rows, seen: set[int], page_size: int) -> None:
    result.scanned += len(rows)
    if rows:
        result.last_id = rows[-1]["id"]
        result.last_created_at = rows[-1]["created_at"]
        result.observed.extend((row["id"], row["created_at"]) for row in rows)
    result.drained = len(rows) < page_size
    for row in rows:
        if row["id"] in seen:
            continue
        seen.add(row["id"])
        kind = _classify(row)
        if kind == "hit":
            result.hits.append(_hit_from_row(row))
        elif kind == "header_only":
            result.header_only += 1
        elif kind == "no_seat":
            result.no_seat += 1
        elif kind == "same_principal":
            result.same_principal += 1
        elif kind == "missing_evidence":
            result.missing_evidence += 1
    result.hit_count = len(result.hits)


async def _fetch_arm_page(
    conn,
    *,
    window_end: datetime,
    lower_bound: datetime | None,
    cursor_at: datetime,
    cursor_id: int,
    seen_ids: set[int],
    page_size: int,
):
    """One page. lower_bound None = forward (exclusive frontier). Else replay
    with created_at >= lower_bound (inclusive equality)."""
    skip = list(seen_ids)
    return await conn.fetch(
        """
        SELECT id, created_at, path, principal, seat, status,
               seat_source, seat_claimant_principal_id, actor_principal_id,
               actor_is_admin
        FROM request_log
        WHERE created_at < $2
          AND path = ANY($5::text[])
          AND NOT (id = ANY($4::bigint[]))
          AND (
            created_at > $3
            OR (created_at = $3 AND id > $6)
          )
          AND ($1::timestamptz IS NULL OR created_at >= $1)
        ORDER BY created_at, id
        LIMIT $7
        """,
        lower_bound,
        window_end,
        cursor_at,
        skip,
        list(WATCH_AND_PRESENCE_PATHS),
        cursor_id,
        page_size,
    )


async def check_cross_principal_seat_acts(
    conn,
    *,
    window_end: datetime,
    overlap_start: datetime,
    cursor_at: datetime,
    cursor_id: int,
    seen_ids: set[int] | None = None,
    page_size: int | None = None,
    replay_cursor_at: datetime | None = None,
    replay_cursor_id: int = 0,
    arm: str = "both",
) -> SeatActCheckResult:
    """Compare logged actor vs logged claimant. No join to live seat rows.

    Two independent arms, both deduped on id against the seen set:
    forward from (cursor_at, cursor_id), replay with created_at >= overlap
    from its own page cursor. SCAN_OVERLAP_SECONDS sizes the replay window.
    """
    result = SeatActCheckResult(window_end=window_end, drained=True)
    if page_size is None:
        page_size = PAGE_SIZE
    seen = set(seen_ids or ())
    _ = SCAN_OVERLAP_SECONDS  # window sizing lives with the caller
    if arm in ("forward", "both"):
        rows = await _fetch_arm_page(
            conn, window_end=window_end, lower_bound=None,
            cursor_at=cursor_at, cursor_id=cursor_id,
            seen_ids=seen, page_size=page_size,
        )
        _ingest_rows(result, rows, seen, page_size)
    if arm in ("replay", "both"):
        r_at = replay_cursor_at if replay_cursor_at is not None else overlap_start
        rows = await _fetch_arm_page(
            conn, window_end=window_end, lower_bound=overlap_start,
            cursor_at=r_at, cursor_id=replay_cursor_id,
            seen_ids=seen, page_size=page_size,
        )
        replay = SeatActCheckResult(window_end=window_end)
        _ingest_rows(replay, rows, seen, page_size)
        result.scanned += replay.scanned
        result.no_seat += replay.no_seat
        result.header_only += replay.header_only
        result.same_principal += replay.same_principal
        result.missing_evidence += replay.missing_evidence
        result.hits.extend(replay.hits)
        result.observed.extend(replay.observed)
        result.hit_count = len(result.hits)
        result.drained = result.drained and replay.drained
        if replay.last_created_at is not None and arm == "replay":
            result.last_id = replay.last_id
            result.last_created_at = replay.last_created_at
    return result


def _record_health(result: SeatActCheckResult) -> None:
    _health["last_run_at"] = datetime.now(timezone.utc).isoformat(timespec="seconds")
    _health["last_hits"] = result.hit_count
    _health["total_hits"] = int(_health["total_hits"]) + result.hit_count
    _health["blind"] = {
        "header_only": result.header_only,
        "no_seat": result.no_seat,
        "same_principal": result.same_principal,
        "missing_evidence": result.missing_evidence,
    }


def _freeze(result: SeatActCheckResult) -> SeatActCheckResult:
    global _batch_seq
    samples = list(result.hits[:NOTIFY_HIT_LIMIT])
    _batch_seq += 1
    first = samples[0].id if samples else 0
    digest = hashlib.sha256(f"{first}:{_batch_seq}".encode()).hexdigest()[:16]
    return SeatActCheckResult(
        hits=samples,
        hit_count=result.hit_count,
        scanned=result.scanned,
        no_seat=result.no_seat,
        header_only=result.header_only,
        same_principal=result.same_principal,
        missing_evidence=result.missing_evidence,
        inbox_key=f"inbox/seat-act-{digest}",
        window_end=result.window_end,
    )


def _accumulate_next(new: SeatActCheckResult) -> None:
    global _next_batch
    if new.hit_count <= 0 and not new.hits:
        return
    if _next_batch is None:
        _next_batch = SeatActCheckResult(
            hits=list(new.hits[:NOTIFY_HIT_LIMIT]),
            hit_count=new.hit_count,
            scanned=new.scanned,
            no_seat=new.no_seat,
            header_only=new.header_only,
            same_principal=new.same_principal,
            missing_evidence=new.missing_evidence,
        )
        return
    room = NOTIFY_HIT_LIMIT - len(_next_batch.hits)
    if room > 0:
        _next_batch.hits.extend(new.hits[:room])
    _next_batch.hit_count += new.hit_count
    _next_batch.scanned += new.scanned
    _next_batch.no_seat += new.no_seat
    _next_batch.header_only += new.header_only
    _next_batch.same_principal += new.same_principal
    _next_batch.missing_evidence += new.missing_evidence


def _hit_body(result: SeatActCheckResult) -> str:
    total = result.hit_count or len(result.hits)
    lines = [
        f"hits={total} scanned={result.scanned}",
        "blind: "
        f"header_only={result.header_only} no_seat={result.no_seat} "
        f"same_principal={result.same_principal} "
        f"missing_evidence={result.missing_evidence}",
        f"showing={min(len(result.hits), NOTIFY_HIT_LIMIT)} of {total}",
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
    """One inbox message per frozen batch; insert is idempotent on inbox_key."""
    if not notify_configured() or not result.hits:
        return None
    to = settings.seat_act_check_notify.strip()
    n = result.hit_count or len(result.hits)
    return await inbox_send(
        to=to,
        body=_hit_body(result),
        subject=f"SEAT-ACT-CHECK hit: {n} rows",
        from_=SYSTEM_SENDER,
        from_principal=SYSTEM_SENDER,
        intent="action",
        message_id=result.inbox_key,
    )


async def _try_notify(batch: SeatActCheckResult) -> bool:
    for _ in range(NOTIFY_ATTEMPTS_PER_TICK):
        try:
            await asyncio.wait_for(
                notify_hits(batch), timeout=NOTIFY_DEADLINE_SECONDS,
            )
            return True
        except Exception:
            logger.exception("Seat-act check notify failed")
    return False


async def _with_scan_connection(handler):
    pool = await get_pool()
    async with pool.acquire(timeout=ACQUIRE_TIMEOUT_SECONDS) as conn:
        async with conn.transaction(readonly=True):
            await conn.execute(f"SET LOCAL statement_timeout = {int(STATEMENT_TIMEOUT_MS)}")
            return await handler(conn)


def _merge_chunk(combined: SeatActCheckResult, chunk: SeatActCheckResult) -> None:
    combined.scanned += chunk.scanned
    combined.no_seat += chunk.no_seat
    combined.header_only += chunk.header_only
    combined.same_principal += chunk.same_principal
    combined.missing_evidence += chunk.missing_evidence
    combined.hits.extend(chunk.hits)
    combined.observed.extend(chunk.observed)
    combined.hit_count = len(combined.hits)


async def _scan_arm_pages(
    *,
    window_end: datetime,
    overlap_start: datetime,
    cursor_at: datetime,
    cursor_id: int,
    arm: str,
    max_pages: int,
    seen: set[int],
) -> tuple[SeatActCheckResult, int]:
    combined = SeatActCheckResult(window_end=window_end, drained=True)
    if max_pages <= 0:
        combined.drained = False
        return combined, 0
    page_at, page_id = cursor_at, cursor_id
    pages_used = 0
    replay_at = cursor_at if arm == "replay" else overlap_start
    replay_id = cursor_id if arm == "replay" else 0

    for _ in range(max_pages):
        async def page(conn, _at=page_at, _id=page_id, _r_at=replay_at, _r_id=replay_id):
            return await check_cross_principal_seat_acts(
                conn,
                window_end=window_end,
                overlap_start=overlap_start,
                cursor_at=_at,
                cursor_id=_id,
                seen_ids=seen,
                replay_cursor_at=_r_at,
                replay_cursor_id=_r_id,
                arm=arm,
            )

        chunk = await _with_scan_connection(page)
        pages_used += 1
        _merge_chunk(combined, chunk)
        for row_id, created_at in chunk.observed:
            seen.add(row_id)
        if chunk.scanned == 0 or chunk.scanned < PAGE_SIZE:
            combined.drained = True
            if chunk.last_created_at is not None:
                combined.last_id = chunk.last_id
                combined.last_created_at = chunk.last_created_at
            break
        combined.drained = False
        combined.last_id = chunk.last_id
        combined.last_created_at = chunk.last_created_at
        if arm == "forward":
            page_at = chunk.last_created_at
            page_id = chunk.last_id
        else:
            replay_at = chunk.last_created_at
            replay_id = chunk.last_id
    return combined, pages_used


def _publish_tick(
    *,
    seen: dict[int, datetime],
    cursor: tuple[datetime, int] | None,
    replay_cursor: tuple[datetime, int] | None,
    window_end: datetime | None,
    replay_start: datetime | None,
    forward_drained: bool,
    replay_drained: bool,
    result: SeatActCheckResult,
    pending: SeatActCheckResult | None,
    nxt: SeatActCheckResult | None,
) -> None:
    """One assignment of scan + notify state after a successful tick."""
    global _pending, _next_batch, _cursor
    global _window_end, _replay_start, _replay_cursor
    global _forward_drained, _replay_drained
    _seen_ids.clear()
    _seen_ids.update(seen)
    _cursor = cursor
    _replay_cursor = replay_cursor
    _window_end = window_end
    _replay_start = replay_start
    _forward_drained = forward_drained
    _replay_drained = replay_drained
    _record_health(result)
    _pending = pending
    _next_batch = nxt


async def apply_seat_act_check() -> SeatActCheckResult:
    global _pending, _next_batch
    if not request_log_evidence_columns_ready():
        return SeatActCheckResult()
    if _pending is not None:
        if await _try_notify(_pending):
            _pending = None
            if _next_batch is not None and _next_batch.hit_count:
                _pending = _freeze(_next_batch)
                _next_batch = None
    now = _clock()
    if _cursor is None:
        seed_frontier(now)
    window_end = _window_end
    cursor = _cursor
    replay_cursor = _replay_cursor
    replay_start = _replay_start
    forward_drained = _forward_drained
    replay_drained = _replay_drained
    seen = dict(_seen_ids)
    pending = _pending
    nxt = _next_batch
    if window_end is None:
        window_end = now - timedelta(seconds=SCAN_LAG_SECONDS)
        cursor_at, _cid = cursor
        overlap_start = cursor_at - timedelta(seconds=SCAN_OVERLAP_SECONDS)
        if _seed_at is not None and overlap_start < _seed_at:
            overlap_start = _seed_at
        replay_start = overlap_start
        replay_cursor = (replay_start, 0)
        forward_drained = False
        replay_drained = False
    cursor_at, cursor_id = cursor
    overlap_start = replay_start
    replay_at, replay_id = replay_cursor
    stale = [i for i, ts in seen.items() if ts < overlap_start]
    for i in stale:
        del seen[i]
    seen_set = set(seen)
    remaining = MAX_PAGES_PER_TICK
    if forward_drained:
        forward = SeatActCheckResult(window_end=window_end, drained=True)
        used = 0
    else:
        forward, used = await _scan_arm_pages(
            window_end=window_end, overlap_start=overlap_start,
            cursor_at=cursor_at, cursor_id=cursor_id, arm="forward",
            max_pages=remaining, seen=seen_set,
        )
        remaining -= used
        forward_drained = forward.drained
    if replay_drained:
        replay = SeatActCheckResult(window_end=window_end, drained=True)
    else:
        replay, _used_r = await _scan_arm_pages(
            window_end=window_end, overlap_start=overlap_start,
            cursor_at=replay_at, cursor_id=replay_id, arm="replay",
            max_pages=remaining, seen=seen_set,
        )
        replay_drained = replay.drained
    result = SeatActCheckResult(window_end=window_end)
    _merge_chunk(result, forward)
    _merge_chunk(result, replay)
    result.drained = forward_drained and replay_drained
    for row_id, created_at in result.observed:
        seen[row_id] = created_at
    if forward.last_created_at is not None:
        last_at, last_id = forward.last_created_at, forward.last_id
        if last_at > cursor_at or (last_at == cursor_at and last_id > cursor_id):
            cursor = (last_at, last_id)
    if replay.last_created_at is not None:
        replay_cursor = (replay.last_created_at, replay.last_id)
    if result.drained:
        window_end = None
        replay_start = None
        replay_cursor = None
        forward_drained = False
        replay_drained = False
    if notify_configured() and result.hits:
        frozen = _freeze(result)
        if pending is None:
            pending = frozen
        elif nxt is None:
            nxt = SeatActCheckResult(
                hits=list(frozen.hits[:NOTIFY_HIT_LIMIT]),
                hit_count=frozen.hit_count,
                scanned=frozen.scanned,
                no_seat=frozen.no_seat,
                header_only=frozen.header_only,
                same_principal=frozen.same_principal,
                missing_evidence=frozen.missing_evidence,
            )
        else:
            room = NOTIFY_HIT_LIMIT - len(nxt.hits)
            if room > 0:
                nxt.hits.extend(frozen.hits[:room])
            nxt.hit_count += frozen.hit_count
            nxt.scanned += frozen.scanned
            nxt.no_seat += frozen.no_seat
            nxt.header_only += frozen.header_only
            nxt.same_principal += frozen.same_principal
            nxt.missing_evidence += frozen.missing_evidence
    _publish_tick(
        seen=seen, cursor=cursor, replay_cursor=replay_cursor,
        window_end=window_end, replay_start=replay_start,
        forward_drained=forward_drained, replay_drained=replay_drained,
        result=result, pending=pending, nxt=nxt,
    )
    if pending is not None and notify_configured():
        if await _try_notify(pending):
            _pending = None
            if _next_batch is not None and _next_batch.hit_count:
                _pending = _freeze(_next_batch)
                _next_batch = None
    return result


def _warn_if_unconfigured() -> None:
    if settings.seat_act_check_interval_seconds > 0 and not notify_configured():
        logger.warning(
            "Seat-act check is enabled with no valid notify address "
            "(set ENGRAM_SEAT_ACT_CHECK_NOTIFY to a mailbox with @)"
        )


async def seat_act_check_loop() -> None:
    """Frontier is in-memory. Interval 0 disables. Failures are logged."""
    if settings.seat_act_check_interval_seconds <= 0:
        logger.info("Seat-act check disabled (interval_seconds=0)")
        return
    _warn_if_unconfigured()
    seed_frontier()
    try:
        while True:
            interval = settings.seat_act_check_interval_seconds
            if interval <= 0:
                logger.info("Seat-act check disabled (interval_seconds=0)")
                return
            try:
                await apply_seat_act_check()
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

