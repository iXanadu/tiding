import asyncio
import email.utils
import ipaddress
import json
import logging
import os
import re
import socket
from collections.abc import Callable
from contextvars import ContextVar
from datetime import datetime, timezone

import httpx

from engram_mcp.identity import (
    _is_valid_seat, derive_project_name, identity_anchor_dir, remember_project_dir,
    resolve_session_identity,
)
from engram_mcp.model import resolve_model
from engram_mcp.session_token import SESSION_TOKEN_PREFIX, remove_session_token

# TIME-1: the server's clock as of the LAST response seen, captured from the
# HTTP Date header every request already carries — engram's host clock is the
# fleet's ordering authority, and this costs zero extra requests. The banner
# renderer reads it so every tool result shows the agent an authoritative
# "now" (models otherwise quote stale timestamps from context, because time
# does not pass between turns).
_LAST_SERVER_TIME: datetime | None = None


def _record_server_time(resp: httpx.Response) -> None:
    global _LAST_SERVER_TIME
    date_hdr = resp.headers.get("date")
    if not date_hdr:
        return
    try:
        _LAST_SERVER_TIME = email.utils.parsedate_to_datetime(date_hdr).astimezone(
            timezone.utc
        )
    except (TypeError, ValueError):
        pass


def last_server_time_iso() -> str | None:
    """UTC ISO stamp of the most recent server response, or None before one."""
    if _LAST_SERVER_TIME is None:
        return None
    return _LAST_SERVER_TIME.strftime("%Y-%m-%dT%H:%M:%SZ")


# ─── BRIDGE-2: auth health ──────────────────────────────────────────────────
# A dead credential must not be silent. Two consumers: a banner (so the human
# whose config holds the bad token learns it from their own screen, not from a
# peer reading logs) and a stop-gate (so best-effort retries back off instead
# of hammering a server that has already given a final answer).
_AUTH_FAILURES = 0
_AUTH_LAST_STATUS: int | None = None
_AUTH_LAST_PATH: str | None = None

# Deliberately small. A hard refusal is final, not flaky: the only reason to
# allow any repeat at all is a token rotated in-flight between two calls.
AUTH_REFUSAL_LIMIT = 3
_CONNECT_FAILURES = (httpx.ConnectError, httpx.ConnectTimeout)
_FALLBACK_CONNECT_TIMEOUT = 5.0
_PRIMARY_ONLY_SCOPES = {"inbox", "presence", "seat", "wake"}
_TAILSCALE_IPV4 = ipaddress.ip_network("100.64.0.0/10")
_STANDBY_URL_WARNING = (
    "Standby fallback disabled. ENGRAM_STANDBY_API_URL requires HTTPS "
    "or HTTP with a loopback, 100.64.0.0/10, or .ts.net host."
)
_UTC_STAMP = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}(?:\.[0-9]+)?Z")

# Held-wait classification only (not generic _request). 502/503/504/524
# are gateway cuts; 404/405 keep the pre-slice-1 / standby fallback.
TRANSIENT_GATEWAY_STATUSES = frozenset({502, 503, 504, 524})
_HELD_WAIT_LEGACY_STATUSES = frozenset({404, 405})
_HELD_WAIT_CUT_ERRORS = (
    httpx.TimeoutException,
    httpx.NetworkError,
    httpx.RemoteProtocolError,
    httpx.ProxyError,
    httpx.DecodingError,
    json.JSONDecodeError,
    UnicodeDecodeError,
)


def is_transient_held_wait_failure(exc: Exception) -> bool:
    """True when a held /memory/inbox/wait should fall back, not escape.

    HTTPStatusError (including a late in-band status decoded from a 200
    body): 502/503/504/524 are cuts; 404/405 are legacy fallback; 401/403
    are auth; everything else surfaces. With no error status, only the
    transport/decode types above count — no text matching, no blanket
    ValueError, no cancellation or displacement.
    """
    if isinstance(exc, httpx.HTTPStatusError):
        return exc.response.status_code in (
            TRANSIENT_GATEWAY_STATUSES | _HELD_WAIT_LEGACY_STATUSES)
    return isinstance(exc, _HELD_WAIT_CUT_ERRORS)


def _allowed_standby_url(value: str) -> bool:
    try:
        url = httpx.URL(value)
    except (httpx.InvalidURL, ValueError):
        return False
    host = url.host.lower().removesuffix(".")
    if not host:
        return False
    if url.scheme == "https":
        return True
    if url.scheme != "http":
        return False
    if host == "localhost" or host.endswith(".ts.net"):
        return True
    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        return False
    return ip.is_loopback or ip in _TAILSCALE_IPV4


class PrimaryUnreachable(RuntimeError):
    def __init__(self):
        super().__init__("primary unreachable")


class StandbyReadError(RuntimeError):
    pass


def _is_standby(result: object) -> bool:
    return isinstance(result, dict) and result.get("standby") is True


def standby_line(result: dict) -> str:
    if not _is_standby(result):
        return ""
    stamp = result.get("data_as_of")
    if not isinstance(stamp, str) or not _UTC_STAMP.fullmatch(stamp):
        stamp = "unknown"
    return f"Read from standby (data_as_of: {stamp})\n"


def _note_auth_failure(status: int, path: str) -> None:
    global _AUTH_FAILURES, _AUTH_LAST_STATUS, _AUTH_LAST_PATH
    _AUTH_FAILURES += 1
    _AUTH_LAST_STATUS, _AUTH_LAST_PATH = status, path


def _note_auth_ok() -> None:
    """Any authorised response clears the streak — a rotated-and-fixed token
    must not leave a session permanently marked as refused."""
    global _AUTH_FAILURES
    if _AUTH_FAILURES:
        _AUTH_FAILURES = 0


# Set by inbox_wait.primary() for the watcher operations. Side calls
# (presence, survey, farewell, release) leave this unset.
PRIMARY_OPS = frozenset({
    "inbox_wait", "inbox_list", "wake_poll", "watch_claim", "watch_beat",
    "watch_status", "watch_commit",
})
_PRIMARY_OP: ContextVar[str | None] = ContextVar("engram_primary_op", default=None)


def _on_primary_auth(status: int) -> None:
    """Hook: latch AUTH at the moment a primary call observes 401/403.

    inbox_wait binds this to the current WatchRun so a streamed 403 is
    recorded before response teardown can replace the exception. Only
    fires when primary() has tagged the in-flight operation.
    """
    return


def _record_primary_response(resp: httpx.Response, path: str) -> None:
    _record_server_time(resp)
    if resp.status_code in (401, 403):
        _note_auth_failure(resp.status_code, path)
        if _PRIMARY_OP.get() in PRIMARY_OPS:
            _on_primary_auth(resp.status_code)
    else:
        _note_auth_ok()


def _watch_reader_fields_refused(response: httpx.Response) -> bool:
    if response.status_code != 422:
        return False
    try:
        body = response.json()
    except ValueError:
        return False
    detail = body.get("detail") if isinstance(body, dict) else None
    errors = detail if isinstance(detail, list) else [detail]
    for error in errors:
        if isinstance(error, dict):
            loc = error.get("loc")
            if isinstance(loc, list) and loc and loc[-1] in (
                "reader_attached", "reader_observed_at",
            ):
                return True
            error = error.get("msg") or error.get("message")
        if isinstance(error, str) and re.search(r"\b(reader_attached|reader_observed_at)\b", error):
            return True
    return False


def _decode_response(resp: httpx.Response, *, primary_path: str | None,
                     content: bytearray | None = None, expected_status: int | None = None) -> dict:
    if expected_status is not None and resp.is_success and resp.status_code != expected_status:
        raise httpx.HTTPStatusError(
            f"Expected HTTP {expected_status}, got {resp.status_code}",
            request=resp.request, response=resp,
        )
    try:
        body = resp.json() if content is None else json.loads(content)
    except ValueError:
        if primary_path is None:
            raise StandbyReadError("Invalid standby response (data_as_of: unknown)") from None
        _record_primary_response(resp, primary_path)
        resp.raise_for_status()
        raise

    if _is_standby(body):
        if not resp.is_success:
            code = body.get("code") or f"HTTP {resp.status_code}"
            detail = body.get("detail")
            message = f"{code}: {detail}" if detail else str(code)
            raise StandbyReadError(standby_line(body) + message)
        return body
    if primary_path is None:
        raise StandbyReadError("Invalid standby response (data_as_of: unknown)")

    # An opted-in wait has already sent HTTP 200 by the time a credential
    # can be revoked mid-hold. Decode that late failure like an ordinary one.
    if (primary_path == "/memory/inbox/wait" and resp.is_success
            and resp.headers.get("X-Watch-Status") == "renewed" and body.get("status_code")):
        resp = httpx.Response(body["status_code"], request=resp.request, json=body)

    # Only live primary responses update the clock and auth state used by
    # primary-only presence and watch operations.
    _record_primary_response(resp, primary_path)
    if resp.status_code >= 400 and isinstance(body, dict):
        raw_detail = body.get("detail")
        if isinstance(raw_detail, dict) and isinstance(raw_detail.get("code"), str):
            code = raw_detail["code"]
            message = raw_detail.get("message")
            raw_detail = f"{code}: {message}" if isinstance(message, str) and message else code
        detail = str(raw_detail or "").strip()
        if detail:
            raise httpx.HTTPStatusError(
                f"{resp.status_code}: {detail}",
                request=resp.request, response=resp,
            )
    resp.raise_for_status()
    return body


def auth_health() -> tuple[int, int | None, str | None]:
    return _AUTH_FAILURES, _AUTH_LAST_STATUS, _AUTH_LAST_PATH


def auth_is_refused() -> bool:
    """True once the server has refused this credential repeatedly.

    Callers on BEST-EFFORT paths (heartbeat, presence, seat claim) check this
    and stop. Real tool calls do NOT check it — a user-initiated call should
    still attempt and surface its own error rather than be silently gated.
    """
    return _AUTH_FAILURES >= AUTH_REFUSAL_LIMIT


def identity_headers(api_token: str, *, seat: str = "") -> dict[str, str]:
    """Build headers for a bridge connection or a synchronous exit notice."""
    headers = {"X-Engram-Machine": socket.gethostname().split(".")[0].lower()}
    if api_token:
        headers["Authorization"] = f"Bearer {api_token}"
    if seat:
        headers["X-Engram-Seat"] = seat
    return headers


async def _attach_seat(request: httpx.Request) -> None:
    # A watcher can change seats between requests on the same connection.
    seat = (resolve_session_identity(identity_anchor_dir()) or "").partition("@")[0]
    if _is_valid_seat(seat):
        request.headers["X-Engram-Seat"] = seat


class MemoryClient:
    """Async HTTP client for the engram semantic memory REST API.

    Uses a persistent httpx.AsyncClient to reuse TCP connections across calls,
    avoiding connection setup overhead when multiple calls fire in parallel.
    """

    def __init__(
        self, base_url: str = "http://localhost:8920", api_token: str = "",
        *, standby_url: str = "", token_source: Callable[[], str] | None = None,
    ):
        self.base_url = base_url.rstrip("/")
        self.api_token = api_token
        self._watch_reader_fields_rejected = False
        standby_url = standby_url.strip()
        self.standby_warning = None
        if standby_url and not _allowed_standby_url(standby_url):
            self.standby_warning = _STANDBY_URL_WARNING
            logging.getLogger(__name__).warning(self.standby_warning)
            standby_url = ""
        headers = identity_headers(api_token)
        timeout = 30.0
        if standby_url:
            timeout = httpx.Timeout(30.0, connect=_FALLBACK_CONNECT_TIMEOUT)
        hooks = {"request": [_attach_seat]}
        if token_source is not None:
            async def attach_token(request: httpx.Request) -> None:
                try:
                    token = token_source()
                except (OSError, ValueError):
                    raise httpx.HTTPStatusError(
                        "401: Session token sidecar unavailable or invalid",
                        request=request, response=httpx.Response(401, request=request),
                    ) from None
                if token:
                    request.headers["Authorization"] = f"Bearer {token}"
            hooks["request"].append(attach_token)
        self._client = httpx.AsyncClient(
            base_url=self.base_url, headers=headers, timeout=timeout, event_hooks=hooks,
        )
        self._standby = None
        if standby_url:
            self._standby = httpx.AsyncClient(
                base_url=standby_url.rstrip("/"), headers=headers, timeout=timeout, event_hooks=hooks,
            )

    def use_session_token(self, token: str) -> None:
        self.api_token = token
        self._client.headers["Authorization"] = f"Bearer {token}"
        if self._standby is not None:
            self._standby.headers["Authorization"] = f"Bearer {token}"

    @property
    def standby_configured(self) -> bool:
        return self._standby is not None

    def _provenance_headers(self, project_dir: str | None) -> dict:
        """Per-request headers identifying which folder the caller is in.

        Server stores these into ``metadata.project`` / ``metadata.cwd`` on
        memory rows so the dashboard can filter by origin.

        Resolve through the session anchor (``remember_project_dir``) so an
        omitted ``project_dir`` reports the session's REAL project — via the
        startup-cwd anchor / ``.engram.cfg`` — instead of collapsing to
        ``admin`` / empty. Identity resolution already ran (and set the pin)
        before this call, so this only reads the effective directory.
        """
        effective = remember_project_dir(project_dir)
        headers = {
            "X-Engram-Project": derive_project_name(effective),
            "X-Engram-Cwd": (effective or "").strip(),
        }
        # MODEL-RECORD-1. Which MODEL did this, read from the harness's own
        # record — never asked of the agent (no tokens, not self-attestation)
        # and re-read per call, because the model can change mid-session.
        # `provider` cannot answer this any more: it names the HARNESS, and a
        # harness is no longer one model.
        #
        # The source travels WITH the value and is sent even when the model is
        # unknown. Without it, a blank field is ambiguous between "ran an
        # unrecorded model" and "nobody looked" — the exact half-populated
        # provenance field found on a peer's wire the same day this shipped.
        model, source = resolve_model()
        headers["X-Engram-Model-Source"] = source
        if model:
            headers["X-Engram-Model"] = model
        return headers

    async def _request(self, method: str, path: str, *, allow_standby: bool = False,
                       retry_read: bool = True, expected_status: int | None = None, **kwargs) -> dict:
        """Retry the primary once, with optional fallback after connection failures."""
        read_timed_out = False
        attempts = 2 if retry_read else 1
        for attempt in range(attempts):
            try:
                resp = await self._client.request(method, path, **kwargs)
                break
            except httpx.ReadTimeout:
                read_timed_out = True
                if attempt + 1 >= attempts:
                    raise
            except _CONNECT_FAILURES:
                if attempt + 1 >= attempts:
                    if self._standby is None or read_timed_out:
                        raise
                    if not allow_standby:
                        raise PrimaryUnreachable() from None
                    return await self._request_standby(
                        self._standby, method, path, expected_status=expected_status, **kwargs,
                    )
            await asyncio.sleep(0.5)

        return _decode_response(resp, primary_path=path, expected_status=expected_status)

    async def _request_standby(
        self, standby: httpx.AsyncClient, method: str, path: str, *,
        expected_status: int | None = None, **kwargs,
    ) -> dict:
        if path in {"/memory/get", "/memory/keys", "/memory/search"}:
            body = kwargs["json"]
            if (body["scope"].strip().lower() in _PRIMARY_ONLY_SCOPES
                    or body.get("key", "").strip().lower().startswith("inbox/")
                    or body.get("prefix", "").strip().lower().startswith("inbox/")):
                raise PrimaryUnreachable() from None
        if path == "/memory/search":
            body = dict(kwargs["json"])
            body.pop("listen_set", None)
            body.pop("reader_identity", None)
            kwargs["json"] = body
        try:
            resp = await standby.request(method, path, **kwargs)
        except httpx.RequestError:
            raise StandbyReadError("Standby request failed (data_as_of: unknown)") from None
        return _decode_response(resp, primary_path=None, expected_status=expected_status)

    async def store(
        self,
        key: str,
        value: str,
        namespace: str,
        scope: str,
        user_id: str,
        project: str | None = None,
        tags: str = "",
        project_dir: str | None = None,
        listen_set: list[str] | None = None,
        reader_identity: str | None = None,
        if_match: str | None = None,
    ) -> dict:
        body: dict = {
            "namespace": namespace,
            "key": key,
            "value": value,
            "scope": scope,
            "user_id": user_id,
            "tags": tags,
        }
        if project is not None:
            body["project"] = project
        if listen_set:
            body["listen_set"] = listen_set
        if reader_identity:
            body["reader_identity"] = reader_identity
        if if_match is not None:
            # MEM-4: make the write conditional on the value being unchanged
            # since we read it. Empty string asserts the key is unused.
            body["if_match"] = if_match
        return await self._request(
            "POST",
            "/memory/set",
            json=body,
            headers=self._provenance_headers(project_dir),
        )

    async def get(
        self,
        key: str,
        namespace: str,
        scope: str,
        user_id: str,
        project: str | None = None,
        project_dir: str | None = None,
    ) -> dict:
        body: dict = {
            "namespace": namespace,
            "key": key,
            "scope": scope,
            "user_id": user_id,
        }
        if project is not None:
            body["project"] = project
        return await self._request(
            "POST",
            "/memory/get",
            allow_standby=True,
            json=body,
            headers=self._provenance_headers(project_dir),
        )

    async def search(
        self,
        query: str,
        scope: str,
        user_id: str,
        project: str | None = None,
        limit: int = 5,
        namespace: str | None = None,
        namespaces: list[str] | None = None,
        listen_set: list[str] | None = None,
        reader_identity: str | None = None,
        project_dir: str | None = None,
        snippet_lines: int | None = None,
    ) -> dict:
        body: dict = {
            "query": query,
            "scope": scope,
            "user_id": user_id,
            "limit": limit,
        }
        if snippet_lines:
            body["snippet_lines"] = snippet_lines
        if project is not None:
            body["project"] = project
        if namespaces:
            body["namespaces"] = namespaces
        elif namespace:
            body["namespace"] = namespace
        if listen_set:
            body["listen_set"] = listen_set
        if reader_identity:
            body["reader_identity"] = reader_identity
        return await self._request(
            "POST",
            "/memory/search",
            allow_standby=True,
            json=body,
            headers=self._provenance_headers(project_dir),
        )

    async def keys(
        self,
        prefix: str,
        scope: str,
        user_id: str,
        project: str | None = None,
        limit: int = 500,
        namespaces: list[str] | None = None,
        project_dir: str | None = None,
    ) -> dict:
        """Deterministic key enumeration under a prefix (MEM-2). No embedding;
        key-ordered; response carries `total` so truncation is legible."""
        body: dict = {
            "prefix": prefix,
            "scope": scope,
            "user_id": user_id,
            "limit": limit,
        }
        if project is not None:
            body["project"] = project
        if namespaces:
            body["namespaces"] = namespaces
        return await self._request(
            "POST",
            "/memory/keys",
            allow_standby=True,
            json=body,
            headers=self._provenance_headers(project_dir),
        )

    async def whoami(self, *, allow_standby: bool = True) -> dict:
        """Return the authenticated principal record. Requires a valid
        bearer token; returns 401 if anonymous."""
        return await self._request("GET", "/whoami", allow_standby=allow_standby)

    async def project_info(self, name: str) -> dict:
        """PROJECT-RENAME-1: is ``name`` current, or an old name of another
        project? Shape: ``{project, canonical, renamed, old_names}``."""
        return await self._request("GET", f"/memory/project/{name}")

    async def namespaces(self) -> dict:
        """Return the namespaces the caller can read/write, with wildcards
        expanded server-side to concrete namespaces. Requires a valid token.
        Shape: ``{"status": "ok", "read": [...], "write": [...]}``."""
        return await self._request("GET", "/namespaces")

    async def inbox_wait(
        self,
        listen_set: list[str],
        reader_identity: str | None = None,
        since: str | None = None,
        timeout_seconds: float = 300.0,
        watch_nonce: str | None = None,
        watch_renewed: Callable[[], None] | None = None,
    ) -> dict:
        """Held POST /memory/inbox/wait — mail AND wakes, until timeout.

        Client timeout is the hold plus a small cushion so a server-side
        300 s cap returns as ``status=timeout`` rather than a transport
        abort. A transport timeout is the caller's cue to fall back.
        """
        payload: dict = {
            "listen_set": listen_set,
            "timeout_seconds": timeout_seconds,
        }
        if reader_identity:
            payload["reader_identity"] = reader_identity
        if since:
            payload["since"] = since
        http_timeout = httpx.Timeout(timeout_seconds + 30.0, connect=10.0)
        if watch_nonce:
            payload["watch_nonce"] = watch_nonce
        # Stream every wait so the status is visible before any body. On a
        # non-success status, raise_for_status before reading — a truncated
        # 403 or 500 still classifies by status. Unclaimed waits stay off
        # the early-ack path (no X-Watch-Ack); claimed waits keep it.
        early_ack = bool(watch_nonce and watch_renewed is not None)
        path = "/memory/inbox/wait"
        headers = {"X-Watch-Ack": "early"} if early_ack else None
        async with self._client.stream(
            "POST", path, json=payload, timeout=http_timeout,
            headers=headers,
        ) as response:
            if not response.is_success:
                _record_primary_response(response, path)
                response.raise_for_status()
            if response.headers.get("X-Watch-Status") == "renewed":
                if watch_renewed is not None:
                    watch_renewed()
                content = bytearray()
                async for chunk in response.aiter_bytes():
                    # Only leading newlines acknowledge refreshes. HTTP chunks
                    # may combine several of them with the final JSON.
                    if not content and chunk.startswith(b"\n"):
                        if watch_renewed is not None:
                            watch_renewed()
                        chunk = chunk.lstrip(b"\n")
                    content.extend(chunk)
                return _decode_response(response, primary_path=path, content=content)
            await response.aread()
            return _decode_response(response, primary_path=path)

    async def wake_poll(
        self,
        listen_set: list[str],
        reader_identity: str | None = None,
        since: str | None = None,
    ) -> dict:
        """Band D 10a: one non-blocking fetch of unexpired wake rows for the
        listen_set. The server never pops — every live watcher on a shared
        address sees the wake and dedupes by id, exactly like mail `seen`."""
        payload: dict = {"listen_set": listen_set, "timeout_seconds": 0}
        if reader_identity:
            payload["reader_identity"] = reader_identity
        if since:
            payload["since"] = since
        return await self._request("POST", "/memory/wake/poll", json=payload)

    async def session_addresses(self, project: str | None = None) -> dict:
        """ADDR-REG: every name the store holds (optionally one project's
        subtree), each with its mail count, liveness facts, and why the
        allocator would skip it. Shape: ``{"status": "ok", "entries": [...]}``."""
        params = {"project": project} if project else None
        return await self._request("GET", "/session/addresses", params=params)

    async def inbox_send(
        self,
        to: str | list[str],
        body: str,
        subject: str = "",
        from_: str | None = None,
        thread_id: str | None = None,
        project_dir: str | None = None,
        intent: str | None = None,
        supersedes: str | None = None,
        listen_set: list[str] | None = None,
        from_lane: str | None = None,
        in_reply_to: str | None = None,
    ) -> dict:
        payload: dict = {"to": to, "body": body, "subject": subject}
        if in_reply_to:
            # Step 12: the id this message ANSWERS — what makes "a reply to
            # that ask" recoverable for the handled discriminator.
            payload["in_reply_to"] = in_reply_to
        if from_lane:
            # LANE-5: the sender's immortal lane — recipients' replies route
            # here so they survive this session's death. Empty = legacy routing.
            payload["from_lane"] = from_lane
        if from_:
            payload["from_"] = from_
        if thread_id:
            payload["thread_id"] = thread_id
        if intent:
            payload["intent"] = intent
        if supersedes:
            payload["supersedes"] = supersedes
        if listen_set:
            # ADDR-1: the server cannot reconstruct this from from_ once a
            # session holds a seat — the identity string carries neither the
            # project group address nor channel subscriptions.
            payload["listen_set"] = listen_set
        return await self._request(
            "POST",
            "/memory/send",
            json=payload,
            headers=self._provenance_headers(project_dir),
        )

    async def presence_update(
        self,
        identity: str,
        project: str,
        state: str = "running",
        provider: str | None = "unknown",
        overlays: list[str] | None = None,
        channels: list[str] | None = None,
        session_nonce: str | None = None,
        project_dir: str | None = None,
        watcher: bool = False,
        host: str | None = None,
        activity: bool = True,
    ) -> dict:
        """Self-reported liveness heartbeat (MSG-4).

        ``watcher=True`` marks the beat as coming from the inbox watcher
        rather than the session: it records that an EAR is alive at this
        address (MSG-5) and refreshes liveness (SEAT-7) without touching the
        state the session reported.

        ``host`` (PRES-2) stamps the box this beat comes from — the server
        cannot derive it, and the seat-exempt admin role has no seat row to
        join one from.
        """
        return await self._request(
            "POST",
            "/memory/presence",
            json={
                "identity": identity,
                "project": project,
                "state": state,
                "provider": provider,
                "overlays": overlays or [],
                "channels": channels or [],
                "session_nonce": session_nonce,
                "watcher": watcher,
                "host": host,
                # AGENT-ACTIVE-1: False on the bridge's keep-alive timer.
                "activity": activity,
            },
            headers=self._provenance_headers(project_dir),
        )

    async def presence_farewell(
        self,
        identity: str,
        project: str,
        project_dir: str | None = None,
    ) -> dict:
        """Report that the watched SESSION process is gone.

        Sent by the watcher, which OUTLIVES its session and therefore observes
        the death rather than announcing its own. A dying process is a poor
        reporter — it may never be scheduled, and SIGKILL gives it nothing to
        say — so the farewell is an observation, not a last gasp.

        Only ever sent for an observed transition alive → gone. A watcher that
        is killed itself sends nothing, and that silence is correct: absence of
        a farewell means nothing at all.
        """
        return await self._request(
            "POST",
            "/memory/presence",
            json={
                "identity": identity,
                "project": project,
                "state": "running",  # ignored on the farewell path
                "farewell": True,
            },
            headers=self._provenance_headers(project_dir),
        )

    async def session_claim(
        self,
        session_key: str,
        project: str,
        provider: str = "unknown",
        session_nonce: str | None = None,
        host: str | None = None,
        preferred_seat: str | None = None,
        project_dir: str | None = None,
        runtime_seat: bool = False,
        assigned_by: str | None = None,
        assigned_role: str | None = None,
        holder_key_name: str | None = None,
    ) -> dict:
        """Claim this session's unique inbox address (SEAT-3).

        Idempotent on ``session_key`` — safe to call on every heartbeat.
        ``runtime_seat=True`` (ID-2) tells the server the preferred seat was
        taken deliberately mid-session, so continuity should MOVE the
        registration to it rather than answer with the seat already held.
        """
        requesting_role = assigned_role is not None or holder_key_name is not None
        if requesting_role and not (assigned_role and holder_key_name):
            raise ValueError("A role grant requires both assigned_role and holder_key_name")
        result = await self._request(
            "POST",
            "/session/claim",
            json={
                "session_key": session_key,
                "project": project,
                "provider": provider,
                "session_nonce": session_nonce,
                "host": host,
                "preferred_seat": preferred_seat,
                "runtime_seat": runtime_seat,
                **({"assigned_by": assigned_by} if assigned_by else {}),
                **({"assigned_role": assigned_role, "holder_key_name": holder_key_name}
                   if requesting_role else {}),
            },
            headers=self._provenance_headers(project_dir),
        )
        if requesting_role and (
            result.get("status") != "ok" or not result.get("seat") or result.get("assigned_role") != assigned_role
        ):
            raise ValueError("Server did not confirm the requested role grant")
        return result

    async def role_capabilities(self) -> dict:
        try:
            return await self._request("GET", "/session/role-capabilities")
        except httpx.HTTPStatusError as exc:
            if exc.response.status_code == 404:
                return {"role_claim_grant": False, "role_history": False}
            raise

    async def role_history(
        self, *, query: str | None = None, since: str | None = None, until: str | None = None,
        thread_id: str | None = None, counterpart: str | None = None, cursor: str | None = None,
        limit: int = 25,
    ) -> dict:
        body = {
            "query": query, "since": since, "until": until, "thread_id": thread_id,
            "counterpart": counterpart, "cursor": cursor, "limit": limit,
        }
        return await self._request(
            "POST", "/memory/role-history", json={key: value for key, value in body.items() if value is not None},
        )

    async def session_release(
        self,
        session_key: str,
        project: str,
        project_dir: str | None = None,
        evidence: str | None = None,
        session_nonce: str | None = None,
    ) -> dict:
        """Free this session's seat immediately (SEAT-3 / SEAT-RELEASE-FENCE-1).

        ``session_nonce`` is optional (WIRE-1). When supplied it must be the
        nonce THIS process claimed with — never a lookup of the current
        holder — so a delayed Stop cannot free a successor's seat.
        """
        body: dict = {"session_key": session_key, "project": project}
        if evidence is not None:
            body["evidence"] = evidence
        if session_nonce is not None:
            body["session_nonce"] = session_nonce
        token = self.api_token
        result = await self._request(
            "POST",
            "/session/release",
            json=body,
            headers=self._provenance_headers(project_dir),
        )
        if result.get("released") and token.startswith(SESSION_TOKEN_PREFIX):
            remove_session_token(session_key, token)
        return result

    async def roster(
        self,
        project: str | None = None,
        channel: str | None = None,
        include_done: bool = False,
        project_dir: str | None = None,
    ) -> dict:
        """Who is live on a project / #channel / the whole box (MSG-4)."""
        return await self._request(
            "POST",
            "/memory/roster",
            json={
                "project": project,
                "channel": channel,
                "include_done": include_done,
            },
            headers=self._provenance_headers(project_dir),
        )

    # ─── Watch-claim (docs/design/watch-claim.md v2) ────────────────────────
    async def watch_claim(self, seat: str, nonce: str, armed_by: str,
                          project_dir: str, listen_set: list[str],
                          host: str | None = None,
                          seat_nonce: str | None = None, *, progress: dict | None = None) -> dict:
        return await self._request("POST", "/session/watch/claim", json={
            "seat": seat, "nonce": nonce, "armed_by": armed_by,
            "project_dir": project_dir, "listen_set": listen_set,
            "host": host,
            # WATCH-CLAIM-4(b): the seat register's nonce for the session
            # this watcher serves, so the claim follows the seat.
            "seat_nonce": seat_nonce,
            **(progress or {}),
        }, headers=self._provenance_headers(None), retry_read=progress is None,
            **({"timeout": 5.0} if progress is not None else {}))

    async def watch_beat(self, seat: str, nonce: str,
                         fetched_through: str | None = None, *,
                         reader_attached: bool | None = None,
                         reader_observed_at: str | None = None,
                         fence: dict | None = None) -> dict:
        payload = {"seat": seat, "nonce": nonce, "fetched_through": fetched_through}
        if fence is not None:
            return await self._request("POST", "/session/watch/beat", json={
                **payload, **fence, "reader_attached": reader_attached,
                "reader_observed_at": reader_observed_at,
            }, headers=self._provenance_headers(None), retry_read=False, timeout=5.0)
        headers = self._provenance_headers(None)
        # A detach report must get out of the reattach path promptly.
        retry_read = reader_attached is not False
        if reader_attached is not None and not self._watch_reader_fields_rejected:
            try:
                return await self._request("POST", "/session/watch/beat", json={
                    **payload, "reader_attached": reader_attached,
                    "reader_observed_at": reader_observed_at,
                }, headers=headers, retry_read=retry_read)
            except httpx.HTTPStatusError as exc:
                if not _watch_reader_fields_refused(exc.response):
                    raise
                # Older servers reject extra fields. This client stays bound
                # to one primary for the life of the watcher.
                self._watch_reader_fields_rejected = True
                retry_read = False
        return await self._request("POST", "/session/watch/beat", json=payload,
                                   headers=headers, retry_read=retry_read)

    async def watch_release(self, seat: str, nonce: str, *, fence: dict | None = None) -> dict:
        return await self._request("POST", "/session/watch/release", json={
            "seat": seat, "nonce": nonce, **(fence or {}),
        }, headers=self._provenance_headers(None))

    async def watch_status(self, seat: str, *, capabilities: bool = False) -> dict:
        """Read the seat's coverage: covered, uncovered, or unknown."""
        return await self._request("GET", "/session/watch/status",
                                   params={"seat": seat, **({"capabilities": "true"} if capabilities else {})},
                                   headers=self._provenance_headers(None),
                                   retry_read=not capabilities,
                                   **({"timeout": 5.0} if capabilities else {}))

    async def watch_commit(self, operation: dict) -> dict:
        return await self._request("POST", "/session/watch/commit", json=operation,
                                   retry_read=False, timeout=5.0)

    async def watch_fetch(self, op: str, payload: dict) -> dict:
        path = {
            "inbox_wait": "/memory/inbox/wait",
            "inbox_list": "/memory/inbox",
            "wake_poll": "/memory/wake/poll",
        }[op]
        timeout = httpx.Timeout(payload.get("timeout_seconds", 0) + 5.0, connect=5.0)
        return await self._request("POST", path, json=payload, retry_read=False, timeout=timeout)

    async def inbox_list(
        self,
        listen_set: list[str],
        reader_identity: str | None = None,
        unread_only: bool = True,
        limit: int = 20,
        project_dir: str | None = None,
        newest_first: bool = False,
        include_resolved: bool = False,
        since: str | None = None,
    ) -> dict:
        body: dict = {
            "listen_set": listen_set,
            "reader_identity": reader_identity,
            "unread_only": unread_only,
            "limit": limit,
            "newest_first": newest_first,
            "include_resolved": include_resolved,
        }
        if since:
            body["since"] = since
        return await self._request(
            "POST",
            "/memory/inbox",
            json=body,
            headers=self._provenance_headers(project_dir),
        )

    async def inbox_ack(
        self,
        message_id: str,
        reader_identity: str,
        project_dir: str | None = None,
    ) -> dict:
        return await self._request(
            "POST",
            f"/memory/inbox/{message_id}/ack",
            json={"reader_identity": reader_identity},
            headers=self._provenance_headers(project_dir),
        )

    async def inbox_archive(
        self,
        message_id: str,
        reader_identity: str,
        project_dir: str | None = None,
    ) -> dict:
        return await self._request(
            "POST",
            f"/memory/inbox/{message_id}/archive",
            json={"reader_identity": reader_identity},
            headers=self._provenance_headers(project_dir),
        )

    async def inbox_resolve(
        self,
        message_id: str,
        reader_identity: str,
        project_dir: str | None = None,
    ) -> dict:
        return await self._request(
            "POST",
            f"/memory/inbox/{message_id}/resolve",
            json={"reader_identity": reader_identity},
            headers=self._provenance_headers(project_dir),
        )

    async def inbox_resolve_thread(
        self,
        thread_id: str,
        listen_set: list[str],
        reader_identity: str | None = None,
        project_dir: str | None = None,
    ) -> dict:
        return await self._request(
            "POST",
            "/memory/inbox/resolve-thread",
            json={
                "thread_id": thread_id,
                "listen_set": listen_set,
                "reader_identity": reader_identity,
            },
            headers=self._provenance_headers(project_dir),
        )

    async def supersede(
        self,
        key: str,
        namespace: str,
        project: str | None,
        target_user_id: str,
        reason: str,
        replacement_key: str | None = None,
        project_dir: str | None = None,
        scope: str = "project",
    ) -> dict:
        body: dict = {
            "namespace": namespace,
            "key": key,
            "scope": scope,
            "project": project,
            "target_user_id": target_user_id,
            "reason": reason,
        }
        if replacement_key:
            body["replacement_key"] = replacement_key
        return await self._request(
            "POST", "/memory/supersede", json=body,
            headers=self._provenance_headers(project_dir),
        )

    async def flag_deletion(
        self,
        key: str,
        namespace: str,
        scope: str,
        user_id: str,
        reason: str,
        project: str | None = None,
        project_dir: str | None = None,
    ) -> dict:
        body: dict = {
            "namespace": namespace,
            "key": key,
            "scope": scope,
            "user_id": user_id,
            "reason": reason,
        }
        if project is not None:
            body["project"] = project
        return await self._request(
            "POST", "/memory/flag_deletion", json=body,
            headers=self._provenance_headers(project_dir),
        )

    async def forget(
        self,
        key: str,
        namespace: str,
        scope: str,
        user_id: str,
        project: str | None = None,
        project_dir: str | None = None,
    ) -> dict:
        body: dict = {
            "namespace": namespace,
            "key": key,
            "scope": scope,
            "user_id": user_id,
        }
        if project is not None:
            body["project"] = project
        return await self._request(
            "POST",
            "/memory/forget",
            json=body,
            headers=self._provenance_headers(project_dir),
        )

    async def health(self, *, allow_standby: bool = True) -> dict:
        timeout = 10.0
        if self.standby_configured:
            timeout = httpx.Timeout(10.0, connect=_FALLBACK_CONNECT_TIMEOUT)
        return await self._request(
            "GET", "/health", allow_standby=allow_standby, expected_status=200, timeout=timeout,
        )

    async def close(self):
        await self._client.aclose()
        if self._standby is not None:
            await self._standby.aclose()
