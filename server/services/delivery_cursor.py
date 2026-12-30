"""WATCH-CUT-DELIVERY-1: snapshot-difference cursors on immutable insert XID.

A completed position S=(H,P) is pg_current_snapshot()'s xmax and the set of
in-progress top-level xids below xmax. Covered = x < H except P. Candidate
inserts visible in T and outside S are the late-commit holes (S.P - T.P,
x < T.H) and the range [S.H, T.H) excluding T.P. T is frozen through a
page, including T.P exclusion. Tokens are opaque v1.base64url JSON with
decimal XIDs. SQL talks xid8 as text at the asyncpg boundary; the indexed
column stays bare.
"""
from __future__ import annotations

import base64
import hashlib
import json
from dataclasses import dataclass

from fastapi import HTTPException


DELIVERY_VERSION = 1
TOKEN_PREFIX = "v1."
_BEGINNING = 0

# Optional test hook: await hook(conn, snapshot) after capture, before listing.
after_delivery_snapshot = None


class DeliveryCursorError(ValueError):
    """Opaque token failed version/bounds/context checks."""


@dataclass(frozen=True)
class DeliverySnapshot:
    h: int
    p: tuple[int, ...]

    def holes_from(self, start: "DeliverySnapshot") -> tuple[int, ...]:
        return tuple(sorted(x for x in start.p if x not in self.p and x < self.h))


@dataclass(frozen=True)
class DeliveryPosition:
    """Completed T, or mid-page (S, T, last consumed pair)."""
    t: DeliverySnapshot
    s: DeliverySnapshot | None = None
    last_xid: int | None = None
    last_id: int | None = None
    stream: str | None = None
    context: str | None = None

    @property
    def completed(self) -> bool:
        return self.s is None

    def interval_start(self) -> DeliverySnapshot:
        return self.t if self.s is None else self.s


def beginning_snapshot() -> DeliverySnapshot:
    return DeliverySnapshot(h=_BEGINNING, p=())


def beginning_position(*, stream: str, context: str) -> DeliveryPosition:
    return DeliveryPosition(
        t=beginning_snapshot(), stream=stream, context=context,
    )


def completed_position(snap: DeliverySnapshot, *, stream: str, context: str) -> DeliveryPosition:
    return DeliveryPosition(t=snap, stream=stream, context=context)


def listen_context(listen_set: list[str]) -> str:
    addrs = list(dict.fromkeys(a.strip().lower() for a in listen_set if a and a.strip()))
    payload = json.dumps(addrs, separators=(",", ":")).encode()
    return hashlib.sha256(payload).hexdigest()[:16]


def _xid_text(n: int) -> str:
    if not isinstance(n, int) or n < 0:
        raise DeliveryCursorError("xid out of bounds")
    return str(n)


def _parse_xid(value) -> int:
    if isinstance(value, bool) or not isinstance(value, (str, int)):
        raise DeliveryCursorError("xid must be a decimal string")
    text = value if isinstance(value, str) else str(value)
    if not (text.isascii() and text.isdigit()):
        raise DeliveryCursorError("xid must be a decimal string")
    n = int(text)
    if n >= 2**64:
        raise DeliveryCursorError("xid out of bounds")
    return n


def _parse_snapshot(h, p) -> DeliverySnapshot:
    hi = _parse_xid(h)
    if not isinstance(p, list):
        raise DeliveryCursorError("in-progress set must be a list")
    xids = tuple(sorted({_parse_xid(x) for x in p}))
    if any(x >= hi for x in xids):
        raise DeliveryCursorError("in-progress xid is not below xmax")
    return DeliverySnapshot(h=hi, p=xids)


def encode_delivery_token(position: DeliveryPosition) -> str:
    payload = {
        "v": DELIVERY_VERSION,
        "h": _xid_text(position.t.h),
        "p": [_xid_text(x) for x in position.t.p],
    }
    if position.stream:
        payload["st"] = position.stream
    if position.context:
        payload["ctx"] = position.context
    if position.s is not None:
        payload["sh"] = _xid_text(position.s.h)
        payload["sp"] = [_xid_text(x) for x in position.s.p]
        if position.last_xid is None or position.last_id is None:
            raise DeliveryCursorError("mid-page token requires last pair")
        payload["lx"] = _xid_text(position.last_xid)
        payload["lid"] = int(position.last_id)
    raw = json.dumps(payload, separators=(",", ":"), sort_keys=True).encode()
    return TOKEN_PREFIX + base64.urlsafe_b64encode(raw).decode().rstrip("=")


def encode_delivery_arm(snap: DeliverySnapshot, *, context: str) -> str:
    payload = {
        "v": DELIVERY_VERSION,
        "kind": "arm",
        "h": _xid_text(snap.h),
        "p": [_xid_text(x) for x in snap.p],
        "ctx": context,
    }
    raw = json.dumps(payload, separators=(",", ":"), sort_keys=True).encode()
    return TOKEN_PREFIX + base64.urlsafe_b64encode(raw).decode().rstrip("=")


def _load_token(token: str) -> dict:
    if not isinstance(token, str) or not token.startswith(TOKEN_PREFIX):
        raise DeliveryCursorError("delivery token must be v1.base64url JSON")
    body = token[len(TOKEN_PREFIX):]
    pad = "=" * ((4 - len(body) % 4) % 4)
    try:
        data = json.loads(base64.urlsafe_b64decode(body + pad))
    except (ValueError, json.JSONDecodeError) as exc:
        raise DeliveryCursorError("delivery token is not v1 JSON") from exc
    if not isinstance(data, dict):
        raise DeliveryCursorError("delivery token is not v1 JSON")
    if data.get("v") != DELIVERY_VERSION:
        raise DeliveryCursorError("delivery token version mismatch")
    return data


def decode_delivery_arm(token: str, *, context: str) -> DeliverySnapshot:
    data = _load_token(token)
    if data.get("kind") != "arm":
        raise DeliveryCursorError("delivery_arm is not an arm token")
    if data.get("ctx") != context:
        raise DeliveryCursorError("delivery token context mismatch")
    return _parse_snapshot(data.get("h"), data.get("p") or [])


def decode_delivery_token(
    token: str, *, stream: str, context: str,
) -> DeliveryPosition:
    data = _load_token(token)
    if data.get("kind") == "arm":
        if data.get("ctx") != context:
            raise DeliveryCursorError("delivery token context mismatch")
        snap = _parse_snapshot(data.get("h"), data.get("p") or [])
        return completed_position(snap, stream=stream, context=context)
    if data.get("st") != stream:
        raise DeliveryCursorError("delivery token stream mismatch")
    if data.get("ctx") != context:
        raise DeliveryCursorError("delivery token context mismatch")
    t = _parse_snapshot(data.get("h"), data.get("p") or [])
    if "sh" in data:
        s = _parse_snapshot(data.get("sh"), data.get("sp") or [])
        if s.h > t.h:
            raise DeliveryCursorError("interval start is past T")
        last_xid = _parse_xid(data.get("lx"))
        last_id = data.get("lid")
        if not isinstance(last_id, int) or isinstance(last_id, bool) or last_id < 0:
            raise DeliveryCursorError("last id out of bounds")
        return DeliveryPosition(
            t=t, s=s, last_xid=last_xid, last_id=last_id,
            stream=stream, context=context,
        )
    return completed_position(t, stream=stream, context=context)


def http_cursor_error(exc: DeliveryCursorError) -> HTTPException:
    return HTTPException(status_code=422, detail={"code": "delivery_cursor_invalid", "error": str(exc)})


def normalize_delivery_addresses(listen_set: list[str]) -> list[str]:
    return list(dict.fromkeys(
        a.strip().lower() for a in listen_set if a and str(a).strip()
    ))


async def capture_delivery_snapshot(conn) -> DeliverySnapshot:
    row = await conn.fetchrow(
        """
        SELECT pg_snapshot_xmax(pg_current_snapshot())::text AS h,
               COALESCE(
                   ARRAY(
                       SELECT x::text
                       FROM pg_snapshot_xip(pg_current_snapshot()) AS x
                       WHERE x < pg_snapshot_xmax(pg_current_snapshot())
                   ),
                   '{}'::text[]
               ) AS p
        """
    )
    snap = _parse_snapshot(row["h"], list(row["p"] or []))
    hook = after_delivery_snapshot
    if hook is not None:
        await hook(conn, snap)
    return snap


def next_delivery_position(
    *,
    start: DeliveryPosition,
    stop: DeliverySnapshot,
    raw_rows: list,
    limit: int,
    stream: str,
    context: str,
) -> tuple[list, bool, DeliveryPosition]:
    """Consume first n RAW rows; lookahead is more. Freeze T while paging."""
    n1 = limit + 1
    more = len(raw_rows) >= n1
    consumed = raw_rows[:limit] if more else raw_rows
    if more:
        last = consumed[-1]
        return consumed, True, DeliveryPosition(
            t=stop,
            s=start.interval_start(),
            last_xid=int(last["delivery_xid"]),
            last_id=int(last["id"]),
            stream=stream,
            context=context,
        )
    return consumed, False, completed_position(stop, stream=stream, context=context)


def delivery_bind_args(start: DeliveryPosition, stop: DeliverySnapshot) -> dict:
    s = start.interval_start()
    holes = stop.holes_from(s)
    last = start.last_xid is not None and start.last_id is not None
    return {
        "sh": _xid_text(s.h),
        "th": _xid_text(stop.h),
        "tp": [_xid_text(x) for x in stop.p],
        "holes": [_xid_text(x) for x in holes],
        "has_last": last,
        "lx": _xid_text(start.last_xid if last else 0),
        "lid": int(start.last_id if last else 0),
    }
