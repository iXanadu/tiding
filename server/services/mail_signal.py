"""WEBPUSH-1 — the mail signal: a login-free "is there new mail?" URL.

Built for agents hosted in someone else's cloud that can POLL a URL from a
hook but cannot be called and cannot hand their engram token to that hook
(measured on consumer Muse, 2026-10-09). The agent's hook polls

    GET /memory/signal/<key>  ->  {"v": 1, "cursor", "pending", "latest_at"}

and starts a run when ``cursor`` changes; the run then reads mail normally,
with the agent's own token. The signal deliberately carries no body, no
subject and no sender: a leaked key reveals only WHEN mail arrives and HOW
MUCH is waiting, and one admin call revokes it.

Two semantics worth knowing before changing anything here:

* ``cursor`` moves on ARRIVAL only. It is derived from the newest waking
  message ever addressed to the signal's address, regardless of whether it
  has since been read or resolved. If it moved on ack, the agent acking its
  mail would itself trip the hook and buy a pointless run — a paid turn per
  ack, on a receiver that pays per turn.
* Waking mail excludes FYIs, archived messages and mail sent by the
  address or its held roles. Host suffixes do not distinguish mailboxes
  or readers here. Only open mail unacked by the address is pending.
"""
import hashlib
import time
from collections.abc import Awaitable, Callable

from asyncpg import Connection

from server.db import get_pool
from server.services import address_roles
from server.services.inbox_authz import PRINCIPAL_RENAME_ALIASES_SQL
from server.services.memory_service import (
    INBOX_NAMESPACE,
    INBOX_OPEN,
    INBOX_SCOPE,
)
from server.token_format import SIGNAL_KEY_PREFIX, generate_raw_token

SIGNAL_PATH_PREFIX = "/memory/signal/"
REDACTED_PATH = SIGNAL_PATH_PREFIX + "<redacted>"

# One poll per key per this many seconds; a hook is told to poll every
# 10-15s, so this only ever bites a runaway loop or someone hammering a key.
MIN_POLL_INTERVAL_S = 2.0
_last_poll: dict[str, float] = {}
SignalAuthorization = Callable[[str, Connection], Awaitable[None]]


def is_signal_path(path: str) -> bool:
    """True for exactly ``/memory/signal/<one segment>`` and nothing else.

    This is the predicate the auth middleware exempts, so it is EXACT on
    purpose: no trailing slash, no sub-path, no empty key. Anything it
    rejects falls through to normal bearer auth and 401s.
    """
    if not path.startswith(SIGNAL_PATH_PREFIX):
        return False
    rest = path[len(SIGNAL_PATH_PREFIX):]
    return bool(rest) and "/" not in rest


def redact_path(path: str) -> str:
    """The path as it may be LOGGED: a signal key never reaches a log line."""
    if path.startswith(SIGNAL_PATH_PREFIX):
        return REDACTED_PATH
    return path


def generate_key() -> str:
    return generate_raw_token(SIGNAL_KEY_PREFIX)


def hash_key(raw_key: str) -> str:
    return hashlib.sha256(raw_key.encode()).hexdigest()


def rate_limited(key_hash: str, now: float | None = None) -> bool:
    """True when this key polled less than MIN_POLL_INTERVAL_S ago.

    In-process on purpose: prod runs one uvicorn worker, and a limiter that
    resets on restart costs nothing here — the worst case is one extra poll.
    """
    now = time.monotonic() if now is None else now
    last = _last_poll.get(key_hash)
    if last is not None and now - last < MIN_POLL_INTERVAL_S:
        return True
    _last_poll[key_hash] = now
    return False


def _row(r) -> dict:
    return {
        "id": r["id"],
        "address": r["address"],
        "principal": r["principal"],
        "issued_by": r["issued_by"],
        "created_at": r["created_at"],
        "revoked_at": r["revoked_at"],
        "last_polled_at": r["last_polled_at"],
        "poll_count": r["poll_count"],
    }


async def _authorize_signal_change(
    conn: Connection, address: str, authorize_existing: SignalAuthorization | None,
) -> None:
    # Serialize issue and revoke even when the address has no signal row yet.
    await conn.execute(
        "SELECT pg_advisory_xact_lock(hashtextextended($1, 0))",
        f"mail-signal/{address}",
    )
    if authorize_existing is not None:
        rows = await conn.fetch(
            "SELECT DISTINCT principal FROM mail_signal "
            "WHERE address = $1 AND revoked_at IS NULL",
            address,
        )
        for row in rows:
            await authorize_existing(row["principal"], conn)


async def issue_signal(
    address: str, principal: str, issued_by: str | None, *,
    authorize_existing: SignalAuthorization | None = None,
) -> tuple[dict, str]:
    """Issue a new key for ``address``, revoking any live one (rotation).

    Returns (row, raw_key). The raw key exists only in this return value.
    """
    address = address.strip().lower()
    raw_key = generate_key()
    pool = await get_pool()
    async with pool.acquire() as conn:
        async with conn.transaction():
            await _authorize_signal_change(conn, address, authorize_existing)
            await conn.execute(
                "UPDATE mail_signal SET revoked_at = NOW() "
                "WHERE address = $1 AND revoked_at IS NULL",
                address,
            )
            r = await conn.fetchrow(
                """
                INSERT INTO mail_signal (address, principal, key_hash, issued_by)
                VALUES ($1, $2, $3, $4)
                RETURNING *
                """,
                address, principal.strip().lower(), hash_key(raw_key), issued_by,
            )
    return _row(r), raw_key


async def revoke_signal(
    address: str, *, authorize_existing: SignalAuthorization | None = None,
) -> int:
    """Revoke every live key for ``address``. Returns how many were live."""
    address = address.strip().lower()
    pool = await get_pool()
    async with pool.acquire() as conn, conn.transaction():
        await _authorize_signal_change(conn, address, authorize_existing)
        result = await conn.execute(
            "UPDATE mail_signal SET revoked_at = NOW() "
            "WHERE address = $1 AND revoked_at IS NULL",
            address,
        )
    try:
        return int(result.split()[-1])
    except (ValueError, IndexError):
        return 0


async def list_signals(include_revoked: bool = False) -> list[dict]:
    pool = await get_pool()
    async with pool.acquire() as conn:
        rows = await conn.fetch(
            "SELECT * FROM mail_signal "
            "WHERE ($1 OR revoked_at IS NULL) "
            "ORDER BY address, created_at DESC",
            include_revoked,
        )
    return [_row(r) for r in rows]


async def lookup_signal(raw_key: str) -> dict | None:
    """Resolve a raw key to its live signal row and record the poll.

    None for an unknown key, a revoked key, or a key whose principal has been
    deactivated or deleted — deactivating the agent's login kills its signal
    too, with no second step to forget. The caller turns every None into the
    same 404, so the response never says which of those it was.
    """
    if not raw_key.startswith(SIGNAL_KEY_PREFIX):
        return None
    pool = await get_pool()
    async with pool.acquire() as conn:
        r = await conn.fetchrow(
            """
            UPDATE mail_signal s
            SET last_polled_at = NOW(), poll_count = s.poll_count + 1
            FROM principals p
            WHERE s.key_hash = $1
              AND s.revoked_at IS NULL
              AND p.name = s.principal
              AND p.active
            RETURNING s.*
            """,
            hash_key(raw_key),
        )
    return _row(r) if r else None


async def waking_assistants(
    conn: Connection, recipients: list[str], sender: str, assistants: list[str],
) -> set[str]:
    return set((await _live_signal_destinations(conn, recipients, assistants, sender)).values())


async def assistant_recipients(
    recipients: list[str], assistants: list[str],
) -> tuple[set[str], set[str]]:
    """Return classified recipient addresses and those covered by a live signal."""
    if not assistants:
        return set(), set()
    await address_roles.refresh()
    bases = {addr: addr.partition("@")[0] for addr in recipients}
    pool = await get_pool()
    async with pool.acquire() as conn:
        aliases = await conn.fetch(
            f"SELECT alias FROM ({PRINCIPAL_RENAME_ALIASES_SQL}) names "
            "WHERE name = ANY($1::text[]) AND alias = ANY($2::text[])",
            assistants, list(bases.values()),
        )
        signaled = await _live_signal_destinations(conn, list(set(bases.values())), assistants)
    names = set(assistants) | {row["alias"] for row in aliases}
    return (
        {addr for addr, base in bases.items() if (address_roles.holder(base) or base) in names},
        {addr for addr, base in bases.items() if base in signaled},
    )


async def _live_signal_destinations(
    conn: Connection, recipients: list[str], assistants: list[str], sender: str | None = None,
) -> dict[str, str]:
    rows = await conn.fetch(
        f"""
        SELECT s.principal, split_part(s.address, '@', 1) AS mailbox,
               ARRAY(SELECT alias FROM ({PRINCIPAL_RENAME_ALIASES_SQL}) names
                     WHERE name = s.principal) AS aliases
        FROM mail_signal s JOIN principals p ON p.name = s.principal
        WHERE s.revoked_at IS NULL AND p.active AND s.principal = ANY($1::text[])
        """,
        assistants,
    )
    destinations = {addr: address_roles.holder(addr) or addr for addr in recipients}
    signaled = {}
    for row in rows:
        principal, mailbox = row["principal"], row["mailbox"]
        mailboxes = {mailbox, *address_roles.roles_held_by(mailbox)}
        if mailbox == principal:
            mailboxes.update(row["aliases"])
        if sender not in mailboxes:
            signaled.update(
                (addr, principal) for addr, holder in destinations.items()
                if addr in mailboxes and holder in {principal, *row["aliases"]}
            )
    return signaled


async def signal_state(address: str, *, principal: str | None = None) -> dict:
    """``{cursor, pending, latest_at}`` for one address. See module docstring."""
    address = address.strip().lower()
    await address_roles.refresh()
    base = address.partition("@")[0]
    roles = address_roles.roles_held_by(address)
    pool = await get_pool()
    async with pool.acquire() as conn:
        r = await conn.fetchrow(
            f"""
            WITH readers AS (
                SELECT $3::text AS address
                UNION ALL
                SELECT alias FROM ({PRINCIPAL_RENAME_ALIASES_SQL}) names
                WHERE name = $3 AND $5::boolean
            ), mailboxes AS (
                SELECT address FROM readers
                UNION ALL
                SELECT unnest($6::text[])
            ), waking AS (
                SELECT key, created_at, metadata
                FROM memories
                WHERE namespace = $1
                  AND scope = $2
                  AND lower(split_part(user_id, '@', 1)) IN (SELECT address FROM mailboxes)
                  AND COALESCE((metadata->>'archived')::bool, false) = false
                  AND COALESCE(metadata->>'intent', '') <> 'fyi'
                  AND lower(split_part(COALESCE(metadata->>'from', ''), '@', 1))
                      NOT IN (SELECT address FROM mailboxes)
            )
            SELECT
                (SELECT key FROM waking
                 ORDER BY created_at DESC, key DESC LIMIT 1) AS latest_key,
                (SELECT max(created_at) FROM waking) AS latest_at,
                (SELECT count(*) FROM waking
                 WHERE COALESCE(metadata->>'status', $4) = $4
                   AND NOT EXISTS (
                       SELECT 1
                       FROM jsonb_array_elements_text(metadata->'read_by') AS acknowledgments(reader)
                       WHERE lower(split_part(reader, '@', 1)) IN (SELECT address FROM readers)
                   )
                ) AS pending
            """,
            INBOX_NAMESPACE, INBOX_SCOPE, base, INBOX_OPEN, principal in (None, base), roles,
        )
    latest_key = r["latest_key"]
    # Opaque on purpose: the agent only compares it for equality, and a raw
    # message id would hand a key-holder something to probe the API with.
    cursor = (
        hashlib.sha256(f"{address}|{latest_key}".encode()).hexdigest()[:16]
        if latest_key else "0"
    )
    return {
        "v": 1,
        "cursor": cursor,
        "pending": int(r["pending"] or 0),
        "latest_at": r["latest_at"].isoformat() if r["latest_at"] else None,
    }
