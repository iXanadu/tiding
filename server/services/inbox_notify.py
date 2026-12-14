"""One coarse inbox-change signal for held waits (PERF-POLL-1).

Any commit that can change what a waiter would return (new inbox/wake row,
or metadata that flips unread/ack/resolve) NOTIFY's ``engram_inbox_changed``
with no payload. Address matching stays in the existing listing SQL.

This module owns ONE dedicated asyncpg connection per process. Waiters never
hold a LISTEN connection; they watch a process-wide generation counter.
"""
from __future__ import annotations

import asyncio
import logging
from contextlib import suppress

import asyncpg

from server.config import settings
from server.shutdown import shutting_down

logger = logging.getLogger(__name__)

CHANNEL = "engram_inbox_changed"
SAFETY_INTERVAL_S = 30.0
FALLBACK_INTERVAL_S = 2.0

_generation = 0
_event = asyncio.Event()
_connected = False
_connected_wait = asyncio.Event()
_stop = asyncio.Event()
_allow_reconnect = True
_task: asyncio.Task | None = None
_conn: asyncpg.Connection | None = None


def generation() -> int:
    return _generation


def is_connected() -> bool:
    return _connected


def bump() -> int:
    """Advance the generation and wake every waiter.

    A new Event is installed rather than Event.clear(): a waiter that is
    mid-query snapshots the generation before the query and compares after,
    so a signal that arrived during the query is still visible.
    """
    global _generation, _event
    _generation += 1
    previous = _event
    _event = asyncio.Event()
    previous.set()
    return _generation


def _set_connected(value: bool) -> None:
    global _connected
    _connected = value
    if value:
        _connected_wait.set()
    else:
        _connected_wait.clear()


def _on_notify(connection, pid, channel, payload) -> None:
    bump()


async def wait_for_change(seen_generation: int, timeout: float) -> int:
    """Sleep until the generation moves, shutdown, or ``timeout`` seconds."""
    if timeout <= 0:
        return _generation
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    while True:
        if shutting_down.is_set() or _generation != seen_generation:
            return _generation
        remaining = deadline - loop.time()
        if remaining <= 0:
            return _generation
        ev = _event
        if shutting_down.is_set() or _generation != seen_generation:
            return _generation
        change = asyncio.create_task(ev.wait())
        stop = asyncio.create_task(shutting_down.wait())
        try:
            done, pending = await asyncio.wait(
                {change, stop},
                timeout=remaining,
                return_when=asyncio.FIRST_COMPLETED,
            )
            for task in pending:
                task.cancel()
            for task in pending:
                with suppress(asyncio.CancelledError):
                    await task
        except asyncio.CancelledError:
            change.cancel()
            stop.cancel()
            raise
        return _generation


async def start_listener() -> None:
    """Idempotent: one listener task, reconnecting until stop_listener()."""
    global _task, _allow_reconnect
    _allow_reconnect = True
    if _task is not None and not _task.done():
        if _connected:
            return
        with suppress(asyncio.TimeoutError):
            await asyncio.wait_for(_connected_wait.wait(), timeout=5)
        return
    _stop.clear()
    _task = asyncio.create_task(_listener_loop(), name="inbox-notify-listener")
    with suppress(asyncio.TimeoutError):
        await asyncio.wait_for(_connected_wait.wait(), timeout=5)


async def stop_listener(*, reconnect: bool = True) -> None:
    """Drop the dedicated LISTEN connection. ``reconnect=False`` stays down."""
    global _task, _conn, _allow_reconnect
    _allow_reconnect = reconnect
    _stop.set()
    conn, _conn = _conn, None
    if conn is not None:
        with suppress(Exception):
            await conn.close()
    if _task is not None:
        _task.cancel()
        with suppress(asyncio.CancelledError):
            await _task
        _task = None
    _set_connected(False)
    if reconnect:
        _stop.clear()


async def _listener_loop() -> None:
    global _conn
    while not _stop.is_set() and _allow_reconnect:
        conn = None
        dropped = asyncio.Event()
        try:
            conn = await asyncpg.connect(dsn=settings.dsn)
            _conn = conn

            def _on_term(_connection) -> None:
                dropped.set()

            conn.add_termination_listener(_on_term)
            await conn.add_listener(CHANNEL, _on_notify)
            _set_connected(True)
            logger.info("inbox notify listener listening on %s", CHANNEL)
            stop = asyncio.create_task(_stop.wait())
            drop = asyncio.create_task(dropped.wait())
            try:
                await asyncio.wait(
                    {stop, drop},
                    return_when=asyncio.FIRST_COMPLETED,
                )
            finally:
                stop.cancel()
                drop.cancel()
                with suppress(asyncio.CancelledError):
                    await stop
                with suppress(asyncio.CancelledError):
                    await drop
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception("inbox notify listener connection failed")
        finally:
            _set_connected(False)
            _conn = None
            if conn is not None:
                with suppress(Exception):
                    await conn.close()
        if _stop.is_set() or not _allow_reconnect:
            return
        await asyncio.sleep(0.5)
