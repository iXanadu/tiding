"""engram-inbox-wait — shell-callable inbox watcher.

Closes the "a sender can't see its own reply" gap: a Claude session is dormant
between turns and only resumes when the human types, so it never learns a reply
arrived without a human relaying it. This watcher is a plain shell process that
polls the inbox and emits on new mail, which the Claude Code harness turns into
a wake-up two ways:

  * Bash run_in_background — the command EXITS when there's new mail, and the
    harness re-invokes the session on exit. One wake. Use the default (one-shot).
  * Monitor tool — each stdout line becomes an injected notification. Use
    ``--follow`` to keep running and print one JSON line per new message, so a
    session armed at /startup listens continuously ("always on").

Auth + identity reuse the MCP bridge exactly (engram_mcp.config.settings +
compute_identity) — no second auth path to drift. IMPORTANT: a bare shell
invocation does NOT inherit the bridge's ~/.claude.json env, so the token must
live in ~/.config/engram/identity (the durable identity file) for the watcher
to authenticate.

The watcher NEVER acks — it only wakes the session; the session reads and handles
each message itself. (Acking here would hide mail from the very session that must
act on it.)
"""

import argparse
import asyncio
import datetime as _dt
import ipaddress
import os
import json
import random
import re
import stat
import shlex
import signal
import sys
import threading
import time
from contextlib import suppress
from contextvars import ContextVar
from urllib.parse import urlparse
from uuid import UUID, uuid4

import httpx

from engram_mcp.client import MemoryClient, is_transient_held_wait_failure, standby_line
from engram_mcp import client as _client_mod
from engram_mcp.config import settings
from engram_mcp.session_token import watcher_token_source
from engram_mcp.fence import _defang, _fence_body, _owner_badge
from engram_mcp import identity as _identity
from engram_mcp.identity import (
    ABSENT,
    UNKNOWN,
    Same,
    compute_identity,
    derive_project_name,
    identity_matches_project,
    discover_session_process,
    process_is_gone,
    reader_to_address,
    assert_local_seat,
    set_identity_anchor,
)

# Exit code for auth failure — distinct from 0 (clean) so a Monitor-armed
# session sees the watcher die with a reason instead of it silently
# retrying forever while every wake is missed.
EXIT_AUTH_FAILED = 2

# WATCH-1: the watcher refused to start because the identity it inherited
# contradicts the folder it was pointed at. Distinct code so a Monitor-armed
# session wakes on the refusal instead of silently listening at the wrong
# address for its whole life.
EXIT_IDENTITY_CONFLICT = 3
# Watch-claim (v2): DISPLACED means another live watcher holds this seat's
# watch — a supervisor should respawn-and-reclaim on a timer, never hot-loop.
# PARTIAL means our own listen set omits the seat we would claim for: a
# CONFIG error, not a race — retrying as-is can never succeed (F10). Exit 5
# is also a confirmed handover. UNSEATED is a first claim before the seat
# exists; the supervisor retries that one.
EXIT_DISPLACED = 4
EXIT_PARTIAL_CLAIM = 5
EXIT_UNSEATED = 6


def _apply_watch_exit(run, code):
    if run is None or code is None:
        return
    if code in (EXIT_PARTIAL_CLAIM, EXIT_UNSEATED):
        run.explicit_rc = code
    elif code == EXIT_DISPLACED:
        run.note_displaced()
    elif code == EXIT_AUTH_FAILED and not run.has_auth():
        run.record("AUTH", 401)


class WatchAuthFailed(Exception):
    """Primary watch-call 401/403. Callers exit EXIT_AUTH_FAILED."""

    def __init__(self, code: int):
        self.code = int(code)
        super().__init__(f"auth {self.code}")


class WatchProtocolChanged(RuntimeError):
    pass


class WatchStop(Exception):
    """Unwind the watcher through the exit arbiter, never a transient fallback."""

    def __init__(self, reason: str):
        self.reason = reason
        super().__init__(reason)


_CURRENT_RUN: ContextVar["WatchRun | None"] = ContextVar(
    "engram_watch_run", default=None)


def _current_run() -> "WatchRun | None":
    return _CURRENT_RUN.get()


class Budget:
    """One absolute monotonic deadline for a watcher run. ``end is None`` is unlimited."""

    __slots__ = ("end",)

    def __init__(self, timeout: float | None):
        if timeout is None:
            self.end = None
        else:
            self.end = time.monotonic() + float(timeout)

    def remaining(self, cap: float | None = None) -> float:
        if self.end is None:
            return float("inf") if cap is None else max(0.0, float(cap))
        left = self.end - time.monotonic()
        if cap is not None:
            left = min(float(cap), left)
        return max(0.0, left)

    def expired(self) -> bool:
        return self.end is not None and time.monotonic() >= self.end

    async def sleep(self, delay: float) -> str:
        """Sleep until ``now+delay`` or the deadline. Raw ``asyncio.sleep`` lives here.

        Returns ``elapsed``, ``orphan``, or ``expired``. The target is computed once;
        each slice recomputes the positive remainder (≤ 1 s).
        """
        now = time.monotonic()
        target = now + max(0.0, float(delay))
        if self.end is not None:
            target = min(target, self.end)
        while True:
            now = time.monotonic()
            left = target - now
            if _orphaned():
                return "orphan"
            if left <= 0:
                return "expired" if self.expired() else "elapsed"
            await asyncio.sleep(min(1.0, left))

    def pause(self, delay: float) -> str:
        """Synchronous FIFO pause. Raw ``time.sleep`` lives here."""
        now = time.monotonic()
        target = now + max(0.0, float(delay))
        if self.end is not None:
            target = min(target, self.end)
        while True:
            now = time.monotonic()
            left = target - now
            if _orphaned():
                return "orphan"
            if left <= 0:
                return "expired" if self.expired() else "elapsed"
            time.sleep(min(1.0, left))


class WatchRun:
    """Per-_run exit arbiter plus the one Budget. Bound on a ContextVar."""

    __slots__ = (
        "budget", "timeout", "client", "claim_state", "args",
        "_causes", "displacement_pending", "explicit_rc",
        "_finished", "_rc", "_cleanup_done", "_orphan_observed",
    )

    def __init__(self, timeout: float | None):
        self.budget = Budget(timeout)
        self.timeout = timeout
        self.client = None
        self.claim_state = None
        self.args = None
        self._causes: dict[str, object] = {}
        self.displacement_pending = False
        self.explicit_rc: int | None = None
        self._finished = False
        self._rc = 0
        self._cleanup_done = False
        self._orphan_observed = False

    def record(self, reason: str, detail=None) -> None:
        """Synchronous and idempotent: the first observation of a reason sticks."""
        if reason not in self._causes:
            self._causes[reason] = detail

    def note_displaced(self) -> None:
        self.displacement_pending = True
        self.record("DISPLACED")

    def clear_displacement(self) -> None:
        self.displacement_pending = False
        self._causes.pop("DISPLACED", None)

    def has_auth(self) -> bool:
        return "AUTH" in self._causes

    def auth_code(self) -> int:
        detail = self._causes.get("AUTH")
        return int(detail) if detail else 401

    def resolve(self) -> str:
        if self.explicit_rc is not None:
            return "EXPLICIT"
        if "AUTH" in self._causes:
            return "AUTH"
        if self.displacement_pending:
            return "DISPLACED"
        if "ORPHAN" in self._causes:
            return "ORPHAN"
        if "DEADLINE" in self._causes:
            return "DEADLINE"
        return "NORMAL"

    async def _terminal_orphan(self) -> None:
        """Run the orphan observer exactly once when ORPHAN is in play."""
        if self._orphan_observed:
            return
        if not (_orphaned() or "ORPHAN" in self._causes):
            return
        self.record("ORPHAN")
        if self.client is None:
            self._orphan_observed = True
            return
        await _orphan_observe(self.client)

    async def finish(self) -> int:
        """Emit the winning diagnostic/gasp once and return the exit code.

        Causes are observed events only — never infer timeout from cleanup time.
        When ORPHAN is recorded or the orphan check is true, run the observer
        exactly once, whatever path led here.
        """
        if self._finished:
            return self._rc
        await self._terminal_orphan()
        self._finished = True
        if self.explicit_rc is not None:
            self._rc = self.explicit_rc
            return self._rc
        cause = self.resolve()
        if cause == "AUTH":
            code = self.auth_code()
            print(_AUTH_FAIL_MSG.format(code=code), file=sys.stderr, flush=True)
            _dying_gasp(
                f"server rejected credentials "
                f"({code}) — fix the token in "
                f"~/.config/engram/identity, then re-arm"
            )
            self._rc = EXIT_AUTH_FAILED
        elif cause == "DISPLACED":
            self._rc = EXIT_DISPLACED
        elif cause == "ORPHAN":
            self._rc = 0
        elif cause == "DEADLINE":
            timeout = self.timeout if self.timeout is not None else 0.0
            _dying_gasp(
                f"--timeout {timeout:.0f}s reached with the watched "
                f"session still alive"
            )
            self._rc = 0
        else:
            self._rc = 0
        return self._rc

    async def cleanup(self) -> None:
        """Release once if still held, close the client. Separate from the run budget."""
        if self._cleanup_done:
            return
        self._cleanup_done = True
        st = self.claim_state
        client = self.client
        try:
            if st is not None and st.held and client is not None:
                try:
                    await asyncio.wait_for(st.release(client), 3.0)
                except asyncio.CancelledError:
                    raise
                except Exception:
                    pass
        finally:
            if client is not None:
                await asyncio.shield(client.close())


def _latch_primary_auth(status: int) -> None:
    """Shared hook: every primary 401/403 latches AUTH before teardown."""
    run = _current_run()
    if run is not None:
        run.record("AUTH", int(status))


_client_mod._on_primary_auth = _latch_primary_auth


async def primary(op, fn, *args, **kwargs):
    """One wrapper for the primary RPC boundaries.

    Classifies 401/403 immediately, records AUTH, then raises WatchAuthFailed.
    A displaced wait/beat verdict is recorded before the result returns to the
    consumer. Side calls (presence, survey, farewell, release) stay outside.
    Tags the in-flight operation so the auth hook latches only for PRIMARY_OPS.
    """
    token = _client_mod._PRIMARY_OP.set(op)
    try:
        run = _current_run()
        if run is not None and run.has_auth():
            raise WatchAuthFailed(run.auth_code())
        try:
            result = await fn(*args, **kwargs)
        except WatchStop:
            raise
        except WatchAuthFailed:
            raise
        except WatchDisplaced:
            raise
        except WatchLeaseExpired:
            raise
        except Exception as e:
            code = _auth_error_code(e)
            if code:
                if run is not None:
                    run.record("AUTH", code)
                raise WatchAuthFailed(code) from e
            raise
        if isinstance(result, dict):
            if op == "inbox_wait" and result.get("watch_status") == "displaced":
                if run is not None:
                    run.note_displaced()
            elif op == "watch_beat" and result.get("verdict") == "displaced":
                if run is not None:
                    run.note_displaced()
        return result
    finally:
        _client_mod._PRIMARY_OP.reset(token)


def _identity_conflict(reader_identity: str, project: str,
                       explicit: bool) -> str | None:
    """WATCH-1: is this watcher about to listen somewhere it wasn't pointed?

    Measured four times (three on 2026-08-05, once on 2026-08-12): a watcher
    launched through a shell inherits identity state from an environment that
    predates it — a daemonized harness's frozen ``ENGRAM_INBOX_IDENTITY``, or
    a stale seat file reachable through a shared parent — and listens at that
    name while the session it serves is addressed at another. SILENT, because
    project-group mail still lands; the session is "correctly named and deaf."

    The rule: the winning identity must be the project's own name or a
    seat derived from it (``<project>`` / ``<project>-<anything>``). Anything
    else is cross-folder inheritance unless the operator ASSERTED it with
    ``--identity`` — stating an intent differs from leaking one, and
    co-working sessions depend on the explicit form.

    Returns the refusal message, or None when the identity is coherent.
    """
    if explicit or identity_matches_project(reader_identity, project):
        return None
    name = reader_identity.split("@", 1)[0]
    return (
        f"inbox-wait: REFUSING to start — resolved identity {name!r} "
        f"contradicts --project-dir (which resolves to project {project!r}).\n"
        f"This watcher would listen at an address inherited from another "
        f"session's environment (a daemonized harness's frozen env, or a "
        f"stale seat file), and every DM to this session's real address "
        f"would silently miss.\n"
        f"THE FIX (almost always this one):\n"
        f"    relaunch with  --identity {project}\n"
        f"{name!r} is most likely LEAKED, not yours: unless YOU deliberately "
        f"chose that exact name for THIS session, do NOT assert it — "
        f"asserting a leaked name re-creates the silent misdelivery this "
        f"refusal exists to stop. (Deliberately chose it? Then, and only "
        f"then: --identity {name})"
    )

_AUTH_FAIL_MSG = (
    "inbox-wait: FATAL — server rejected this watcher's credentials ({code}). "
    "Exiting rather than silently missing every wake. Fix the token in "
    "~/.config/engram/identity (the watcher does NOT inherit the MCP bridge "
    "env), then re-arm the watcher."
)


def _auth_error_code(e: Exception) -> int | None:
    """Return 401/403 when the exception is an auth rejection, else None."""
    if isinstance(e, WatchAuthFailed):
        return e.code
    if isinstance(e, httpx.HTTPStatusError) and e.response.status_code in (401, 403):
        return e.response.status_code
    return None


# InboxWaitRequest.timeout_seconds is capped at 300 server-side.
HELD_WAIT_TIMEOUT_SECONDS = 300.0
# Heuristic 5 s margin under an ASSUMED 60 s idle budget. No deployed
# minimum has been measured. Claimed (early-ack) waits keep the 300 s cap.
# Always clip the hold to the remaining monotonic deadline.
PLAIN_HELD_WAIT_MAX_SECONDS = 55.0
# Two 30 s refresh windows leave 90 s before the claim's 150 s expiry.
WATCH_RENEWAL_TIMEOUT_SECONDS = 60.0
WATCH_READER_BEAT_SECONDS = 60.0  # inside the server's 150s reader freshness window
WATCH_READER_BEAT_RETRY_SECONDS = 10.0
WATCH_DETACH_BEAT_TIMEOUT_SECONDS = 0.9
# server WATCHER_STALE_AFTER_SECONDS = 300; keep ≥3× slack.
WATCHER_PRESENCE_EVERY_SECONDS = 100.0


def _wait_fallback_error(e: Exception) -> bool:
    """Held wait failed transiently: short-poll this cycle, then re-hold."""
    return is_transient_held_wait_failure(e)


def _legacy_held_wait_error(e: Exception) -> bool:
    """404/405: old server without held wait. Base cadence, not a degraded cycle."""
    return isinstance(e, httpx.HTTPStatusError) and e.response.status_code in (404, 405)


def _degraded_backoff_seconds(poll_interval: float, n: int) -> float:
    """Paced sleep from the second consecutive degraded cycle (n >= 1).

    backoff_d = min(60, base * 2**min(n, 4)) with base = clamp(poll_interval, 5, 45).
    d_eff = min(backoff_d, max(poll_interval, 4)): never slower than the base
    cadence; the 4 s floor applies when poll_interval is below that. Sleep
    uniform(0.8 * d_eff, d_eff), so sleeps can go down to 3.2 s. n == 0 does
    not sleep (isolated failure re-holds immediately).
    """
    interval = float(poll_interval)
    base = min(45.0, max(5.0, interval))
    backoff_d = min(60.0, base * (2 ** min(max(int(n), 0), 4)))
    d_eff = min(backoff_d, max(interval, 4.0))
    return random.uniform(0.8 * d_eff, d_eff)


def _parse_ts(value: str | None) -> _dt.datetime | None:
    if not value:
        return None
    text = value.strip()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        dt = _dt.datetime.fromisoformat(text)
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=_dt.timezone.utc)
    return dt


def _wait_cursor(result: dict | None) -> str | None:
    """Next `since`: server cursor, else max created_at of returned items.

    Never a client clock. Missing cursor (pre-slice-2 server) falls back to
    the newest item stamp; a timeout with no items leaves since unset.
    """
    if not result:
        return None
    raw = result.get("cursor")
    if isinstance(raw, str) and raw.strip():
        return raw.strip()
    best_dt = None
    best = None
    for m in result.get("messages") or []:
        ts = m.get("created_at")
        dt = _parse_ts(ts) if isinstance(ts, str) else None
        if dt is not None and (best_dt is None or dt > best_dt):
            best_dt, best = dt, ts
    for w in result.get("wakes") or []:
        ts = w.get("at") or w.get("created_at")
        dt = _parse_ts(ts) if isinstance(ts, str) else None
        if dt is not None and (best_dt is None or dt > best_dt):
            best_dt, best = dt, ts
    return best


async def _wake_poll_cycle(client, listen_set, reader_identity, seen: set,
                           since: str | None = None) -> tuple[list, bool]:
    """One-shot wake fetch (fallback / non-follow). Auth errors propagate.

    Returns ``(wakes, completed)``. Does not emit: the caller stamps
    completion when both fallback RPCs have returned, then emits. A
    swallowed transport error is not completed for the final-poll rule:
    both inbox list and wake/poll must return. Does not record ids in
    ``seen``; the caller marks each wake seen after its emit succeeds.
    """
    try:
        wresp = await primary(
            "wake_poll", client.wake_poll,
            listen_set=listen_set, reader_identity=reader_identity, since=since)
    except (WatchStop, WatchAuthFailed, WatchDisplaced, WatchDisplacedOnDetach):
        raise
    except Exception:
        return [], False
    wakes = []
    for w in (wresp.get("wakes") or []):
        wid = w.get("id")
        if not wid or wid in seen:
            continue
        wakes.append(w)
    return wakes, True


async def _ingest_wait_payload(
    result: dict, seen: set, reader_identity: str, *, client,
) -> tuple[list, list]:
    """Apply seen/self-echo/fyi to a held-wait body. Returns (fresh, wakes)."""
    own = _own_addresses(reader_identity)
    fresh = []
    for m in result.get("messages") or []:
        mid = m.get("id")
        if not mid or mid in seen:
            continue
        seen.add(mid)
        label = m.get("from") or m.get("from_")
        sender = ((m.get("reply_address") or label) if label else "").strip().lower()
        if sender and sender in own:
            print(f"inbox-wait: skip self-echo {mid} (from {sender!r})",
                  file=sys.stderr, flush=True)
            continue
        if (m.get("intent") or "").strip().lower() == "fyi":
            print(f"inbox-wait: skip fyi {mid} (no wake)", file=sys.stderr, flush=True)
            continue
        fresh.append(m)
    wakes = []
    for w in result.get("wakes") or []:
        wid = w.get("id")
        if not wid or wid in seen:
            continue
        seen.add(wid)
        await _emit_wake(w, client=client)
        wakes.append(w)
    return fresh, wakes


class WatchDisplaced(Exception):
    """Watch claim lost while the watcher was running."""


class WatchDisplacedOnDetach(WatchDisplaced):
    """Another watcher holds the seat while this watcher has no reader."""


class WatchLeaseExpired(Exception):
    """Progress fence rejected: the lease lapsed and no successor holds it."""


_WATCH_CONTROL = (
    WatchStop, WatchAuthFailed, WatchDisplaced, WatchDisplacedOnDetach,
    WatchLeaseExpired, WatchProtocolChanged,
)


async def _check_watch_beat(client, claim_state):
    verdict = await claim_state.beat(client)
    if verdict == "displaced":
        claim_state.log_displacement()
        claim_state.drop_hold()
        run = _current_run()
        if run is not None:
            run.note_displaced()
        raise WatchDisplaced()


def _live_reader_identity() -> str | None:
    """Identity at farewell time: the last accepted seat, not a raw recompute."""
    return _WATCHED_READER_IDENTITY


async def _orphan_observe(client) -> None:
    """ORPHAN outranks DEADLINE: observe/farewell, then record the cause."""
    run = _current_run()
    if run is not None and run._orphan_observed:
        return
    if run is not None:
        run._orphan_observed = True
        run.record("ORPHAN")
    global _WATCHED
    if _WATCHED is _WATCHED_UNSET:
        _WATCHED = discover_session_process()
        _record_probe(_WATCHED)
    print("inbox-wait: bridge is gone (ppid 1) — observing the "
          "session before exiting", file=sys.stderr, flush=True)
    reported = await _observe_exit_then_farewell(
        client, _WATCHED, _live_reader_identity(), _WATCHED_PROJECT_DIR)
    print(("inbox-wait: the watched session exited too — farewell "
           "recorded (the seat reads as exited, not silent)")
          if reported else
          ("inbox-wait: session still alive (bridge died alone) — "
           "releasing the watch and exiting, not orphaning"),
          file=sys.stderr, flush=True)


def _classify_wait_child(outcome, *, held, claim_state, requested_cancel=False):
    """Inspect a joined hold task. Returns (result, error) with error to raise."""
    if isinstance(outcome, asyncio.CancelledError):
        if requested_cancel:
            return None, None
        return None, outcome
    if isinstance(outcome, WatchAuthFailed):
        run = _current_run()
        if run is not None:
            run.record("AUTH", outcome.code)
        return None, outcome
    if isinstance(outcome, WatchDisplaced):
        run = _current_run()
        if run is not None:
            run.note_displaced()
        if held and claim_state is not None:
            claim_state.drop_hold()
        return None, outcome
    if isinstance(outcome, BaseException):
        code = _auth_error_code(outcome)
        if code:
            run = _current_run()
            if run is not None:
                run.record("AUTH", code)
            return None, WatchAuthFailed(code)
        return None, outcome
    result = outcome
    if held and isinstance(result, dict):
        status = result.get("watch_status")
        if status == "displaced":
            claim_state.log_displacement()
            claim_state.drop_hold()
            run = _current_run()
            if run is not None:
                run.note_displaced()
            return result, WatchDisplaced()
    return result, None


async def _held_wait_interruptible(
    client, listen_set, reader_identity, since, hold_s, *,
    poll_interval, claim_state, project_dir, watched, request=None,
):
    """Acknowledge renewal per request, never cache it across server changes."""
    held = claim_state is not None and claim_state.held
    next_beat = time.monotonic() + (poll_interval if poll_interval else 1e9)
    explicit_beats = False
    beat_error = None
    wait_result = None

    def renewed():
        nonlocal next_beat
        # Once progress stalls, buffered acknowledgements cannot silence beats.
        now = time.monotonic()
        if not explicit_beats and now < next_beat:
            next_beat = now + WATCH_RENEWAL_TIMEOUT_SECONDS

    wait_task = asyncio.create_task(request if request is not None else primary(
        "inbox_wait", client.inbox_wait,
        listen_set=listen_set,
        reader_identity=reader_identity,
        since=since,
        timeout_seconds=hold_s,
        watch_nonce=claim_state.nonce if held else None,
        watch_renewed=renewed,
    ))
    requested_cancel = False
    next_presence = time.monotonic() + WATCHER_PRESENCE_EVERY_SECONDS
    try:
        while True:
            run = _current_run()
            if _PROGRESS_STOP:
                break
            if _orphaned():
                if run is not None:
                    run.record("ORPHAN")
                break
            if run is not None and run.has_auth():
                break
            if _fifo_mode():
                _maybe_sweep_fifo_orphans(_FIFO_PATH)
                if not _fifo_has_reader(_FIFO_PATH):
                    # Close the HTTP hold before blocking on the FIFO. Otherwise
                    # the server would keep a readerless claim covered.
                    break
            now = time.monotonic()
            beat_due = bool(poll_interval and now >= next_beat)
            reader_due = bool(held and claim_state.reader_beat_due())
            presence_due = now >= next_presence
            expired = run is not None and run.budget.expired()
            if wait_task.done():
                break
            if beat_due or reader_due or presence_due:
                if beat_due:
                    if held:
                        explicit_beats = True
                        try:
                            await _check_watch_beat(client, claim_state)
                        except _WATCH_CONTROL as e:
                            beat_error = e
                            break
                    next_beat = time.monotonic() + (
                        poll_interval if poll_interval else 1e9)
                elif reader_due:
                    try:
                        await _check_watch_beat(client, claim_state)
                    except _WATCH_CONTROL as e:
                        beat_error = e
                        break
                if presence_due:
                    await _beat(client, reader_identity, project_dir)
                    next_presence = time.monotonic() + WATCHER_PRESENCE_EVERY_SECONDS
                if watched:
                    gone = process_is_gone(*watched)
                    _record_probe(watched)
                    if gone:
                        pass
                if expired:
                    break
                continue
            if expired:
                break
            slice_s = 1.0
            if run is not None:
                slice_s = min(slice_s, run.budget.remaining(1.0))
            if poll_interval:
                slice_s = min(slice_s, max(0.0, next_beat - time.monotonic()))
            slice_s = min(slice_s, max(0.0, next_presence - time.monotonic()))
            if slice_s <= 0:
                continue
            await asyncio.wait({wait_task}, timeout=slice_s)
            if watched:
                gone = process_is_gone(*watched)
                _record_probe(watched)
                if gone:
                    pass
    finally:
        if not wait_task.done():
            requested_cancel = True
            wait_task.cancel()
        parent_cancelled = False
        try:
            gathered = await asyncio.gather(wait_task, return_exceptions=True)
        except asyncio.CancelledError:
            parent_cancelled = True
            gathered = await asyncio.gather(wait_task, return_exceptions=True)
        child = gathered[0]
        wait_result, wait_error = _classify_wait_child(
            child, held=held, claim_state=claim_state,
            requested_cancel=requested_cancel)
        if parent_cancelled:
            raise asyncio.CancelledError()
    run = _current_run()
    # Recheck the arbiter AFTER join, before recovery/fallback/emission.
    if run is not None and run.has_auth():
        raise WatchAuthFailed(run.auth_code())
    if isinstance(wait_error, WatchAuthFailed):
        raise wait_error
    if isinstance(beat_error, WatchAuthFailed):
        raise beat_error
    if run is not None and run.displacement_pending:
        raise WatchDisplaced()
    if isinstance(wait_error, WatchDisplaced):
        raise wait_error
    if isinstance(beat_error, WatchDisplaced):
        raise beat_error
    if isinstance(beat_error, WatchStop):
        raise beat_error
    if isinstance(wait_error, WatchStop):
        raise wait_error
    if isinstance(wait_error, BaseException):
        raise wait_error
    if isinstance(beat_error, BaseException):
        raise beat_error
    if request is not None and wait_result is None:
        return {}
    if wait_result is not None:
        if held:
            status = wait_result.get("watch_status")
            if status != "renewed" and status != "displaced":
                await _check_watch_beat(client, claim_state)
        return wait_result
    return {"status": "timeout", "messages": [], "wakes": []}


async def _fallback_poll_and_emit(
    client, listen_set, reader_identity, seen, since, *, claim_state,
):
    """One fallback poll: beat if holding, list + wake_poll, stamp, emit.

    Returns ``(fresh, wakes, completed_at)``. ``completed_at`` is the
    monotonic time both the inbox list and wake/poll returned, or None —
    taken before any mail or wake emit.
    """
    if claim_state is not None and claim_state.held:
        await _check_watch_beat(client, claim_state)
    fresh = await _poll(
        client, listen_set, reader_identity, seen, since=since)
    # Wake poll stays at base (no since): the server honours since, and a
    # hold that started at server-now would drop still-unexpired wakes
    # stamped just before it. `seen` already dedupes. Inbox list keeps since
    # (base ignores it).
    wakes, wake_ok = await _wake_poll_cycle(
        client, listen_set, reader_identity, seen)
    # G4: "completed" is both RPCs returning, stamped here — before ANY emit.
    completed_at = time.monotonic() if wake_ok else None
    for w in wakes:
        wid = w.get("id")
        if not wid or wid in seen:
            continue
        await _emit_wake(w, client=client)
        seen.add(wid)
    for m in fresh:
        await _emit(m, client=client)
        if claim_state is not None:
            claim_state.record_delivery(m)
    return fresh, wakes, completed_at


async def _fetch_cycle(
    client, listen_set, reader_identity, seen, since, *,
    follow, deadline, poll_interval, claim_state, project_dir, watched,
):
    """Follow: one held wait. Else (or on any non-fatal held-wait failure): list + wake_poll.

    Returns ``(fresh, wakes, wait_result, used_fallback, fallback_completed_at,
    degraded)``. ``fallback_completed_at`` is the monotonic stamp when BOTH
    the inbox list and wake/poll returned — a failed, bypassed, or swallowed
    wake/poll is not completed for the final-poll rule, and emission after
    the RPCs does not move the stamp. ``degraded`` is True for cuts and
    surfaced errors; 404/405 legacy fallback is not degraded.
    """
    if follow:
        # Claimed waits keep the 300 s cap (early-ack bytes during the hold).
        # Unclaimed waits stay on the 55 s heuristic. Always clip to deadline.
        streamed = claim_state is not None and claim_state.held
        cap = HELD_WAIT_TIMEOUT_SECONDS if streamed else min(
            HELD_WAIT_TIMEOUT_SECONDS, PLAIN_HELD_WAIT_MAX_SECONDS)
        run = _current_run()
        if run is not None:
            hold = run.budget.remaining(cap)
        elif deadline is not None:
            hold = max(0.0, min(cap, deadline - time.monotonic()))
        else:
            hold = cap
        try:
            if hold <= 0:
                result = {"status": "timeout", "messages": [], "wakes": []}
            else:
                result = await _held_wait_interruptible(
                    client, listen_set, reader_identity, since, hold,
                    poll_interval=poll_interval, claim_state=claim_state,
                    project_dir=project_dir, watched=watched,
                )
        except _WATCH_CONTROL:
            raise
        except Exception as e:
            # Displacement and auth exit; every other non-fatal held-wait
            # failure (classified cut OR surfaced 500) polls once. Legacy
            # 404/405 keeps base cadence; everything else is degraded.
            legacy = _legacy_held_wait_error(e)
            if _wait_fallback_error(e):
                print(f"inbox-wait: held wait unavailable ({e}); falling back to poll",
                      file=sys.stderr, flush=True)
            else:
                print(f"inbox-wait: poll error ({e}); retrying",
                      file=sys.stderr, flush=True)
            try:
                fresh, wakes, completed_at = await _fallback_poll_and_emit(
                    client, listen_set, reader_identity, seen, since,
                    claim_state=claim_state)
                return fresh, wakes, None, True, completed_at, not legacy
            except _WATCH_CONTROL:
                raise
            except Exception as fe:
                print(f"inbox-wait: fallback poll failed ({fe}); degraded cycle",
                      file=sys.stderr, flush=True)
                return [], [], None, True, None, True
        fresh, wakes = await _ingest_wait_payload(
            result or {}, seen, reader_identity, client=client)
        return fresh, wakes, result, False, None, False

    run = _current_run()
    if run is not None and run.budget.expired():
        return [], [], None, False, None, False
    fresh = await _poll(client, listen_set, reader_identity, seen, since=since)
    wakes, _completed = await _wake_poll_cycle(
        client, listen_set, reader_identity, seen, since=since)
    for w in wakes:
        wid = w.get("id")
        if not wid or wid in seen:
            continue
        await _emit_wake(w, client=client)
        seen.add(wid)
    return fresh, wakes, None, False, None, False


# Tailscale's CGNAT range: the private overlay the warning itself recommends.
_OVERLAY_NET = ipaddress.ip_network("100.64.0.0/10")


def _on_overlay(host: str | None) -> bool:
    try:
        return ipaddress.ip_address(host or "") in _OVERLAY_NET
    except ValueError:
        return False


def _warn_plaintext_url(url: str) -> None:
    """Warn when the token would travel plaintext beyond this box."""
    parsed = urlparse(url)
    if parsed.scheme == "http" and parsed.hostname not in (
        "localhost", "127.0.0.1", "::1",
    ) and not _on_overlay(parsed.hostname):
        print(
            f"inbox-wait: WARNING — {url} is plain http to a non-local host; "
            "the auth token travels unencrypted. Prefer https or a private "
            "overlay network (e.g. Tailscale).",
            file=sys.stderr,
            flush=True,
        )


# ─── The wake stream (watch-claim v2 §Consumer) ──────────────────────────────
# With --fifo, every emit lands in a named pipe that the SESSION's streaming
# reader (Monitor cat-loop, or a launcher's reader) consumes. Two facts about
# FIFOs decide the code below, both measured in production 2026-08-21:
#   · open-for-write blocks until a reader exists — so "claim follows attach"
#     is free: a stream nobody reads never claims coverage;
#   · a write with NO reader is EPIPE, NOT a block. The v2 design assumed the
#     detached case would stall the loop and let the claim expire honestly;
#     instead the first emit after the consumer vanished CRASHED the watcher
#     (the dying gasp went down the same dead pipe), the supervisor respawned
#     a child that blocked at open forever, and the seat read `expired` with
#     the live session never told. That is how engram-claude-2 went deaf at
#     11:53Z with the owner typing at it.
# So: emits survive EPIPE by re-opening the FIFO (blocking for the next
# consumer) and re-sending the line that failed; while blocked, beats stop and
# the claim expires — honest — and the first beat after re-attach re-asserts
# it (same nonce; CAS on the store row) or learns it was stolen and exits for
# respawn. The bridge's re-attach banner is the other half: it tells the live
# session its stream is gone.
_FIFO_PATH: str | None = None
_FIFO_FILE = None  # keeps the write end referenced for the process lifetime
_FIFO_FD: int | None = None  # the write end _out targets (tests point it at a pipe)
_MIRROR_TO_STDOUT = True  # dup2 the FIFO onto fd 1 so stray prints ride it too

# WAKE-ORPHAN-1: a Monitor SIGKILL of the consumer shell (exit 144) used to
# leave `cat` reparented to pid 1, still holding this seat's FIFO. Sweep
# those at attach and every few minutes — not on every poll.
_ORPHAN_SWEEP_EVERY = 180.0
_LAST_ORPHAN_SWEEP = 0.0


class FifoHolder:
    """One process with this seat's FIFO open. Built from lsof or /proc, or
    injected by tests as a fake process table."""

    __slots__ = ("pid", "ppid", "uid", "command", "path", "access")

    def __init__(self, pid: int, ppid: int, uid: int, command: str,
                 path: str, access: str):
        self.pid = pid
        self.ppid = ppid
        self.uid = uid
        self.command = command
        self.path = path
        self.access = access


class SweepResult:
    __slots__ = ("killed_pids", "reader_count", "duplicate_warning",
                 "listing_unavailable")

    def __init__(self, killed_pids=None, reader_count=0,
                 duplicate_warning=False, listing_unavailable=False):
        self.killed_pids = list(killed_pids or [])
        self.reader_count = reader_count
        self.duplicate_warning = duplicate_warning
        self.listing_unavailable = listing_unavailable


def wake_consumer_command(fifo: str) -> str:
    """The ONE Monitor command for a seat's wake FIFO.

    Builtin `read`, never `cat`: the FIFO fd belongs to the loop's own shell
    and dies with it. A `cat` child survives SIGKILL of the shell, is
    reparented to pid 1, and keeps COVERED true while feeding no one
    (WAKE-ORPHAN-1, 2026-12-14). Must be valid in both bash and zsh.
    """
    return (
        f"while true; do while IFS= read -r l; do printf '%s\\n' \"$l\"; "
        f"done < {fifo} 2>/dev/null; sleep 1; done"
    )


def _holder_is_reader_of(h: FifoHolder, path: str) -> bool:
    if h.path != path and not _same_fifo_path(h.path, path):
        return False
    acc = (h.access or "").lower()
    return acc in ("r", "u")


def _is_cat_command(command: str) -> bool:
    return os.path.basename((command or "").strip()) == "cat"


def _same_fifo_path(listed: str, want: str) -> bool:
    """macOS lsof prints /private/tmp/... for a /tmp/... FIFO."""
    if listed == want:
        return True
    if not listed or not want:
        return False
    try:
        return os.path.realpath(listed) == os.path.realpath(want)
    except OSError:
        return False


def _parse_lsof_F(blob: str, path: str) -> list[FifoHolder]:
    """Parse `lsof -F pcufanR` output into holders of `path`.

    NAME is matched with realpath: `lsof <fifo>` is empty for a FIFO on
    macOS, so we list this uid's open files and filter here.
    """
    holders: list[FifoHolder] = []
    pid = ppid = uid = 0
    command = fd = access = name = ""
    def _flush():
        nonlocal fd, access, name
        if pid and name and _same_fifo_path(name, path):
            acc = (access or "").lower()
            if not acc and fd:
                tail = fd[-1].lower() if fd[-1:].isalpha() else ""
                acc = tail
            holders.append(FifoHolder(
                pid=pid, ppid=ppid, uid=uid, command=command,
                path=path, access=acc,
            ))
        fd = access = name = ""
    for raw in blob.splitlines():
        if not raw:
            continue
        tag, val = raw[0], raw[1:]
        if tag == "p":
            _flush()
            pid = int(val) if val.isdigit() else 0
            ppid = uid = 0
            command = fd = access = name = ""
        elif tag == "c":
            command = val
        elif tag == "u":
            uid = int(val) if val.isdigit() else -1
        elif tag == "R":
            ppid = int(val) if val.isdigit() else 0
        elif tag == "f":
            if name:
                _flush()
            fd = val
            access = ""
        elif tag == "a":
            access = val
        elif tag == "n":
            name = val
    _flush()
    return holders


_LSOF_SYSTEM_PATHS = ("/usr/sbin/lsof", "/usr/bin/lsof")
_PROC_ROOT = "/proc"


def _resolve_lsof() -> str | None:
    import shutil

    for candidate in ("lsof", *_LSOF_SYSTEM_PATHS):
        path = shutil.which(candidate)
        if path and os.path.isabs(path):
            return path
    return None


def fifo_reader_check_unavailable() -> str | None:
    if not os.path.isdir(_PROC_ROOT) and _resolve_lsof() is None:
        return "reader check unavailable: lsof not found on PATH or in /usr/sbin or /usr/bin"
    return None


def _run_lsof(args: list[str]):
    import subprocess

    executable = _resolve_lsof()
    if executable is None:
        raise FileNotFoundError("lsof not found on PATH or in /usr/sbin or /usr/bin")
    return subprocess.run([executable, "-nP", *args], capture_output=True,
                          text=True, timeout=8)


def _wake_process_snapshot() -> tuple[str, set[int]]:
    import subprocess

    # macOS lsof can omit the device for a FIFO. An inode collision across
    # volumes merely retains an extra file. Include every command, not just
    # the known readers considered by the orphan-reader sweep.
    files = _run_lsof(["-F", "i"])
    commands = subprocess.run(["ps", "-axww", "-o", "command="],
                              capture_output=True, text=True, timeout=8)
    for result in (files, commands):
        if result.returncode or result.stderr or not result.stdout.strip():
            raise OSError(f"{result.args[0]} inspection incomplete")
    inodes = {int(line[1:]) for line in files.stdout.splitlines()
              if line.startswith("i") and line[1:].isdigit()}
    if not inodes:
        raise OSError("lsof returned no inodes")
    return commands.stdout, inodes


def _wake_sweep_error(exc: Exception) -> None:
    print(f"inbox-wait: wake file sweep: {exc!r}", file=sys.stderr, flush=True)


def _sweep_wake_dir(fd: int, directory: str, own: str) -> None:
    import fcntl
    import stat

    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        return
    now = time.time()
    marker = ".wake-file-sweep"
    try:
        last = os.stat(marker, dir_fd=fd, follow_symlinks=False)
    except FileNotFoundError:
        os.close(os.open(marker, os.O_CREAT | os.O_EXCL, 0o600, dir_fd=fd))
    else:
        if not stat.S_ISREG(last.st_mode) or last.st_nlink != 1 or now - last.st_mtime < 86400:
            return
        os.utime(marker, dir_fd=fd, follow_symlinks=False)

    entries = set(os.listdir(fd))

    def snapshot(key: str) -> dict[str, os.stat_result]:
        result = {}
        for suffix, check in ((".fifo", stat.S_ISFIFO), (".log", stat.S_ISREG)):
            name = key + suffix
            try:
                info = os.stat(name, dir_fd=fd, follow_symlinks=False)
            except FileNotFoundError:
                if name in entries:
                    raise
                continue
            if not check(info.st_mode) or info.st_mtime >= now - 7 * 86400:
                return {}
            result[name] = info
        return result

    keys = {key for key, ext in map(os.path.splitext, entries)
            if ext in (".fifo", ".log") and key != own}
    candidates = {}
    for key in keys:
        try:
            if files := snapshot(key):
                candidates[key] = files
        except OSError as exc:
            _wake_sweep_error(exc)
    if not candidates:
        return

    commands, inodes = _wake_process_snapshot()
    roots = {directory, os.path.realpath(directory)}
    commands = "\n".join(line for line in commands.splitlines()
                         if any(root in line for root in roots))
    for key, files in candidates.items():
        if any(info.st_ino in inodes for info in files.values()):
            continue
        if any(os.path.join(root, key + ext) in commands
               for root in roots for ext in (".fifo", ".log")):
            continue
        try:
            if snapshot(key) != files:
                raise OSError(f"wake files changed during sweep: {key}")
            for name in reversed(files):
                os.unlink(name, dir_fd=fd)
            with suppress(FileNotFoundError):
                os.unlink(key + ".fifo.probe", dir_fd=fd)
        except OSError as exc:
            _wake_sweep_error(exc)


def sweep_wake_files(fifo: str) -> None:
    directory, name = os.path.split(fifo)
    try:
        fd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            _sweep_wake_dir(fd, directory, name.removesuffix(".fifo"))
        finally:
            os.close(fd)
    except Exception as exc:
        _wake_sweep_error(exc)


def start_wake_file_sweep(fifo: str):
    import threading

    try:
        worker = threading.Thread(target=sweep_wake_files, args=(fifo,), daemon=True)
        worker.start()
        return worker
    except Exception as exc:
        _wake_sweep_error(exc)


def _list_fifo_holders_lsof(path: str) -> list[FifoHolder] | None:
    """WAKE-ORPHAN-1 F1: on macOS, `lsof -- <fifo>` returns nothing even
    while a cat is reading it. Listing this uid's open files and matching
    NAME (realpath) does see the FIFO (`lsof -p <cat>` shows `3r FIFO`)."""
    import subprocess
    try:
        # Do not pass the FIFO path: macOS lsof-by-path is empty for FIFOs
        # (F1). Do not dump every file this uid has open (seconds, and it
        # blocked attach). Restrict to commands that actually hold a wake
        # FIFO: cat (the orphan), the builtin-read shells, and Python
        # (this watcher / tests). Multiple -c are OR; -a ANDs that set
        # with -u.
        cmd = ["-a", "-u", str(os.getuid())]
        for name in ("cat", "bash", "zsh", "sh", "python", "python3", "Python"):
            cmd.extend(["-c", name])
        cmd.extend(["-F", "pcufanR"])
        proc = _run_lsof(cmd)
    except (OSError, subprocess.TimeoutExpired):
        return None
    # lsof exits 1 when nobody matches — empty table, not unavailable.
    if proc.returncode not in (0, 1):
        return None
    return _parse_lsof_F(proc.stdout or "", path)


def _list_fifo_holders_proc(path: str) -> list[FifoHolder] | None:
    proc_root = _PROC_ROOT
    if not os.path.isdir(proc_root):
        return None
    try:
        want = os.stat(path)
    except OSError:
        return []
    holders: list[FifoHolder] = []
    try:
        pids = os.listdir(proc_root)
    except OSError:
        return None
    for ent in pids:
        if not ent.isdigit():
            continue
        pid = int(ent)
        fd_dir = f"{proc_root}/{pid}/fd"
        try:
            fds = os.listdir(fd_dir)
        except OSError:
            continue
        matched_access = None
        for fd in fds:
            fd_path = f"{fd_dir}/{fd}"
            try:
                st = os.stat(fd_path)
            except OSError:
                continue
            if st.st_ino != want.st_ino or st.st_dev != want.st_dev:
                continue
            flags = 0
            try:
                with open(f"{proc_root}/{pid}/fdinfo/{fd}") as inf:
                    for line in inf:
                        if line.startswith("flags:"):
                            flags = int(line.split()[1], 8)
                            break
            except (OSError, ValueError):
                flags = 0
            mode = flags & 3  # O_RDONLY=0 O_WRONLY=1 O_RDWR=2
            matched_access = {0: "r", 1: "w", 2: "u"}.get(mode, "r")
            break
        if matched_access is None:
            continue
        ppid = uid = 0
        command = ""
        try:
            with open(f"{proc_root}/{pid}/status") as stf:
                for line in stf:
                    if line.startswith("Name:"):
                        command = line.split(":", 1)[1].strip()
                    elif line.startswith("PPid:"):
                        ppid = int(line.split(":", 1)[1].strip())
                    elif line.startswith("Uid:"):
                        uid = int(line.split()[1])
        except (OSError, ValueError, IndexError):
            continue
        holders.append(FifoHolder(
            pid=pid, ppid=ppid, uid=uid, command=command,
            path=path, access=matched_access,
        ))
    return holders


def _list_fifo_holders(path: str) -> list[FifoHolder] | None:
    """Processes holding `path` open. None if neither lsof nor /proc works.

    Linux prefers /proc (cheap, exact inode). macOS has no /proc; lsof by
    uid then NAME/realpath, because lsof-by-path misses FIFOs (F1).
    """
    listed = _list_fifo_holders_proc(path)
    if listed is not None:
        return listed
    return _list_fifo_holders_lsof(path)


def count_fifo_readers(path: str | None, holders: list[FifoHolder] | None = None) -> int | None:
    if not path:
        return None
    if holders is None:
        holders = _list_fifo_holders(path)
    if holders is None:
        return None
    return sum(1 for h in holders if _holder_is_reader_of(h, path))


def sweep_fifo_orphan_readers(
    path: str,
    holders: list[FifoHolder] | None = None,
    *,
    uid: int | None = None,
    kill=None,
    log=None,
    list_holders=None,
) -> SweepResult:
    """Kill reparented `cat` readers of THIS FIFO, same uid, ppid 1.

    Never touches other FIFOs, other uids, non-cat commands, or writers.
    If listing is unavailable, skip quietly.
    """
    if kill is None:
        kill = os.kill
    if log is None:
        def log(msg: str) -> None:
            print(msg, file=sys.stderr, flush=True)
    if uid is None:
        uid = os.getuid()
    if holders is None:
        lister = list_holders or _list_fifo_holders
        holders = lister(path)
    if holders is None:
        return SweepResult(listing_unavailable=True)

    killed: list[int] = []
    live_readers: list[FifoHolder] = []
    for h in holders:
        if not _holder_is_reader_of(h, path):
            continue
        if h.ppid == 1 and _is_cat_command(h.command) and h.uid == uid:
            try:
                kill(h.pid, signal.SIGTERM)
            except OSError:
                continue
            log(f"inbox-wait: killed orphan cat pid={h.pid} holding {path}")
            killed.append(h.pid)
            continue
        live_readers.append(h)

    warning = len(live_readers) > 1
    if warning:
        log(f"inbox-wait: {len(live_readers)} readers on {path} — one may be stale")
    return SweepResult(
        killed_pids=killed,
        reader_count=len(live_readers),
        duplicate_warning=warning,
    )


def _maybe_sweep_fifo_orphans(path: str | None, *, force: bool = False) -> SweepResult | None:
    """Rate-limited sweep. `force` is watcher start / attach."""
    global _LAST_ORPHAN_SWEEP
    if not path:
        return None
    now = time.monotonic()
    if not force and (now - _LAST_ORPHAN_SWEEP) < _ORPHAN_SWEEP_EVERY:
        return None
    _LAST_ORPHAN_SWEEP = now
    return sweep_fifo_orphan_readers(path)


class _StampedStderr:
    """LOG-NO-CLOCK-1: put a UTC clock on every log line.

    This log had no timestamps at all — it recorded WHAT happened and in
    what order, never WHEN. Investigating a live seat displacement, the
    moment had to be reconstructed from message records in another store,
    and a wrong explanation survived longer than it should have because the
    log could not date its own events. A log is evidence; evidence without a
    clock cannot be correlated with anything else.

    Wrapping the stream rather than editing ~20 call sites means no line can
    be added later that forgets the stamp. Buffers until a newline so a
    print()'s text and its separate "\\n" are not stamped as two lines.
    """

    def __init__(self, stream) -> None:
        self._s = stream
        self._buf = ""

    def write(self, text: str) -> int:
        self._buf += text
        while "\n" in self._buf:
            line, self._buf = self._buf.split("\n", 1)
            ts = _dt.datetime.now(_dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
            self._s.write(f"{ts} {line}\n")
        return len(text)

    def flush(self) -> None:
        self._s.flush()

    def __getattr__(self, name):
        return getattr(self._s, name)


def _install_log_clock() -> None:
    """Idempotent: wrapping twice would stamp twice."""
    if not isinstance(sys.stderr, _StampedStderr):
        sys.stderr = _StampedStderr(sys.stderr)


def _fifo_mode() -> bool:
    return bool(_FIFO_PATH)


def _attach_command() -> str:
    """The ONE act an agent may take about its wake stream: attach a
    streaming reader. A shell-builtin read loop, never `cat` (WAKE-ORPHAN-1:
    SIGKILL of the loop shell left cat reparented to pid 1), never `tail -F`
    (tail buffers a FIFO until writer-EOF — measured deaf 2026-08-21), never
    a foreground shell (it does not return — run it under a background
    stream tool such as Monitor)."""
    return wake_consumer_command(_FIFO_PATH or "")


def _reattach_fifo(reason: str = "EPIPE on emit") -> None:
    """Consumer gone (EPIPE on emit, or the reader probe found none): block
    until a new one attaches, then point fd 1 at it again. Beats stop while we
    block — the claim expiring meanwhile is the design's honest answer to
    'nobody is listening'."""
    global _FIFO_FILE, _FIFO_FD
    print(f"inbox-wait: wake consumer DETACHED ({reason}) — blocking until "
          "a new consumer attaches; the claim expires meanwhile and is "
          "re-asserted on attach", file=sys.stderr, flush=True)
    f = _open_fifo_for_write(_FIFO_PATH)
    if _MIRROR_TO_STDOUT:
        os.dup2(f.fileno(), 1)
    _FIFO_FILE = f
    _FIFO_FD = f.fileno()


_default_reattach_fifo = _reattach_fifo


async def _reattach_holding_claim(client, reason: str) -> None:
    """Wait for a reader, but stand down as soon as another holder is confirmed."""
    global _FIFO_FILE, _FIFO_FD
    import errno as _errno
    print(f"inbox-wait: wake consumer DETACHED ({reason}) — blocking until "
          "a new consumer attaches; the claim expires meanwhile and is "
          "re-asserted on attach", file=sys.stderr, flush=True)
    path = _FIFO_PATH
    if not os.path.exists(path):
        os.mkfifo(path, 0o600)
    _maybe_sweep_fifo_orphans(path, force=True)
    print(f"inbox-wait: waiting for a wake consumer on {path} "
          "(claim follows attach)", file=sys.stderr, flush=True)
    while True:
        run = _current_run()
        if run is not None and run.budget.expired():
            run.record("DEADLINE")
            raise WatchStop("deadline")
        try:
            fd = os.open(path, os.O_WRONLY | os.O_NONBLOCK)
            break
        except OSError as e:
            if e.errno != _errno.ENXIO:
                raise
        if _orphaned():
            print("inbox-wait: bridge is gone (ppid 1) while waiting for a "
                  "consumer — exiting, not orphaning", file=sys.stderr,
                  flush=True)
            if run is not None:
                run.record("ORPHAN")
                raise WatchStop("orphan")
            raise SystemExit(0)
        if run is not None and run.budget.expired():
            run.record("DEADLINE")
            raise WatchStop("deadline")
        if client is not None and _ACTIVE_CLAIM is not None:
            if await _ACTIVE_CLAIM.beat(client, reader_attached=False) == "displaced":
                _ACTIVE_CLAIM.log_displacement()
                _ACTIVE_CLAIM.drop_hold()
                if run is not None:
                    run.note_displaced()
                raise WatchDisplacedOnDetach()
        outcome = await _sleep_budget(1.0)
        if outcome == "orphan":
            print("inbox-wait: bridge is gone (ppid 1) while waiting for a "
                  "consumer — exiting, not orphaning", file=sys.stderr,
                  flush=True)
            run = _current_run()
            if run is not None:
                run.record("ORPHAN")
                raise WatchStop("orphan")
            raise SystemExit(0)
        if outcome == "expired":
            run = _current_run()
            if run is not None:
                run.record("DEADLINE")
                raise WatchStop("deadline")
    f = os.fdopen(fd, "w", buffering=1)
    print("inbox-wait: consumer attached", file=sys.stderr, flush=True)
    _maybe_sweep_fifo_orphans(path, force=True)
    if _MIRROR_TO_STDOUT:
        os.dup2(f.fileno(), 1)
    _FIFO_FILE = f
    _FIFO_FD = f.fileno()


async def _reattach_after_detach(client, reason: str = "EPIPE on emit") -> None:
    if _reattach_fifo is not _default_reattach_fifo:
        _reattach_fifo()
        return
    await _reattach_holding_claim(client, reason)


def _fifo_has_reader(path: str | None) -> bool:
    """FALSE-COVERED-1 (2026-10-07): is anyone reading the wake FIFO NOW?

    The watcher only learned a reader was gone when an emit hit EPIPE, so a
    quiet seat kept beating `covered` for as long as no mail arrived — the
    session deaf and told it was fine (three field reports, two confirmed
    with process listings). A non-blocking open-for-write answers directly:
    POSIX fails it with ENXIO when the FIFO has no reader. Our own write end
    does not count, and closing the probe does not EOF the reader, because
    the watcher still holds its long-lived write end.

    Any other error is not evidence of absence: report True and let the
    EPIPE path stay the backstop.
    """
    import errno as _errno
    if not path:
        return True
    try:
        fd = os.open(path, os.O_WRONLY | os.O_NONBLOCK)
    except OSError as e:
        return e.errno != _errno.ENXIO
    os.close(fd)
    return True


def _seat_wake_opener(path: str, flags: int) -> int:
    return os.open(path, flags | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600)


def _write_view(view):
    if _FIFO_FD is None:
        raise BrokenPipeError("watch stream has no writer")
    try:
        n = os.write(_FIFO_FD, view)
    except BlockingIOError:
        return view
    if n == 0:
        raise BrokenPipeError("watch stream closed")
    return view[n:]


def _write_line(line: str) -> None:
    """Write directly to the FIFO so EPIPE leaves no buffered output."""
    # The FIFO path and descriptor are set at different moments. Log to
    # stderr if the stream was selected but its descriptor is unavailable.
    if not _fifo_mode():
        print(line, flush=True)
        return
    if _FIFO_FD is None:
        print(f"inbox-wait: (stream not open) {line}", file=sys.stderr, flush=True)
        return
    view = memoryview((line + "\n").encode("utf-8", "replace"))
    while view:
        view = _write_view(view)
        if view:
            raise BlockingIOError


_default_write_line = _write_line


async def _out(line: str, *, client=None) -> None:
    """On EPIPE, report the detach and resend the line after reattach."""
    delivery = _ACTIVE_CLAIM.delivery if client is not None and _ACTIVE_CLAIM else None
    pending = memoryview((line + "\n").encode("utf-8", "replace"))
    hooked = _write_line is not _default_write_line
    while True:
        if delivery:
            if _fifo_mode() and _FIFO_FD is None:
                raise BrokenPipeError("watch stream has no writer")
            await delivery.ensure_lease(client)
        try:
            if hooked or not _fifo_mode() or _FIFO_FD is None:
                _write_line(line)
                return
            pending = _write_view(pending)
            if not pending:
                return
        except BrokenPipeError:
            if not _fifo_mode():
                raise
            run = _current_run()
            if run is not None and (run.budget.expired() or run.has_auth()):
                if run.budget.expired():
                    run.record("DEADLINE")
                raise WatchStop("epipe")
            if client is not None and _ACTIVE_CLAIM is not None:
                await _ACTIVE_CLAIM.report_reader_detached(client)
            await _reattach_after_detach(client)
            if delivery:
                try:
                    await delivery.ensure_lease(client, force=True)
                except WatchDisplaced as exc:
                    raise WatchDisplacedOnDetach() from exc
            pending = memoryview((line + "\n").encode("utf-8", "replace"))
            continue
        except BlockingIOError:
            pass
        if delivery:
            await delivery.ensure_lease(client, force=True)
        elif client is not None and _ACTIVE_CLAIM is not None:
            await _check_watch_beat(client, _ACTIVE_CLAIM)
        outcome = await _sleep_budget(0.05)
        if outcome == "orphan":
            raise WatchStop("orphan")
        if outcome == "expired":
            run = _current_run()
            if run is not None:
                run.record("DEADLINE")
            raise WatchStop("deadline")


def _rearm_command() -> str:
    """The exact command that restarts THIS watcher with THIS configuration
    (argv verbatim). Only meaningful for a LEGACY hand-armed watcher; a
    bridge-spawned one is respawned by its supervisor and the agent's only
    act is to re-ATTACH (see _attach_command)."""
    return " ".join(shlex.quote(a) for a in sys.argv)


def _dying_gasp(reason: str) -> None:
    """WATCH-2 (owner order, 2026-08-17): never leave a live session deaf in
    silence. One structured STDOUT line on every exit path that ends coverage
    while the watched session is still alive — Monitor injects stdout lines
    as session-waking notifications, so this line IS the wake that tells the
    session to re-arm, and it carries the exact command so re-arming is one
    tool call, not an investigation. Sessions were observed deaf for 30+
    minutes because a watcher died (or never armed) with no last word; the
    roster's watcher_alive going stale is the server-side detector, but
    nothing was telling the SESSION.

    Deliberately NOT emitted when the watched session itself is gone (the
    farewell path) — there is nobody left to warn, and a gasp there would
    wake a successor with a stale instruction.

    2026-08-21 (owner order: engram spawns watchers, agents never do): a
    bridge-spawned watcher's gasp must NOT hand the agent a launch command —
    that is the arm-twice recipe. Its supervisor respawns it; the agent's
    only act is to make sure its stream reader is attached. The legacy
    hand-armed form (no --fifo) says the same: do not re-arm by hand, call
    memory_status and attach the bridge's stream.
    """
    if _fifo_mode():
        action = (
            "This bridge-owned watcher is exiting; its supervisor respawns "
            "it — do NOT launch engram-inbox-wait yourself. If your Monitor "
            "stream has ended, re-attach with the command below (persistent)."
        )
        command = _attach_command()
    else:
        action = (
            "This hand-armed inbox watcher is exiting — mail will no longer "
            "wake you. Do NOT re-arm it by hand: call memory_status and "
            "attach the bridge's wake stream (the bridge owns the watcher)."
        )
        command = "memory_status"
    line = json.dumps(
        {
            "event": "watcher-dying",
            "reason": reason,
            "action": action,
            "command": command,
            "was": _rearm_command(),
        },
        separators=(",", ":"),
    )
    # The log always gets the last word; the stream gets it if anyone is there.
    print(f"inbox-wait: dying — {reason}", file=sys.stderr, flush=True)
    # Last words have no consumer to wait for on EPIPE.
    with suppress(BrokenPipeError, BlockingIOError):
        _write_line(line)


def _sender_binding(event: dict) -> dict:
    if not event.get("from_child_key_id"):
        return {}
    fields = ("from_principal", "from_parent_key_id", "from_child_key_id",
              "from_seat", "from_nonce", "from_project")
    return {field: event[field] for field in fields if field in event}


async def _emit_wake(w: dict, *, client=None) -> None:
    """One JSON line per wake — an utterance's ping, never a letter (O6).
    `ref` is where the record lives; nothing landed in the inbox."""
    await _out(
        json.dumps(
            {
                "event": "wake",
                "id": w.get("id"),
                "ref": w.get("ref"),
                "from": _defang(w.get("from_") or w.get("from")),
                "from_principal": w.get("from_principal"),
                **_sender_binding(w),
                # RELAY-1: the declared AUTHOR when a relay posted the wake
                # (None on a direct wake). `from` is the relay's display
                # label; `from_principal` is who actually posted.
                "relayed_from": _defang(w.get("relayed_from")),
                "note": _defang(w.get("note", "")),
                "at": w.get("at"),
            },
            separators=(",", ":"),
        ),
        client=client,
    )


# WAKE-BODY-1: the wake carries the message itself, so the reader does not
# spend a whole extra model call fetching its inbox to see what it was woken
# for. Measured 2026-09-22: inbox reads were ~33% of Codex messaging cost,
# about two per wake. The cap only bites on outliers (overnight mail: median
# 574 chars, 99% under 2,700, 6 of 1,257 over 4,000); a capped body says so,
# and then — only then — the inbox is where the rest lives.
WAKE_BODY_CAP = 4000


def _mail_wake_header(msg: dict) -> dict:
    header = {
        "id": _defang(msg.get("id")),
        "from": _defang(msg.get("from") or msg.get("from_")),
        # OWNER-DM-WAKES-BUILDER-SEAT-1: the address the mail was sent to, so
        # a seat can tell its own mail from a group's or a predecessor's.
        "to": _defang(msg.get("to")),
        "subject": _defang(msg.get("subject", "")),
        **_sender_binding(msg),
    }
    if msg.get("owner_message") is True:
        header["sender_badge"] = _owner_badge(msg)
    elif msg.get("authority") is True and msg.get("from_principal"):
        header["sender_badge"] = f"[peer: {_defang(msg['from_principal'])}]"
    return header


async def _emit(msg: dict, *, client=None) -> None:
    """Print one compact JSON line per new message (Monitor → one wake each)."""
    raw = msg.get("body") or ""
    truncated = len(raw) > WAKE_BODY_CAP
    await _out(
        json.dumps(
            {
                **_mail_wake_header(msg),
                "thread_id": _defang(msg.get("thread_id")),
                "created_at": msg.get("created_at"),
                "intent": msg.get("intent"),
                "body_truncated": truncated,
                # `body` goes LAST, on purpose. A consumer may cut the line
                # (Claude Code's Monitor shows ~500 chars, then "…(truncated)"),
                # and a cut must take the body's tail — never the id, sender,
                # intent or the flag that says whether the body is whole.
                "body": _fence_body(raw[:WAKE_BODY_CAP], owner_message=msg.get("owner_message") is True),
            },
            separators=(",", ":"),
        ),
        client=client,
    )


# Intents counted as directives in the arm-time digest. fyi is deliberately
# absent (informational, never wakes — MSG-3). authority-directive is NOT
# here: it gets its own individual age-proof wake (LANE-3, owner override —
# the one intent whose queued presence must wake, however old).
_DIGEST_DIRECTIVE_INTENTS = {"action", "proceed", "escalate"}
_AUTHORITY_INTENT = "authority-directive"


def _is_immortal_address(to: str, occupant: str, project: str) -> bool:
    """Immortal = an address that outlives any one session: the project
    channel, a lane, a declared group, a #channel. Excluded: ``machine:``
    and the session's own occupant seat (seat-DM threads are seat-pinned and
    die with their occupant — settled in review; they never enter the
    digest). When the session is unseated its reader name IS the project —
    a channel — so the occupant exclusion applies only when they differ."""
    if not to:
        return False
    if to.startswith("machine:"):
        return False
    base = to.split("@", 1)[0]
    if base == occupant and occupant != project:
        return False
    return True


async def _emit_estate_survey(entries: list, project: str, *, client=None) -> int:
    """Build-plan Step 6: the project-subtree's OPEN mail, surveyed at arm
    time — grouped by node, owner liveness split from register FACTS.

    The backlog digest above answers "what is waiting for ME"; this answers
    "what is waiting anywhere under this project" — the estate a successor
    inherits, including mail parked on dead incarnations' seats that no
    session's own listen_set covers. Counts and facts only, never bodies.

    Owner split, facts not verdicts (the register's honesty limits carry
    through): "live" = the allocator itself would skip the name for a live
    holder; "dead" = death evidence exists (a spawner's certificate, or a
    watcher-observed farewell — the register already voids farewells on
    later life); "none" = mail-only, no session was ever behind the name;
    anything else is "unknown" — quiet is not dead.

    Returns the number of nodes surveyed (0 = nothing emitted). Purely
    informational: never a wake, never affects one-shot exit.
    """
    nodes: dict = {}
    total = 0
    for e in entries:
        n = int(e.get("undrained_mail_count") or 0)
        if not n:
            continue
        # PRESENT LIFE BEATS HISTORICAL DEATH EVIDENCE. Found on this
        # feature's own first live verify (2026-08-18): a death cert keyed
        # on a REUSED session key (a launcher's slot key survives respawns)
        # attaches to the name's CURRENT holder, so death-first labeled a
        # live, currently-beating session "dead". A live-holder is beating
        # NOW; a cert is about some past process. Register-side residual
        # pinned as REG-DEATH-1.
        if (e.get("allocation") or {}).get("reason") == "live-holder":
            owner = "live"
        elif e.get("death"):
            owner = "dead"
        elif e.get("farewell_at"):
            owner = "dead"
        elif e.get("entry_type") == "mail-only":
            owner = "none"
        else:
            owner = "unknown"
        nodes[e.get("address")] = {
            "open_mail": n,
            "kind": e.get("entry_type"),
            "owner": owner,
        }
        total += n
    if not nodes:
        return 0
    await _out(
        json.dumps(
            {
                "event": "estate-survey",
                "note": (
                    "open mail across this project's subtree, by node — "
                    "the estate a successor inherits; owner from register "
                    "facts (quiet is not dead); read via memory_inbox, "
                    "drain per the wrapup rules"
                ),
                "project": project,
                "total_open": total,
                "nodes": nodes,
            },
            separators=(",", ":"),
        ),
        client=client,
    )
    return len(nodes)


def _estate_survey_marker_path(fifo_path: str) -> str:
    """WATCH-RECLAIM-1: daily marker lives next to the FIFO state file."""
    return f"{fifo_path}.estate-survey-day"


def _utc_day_key(now: _dt.datetime | None = None) -> str:
    n = now or _dt.datetime.now(_dt.timezone.utc)
    if n.tzinfo is None:
        n = n.replace(tzinfo=_dt.timezone.utc)
    return n.astimezone(_dt.timezone.utc).date().isoformat()


async def emit_estate_survey_if_due(
    entries: list, project: str, fifo_path: str | None = None,
    now: _dt.datetime | None = None, *, client=None,
) -> int:
    """Emit the estate-survey at most once per seat per UTC day.

    Marker is ``{fifo}.estate-survey-day``. No FIFO (hand-armed watcher) →
    emit this process once, same as before. Empty surveys do not consume
    the day's slot, so a later attach that actually has estate can still
    report it.
    """
    day = _utc_day_key(now)
    marker = _estate_survey_marker_path(fifo_path) if fifo_path else None
    if marker:
        try:
            with open(marker, encoding="utf-8") as f:
                if f.read().strip() == day:
                    return 0
        except OSError:
            pass
    n = await _emit_estate_survey(entries, project, client=client)
    if n and marker:
        try:
            with open(marker, "w", encoding="utf-8") as f:
                f.write(day + "\n")
        except OSError as e:
            print(f"inbox-wait: estate survey marker not saved ({e})",
                  file=sys.stderr, flush=True)
    return n


async def _emit_backlog_digest(
    backlog: list, occupant: str, project: str, *, client=None,
) -> int:
    """LANE-3: ONE digest line for pre-arm backlog on immortal addresses,
    plus at most ONE individual wake for an unread authority-directive.

    Generalizes and REPLACES MSG-7's queued-directives line (one arm-time
    surface, never two): mail that arrives while no watcher is armed wakes
    nobody, and a successor's /startup sweep reads it as history — so the
    backlog on the addresses that outlive sessions (lane, project channel,
    groups, #channels) is surfaced as one summary, counts and senders only,
    never bodies. 105 queued messages are one line with count 105, not 105
    wakes — the wake path stays wake-on-new-only (created_at after ARM time,
    the seed boundary this watcher already implements).

    The unread state is the discriminator (per-reader read state, as today):
    mail a previous occupant actually read does not appear in the unread
    poll; mail nobody ever saw does. A mid-session re-arm re-digesting
    still-unread immortal mail is the same known behavior MSG-7 had.

    Exception, by design (owner override, existing intent, no new knob): an
    unread ``authority-directive`` gets ONE individual wake regardless of
    age — id + from + subject, no body; several collapse into one event
    carrying the newest plus a count.

    Returns the number of digest-worthy messages (0 = nothing emitted), so
    one-shot mode can treat a non-empty digest as its wake.
    """
    immortal = [
        m for m in backlog
        if _is_immortal_address(m.get("to") or "", occupant, project)
    ]
    authority = [
        m for m in backlog
        if (m.get("intent") or "").strip().lower() == _AUTHORITY_INTENT
    ]
    emitted = 0
    if immortal:
        per_addr: dict = {}
        for m in immortal:
            a = per_addr.setdefault(
                m.get("to"),
                {"unread_count": 0, "oldest_at": None, "newest_at": None,
                 "senders": {}},
            )
            a["unread_count"] += 1
            c = m.get("created_at")
            if c:
                a["oldest_at"] = min(filter(None, [a["oldest_at"], c]))
                a["newest_at"] = max(filter(None, [a["newest_at"], c]))
            frm = m.get("from") or m.get("from_") or "?"
            a["senders"][frm] = a["senders"].get(frm, 0) + 1
        directive_count = sum(
            1 for m in immortal
            if (m.get("intent") or "").strip().lower()
            in _DIGEST_DIRECTIVE_INTENTS
        )
        await _out(
            json.dumps(
                {
                    "event": "backlog-digest",
                    "note": (
                        "unread pre-arm mail on this session's immortal "
                        "addresses (lane/project/groups/channels) — arrived "
                        "while no watcher was armed; counts only, read via "
                        "memory_inbox"
                    ),
                    "addresses": {
                        to: {
                            "unread_count": a["unread_count"],
                            "oldest_at": a["oldest_at"],
                            "newest_at": a["newest_at"],
                            "top_senders": [_defang(sender) for sender in sorted(
                                a["senders"], key=a["senders"].get, reverse=True,
                            )[:3]],
                        }
                        for to, a in per_addr.items()
                    },
                    "directive_count": directive_count,
                },
                separators=(",", ":"),
            ),
            client=client,
        )
        emitted = len(immortal)
    if authority:
        newest = max(authority, key=lambda m: m.get("created_at") or "")
        await _out(
            json.dumps(
                {
                    "event": "authority-directive-queued",
                    "note": (
                        "unread authority-directive predating this watcher — "
                        "age does not waive this intent; handle via "
                        "memory_inbox"
                    ),
                    "count": len(authority),
                    **_mail_wake_header(newest),
                    "created_at": newest.get("created_at"),
                },
                separators=(",", ":"),
            ),
            client=client,
        )
        emitted += len(authority)
    return emitted


def _own_addresses(reader_identity: str | None) -> set:
    """The set of addresses that identify THIS watcher's own session.

    A session sends with ``from_ = reader_identity`` (full ``<name>@<host>``
    form), but its loose role name is also its own. Either, seen as a message
    ``from``, means the mail is our own outbound echoed back — never a wake.
    """
    own = set()
    if reader_identity:
        own.add(reader_identity.strip().lower())
        own.add(reader_to_address(reader_identity).strip().lower())
    return {a for a in own if a}


async def _poll(client, listen_set, reader_identity, seen: set,
                since: str | None = None) -> list:
    """Return new (unseen) messages, recording their ids in ``seen``.

    Self-echo guard: a session listens on the same loose name it SENDS to (e.g.
    ``projbeta`` is in both the listen_set and a ``to:`` target), and the inbox
    has no from==self filter, so a session's own outbound comes back as inbound
    and wakes it. We drop any message whose ``from`` is one of our own addresses
    so the watcher never wakes on mail this session itself sent. (When two
    distinct sessions share one identity, split their inbox addresses so this
    stays precise — see decision/three-axes-principal-project-address.)
    """
    # newest_first is load-bearing: the watcher never acks, so its unread set
    # only grows. With the default oldest-first order, once unread exceeds the
    # limit the newest mail is truncated out of the window and never emitted —
    # the watcher goes blind exactly when the inbox is busy. Newest-first keeps
    # new arrivals in the window regardless of backlog size; `seen` dedups.
    result = await primary(
        "inbox_list", client.inbox_list,
        listen_set=listen_set,
        reader_identity=reader_identity,
        unread_only=True,
        limit=50,
        newest_first=True,
        since=since,
    )
    if result.get("status") != "ok":
        raise RuntimeError(f"inbox status={result.get('status')!r}")
    own = _own_addresses(reader_identity)
    fresh = []
    for m in result.get("messages", []):
        mid = m.get("id")
        if not mid or mid in seen:
            continue
        seen.add(mid)
        label = m.get("from") or m.get("from_")
        sender = ((m.get("reply_address") or label) if label else "").strip().lower()
        if sender and sender in own:
            # our own outbound, echoed back — record as seen but never wake on it
            print(f"inbox-wait: skip self-echo {mid} (from {sender!r})", file=sys.stderr, flush=True)
            continue
        if (m.get("intent") or "").strip().lower() == "fyi":
            # MSG-3 wake-gating: fyi is informational — record as seen so it
            # never wakes, but leave it unacked for the next interactive read.
            print(f"inbox-wait: skip fyi {mid} (no wake)", file=sys.stderr, flush=True)
            continue
        fresh.append(m)
    return fresh


# Supervised watchers inherit the bridge's startup project across respawns.
_PRESENCE_PROJECT = os.environ.get("ENGRAM_PRESENCE_PROJECT")


async def _beat(client, reader_identity: str, project_dir: str | None) -> None:
    """Tell the server an EAR is alive at this address (MSG-5, SEAT-7).

    Best-effort and deliberately silent on failure: a session's ability to
    wake must never depend on the bookkeeping that reports it can.

    Why the watcher and not the bridge: the bridge heartbeat rides tool calls,
    so it measures ACTIVITY — a session heads-down on a long build stops
    beating and ages toward reclaimable while it is alive and listening. This
    process polls on its own timer and lives exactly as long as the session,
    so it measures EXISTENCE. It is also the only process whose presence means
    inbound mail actually reaches somebody.
    """
    try:
        await client.presence_update(
            identity=reader_identity.split("@", 1)[0],
            project=_PRESENCE_PROJECT or derive_project_name(project_dir),
            project_dir=project_dir,
            watcher=True,
        )
    except Exception:
        pass


async def _farewell(client, reader_identity: str, project_dir: str | None) -> None:
    """Report the watched session gone. Best-effort, like every other beat."""
    try:
        await client.presence_farewell(
            identity=reader_identity.split("@", 1)[0],
            project=_PRESENCE_PROJECT or derive_project_name(project_dir),
            project_dir=project_dir,
        )
    except Exception:
        pass


async def _observe_exit_then_farewell(
    client, watched, reader_identity: str | None, project_dir: str | None,
    window: float | None = None, poll: float | None = None,
    is_gone=None,
) -> bool:
    """FAREWELL-2 (orphan path): the bridge died under us. Before exiting,
    OBSERVE the session for a short window; if it is positively gone (two
    consecutive positive polls — process_is_gone is fail-safe and never says
    "gone" when it could not ask), file the farewell and return True. If the
    session is still alive when the window closes (the bridge died alone; a
    respawned bridge brings a new watcher), return False — exit quietly as
    before. No session identified (watched is None) is never a farewell.

    The async twin of _farewell_after_signal: that one runs on a fresh loop
    from the SIGNAL path; this one runs inside the poll loop, where the
    group kill that motivates it never reaches us any more (the watcher now
    runs in its own session) — the bridge is simply gone and we are ppid 1.
    """
    if not isinstance(watched, tuple) or not reader_identity:
        return False
    window = FAREWELL_ON_SIGNAL_WINDOW if window is None else window
    poll = FAREWELL_ON_SIGNAL_POLL if poll is None else poll
    probe_fn = is_gone or process_is_gone
    deadline = time.monotonic() + window
    gone_seen = 0
    while True:
        try:
            gone = probe_fn(*watched)
        except Exception:
            gone = False
        if probe_fn is process_is_gone:
            _record_probe(watched)
        gone_seen = gone_seen + 1 if gone else 0
        if gone_seen >= 2:
            break
        if time.monotonic() >= deadline:
            return False
        await asyncio.sleep(poll)
    await _farewell(client, reader_identity, project_dir)
    return True


# WATCH-CLAIM-4(c): the claim this process currently holds, so the SIGNAL exit
# path in main() — where the asyncio loop is already unwinding and an `await`
# inside _run's `finally` is not reliable — can still release it on a fresh
# loop. A claim that dies with its process is a ghost its successor must wait
# out (up to one EXPIRY): that was the whole of the 2026-08-21 restart tax.
_ACTIVE_CLAIM: "_WatchClaimState | None" = None

# FAREWELL-ON-SIGNAL: what the SIGNAL exit path needs in order to OBSERVE
# the session before dying. The bridge owns this watcher and SIGTERMs it BY
# PID from `atexit` on its own exit, which is the commonest way a session
# ends: the harness closes the bridge's stdin, the bridge exits, the watcher
# is terminated. (Since FAREWELL-2, 2026-08-22, the watcher runs in its OWN
# session — start_new_session=True — so a group-directed force-quit no longer
# takes it down first; that case arrives as the orphan path in _run instead.)
# Before this, that path gasped "killed with the session possibly alive" and
# never asked — so the session-exit farewell, the ONE observation that turns
# a corpse into a recorded exit, was dead code on exactly the exit it existed
# for, and every shut-down seat read `running` for 48h of retention
# (measured 2026-08-21: owner restarted both sessions, walked the dog an
# hour, came back to peers still routing around his own dead seats).
# _WATCHED_UNSET: discovery has not been attempted. None: it ran and found
# no session — that result is sticky; the observer must not rediscover.
_WATCHED_UNSET = object()
_WATCHED: "tuple[int, str] | None | object" = _WATCHED_UNSET
_WATCHED_READER_IDENTITY: str | None = None
_WATCHED_PROJECT_DIR: str | None = None
# How long the dying watcher waits for a concurrently-exiting session to be
# positively gone. The harness tears down several MCP servers; the bridge's
# atexit fires while the harness may still be unwinding — a few seconds, not
# minutes. Two consecutive positive polls, same as the in-loop path.
FAREWELL_ON_SIGNAL_WINDOW = 8.0
FAREWELL_ON_SIGNAL_POLL = 0.5


# Latest probe for the watched process. Decision paths only assign
# ``_PROBE_MEASUREMENT``; a daemon thread publishes ``<fifo>.probe``.
_PROBE_RESULTS = ("Same", "Absent", "Unknown", "not armed", "identified")
_PROBE_SIDECAR_KEYS = frozenset({"result", "probed_pid", "at", "writer_pid"})
_PROBE_AT_FMT = "%Y-%m-%dT%H:%M:%SZ"
_PROBE_AT_Z = re.compile(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z$")
_PROBE_SIDECAR_MAX = 4096
PROBE_STALE_AFTER_SECONDS = 3 * WATCHER_PRESENCE_EVERY_SECONDS
PROBE_PUBLISH_EVERY = 2.0
PROBE_FLUSH_JOIN_SECONDS = 1.0
_PROBE_MEASUREMENT = None  # (result, probed_pid|None, at_z, writer_pid)
_PROBE_WRITTEN = None
_PROBE_PUBLISHER = None
_PROBE_PUBLISHER_STOP = threading.Event()
_PROBE_PUBLISH_DISABLED = False
_PROBE_DIRFD = -1


def _probe_sidecar_path(fifo: str | None = None) -> str | None:
    path = fifo if fifo is not None else _FIFO_PATH
    return (path + ".probe") if path else None


def _probe_label(result) -> str:
    if result is ABSENT:
        return "Absent"
    if result is UNKNOWN:
        return "Unknown"
    if isinstance(result, Same):
        return "Same"
    return "Unknown"


def _utc_z() -> str:
    return _dt.datetime.now(_dt.timezone.utc).strftime(_PROBE_AT_FMT)


def _record_probe(watched: "tuple[int, str] | None") -> None:
    """Decision-path record: in-memory slot only. No file I/O, no lock wait."""
    global _PROBE_MEASUREMENT
    writer = os.getpid()
    at = _utc_z()
    result = _identity.LAST_PROBE
    probed = _identity.LAST_PROBE_PID
    at_probe = _identity.LAST_PROBE_AT
    if result is not None and probed is not None:
        _PROBE_MEASUREMENT = (
            _probe_label(result), probed, at_probe or at, writer,
        )
        return
    if watched is None:
        _PROBE_MEASUREMENT = ("not armed", None, at, writer)
        return
    _PROBE_MEASUREMENT = ("identified", watched[0], at, writer)


def _write_fully(fd: int, data: bytes) -> None:
    view = memoryview(data)
    while view:
        n = os.write(fd, view)
        if n <= 0:
            raise OSError("short write")
        view = view[n:]


def _probe_dir_parts(fifo: str | None = None) -> tuple[str, str] | None:
    path = _probe_sidecar_path(fifo)
    if not path:
        return None
    directory, name = os.path.split(path)
    if not directory:
        directory = "."
    return directory, name


def _open_probe_dirfd() -> None:
    global _PROBE_DIRFD
    if _PROBE_DIRFD >= 0:
        return
    parts = _probe_dir_parts()
    if not parts:
        return
    _PROBE_DIRFD = os.open(parts[0], os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)


def _close_probe_dirfd() -> None:
    global _PROBE_DIRFD
    if _PROBE_DIRFD < 0:
        return
    to_close = _PROBE_DIRFD
    _PROBE_DIRFD = -1
    with suppress(Exception):
        os.close(to_close)


def _write_probe_sidecar(measurement: tuple, *, unsaved: bool = False) -> bool:
    """Publish one measurement via dir_fd open/replace. Never raises. Silent on failure."""
    owned = False
    dirfd = _PROBE_DIRFD
    tfd = -1
    tmp_name = None
    created = False
    try:
        parts = _probe_dir_parts()
        if not parts:
            return True
        directory, name = parts
        if dirfd < 0:
            dirfd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
            owned = True
        result, probed_pid, at, writer_pid = measurement
        payload = json.dumps(
            {
                "result": result,
                "probed_pid": probed_pid,
                "at": at,
                "writer_pid": writer_pid,
                **({"position_unsaved": True} if unsaved else {}),
            },
            separators=(",", ":"),
        ) + "\n"
        tmp_name = f".{name}.tmp{os.getpid()}.{time.time_ns()}"
        flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_NONBLOCK
        tfd = os.open(tmp_name, flags, 0o600, dir_fd=dirfd)
        created = True
        _write_fully(tfd, payload.encode("utf-8"))
        to_close = tfd
        tfd = -1
        os.close(to_close)
        os.replace(tmp_name, name, src_dir_fd=dirfd, dst_dir_fd=dirfd)
        tmp_name = None
        return True
    except Exception:
        if tfd >= 0:
            to_close = tfd
            tfd = -1
            with suppress(Exception):
                os.close(to_close)
        if created and tmp_name is not None and dirfd >= 0:
            with suppress(Exception):
                os.unlink(tmp_name, dir_fd=dirfd)
        return False
    finally:
        if owned and dirfd >= 0:
            to_close = dirfd
            dirfd = -1
            with suppress(Exception):
                os.close(to_close)


def _publish_probe_if_changed() -> None:
    global _PROBE_WRITTEN
    try:
        slot = _PROBE_MEASUREMENT
        claim = _ACTIVE_CLAIM
        unsaved = bool(claim and claim.delivery and claim.delivery.warned)
        if slot is None or (slot, unsaved) == _PROBE_WRITTEN:
            return
        if _write_probe_sidecar(slot, unsaved=unsaved):
            _PROBE_WRITTEN = slot, unsaved
    except Exception:
        pass


def _probe_publisher_loop() -> None:
    try:
        try:
            _open_probe_dirfd()
            while not _PROBE_PUBLISHER_STOP.wait(PROBE_PUBLISH_EVERY):
                _publish_probe_if_changed()
            _publish_probe_if_changed()
        finally:
            _close_probe_dirfd()
    except BaseException:
        return


def _ensure_probe_publisher() -> None:
    global _PROBE_PUBLISHER, _PROBE_PUBLISH_DISABLED
    if _PROBE_PUBLISH_DISABLED:
        return
    if _PROBE_PUBLISHER is not None and _PROBE_PUBLISHER.is_alive():
        return
    try:
        _PROBE_PUBLISHER_STOP.clear()
        worker = threading.Thread(
            target=_probe_publisher_loop, name="engram-probe-publisher", daemon=True,
        )
        worker.start()
        _PROBE_PUBLISHER = worker
    except Exception:
        _PROBE_PUBLISH_DISABLED = True


def _flush_probe_publisher(timeout: float = PROBE_FLUSH_JOIN_SECONDS) -> None:
    """Outermost main() finally: publish the last slot, then join (1 s)."""
    if _PROBE_PUBLISH_DISABLED:
        return
    worker = _PROBE_PUBLISHER
    if worker is None:
        return
    _PROBE_PUBLISHER_STOP.set()
    if worker.is_alive():
        worker.join(timeout)


def format_probe_age(seconds: float) -> str:
    """Relative age for the probe line. Same bands as ``_age_line`` once past a minute."""
    if seconds < 0:
        return "in the future (clock skew?)"
    if seconds < 60:
        return f"{int(seconds)}s ago"
    minutes = seconds / 60.0
    if minutes < 60:
        return f"{int(minutes)}m ago"
    hours = seconds / 3600.0
    if hours < 48:
        return f"{hours:.1f}h ago"
    return f"{int(hours // 24)}d ago"


def _valid_probe_at(at) -> _dt.datetime | None:
    if type(at) is not str or _PROBE_AT_Z.fullmatch(at) is None:
        return None
    try:
        stamp = _dt.datetime.strptime(at, _PROBE_AT_FMT).replace(tzinfo=_dt.timezone.utc)
    except ValueError:
        return None
    if stamp.strftime(_PROBE_AT_FMT) != at:
        return None
    return stamp


def _reject_probe_json_constant(value):
    raise ValueError(value)


def _validated_probe_sidecar(data: dict):
    """Return (result, probed_pid, stamp, writer_pid) or None if unreadable."""
    if (type(data) is not dict or set(data) - {"position_unsaved"} != _PROBE_SIDECAR_KEYS
            or ("position_unsaved" in data and data["position_unsaved"] is not True)):
        return None
    result = data["result"]
    at = data["at"]
    probed = data["probed_pid"]
    writer = data["writer_pid"]
    if result not in _PROBE_RESULTS:
        return None
    stamp = _valid_probe_at(at)
    if stamp is None:
        return None
    if type(writer) is not int or writer <= 0:
        return None
    if result == "not armed":
        if probed is not None:
            return None
    elif type(probed) is not int or probed <= 0:
        return None
    return result, probed, stamp, writer


def watcher_probe_status_line(
    fifo: str | None, *, now: _dt.datetime | None = None,
) -> str:
    """Harness-neutral ``memory_status`` line: measured result, pids, and time."""
    dirfd = -1
    fd = -1
    try:
        parts = _probe_dir_parts(fifo)
        if not parts:
            return "  watcher probe: not reported"
        directory, name = parts
        dirfd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=dirfd)
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            return "  watcher probe: unreadable"
        raw = os.read(fd, _PROBE_SIDECAR_MAX + 1)
        if len(raw) > _PROBE_SIDECAR_MAX:
            return "  watcher probe: unreadable"
        data = json.loads(raw.decode("utf-8"), parse_constant=_reject_probe_json_constant)
        parsed = _validated_probe_sidecar(data)
        if parsed is None:
            return "  watcher probe: unreadable"
        result, probed, stamp, writer = parsed
        clock = now or _dt.datetime.now(_dt.timezone.utc)
        if clock.tzinfo is None:
            clock = clock.replace(tzinfo=_dt.timezone.utc)
        age_s = (clock - stamp).total_seconds()
        age = format_probe_age(age_s)
        stale = age_s > PROBE_STALE_AFTER_SECONDS
        prefix = "STALE: " if stale else ""
        at = stamp.strftime(_PROBE_AT_FMT)
        if result == "not armed":
            head = f"{prefix}not armed (no process identified)"
            when = age
        elif result == "identified":
            head = f"{prefix}identified pid {probed} from its .proc record"
            when = f"{age}; not probed"
        else:
            head = f"{prefix}{result} of pid {probed}"
            when = age
        return (
            f"  watcher probe: {head} at {at} ({when}) "
            f"— written by watcher pid {writer}"
            + (f"\n  wake stream: WARNING — {_POSITION_WARNING}" if data.get("position_unsaved") else "")
        )
    except FileNotFoundError:
        return "  watcher probe: not reported"
    except Exception:
        return "  watcher probe: unreadable"
    finally:
        if fd >= 0:
            to_close = fd
            fd = -1
            with suppress(Exception):
                os.close(to_close)
        if dirfd >= 0:
            to_close = dirfd
            dirfd = -1
            with suppress(Exception):
                os.close(to_close)


SAVE_RETRY_WINDOW = 60.0
SAVE_RETRY_SECONDS = 2.0
_POSITION_WARNING = "watch position isn't being saved"
_PROGRESS_STOP = False


def _protocol_status(exc):
    return exc.response.status_code if isinstance(exc, httpx.HTTPStatusError) else None


def _protocol_detail(exc):
    if _protocol_status(exc) != 409:
        return None
    try:
        detail = exc.response.json().get("detail")
    except Exception:
        return None
    return detail if isinstance(detail, dict) else None


def _protocol_exit(exc):
    if _protocol_status(exc) in (404, 405, 422):
        raise WatchProtocolChanged("watch progress protocol rejected; restart to renegotiate") from exc
    detail = _protocol_detail(exc)
    if detail:
        if detail.get("code") == "watch_fetch_stale":
            return
        if detail.get("code") == "watch_lease_expired":
            raise WatchLeaseExpired() from exc
        raise WatchDisplaced() from exc
    if _protocol_status(exc) == 409:
        raise WatchDisplaced() from exc


async def _negotiate_watch(client, seat):
    while True:
        try:
            reply = await primary("watch_status", client.watch_status, seat, capabilities=True)
        except _WATCH_CONTROL:
            raise
        except Exception as exc:
            if _protocol_status(exc) in (404, 405):
                return False
            print(f"inbox-wait: watch capabilities unavailable ({exc}); retrying",
                  file=sys.stderr, flush=True)
            if await _sleep_budget(1.0) != "elapsed":
                raise WatchStop("watch-negotiation")
            continue
        if (not isinstance(reply, dict) or standby_line(reply)
                or reply.get("state") not in {"covered", "uncovered", "unknown"}
                or reply.get("seat") != seat):
            raise RuntimeError("invalid watch capabilities response")
        if "watch_progress_version" not in reply:
            return False
        version = reply["watch_progress_version"]
        if type(version) is not int or version != 1:
            raise RuntimeError("unsupported watch progress version")
        return True


class DeliverySession:
    def __init__(self, claim, reader, project, include_existing):
        self.claim = claim
        self.reader = reader
        self.project = project
        self.include_existing = include_existing
        self.state = None
        self.seq = 0
        self.lease_until = 0.0
        self.accepted = {}
        self.frontiers = {}
        self.emitted = {stream: set() for stream in ("mail", "wake", "bootstrap")}
        self.history = set()
        self.reread = False
        self.operation = None
        self.failed_at = None
        self.warned = False
        self.zero_poll = True
        self.seed_wake = False
        self.history_after = None

    def claim_fields(self):
        fields = {
            "progress_version": 1, "attempt": str(uuid4()), "reader_identity": self.reader,
            "project": self.project, "filters": {"include_existing": self.include_existing},
        }
        if self.claim.predecessor_nonce:
            fields["predecessor_nonce"] = self.claim.predecessor_nonce
        return fields

    def fence(self, *, release=False):
        fields = {key: self.state[key] for key in ("subscription", "epoch")}
        if not release:
            fields["expected_revision"] = self.state["revision"]
        return {"seat": self.claim.seat, "nonce": self.claim.nonce, **fields}

    @staticmethod
    def validate_state(reply):
        if (not isinstance(reply, dict) or standby_line(reply)
                or type(reply.get("revision")) is not int or reply["revision"] < 0
                or not re.fullmatch("[a-f0-9]{64}", str(reply.get("subscription")))
                or reply.get("bootstrap_phase") not in ("pending", "history", "done")
                or type(reply.get("expiry_seconds")) not in (int, float)
                or not 0 < reply["expiry_seconds"] <= 300
                or any(not isinstance(reply.get(k), str) or not reply[k]
                       for k in ("delivery_arm", "mail_next", "wake_next"))
                or any(type(reply.get(k)) is not bool for k in ("mail_more", "wake_more"))):
            raise ValueError("incomplete watch progress state")
        UUID(reply["epoch"])

    def grant(self, reply, started):
        self.validate_state(reply)
        if self.state is None:
            self.reread = self.include_existing and reply["bootstrap_phase"] != "history"
        elif self.state["subscription"] != reply["subscription"]:
            for ids in self.emitted.values():
                ids.clear()
            self.history.clear()
        self.state = reply
        self.seq = 0
        self.renewed(started)
        self.accepted.clear()
        self.frontiers.clear()
        self.operation = None
        self.zero_poll = True

    def renewed(self, started):
        self.lease_until = max(self.lease_until, started + self.state["expiry_seconds"])

    async def ensure_lease(self, client, *, force=False):
        if force or time.monotonic() >= self.lease_until:
            await _check_watch_beat(client, self.claim)

    async def fetch(self, client, op, listen, streams, *, hold=0):
        started = time.monotonic()
        self.seq += 1
        seq = self.seq
        payload = {
            **self.fence(), "listen_set": listen, "reader_identity": self.reader,
            "delivery_version": 1, "fetch_seq": seq,
            "advance_after": {s: self.accepted[s] for s in streams if s in self.accepted},
        }
        if op == "inbox_list":
            payload["bootstrap"] = streams == ("bootstrap",)
        else:
            payload["timeout_seconds"] = hold
            if op == "inbox_wait":
                payload["watch_nonce"] = self.claim.nonce
        try:
            reply = await primary(op, client.watch_fetch, op, payload)
        except _WATCH_CONTROL:
            raise
        except Exception as exc:
            _protocol_exit(exc)
            raise
        if isinstance(reply, dict) and reply.get("watch_status") == "displaced":
            raise WatchDisplaced()
        self.validate_page(reply, seq, streams, op)
        if reply.get("offered"):
            self.renewed(started)
        return reply

    def validate_page(self, reply, seq, streams, op):
        if (not isinstance(reply, dict) or standby_line(reply)
                or reply.get("refusal_code") or reply.get("refused_addresses")
                or reply.get("status") not in ("ok", "timeout")
                or type(reply.get("delivery_version")) is not int or reply["delivery_version"] != 1
                or reply.get("delivery_arm") != self.state["delivery_arm"]
                or (op != "inbox_list" and reply.get("watch_status") != "renewed")):
            raise ValueError("invalid watch page")
        offered = reply.get("offered", [])
        if (type(offered) is not list or any(s not in streams for s in offered)
                or len(set(offered)) != len(offered)
                or (offered and (type(reply.get("fetch_seq")) is not int or reply["fetch_seq"] != seq))
                or (not offered and "fetch_seq" in reply)):
            raise ValueError("invalid watch offer")
        for field, stream in (("messages", "bootstrap" if "bootstrap" in streams else "mail"),
                              ("wakes", "wake")):
            if stream in streams:
                key = "mail" if stream == "bootstrap" else stream
                if (not isinstance(reply.get(f"{key}_next"), str) or not reply[f"{key}_next"]
                        or type(reply.get(f"{key}_more")) is not bool):
                    raise ValueError("missing watch position")
            if field == "wakes" and op == "inbox_list":
                continue
            items = reply.get(field)
            if (not self.valid_items(items, field) or (items and stream not in offered)):
                raise ValueError("invalid watch events")
        digest = reply.get("bootstrap_digest")
        directive = reply.get("bootstrap_directive")
        if digest is not None or directive is not None:
            if "bootstrap" not in offered or reply["mail_more"]:
                raise ValueError("bootstrap summary outside final offer")
            if digest is not None and (
                type(digest) is not dict or type(digest.get("addresses")) is not dict
                or type(digest.get("directive_count")) is not int
                or any(
                    type(counts) is not dict or type(counts.get("unread_count")) is not int
                    or type(counts.get("top_senders")) is not list
                    or any(not isinstance(sender, str) for sender in counts["top_senders"])
                    for counts in digest["addresses"].values()
                )
            ):
                raise ValueError("invalid bootstrap digest")
            if directive is not None and (
                type(directive) is not dict or not isinstance(directive.get("id"), str)
                or not directive["id"] or type(directive.get("count")) is not int
            ):
                raise ValueError("invalid bootstrap directive")

    @staticmethod
    def valid_items(items, field):
        required = ("id", "to", "body", "created_at") if field == "messages" else ("id", "to", "at")
        return (type(items) is list and len(items) <= 50
                and all(isinstance(item, dict)
                        and all(isinstance(item.get(key), str) for key in required)
                        and (field == "messages" or ("ref" in item and (
                            item["ref"] is None or isinstance(item["ref"], str)
                        ))) and item["id"] for item in items)
                and len({item["id"] for item in items}) == len(items))

    async def deliver(self, client, pages):
        emitted = []
        for page in pages:
            for stream in page.get("offered", []):
                key = "mail" if stream == "bootstrap" else stream
                seen = self.emitted[stream]
                for item in page["wakes" if stream == "wake" else "messages"]:
                    mid = item["id"]
                    if mid in seen or (stream != "wake" and mid in self.history):
                        continue
                    sender = item.get("from_") or item.get("from") or item.get("from_principal") or ""
                    if (stream != "wake" and self.state["bootstrap_phase"] != "history"
                            and (sender.strip().lower() in _own_addresses(self.reader)
                                 or (item.get("intent") or "").strip().lower() == "fyi")):
                        continue
                    await (_emit_wake if stream == "wake" else _emit)(item, client=client)
                    seen.add(mid)
                    if stream != "wake":
                        self.claim.record_delivery(item)
                    emitted.append(item)
                digest = page.get("bootstrap_digest") if stream == "bootstrap" else None
                if digest is not None and ("digest",) not in seen:
                    await _write_backlog_summary("backlog-digest", digest, client)
                    seen.add(("digest",))
                    emitted.append(digest)
                directive = page.get("bootstrap_directive") if stream == "bootstrap" else None
                if directive is not None and directive["id"] not in seen:
                    await _write_backlog_summary("authority-directive-queued", {
                        **_mail_wake_header(directive), "count": directive["count"],
                        "created_at": directive.get("created_at"),
                    }, client)
                    seen.add(directive["id"])
                    emitted.append(directive)
                self.accepted[stream] = page["fetch_seq"]
                self.frontiers[stream] = (page[f"{key}_next"], page[f"{key}_more"])
                self.operation = None
        return emitted

    async def commit(self, client, *, must_save):
        if not self.accepted:
            return
        if self.operation is None:
            self.operation = {**self.fence(), "op_uuid": str(uuid4()), "accepted": dict(self.accepted)}
        reconcile = False
        while True:
            try:
                reply = await primary("watch_commit", client.watch_commit, self.operation)
                self.validate_state(reply)
                for key in ("subscription", "epoch", "delivery_arm"):
                    if reply[key] != self.state[key]:
                        raise ValueError("watch commit changed binding")
                if reply["revision"] != self.state["revision"] + 1:
                    raise ValueError("watch commit returned the wrong revision")
                for stream, pos in self.frontiers.items():
                    if stream != "bootstrap" and (reply[f"{stream}_next"], reply[f"{stream}_more"]) != pos:
                        raise ValueError("watch commit returned the wrong position")
                if "bootstrap" in self.accepted and (
                    (reply["bootstrap_phase"] == "done") == self.frontiers["bootstrap"][1]
                ):
                    raise ValueError("watch commit returned the wrong bootstrap phase")
            except _WATCH_CONTROL:
                raise
            except Exception as exc:
                _protocol_exit(exc)
                now = time.monotonic()
                if self.failed_at is None:
                    self.failed_at = now
                    print(f"inbox-wait: {_POSITION_WARNING} ({exc}); pausing fetches",
                          file=sys.stderr, flush=True)
                if _orphaned():
                    raise WatchStop("orphan")
                overdue = now >= self.failed_at + SAVE_RETRY_WINDOW
                if overdue and not self.warned:
                    self.warned = True
                    await _out(json.dumps({"event": "watch-progress-warning",
                                           "note": _POSITION_WARNING}), client=client)
                if overdue and not (must_save or _PROGRESS_STOP or reconcile):
                    try:
                        if await self.claim.beat(client) == "holder":
                            return
                    except WatchDisplaced:
                        # A lost commit reply can make the old revision fail a beat.
                        reconcile = True
                if not reconcile and time.monotonic() >= self.claim.next_reader_beat:
                    try:
                        await self.claim.beat(client)
                    except WatchDisplaced:
                        # Reconcile the identical operation on the next retry.
                        pass
                if await Budget(None).sleep(random.uniform(0.8, 1.0) * SAVE_RETRY_SECONDS) == "orphan":
                    raise WatchStop("orphan")
                continue
            self.state = reply
            for stream in self.accepted:
                self.emitted[stream].clear()
            self.accepted.clear()
            self.frontiers.clear()
            self.operation = None
            self.failed_at = None
            if self.warned:
                self.warned = False
                await _out(json.dumps({"event": "watch-progress-recovered",
                                       "note": "watch position is being saved"}), client=client)
            return

    def more(self, stream):
        if stream in self.frontiers:
            return self.frontiers[stream][1]
        return self.state[f"{stream}_more"]


async def _progress_poll(client, delivery, listen, requests):
    results = await asyncio.gather(*(
        delivery.fetch(client, op, listen, streams) for op, streams in requests
    ), return_exceptions=True)
    completed = time.monotonic()
    run = _current_run()
    if run is not None and run.has_auth():
        raise WatchAuthFailed(run.auth_code())
    for result in results:
        if isinstance(result, (*_WATCH_CONTROL, asyncio.CancelledError)):
            raise result
    pages = []
    for result in results:
        if isinstance(result, Exception):
            print(f"inbox-wait: progress poll failed ({result})", file=sys.stderr, flush=True)
        else:
            pages.append(result)
    return pages, completed if len(pages) == len(requests) else None


async def _progress_cycle(
    client, delivery, listen, *, follow, poll_interval, project_dir, watched, final=False,
):
    run = _current_run()
    phase = delivery.state["bootstrap_phase"]
    if phase != "done":
        requests = []
        if not delivery.seed_wake and delivery.frontiers.get("bootstrap", (None, True))[1]:
            requests.append(("inbox_list", ("bootstrap",)))
            delivery.seed_wake = True
        else:
            requests.append(("wake_poll", ("wake",)))
            delivery.seed_wake = False
        pages, completed = await _progress_poll(client, delivery, listen, requests)
        emitted = await delivery.deliver(client, pages)
        await delivery.commit(client, must_save=not follow)
        if not pages or (not emitted and delivery.failed_at is not None):
            await _sleep_budget(1.0)
        # Finish history through the arm before ending a one-shot.
        if phase == "history" and delivery.state["bootstrap_phase"] != "done":
            return [], [], {}, False, None, False
        return emitted, [], {}, False, completed, False

    if delivery.reread:
        emitted = await _reread_history(client, delivery, listen)
        if emitted and not follow:
            return emitted, [], {}, False, None, False

    used_fallback = final
    hold = 0.0
    if follow and not final and not delivery.zero_poll and not any(
        delivery.more(stream) for stream in ("mail", "wake")
    ):
        cap = SAVE_RETRY_SECONDS if delivery.accepted else HELD_WAIT_TIMEOUT_SECONDS
        hold = run.budget.remaining(cap)
    delivery.zero_poll = False
    started = time.monotonic()
    pages, completed = [], None
    if not final:
        try:
            if hold:
                request = delivery.fetch(client, "inbox_wait", listen, ("mail", "wake"), hold=hold)
                page = await _held_wait_interruptible(
                    client, listen, delivery.reader, None, hold,
                    poll_interval=poll_interval, claim_state=delivery.claim,
                    project_dir=project_dir, watched=watched, request=request,
                )
            else:
                page = await delivery.fetch(client, "inbox_wait", listen, ("mail", "wake"))
            pages = [page]
        except _WATCH_CONTROL:
            raise
        except Exception as exc:
            print(f"inbox-wait: progress wait cut ({exc}); polling both streams",
                  file=sys.stderr, flush=True)
            used_fallback = True
    if used_fallback and not _PROGRESS_STOP:
        await delivery.ensure_lease(client, force=True)
        pages, completed = await _progress_poll(client, delivery, listen, (
            ("inbox_list", ("mail",)), ("wake_poll", ("wake",)),
        ))
    emitted = await delivery.deliver(client, pages)
    await delivery.commit(client, must_save=not follow or final)
    if (not final and not emitted and (used_fallback or hold)
            and time.monotonic() - started < 1.0 and not _PROGRESS_STOP):
        await _sleep_budget(1.0)
    return emitted, [], {}, used_fallback, completed, used_fallback


async def _reread_history(client, delivery, listen):
    emitted = []
    while True:
        payload = {
            "listen_set": listen, "reader_identity": delivery.reader,
            "delivery_version": 1, "limit": 50, "unread_only": False,
            "include_resolved": True,
        }
        if delivery.history_after is not None:
            payload["mail_after"] = delivery.history_after
        try:
            reply = await primary("inbox_list", client.watch_fetch, "inbox_list", payload)
        except _WATCH_CONTROL:
            raise
        except Exception as exc:
            _protocol_exit(exc)
            raise
        if (not isinstance(reply, dict) or standby_line(reply) or reply.get("status") != "ok"
                or reply.get("refused_addresses") or reply.get("refusal_code")
                or reply.get("delivery_version") != 1
                or not DeliverySession.valid_items(reply.get("messages"), "messages")
                or not isinstance(reply.get("mail_next"), str) or not reply["mail_next"]
                or type(reply.get("mail_more")) is not bool):
            raise ValueError("invalid watch history page")
        for item in reply["messages"]:
            if item["id"] not in delivery.history:
                await _emit(item, client=client)
                delivery.history.add(item["id"])
                emitted.append(item)
        delivery.history_after = reply["mail_next"]
        if not reply["mail_more"]:
            delivery.reread = False
            break
        if _PROGRESS_STOP or _orphaned() or _current_run().budget.expired():
            break
    return emitted


async def _write_backlog_summary(event, payload, client):
    if event == "backlog-digest":
        payload = {**payload, "addresses": {
            address: {**counts, "top_senders": [_defang(sender) for sender in counts["top_senders"]]}
            for address, counts in payload["addresses"].items()
        }}
    await _out(json.dumps({"event": event, **payload}, separators=(",", ":")), client=client)


class _WatchClaimState:
    def __init__(self, seat: str):
        import secrets
        self.seat = seat
        self.nonce = os.environ.get("ENGRAM_WATCH_NONCE") or secrets.token_hex(16)
        self.predecessor_nonce = os.environ.get("ENGRAM_WATCH_PREDECESSOR_NONCE")
        # WATCH-CLAIM-4(b): the seat register's per-process nonce of the
        # bridge that spawned us (ENGRAM_SEAT_NONCE, set at spawn). With it
        # the store can tell the OCCUPANT's watcher from a corpse's and let
        # the claim follow the seat at once instead of waiting out EXPIRY.
        # Absent on a hand-launched watcher: the old rules apply unchanged.
        self.seat_nonce = (os.environ.get("ENGRAM_SEAT_NONCE") or "").strip() or None
        self.held = False
        self.delivery: DeliverySession | None = None
        self._beat_failed = False
        # K2 delivery-liveness: the newest mail created_at this process has
        # actually EMITTED. Beating proves existence; THIS proves delivery,
        # and a holder that beats without advancing it while mail waits is
        # displaceable — the beating-but-mute monopoly cannot form.
        self.fetched_through: str | None = None
        self.reported_through: str | None = None
        self.next_reader_beat = 0.0
        self.catch_up_after: str | None = None   # P4, set on a stolen grant
        self.seat_granted_at: _dt.datetime | None = None

    def restore_seat_wakes(self, seen: set) -> None:
        if not _FIFO_PATH or not self.seat_granted_at:
            return
        try:
            with open(_FIFO_PATH + ".seat-wakes", encoding="utf-8",
                      errors="replace", opener=_seat_wake_opener) as f:
                for line in f:
                    try:
                        grant, mid = json.loads(line)
                        if grant == self.seat_granted_at.isoformat():
                            seen.add(mid)
                    except (ValueError, TypeError):
                        continue
        except FileNotFoundError:
            pass
        except OSError as exc:
            print(f"inbox-wait: cannot restore seat wakes ({exc})", file=sys.stderr)

    def record_delivery(self, msg: dict) -> None:
        created = msg.get("created_at")
        if created and (not self.fetched_through or created > self.fetched_through):
            self.fetched_through = created
        if self.delivery is not None or not _FIFO_PATH or not self.seat_granted_at:
            return
        if (msg.get("to") or "").lower() not in _own_addresses(_WATCHED_READER_IDENTITY):
            return
        try:
            with open(_FIFO_PATH + ".seat-wakes", "a", encoding="utf-8",
                      opener=_seat_wake_opener) as f:
                print(json.dumps([self.seat_granted_at.isoformat(), msg["id"]]), file=f)
        except OSError as exc:
            print(f"inbox-wait: cannot save seat wake ({exc})", file=sys.stderr)

    async def release(self, client) -> bool:
        """Give the watch back on the way out (best-effort, nonce-guarded —
        a not-holder release is a no-op at the store). Returns True when a
        release was POSTed. Idempotent: a released claim is no longer held,
        so a second call does nothing. Every exit path calls this, because a
        claim that outlives its process is a ghost the successor must wait
        out (WATCH-CLAIM-4)."""
        global _ACTIVE_CLAIM
        if not self.held:
            return False
        self.held = False
        if _ACTIVE_CLAIM is self:
            _ACTIVE_CLAIM = None
        try:
            fields = {"fence": self.delivery.fence(release=True)} if self.delivery else {}
            await client.watch_release(self.seat, self.nonce, **fields)
            return True
        except Exception:
            return False

    def drop_hold(self) -> None:
        """Stop believing we hold, without POSTing release (we were displaced)."""
        global _ACTIVE_CLAIM
        self.held = False
        if _ACTIVE_CLAIM is self:
            _ACTIVE_CLAIM = None

    async def acquire(self, client, project_dir: str, listen_set: list[str],
                      deadline: float | None = None) -> int | None:
        """Claim, retrying on `held` in-process (K1 / WATCH-RECLAIM-1 F2).

        Retry wait is the store's ``retry_after_seconds`` (capped at expiry,
        ~150s) so a dead holder is taken over inside one expiry, without
        dropping the FIFO or re-sending the estate-survey. The sleep is
        clipped at ``deadline``; a claim is never started at or after the
        deadline (EXIT_DISPLACED instead of retrying forever). A claim that
        already started before the deadline and returns granted is success
        even if the response arrives after it; auth (401/403) returns
        EXIT_AUTH_FAILED — it wins over displacement. Returns an EXIT_ code
        for a refused claim; None once we hold.
        """
        run = _current_run()
        fields = {"progress": self.delivery.claim_fields()} if self.delivery else {}
        while True:
            if _PROGRESS_STOP:
                raise WatchStop("planned-stop")
            end = run.budget.end if run is not None else deadline
            if end is not None and time.monotonic() >= end:
                if run is not None:
                    run.note_displaced()
                return EXIT_DISPLACED
            started = time.monotonic()
            try:
                r = await primary(
                    "watch_claim", client.watch_claim,
                    seat=self.seat, nonce=self.nonce, armed_by="bridge",
                    project_dir=project_dir or "", listen_set=listen_set,
                    seat_nonce=self.seat_nonce, **fields,
                )
                if not isinstance(r, dict) or standby_line(r):
                    raise ValueError("invalid watch claim response")
                if self.delivery and r.get("verdict") == "granted":
                    self.delivery.grant(r, started)
            except _WATCH_CONTROL:
                raise
            except Exception as exc:
                if self.delivery:
                    _protocol_exit(exc)
                print(f"inbox-wait: watch claim failed ({exc})", file=sys.stderr, flush=True)
                if not self.delivery and not (run and run.displacement_pending):
                    return EXIT_DISPLACED
                if await _sleep_budget(1.0) == "orphan":
                    raise WatchStop("orphan")
                continue
            v = r.get("verdict")
            if v == "granted":
                self.held = True
                self.reported_through = None
                self.next_reader_beat = 0.0
                global _ACTIVE_CLAIM
                _ACTIVE_CLAIM = self
                if run is not None:
                    run.clear_displacement()
                if r.get("stolen"):
                    print(f"inbox-wait: watch claim GRANTED by displacing the "
                          f"incumbent ({r.get('displaced_reason') or 'stale'})",
                          file=sys.stderr, flush=True)
                # P4: a STOLEN grant carries the corpse's delivery watermark.
                # Mail after it may never have been emitted by anyone — the
                # successor's first poll must EMIT that gap, not seed it.
                self.catch_up_after = r.get("catch_up_after")
                self.seat_granted_at = _parse_ts(r.get("seat_granted_at"))
                return None
            if r.get("code") == "watch_claim_unseated":
                return EXIT_UNSEATED
            if v == "partial-refused":
                print(f"inbox-wait: watch claim PARTIAL-REFUSED: {r.get('reason')}",
                      file=sys.stderr, flush=True)
                return EXIT_PARTIAL_CLAIM
            if end is not None and time.monotonic() >= end:
                if run is not None:
                    run.note_displaced()
                return EXIT_DISPLACED
            retry = float(r.get("retry_after_seconds") or 150)
            retry = max(1.0, min(150.0, retry))
            print(f"inbox-wait: watch held by {r.get('holder_armed_by')!r} — "
                  f"re-claiming in {retry:.0f}s (FIFO stays attached)",
                  file=sys.stderr, flush=True)
            budget = run.budget if run is not None else Budget(
                None if deadline is None else max(0.0, deadline - time.monotonic()))
            # Absolute retry target: while live, do not claim again before it.
            outcome = await budget.sleep(retry)
            if outcome == "orphan":
                await _orphan_observe(client)
                if run is not None:
                    run.note_displaced()
                raise WatchStop("orphan")
            if outcome == "expired" or (
                    end is not None and time.monotonic() >= end):
                if run is not None:
                    run.note_displaced()
                return EXIT_DISPLACED

    def reader_beat_due(self) -> bool:
        return self.held and _fifo_mode() and time.monotonic() >= self.next_reader_beat

    async def report_reader_detached(self, client) -> None:
        """Report a known detach before reattach, within one timeout budget."""
        if not self.held:
            return
        run = _current_run()
        bound = WATCH_DETACH_BEAT_TIMEOUT_SECONDS
        if run is not None:
            bound = run.budget.remaining(WATCH_DETACH_BEAT_TIMEOUT_SECONDS)
        if bound <= 0:
            self.next_reader_beat = 0.0
            return
        try:
            async with asyncio.timeout(bound):
                if await self.beat(client, reader_attached=False) == "displaced":
                    self.log_displacement()
                    self.drop_hold()
                    if run is not None:
                        run.note_displaced()
                    raise WatchDisplacedOnDetach()
        except TimeoutError:
            pass
        except _WATCH_CONTROL:
            raise
        finally:
            # Publish a fresh observation immediately after reattachment.
            self.next_reader_beat = 0.0

    async def beat(self, client, *, reader_attached: bool | None = None) -> str:
        """Return holder, displaced, or unknown. Only displacement gates delivery."""
        try:
            if reader_attached is None:
                readers = count_fifo_readers(_FIFO_PATH)
                reader_attached = None if readers is None else readers > 0
            observed_at = _dt.datetime.now(_dt.timezone.utc).isoformat()
            started = time.monotonic()
            fields = {"fence": self.delivery.fence()} if self.delivery else {}
            r = await primary(
                "watch_beat", client.watch_beat,
                self.seat, self.nonce, fetched_through=self.fetched_through,
                reader_attached=reader_attached,
                reader_observed_at=observed_at, **fields,
            )
            if not isinstance(r, dict) or standby_line(r):
                raise ValueError("invalid watch beat response")
        except _WATCH_CONTROL:
            raise
        except Exception as exc:
            if self.delivery:
                detail = _protocol_detail(exc)
                if detail and detail.get("code") == "watch_lease_expired":
                    raise WatchLeaseExpired() from exc
                if _protocol_status(exc) == 409 and (
                        reader_attached is False
                        or (detail and detail.get("code") == "watch_displaced")):
                    return "displaced"
                _protocol_exit(exc)
            self.next_reader_beat = time.monotonic() + WATCH_READER_BEAT_RETRY_SECONDS
            if not self._beat_failed:
                self._beat_failed = True
                print("inbox-wait: watch beat failed — coverage unconfirmed",
                      file=sys.stderr, flush=True)
            return "unknown"
        if r.get("verdict") == "holder":
            if self.delivery:
                self.delivery.renewed(started)
            self.next_reader_beat = time.monotonic() + WATCH_READER_BEAT_SECONDS
            self.reported_through = self.fetched_through
            if self._beat_failed:
                self._beat_failed = False
                print("inbox-wait: watch beat recovered", file=sys.stderr, flush=True)
            return "holder"
        self.next_reader_beat = time.monotonic() + WATCH_READER_BEAT_RETRY_SECONDS
        return "displaced" if r.get("verdict") == "displaced" else "unknown"

    @staticmethod
    def log_displacement():
        # WATCH-DISPLACE-ORPHAN-1: "exiting for supervisor respawn" states an
        # ASSUMPTION — that a supervisor is alive to respawn us. When the
        # bridge is already gone we are re-parented to pid 1, nothing will
        # respawn anything, and this exit hands the seat to nobody. That case
        # cost a live session its wake stream and read, from outside, as an
        # agent ignoring its owner. We cannot fix it from here (we do not hold
        # the claim and must still go) — but it must never again be silent or
        # require forensics to reconstruct.
        if _orphaned():
            print("inbox-wait: ⛔ DISPLACED WHILE ORPHANED — another watcher "
                  "holds this seat AND our bridge is gone (ppid 1), so NOTHING "
                  "WILL RESPAWN A WATCHER. The seat that displaced us is very "
                  "likely UNCOVERED: mail will queue there but will not "
                  "interrupt it. Whatever supervises the displacing session "
                  "must start its watcher.", file=sys.stderr, flush=True)
            return
        print("inbox-wait: DISPLACED — another watcher holds this seat "
              "(observed; exit cause pending arbitration)",
              file=sys.stderr, flush=True)


def _orphaned() -> bool:
    """WATCH-CLAIM-3: a bridge-spawned watcher whose parent is gone has been
    re-parented to pid 1. "Dies with the bridge by lineage" was FALSE as
    shipped (three ppid-1 corpses measured 2026-08-21 02:52Z, blocked at
    open with no claim, ready to race a live watcher the moment a consumer
    attached to a same-named FIFO); macOS has no PDEATHSIG, so the watcher
    has to LOOK. Only meaningful in FIFO mode — a legacy hand-armed watcher
    under nohup may legitimately have ppid 1."""
    return _fifo_mode() and os.getppid() == 1


async def _sleep_budget(seconds: float) -> str:
    """Sleep under the current run's Budget (unlimited if no run is bound)."""
    run = _current_run()
    budget = run.budget if run is not None else Budget(None)
    return await budget.sleep(seconds)


def _open_fifo_for_write(path: str):
    """Open the wake FIFO, waiting until a reader attaches.

    Load-bearing ordering (review rider): the claim is not taken until a
    reader is attached, because this does not return before one exists. A
    FIFO nobody reads therefore never claims — it cannot become
    F4-with-extra-steps.

    Implemented as a non-blocking open polled once a second rather than a
    blocking open(), so the wait is interruptible: a watcher whose bridge has
    died (ppid 1) exits here instead of sitting blocked forever as an orphan
    (WATCH-CLAIM-3). The write end stays non-blocking so a full pipe cannot
    hide a confirmed displacement; a non-displaced write waits until the
    pipe accepts the rest of the line.

    NOTE (corrects the v2 design text): a reader that later DETACHES does not
    make writes block — it makes them EPIPE. `_out` handles that by coming
    back here to wait for the next reader and re-sending the lost line.
    """
    import errno as _errno
    if not os.path.exists(path):
        os.mkfifo(path, 0o600)
    # WAKE-ORPHAN-1: drop reparented `cat` before we treat an existing
    # reader as a live consumer (open-for-write would succeed on the orphan).
    _maybe_sweep_fifo_orphans(path, force=True)
    print(f"inbox-wait: waiting for a wake consumer on {path} "
          "(claim follows attach)", file=sys.stderr, flush=True)
    while True:
        run = _current_run()
        if run is not None and run.budget.expired():
            run.record("DEADLINE")
            raise WatchStop("deadline")
        try:
            fd = os.open(path, os.O_WRONLY | os.O_NONBLOCK)
            break
        except OSError as e:
            if e.errno != _errno.ENXIO:   # ENXIO: no reader yet
                raise
        run = _current_run()
        if _orphaned():
            print("inbox-wait: bridge is gone (ppid 1) while waiting for a "
                  "consumer — exiting, not orphaning", file=sys.stderr,
                  flush=True)
            if run is not None:
                run.record("ORPHAN")
                raise WatchStop("orphan")
            raise SystemExit(0)
        if run is not None and run.budget.expired():
            run.record("DEADLINE")
            raise WatchStop("deadline")
        budget = run.budget if run is not None else Budget(None)
        outcome = budget.pause(1.0)
        if outcome == "orphan":
            print("inbox-wait: bridge is gone (ppid 1) while waiting for a "
                  "consumer — exiting, not orphaning", file=sys.stderr,
                  flush=True)
            if run is not None:
                run.record("ORPHAN")
                raise WatchStop("orphan")
            raise SystemExit(0)
        if outcome == "expired":
            if run is not None:
                run.record("DEADLINE")
                raise WatchStop("deadline")
    f = os.fdopen(fd, "w", buffering=1)
    print("inbox-wait: consumer attached", file=sys.stderr, flush=True)
    _maybe_sweep_fifo_orphans(path, force=True)
    return f


def _watcher_client():
    source = watcher_token_source(settings.memory_api_token)
    return MemoryClient(settings.memory_api_url, token_source=source)


async def _run(args) -> int:
    timeout = getattr(args, "timeout", None)
    if timeout is not None and float(timeout) <= 0:
        timeout = None
    run = WatchRun(timeout)
    run.args = args
    token = _CURRENT_RUN.set(run)
    try:
        try:
            try:
                await _run_loop(args)
            except WatchStop:
                pass
            except WatchAuthFailed as e:
                run.record("AUTH", e.code)
            except WatchDisplacedOnDetach:
                run.note_displaced()
                run.explicit_rc = EXIT_PARTIAL_CLAIM
                if run.claim_state is not None:
                    run.claim_state.drop_hold()
            except WatchDisplaced:
                run.note_displaced()
            except WatchLeaseExpired:
                if run.claim_state is not None:
                    run.claim_state.drop_hold()
            except WatchProtocolChanged as exc:
                print(f"inbox-wait: {exc}", file=sys.stderr, flush=True)
                run.explicit_rc = 1
            except (KeyboardInterrupt, SystemExit):
                raise
            except asyncio.CancelledError:
                raise
            except Exception as e:
                _dying_gasp(f"unexpected watcher crash: {e!r}")
                raise
            return await run.finish()
        finally:
            await run.cleanup()
    finally:
        _CURRENT_RUN.reset(token)


async def _run_loop(args) -> None:
    global _WATCHED, _WATCHED_READER_IDENTITY, _WATCHED_PROJECT_DIR
    _WATCHED = _WATCHED_UNSET
    # This process's cwd is whatever shell launched it, not the session's
    # project root, so `--project-dir` is the only authoritative anchor the
    # watcher has. Declare it once, before any identity is computed — the
    # bridge needs no equivalent, its spawn cwd already is the anchor.
    set_identity_anchor(args.project_dir or None)
    # --identity is the operator's explicit assertion (WATCH-1). It takes the
    # runtime-seat slot — the highest precedence resolve_session_identity
    # knows — so it beats a poisoned env AND a stale seat file, the two
    # inheritance vectors this flag exists to override.
    explicit_identity = bool(getattr(args, "identity", "") or "")
    if explicit_identity:
        assert_local_seat(args.identity)
    reader_identity, listen_set = compute_identity(args.project_dir or None)

    # WATCH-1: refuse a contradictory inherited identity at arm time, loudly,
    # rather than listening at the wrong address for the session's whole life.
    conflict = _identity_conflict(
        reader_identity,
        derive_project_name(args.project_dir or None),
        explicit_identity,
    )
    if conflict:
        print(conflict, file=sys.stderr, flush=True)
        run = _current_run()
        if run is not None:
            run.explicit_rc = EXIT_IDENTITY_CONFLICT
        return

    # Validated before FIFO attach: an ENXIO orphan can exit here, and the
    # observer must already know the accepted identity. Later accepted
    # updates (claim re-resolve, mid-run reseat) still overwrite these.
    _WATCHED_READER_IDENTITY = reader_identity
    _WATCHED_PROJECT_DIR = args.project_dir or None

    if args.address:
        listen_set = [a.strip() for a in args.address.split(",") if a.strip()]

    _warn_plaintext_url(settings.memory_api_url)
    client = _watcher_client()
    run = _current_run()
    if run is not None:
        run.client = client

    # v2 spawn path (watch-claim design). ORDER IS LOAD-BEARING: the FIFO
    # attach comes FIRST, because open-for-write blocks until a reader
    # exists — so with --claim, coverage is never claimed for a wake stream
    # nobody consumes (the F4-with-extra-steps case from review).
    if getattr(args, "fifo", ""):
        global _FIFO_PATH, _FIFO_FILE, _FIFO_FD
        _FIFO_PATH = args.fifo
        _maybe_sweep_fifo_orphans(_FIFO_PATH, force=True)
        _identity.LAST_PROBE = None
        _identity.LAST_PROBE_PID = None
        _identity.LAST_PROBE_AT = None
        _record_probe(None)
        _ensure_probe_publisher()
        fifo_f = _open_fifo_for_write(args.fifo)
        if _MIRROR_TO_STDOUT:
            os.dup2(fifo_f.fileno(), 1)  # stray prints ride the FIFO too;
            #                              stderr stays a real log (never
            #                              DEVNULL — AB's maintenance watcher
            #                              died silently behind exactly that)
        _FIFO_FILE = fifo_f
        _FIFO_FD = fifo_f.fileno()
    claim_state = None
    # Re-resolve NOW, not at process start: this watcher is typically
    # spawned by the bridge in the same breath as the bridge's own seat
    # claim, and the FIFO block above may have held us long enough for
    # the seat to land. An identity read too early claims a STALE string
    # — the step-6 gate caught exactly that on its first run: the watch
    # held by a previous incarnation's wrong-seat claim while the real
    # seat read unheld.
    if getattr(args, "claim", False) and not args.address:
        reader_identity, listen_set = compute_identity(args.project_dir or None)
    seat = reader_identity.split("@", 1)[0]
    progress = await _negotiate_watch(client, seat)
    if progress or getattr(args, "claim", False):
        claim_state = _WatchClaimState(seat)
        if progress:
            claim_state.delivery = DeliverySession(
                claim_state, reader_identity, derive_project_name(args.project_dir or None),
                args.include_existing,
            )
        if run is not None:
            run.claim_state = claim_state
        _WATCHED_READER_IDENTITY = reader_identity
        _WATCHED_PROJECT_DIR = args.project_dir or None
        code = await claim_state.acquire(
            client, args.project_dir or "", listen_set)
        if code is not None:
            _apply_watch_exit(run, code)
            return
        if run is not None and run.budget.expired():
            run.record("NORMAL")
            return

    # Resolved ONCE, at arm time, while the session is definitely alive — a
    # later lookup could resolve a recycled pid or find nothing and read that
    # as a death. None means "no session identified", which stays permanently
    # distinct from "the session is gone": we simply never report a farewell.
    # _WATCHED_UNSET means this has not run yet; the observer discovers only
    # then (a held-claim retry that orphans before we get here).
    _identity.LAST_PROBE = None
    _identity.LAST_PROBE_PID = None
    _identity.LAST_PROBE_AT = None
    watched = discover_session_process()
    _WATCHED = watched
    _WATCHED_READER_IDENTITY = reader_identity
    _WATCHED_PROJECT_DIR = args.project_dir or None
    _record_probe(watched)
    if watched is None:
        print(
            "inbox-wait: no session process identified — wake still works, "
            "but this watcher will not report the session's exit",
            file=sys.stderr, flush=True,
        )
    gone_seen = 0  # consecutive polls that positively observed the exit

    try:
        # A supervised seat starts receiving DMs at grant, even if its FIFO
        # reader attaches later. Other mail keeps the arm-time boundary.
        #
        # LANE-3 exception (subsumes MSG-7's queued-directives line — one
        # arm-time surface, never two): pre-arm backlog on IMMORTAL addresses
        # gets ONE digest line (counts + senders, no bodies), and an unread
        # authority-directive gets one individual wake regardless of age.
        # Queued-while-down and delivered-live are different outcomes, not
        # degrees of one — mail sent into a restart window otherwise becomes
        # history nobody acts on, with no error on either side.
        # See _emit_backlog_digest.
        seen: set = set()
        if not args.include_existing and not progress:
            try:
                if claim_state and args.follow:
                    claim_state.restore_seat_wakes(seen)
                run = _current_run()
                if run is not None and run.budget.expired():
                    run.record("DEADLINE")
                    return
                backlog = await _poll(client, listen_set, reader_identity, seen)
                occupant = reader_to_address(reader_identity or "")
                anchor_project = derive_project_name(args.project_dir or None)
                # P4 (watch-claim): a successor whose grant was STOLEN from a
                # corpse EMITS the gap — unread mail newer than what the
                # corpse provably delivered — instead of seeding it silently.
                # Found by the murder row of the step-6 gate: a DM sent
                # during the expiry window landed in the successor's seed
                # set and woke nobody, ever. Gap mail must never depend on a
                # side path reaching back.
                cua = claim_state.catch_up_after if claim_state else None
                grant = claim_state.seat_granted_at if claim_state and args.follow else None
                own = _own_addresses(reader_identity) if grant and occupant != anchor_project else set()
                remaining = []
                gap_count = 0
                for m in backlog:
                    created = m.get("created_at") or ""
                    # A displaced watch can predate this occupant. Its P4
                    # cursor must never reopen the prior holder's seat DMs.
                    if (m.get("to") or "").lower() in own:
                        sent = _parse_ts(created)
                        wake = (sent is not None and sent > grant
                                and (m.get("intent") or "").strip().lower() != _AUTHORITY_INTENT)
                    else:
                        wake = bool(cua and created > cua)
                        gap_count += wake
                    if wake:
                        await _emit(m, client=client)
                        claim_state.record_delivery(m)
                    else:
                        remaining.append(m)
                if gap_count:
                    print(f"inbox-wait: P4 catch-up emitted {gap_count} "
                          f"gap message(s) newer than {cua}", file=sys.stderr, flush=True)
                digest_hits = await _emit_backlog_digest(
                    remaining, occupant, anchor_project, client=client)
                # Step 6: the subtree estate, own try — informational, never
                # a wake, and a register hiccup must not cost the digest or
                # the arm (an old server without ADDR-REG 404s here).
                try:
                    reg = await client.session_addresses(
                        project=anchor_project)
                    await emit_estate_survey_if_due(
                        reg.get("entries") or [], anchor_project,
                        fifo_path=getattr(args, "fifo", "") or None, client=client)
                except _WATCH_CONTROL:
                    raise
                except Exception as se:
                    print(f"inbox-wait: estate survey skipped ({se})",
                          file=sys.stderr, flush=True)
                if digest_hits and not args.follow:
                    run = _current_run()
                    if run is not None:
                        run.record("NORMAL")
                    return
            except _WATCH_CONTROL:
                raise
            except Exception as e:  # seeding failure is non-fatal — start clean
                print(f"inbox-wait: seed poll failed ({e})", file=sys.stderr, flush=True)

        if progress and not args.include_existing:
            project = derive_project_name(args.project_dir or None)
            try:
                reg = await client.session_addresses(project=project)
                await emit_estate_survey_if_due(reg.get("entries") or [], project,
                                               fifo_path=_FIFO_PATH, client=client)
            except _WATCH_CONTROL:
                raise
            except Exception as exc:
                print(f"inbox-wait: estate survey skipped ({exc})", file=sys.stderr, flush=True)

        run = _current_run()
        deadline = run.budget.end if run is not None else (
            (time.monotonic() + args.timeout) if args.timeout else None)
        since = None  # first wait: server defaults to its own now (not our clock)
        last_watcher_presence = 0.0
        last_fallback_at = None
        degraded_n = 0
        last_cycle_fallback = False
        g4_attempted = False

        async def _after_expired() -> int | None:
            run = _current_run()
            if run is not None and run.has_auth():
                return EXIT_AUTH_FAILED
            if claim_state is None:
                return EXIT_DISPLACED
            claim_state.drop_hold()
            code = await claim_state.acquire(
                client, args.project_dir or "", listen_set, deadline=deadline)
            run = _current_run()
            if run is not None:
                run.claim_state = claim_state
            if code is None:
                if run is not None and run.budget.expired():
                    run.record("NORMAL")
                    raise WatchStop("late-grant")
                return None
            return code

        async def _after_displaced() -> int | None:
            run = _current_run()
            if run is not None and run.has_auth():
                return EXIT_AUTH_FAILED
            if _orphaned():
                await _orphan_observe(client)
                if run is not None:
                    run.note_displaced()
                return EXIT_DISPLACED
            if run is not None and run.budget.expired():
                run.note_displaced()
                return EXIT_DISPLACED
            if claim_state is not None:
                if progress:
                    claim_state.drop_hold()
                    return EXIT_PARTIAL_CLAIM
                claim_state.drop_hold()
                code = await claim_state.acquire(
                    client, args.project_dir or "", listen_set,
                    deadline=deadline)
                run = _current_run()
                if run is not None:
                    run.claim_state = claim_state
                if code is None:
                    if run is not None and run.budget.expired():
                        run.record("NORMAL")
                        raise WatchStop("late-grant")
                    return None
                return code
            return EXIT_DISPLACED

        async def _deadline_exit() -> None:
            """One deadline path: G4 final poll at most once, then DEADLINE."""
            nonlocal g4_attempted, last_fallback_at
            run = _current_run()
            if run is not None and run.displacement_pending:
                return
            end = run.budget.end if run is not None else deadline
            need_g4 = (
                bool(args.follow) and last_cycle_fallback and not g4_attempted
                and (last_fallback_at is None
                     or (end is not None and last_fallback_at < end))
            )
            g4_attempted = True
            if progress and claim_state.delivery.accepted:
                await claim_state.delivery.commit(client, must_save=True)
            if need_g4:
                try:
                    if progress:
                        await _progress_cycle(
                            client, claim_state.delivery, listen_set, follow=True, final=True,
                            poll_interval=args.poll_interval, project_dir=args.project_dir or None,
                            watched=watched,
                        )
                    else:
                        await _fallback_poll_and_emit(
                            client, listen_set, reader_identity, seen,
                            since, claim_state=claim_state)
                except WatchDisplacedOnDetach:
                    raise
                except WatchAuthFailed:
                    raise
                except (WatchStop, WatchProtocolChanged):
                    raise
                except WatchDisplaced:
                    if run is not None:
                        run.note_displaced()
                    return
                except Exception as fe:
                    print(
                        f"inbox-wait: fallback poll failed ({fe}); "
                        f"degraded cycle",
                        file=sys.stderr, flush=True,
                    )
            if run is not None:
                run.record("DEADLINE")

        while True:
            if _PROGRESS_STOP:
                await claim_state.delivery.commit(client, must_save=True)
                return
            # SEAT-2: re-resolve identity every poll, so a seat taken mid-session
            # by our sibling bridge reaches us WITHOUT a restart.
            #
            # Before this, a runtime re-seat left the session addressed at the
            # new seat while this watcher still listened at the old one — and
            # because project-addressed mail kept arriving, the failure was
            # quiet rather than obvious. An explicit "now re-arm your watcher"
            # instruction is discipline; this is inheritance.
            #
            # --address is an explicit operator override and always wins.
            if not args.address:
                new_identity, new_listen = compute_identity(args.project_dir or None)
                if new_identity != reader_identity or (progress and new_listen != listen_set):
                    # WATCH-1, mid-run edition: a re-resolved identity that
                    # contradicts the project is NOT followed. At arm time we
                    # refuse and exit; here the session is live and dying
                    # would deafen it completely, so the watcher HOLDS its
                    # coherent identity and says so each time. A legitimate
                    # runtime re-seat is project-derived and follows normally.
                    mid_conflict = _identity_conflict(
                        new_identity,
                        derive_project_name(args.project_dir or None),
                        explicit_identity,
                    )
                    if mid_conflict:
                        print(
                            f"inbox-wait: IGNORING seat change "
                            f"{reader_identity!r} -> {new_identity!r} — the "
                            f"new identity contradicts --project-dir; holding "
                            f"{reader_identity!r}. If the change is "
                            f"deliberate, re-arm with --identity.",
                            file=sys.stderr, flush=True,
                        )
                    else:
                        print(
                            f"inbox-wait: seat changed {reader_identity!r} -> "
                            f"{new_identity!r}; now listening on {new_listen}",
                            file=sys.stderr, flush=True,
                        )
                        if progress:
                            await claim_state.delivery.commit(client, must_save=True)
                        reader_identity, listen_set = new_identity, new_listen
                        _WATCHED_READER_IDENTITY = reader_identity
                        if claim_state is not None:
                            # the watch follows the seat: release the old
                            # claim (best-effort; expiry covers a lost
                            # release) and acquire under the new name
                            await claim_state.release(client)
                            claim_state = _WatchClaimState(
                                reader_identity.split("@", 1)[0])
                            if progress:
                                claim_state.delivery = DeliverySession(
                                    claim_state, reader_identity,
                                    derive_project_name(args.project_dir or None), args.include_existing,
                                )
                            if run is not None:
                                run.claim_state = claim_state
                            code = await claim_state.acquire(
                                client, args.project_dir or "", listen_set,
                                deadline=deadline)
                            if code is not None:
                                _apply_watch_exit(run, code)
                                return
                            if run is not None and run.budget.expired():
                                run.record("NORMAL")
                                return
            if _orphaned():
                # WATCH-CLAIM-3: the bridge died under us. No gasp — nobody
                # is left to re-arm. FAREWELL-2: but DO observe before
                # leaving. ORPHAN outranks DEADLINE: an orphan at the
                # deadline still takes this path.
                await _orphan_observe(client)
                return
            run = _current_run()
            if run is not None and run.budget.expired():
                await _deadline_exit()
                return
            now_m = time.monotonic()
            if now_m - last_watcher_presence >= WATCHER_PRESENCE_EVERY_SECONDS:
                await _beat(client, reader_identity, args.project_dir or None)
                last_watcher_presence = now_m
            run = _current_run()
            if run is not None and run.budget.expired():
                await _deadline_exit()
                return
            try:
                if _fifo_mode():
                    _maybe_sweep_fifo_orphans(_FIFO_PATH)
                    if not _fifo_has_reader(_FIFO_PATH):
                        run = _current_run()
                        if run is not None and run.budget.expired():
                            await _deadline_exit()
                            return
                        if claim_state is not None:
                            await claim_state.report_reader_detached(client)
                        await _reattach_after_detach(
                            client, reason="no reader on the FIFO (probe)")
                        if progress:
                            await claim_state.delivery.ensure_lease(client, force=True)
                # Wait renewals never report reader observations or delivery.
                # Only a successful
                # explicit beat can publish a newly emitted watermark.
                if claim_state is not None and (
                    not args.follow or claim_state.reader_beat_due()
                    or claim_state.fetched_through != claim_state.reported_through
                ):
                    await _check_watch_beat(client, claim_state)
                run = _current_run()
                if run is not None and run.budget.expired():
                    await _deadline_exit()
                    return
                if progress:
                    cycle = await _progress_cycle(
                        client, claim_state.delivery, listen_set, follow=bool(args.follow),
                        poll_interval=args.poll_interval, project_dir=args.project_dir or None,
                        watched=watched,
                    )
                else:
                    cycle = (
                        await _fetch_cycle(
                            client, listen_set, reader_identity, seen, since,
                            follow=bool(args.follow), deadline=deadline,
                            poll_interval=args.poll_interval,
                            claim_state=claim_state,
                            project_dir=args.project_dir or None,
                            watched=watched,
                        )
                    )
                fresh, wakes, wait_result, used_fallback, fallback_completed, degraded = cycle
            except WatchDisplacedOnDetach:
                raise
            except WatchAuthFailed:
                raise
            except (WatchStop, WatchProtocolChanged):
                raise
            except WatchLeaseExpired:
                code = await _after_expired()
                if code is not None:
                    _apply_watch_exit(_current_run(), code)
                    return
                continue
            except WatchDisplaced:
                code = await _after_displaced()
                if code is not None:
                    _apply_watch_exit(_current_run(), code)
                    return
                continue
            except Exception as e:
                # transient server blip (e.g. hosta restart) must not kill a
                # long-lived --follow watcher; log and keep polling. This path
                # did not poll — do not record a completed fallback.
                print(f"inbox-wait: poll error ({e}); retrying", file=sys.stderr, flush=True)
                fresh, wakes, wait_result, used_fallback, fallback_completed, degraded = (
                    [], [], None, True, None, True)

            last_cycle_fallback = bool(used_fallback)
            if used_fallback:
                # Cuts keep the published since frozen. Fallback emits go
                # through `seen` so a recovered hold cannot double-wake.
                # Stamp is the RPC-return time from _fetch_cycle, not now
                # (a slow emit crossing the deadline must not skip G4).
                if fallback_completed is not None:
                    last_fallback_at = fallback_completed
            else:
                nxt = _wait_cursor(wait_result)
                if nxt:
                    since = nxt
                degraded_n = 0
                if not progress:
                    for m in fresh:
                        await _emit(m, client=client)
                        if claim_state is not None:
                            claim_state.record_delivery(m)
            if (args.follow and not used_fallback
                    and (wait_result or {}).get("status") == "ok"
                    and not fresh and not wakes):
                # F2: an ok wait that was all seen/echo/fyi would otherwise
                # re-issue immediately with the same since forever.
                if deadline is None or time.monotonic() < deadline:
                    await _sleep_budget(1.0)
            if (fresh or wakes) and not args.follow:
                run = _current_run()
                if run is not None:
                    run.record("NORMAL")
                return
            if (deadline is not None and time.monotonic() >= deadline
                    and not (args.follow and used_fallback)):
                # Degraded/legacy fall through to paced-sleep then the
                # common deadline-exit (G4). Healthy holds exit here.
                await _deadline_exit()
                return

            # OBSERVE the session, don't announce our own death. We outlive it
            # — measured: the watcher sits in its own process group, so a
            # group-directed kill aimed at the session never reaches us and an
            # exit hook would simply not fire on the commonest death. Being
            # alive is what makes this reportable at all.
            if watched:
                gone = process_is_gone(*watched)
                _record_probe(watched)
            else:
                gone = False
            if gone:
                # Confirm on a second poll before reporting. `process_is_gone`
                # already refuses to answer when it could not ask, so this is
                # belt-and-braces — but a false farewell is the expensive
                # direction, and one extra poll interval of latency on a death
                # report costs nothing that matters.
                gone_seen += 1
                if gone_seen >= 2:
                    # No gasp here, deliberately: the SESSION is what died,
                    # so there is nobody to tell to re-arm (WATCH-2).
                    await _farewell(client, reader_identity, args.project_dir or None)
                    run = _current_run()
                    if run is not None:
                        run.record("NORMAL")
                    return
            else:
                gone_seen = 0
            # Legacy 404/405: poll then sleep poll_interval (base cadence).
            # Degraded: first failed cycle (n == 0) re-holds immediately;
            # from n >= 1, sleep d_eff. Healthy holds already waited.
            if args.follow and used_fallback:
                if degraded:
                    if degraded_n >= 1:
                        await _sleep_budget(
                            _degraded_backoff_seconds(
                                args.poll_interval, degraded_n))
                    degraded_n += 1
                else:
                    await _sleep_budget(float(args.poll_interval))
                if deadline is not None and time.monotonic() >= deadline:
                    await _deadline_exit()
                    return
            elif not args.follow:
                await _sleep_budget(args.poll_interval)
    except _WATCH_CONTROL:
        raise


def _release_after_signal() -> None:
    """SIGTERM/SIGINT path: the loop in _run is unwinding (asyncio cancels the
    main task, so an await in its finally may never complete). Release the
    held claim on a FRESH loop, best-effort, bounded. Silent on failure —
    expiry still covers a lost release; this only shortens the successor's
    wait from EXPIRY to zero in the common case."""
    st = _ACTIVE_CLAIM
    if st is None or not st.held:
        return

    async def _go():
        client = _watcher_client()
        try:
            await asyncio.wait_for(st.release(client), 3.0)
        finally:
            try:
                await client.close()
            except Exception:
                pass
    try:
        asyncio.run(_go())
    except BaseException:
        pass


def _farewell_after_signal(
    window: float | None = None, poll: float | None = None,
) -> bool:
    """SIGTERM/SIGINT path: OBSERVE the session before dying, and farewell if
    it is positively gone. Returns True when a farewell was sent (the session
    died — there is nobody to gasp at), False otherwise (gasp as before).

    Bounded, synchronous, fresh loop — same constraints as
    _release_after_signal. Requires TWO consecutive positive observations
    (process_is_gone is already fail-safe: it never answers "gone" when it
    could not ask); a false farewell is the expensive direction, and a few
    hundred ms of latency on a death report costs nothing. No session
    identified (watched is None) stays permanently distinct from "gone":
    never a farewell.
    """
    watched = _WATCHED
    ident = _WATCHED_READER_IDENTITY
    if not isinstance(watched, tuple) or not ident:
        return False
    window = FAREWELL_ON_SIGNAL_WINDOW if window is None else window
    poll = FAREWELL_ON_SIGNAL_POLL if poll is None else poll
    deadline = time.monotonic() + window
    gone_seen = 0
    while True:
        try:
            gone = process_is_gone(*watched)
        except Exception:
            gone = False
        _record_probe(watched)
        gone_seen = gone_seen + 1 if gone else 0
        if gone_seen >= 2:
            break
        if time.monotonic() >= deadline:
            return False
        time.sleep(poll)

    async def _go():
        client = _watcher_client()
        try:
            await asyncio.wait_for(
                _farewell(client, ident, _WATCHED_PROJECT_DIR), 3.0)
        finally:
            try:
                await client.close()
            except Exception:
                pass
    try:
        asyncio.run(_go())
    except BaseException:
        return False
    print(
        "inbox-wait: the watched session exited while this watcher was being "
        "stopped — farewell recorded (the seat reads as exited, not silent)",
        file=sys.stderr, flush=True,
    )
    return True


#: Exit codes the signal handlers raise → the signal's name, for the gasp.
#: SIGKILL cannot be caught — for that death the roster's watcher_alive going
#: stale, or (FAREWELL-2) this watcher outliving the group kill and observing
#: the exit from the orphan path, are the detectors.
_SIGNAL_EXIT_CODES = {143: "SIGTERM", 129: "SIGHUP"}


def _on_sigterm(signum, frame):
    global _PROGRESS_STOP
    if _ACTIVE_CLAIM is not None and _ACTIVE_CLAIM.delivery is not None:
        _PROGRESS_STOP = True
        return
    raise SystemExit(143)


def _on_sigint(signum, frame):
    if _ACTIVE_CLAIM is not None and _ACTIVE_CLAIM.delivery is not None:
        _on_sigterm(signum, frame)
        return
    raise KeyboardInterrupt


def _on_sighup(signum, frame):
    if _ACTIVE_CLAIM is not None and _ACTIVE_CLAIM.delivery is not None:
        _on_sigterm(signum, frame)
        return
    raise SystemExit(129)


def _install_signal_handlers() -> None:
    """WATCH-2: a kill must not be a silent deafening. SIGTERM is how a
    supervisor or TaskStop ends this process; the handler raises SystemExit
    so the asyncio loop unwinds, and main() then observes the session and
    either farewells (it is gone) or gasps (it is alive, and now deaf).
    FAREWELL-2 adds SIGHUP — a closed terminal / hung-up controlling tty
    delivers it; unhandled it was a silent death with no observation."""
    signal.signal(signal.SIGTERM, _on_sigterm)
    signal.signal(signal.SIGINT, _on_sigint)
    try:
        signal.signal(signal.SIGHUP, _on_sighup)
    except (AttributeError, ValueError, OSError):
        pass  # no SIGHUP on this platform / not the main thread


def main() -> None:
    from engram_mcp import maybe_print_build_stamp

    maybe_print_build_stamp()
    _install_log_clock()  # LOG-NO-CLOCK-1 — before anything can log
    p = argparse.ArgumentParser(
        prog="engram-inbox-wait",
        description="Watch the engram inbox and emit on new mail (wakes a dormant session).",
    )
    p.add_argument("--project-dir", default="", help="working dir for identity (project/listen_set resolution)")
    p.add_argument("--address", default="", help="CSV override of the listen_set to watch")
    p.add_argument("--identity", default="", help=(
        "explicit identity assertion (WATCH-1): listen as this seat, "
        "overriding any inherited env or seat file. Required when the "
        "intended identity does not derive from the project name."
    ))
    p.add_argument("--poll-interval", type=float, default=45.0, help="seconds between polls (default 45)")
    p.add_argument("--follow", action="store_true", help="keep running, emit a line per message (Monitor mode)")
    p.add_argument("--timeout", type=float, default=0.0, help="max seconds to wait in one-shot mode (0=forever)")
    p.add_argument("--include-existing", action="store_true", help="also wake on already-unread backlog")
    p.add_argument("--claim", action="store_true", help=(
        "hold the one-seat-one-watch claim (watch-claim v2): claim before "
        "polling, beat each poll, exit DISPLACED for supervisor respawn"))
    p.add_argument("--fifo", default="", help=(
        "write wake lines to this FIFO instead of stdout; the watcher waits "
        "until a consumer attaches (and exits if its bridge dies meanwhile), "
        "with --claim the claim follows the attach — a FIFO nobody reads "
        "never claims coverage — and a consumer that detaches is waited for "
        "again, the lost line re-sent"))
    args = p.parse_args()
    if args.timeout <= 0:
        args.timeout = None

    _install_signal_handlers()

    try:
        try:
            sys.exit(asyncio.run(_run(args)))
        except KeyboardInterrupt:
            _release_after_signal()
            # Observe before announcing: if the session is gone, this is its
            # exit, not a deafening — farewell, and no gasp (WATCH-2: nobody
            # left to tell). Only a session that is still alive gets the gasp.
            if not _farewell_after_signal():
                _dying_gasp("interrupted (SIGINT) with the session possibly alive")
            sys.exit(0)
        except SystemExit as e:
            name = _SIGNAL_EXIT_CODES.get(e.code)
            if name:
                _release_after_signal()
                if not _farewell_after_signal():
                    _dying_gasp(f"killed ({name}) with the session possibly alive")
            raise
    finally:
        _flush_probe_publisher()


if __name__ == "__main__":
    main()
