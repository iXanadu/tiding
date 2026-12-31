"""MCP server providing persistent semantic memory for Claude Code."""

import asyncio
import os
import re
import sys
import subprocess
import threading
import time
import uuid
from collections.abc import Awaitable
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

import httpx
from mcp import types
from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError

from engram_mcp import identity as session_identity
from engram_mcp._health import health_usable
from engram_mcp.client import (
    MemoryClient, PrimaryUnreachable, StandbyReadError, identity_headers,
    last_server_time_iso, standby_line,
)
from engram_mcp.client import AUTH_REFUSAL_LIMIT, auth_health, auth_is_refused
from engram_mcp.config import CONFIG_SOURCE, settings
from engram_mcp.session_token import (
    remove_session_token, sweep_session_tokens, valid_session_token, write_session_token,
)
from engram_mcp.identity import (
    ADMIN_ROLE,
    SHARED_ROLE_IDENTITIES,
    qualify_admin_target,
    INBOX_IDENTITY_ENV,
    SESSION_KEY_ENV,
    _is_valid_seat,
    _normalize_seat,
    admin_was_fallback,
    current_seat,
    derive_project_name,
    hostname,
    identity_override_notice,
    read_seat_file,
    reader_to_address,
    record_session_process,
    remember_project_dir,
    identity_anchor_dir,
    resolve_channels,
    resolve_provider,
    resolve_session_key,
    seat_file_path,
    sender_lane,
    take_seat,
)
from engram_mcp.scoping import (
    AmbiguousIdentity,
    ensure_project_identity,
    is_real_project_name,
    resolve_partition,
    resolve_project_name,
    write_project_cfg,
)


@dataclass(frozen=True)
class _Principal:
    name: str | None
    namespace: str
    namespace_source: str


_PRINCIPAL_CACHE: _Principal | None = None
_PRINCIPAL_FETCHED = False  # latches only on a DEFINITIVE answer — see _get_principal_name
_PRINCIPAL_RETRY_AT = 0.0  # monotonic deadline gating the next attempt after a transient failure
PRINCIPAL_RETRY_SECONDS = 30.0

def resolve_session_nonce(environ: dict | None = None) -> str:
    """Incarnation id for claim/release fencing (SEAT-RELEASE-FENCE-1).

    Launcher-injected ``ENGRAM_SESSION_NONCE`` wins so a Stop path can send
    the same value this process claimed with. Otherwise mint a fresh uuid.
    """
    env = os.environ if environ is None else environ
    injected = (env.get("ENGRAM_SESSION_NONCE") or "").strip()
    return injected or uuid.uuid4().hex[:12]


# Per-process nonce: seat-collision detection + SEAT-RELEASE-FENCE-1.
# A launcher that must later release THIS incarnation (e.g. AB Stop) injects
# ENGRAM_SESSION_NONCE at daemon launch and persists that exact value — never
# look up the current seat row at Stop time (that would authorise a stale
# predecessor against its successor). Absent env: mint a fresh uuid
# (hand-launched / unmigrated). Same injected env across a bridge restart
# retains the incarnation; a new daemon spawn without the env mints anew.
# ENGRAM_SEAT_NONCE (watcher subprocess) is a different env: the bridge copies
# THIS value into the watcher at spawn so claim-follows-seat stays aligned.
_SESSION_NONCE = resolve_session_nonce()


def _own_project() -> str:
    """THIS session's project — for seat claims, heartbeats, runtime seats and
    "is that parent from another project" tests. Resolves from the identity
    ANCHOR, never from the per-call ``project_dir`` pin.

    ``remember_project_dir(project_dir)`` answers "which project's memory is
    this call reading?" and is last-explicit-wins by design. Until 2026-08-22
    four identity sites read it too, so ONE memory_store scoped to another
    project's folder re-derived the session's project, and the next heartbeat
    CLAIMED A NEW SEAT under that project: a live engram session became
    `projepsilon-claude-2` mid-huddle, its reply to the room was refused
    ("parent not in this session's listen_set"), and its wake stream read
    unheld until it took its seat back. compute_identity had been anchored
    since 81c6637 (2026-08-06); the claim's project had not. Same rule, same
    anchor: anything a per-call argument can move is not an identity.
    """
    return derive_project_name(identity_anchor_dir())


@dataclass(frozen=True)
class _LauncherSeat:
    session_key: str
    assigned_name: str | None
    provider: str | None
    project: str

    def allows_codex_repair(self, name: str, registered: str | None) -> bool:
        # Before the first grant, a restarted bridge may already own a
        # numbered seat in the registry. Wait for continuity to establish it.
        if self.provider != "codex" or registered is None:
            return False
        if re.fullmatch(r".+-codex-[1-9][0-9]*", registered):
            return False
        prefix = f"{self.project}-codex-"
        return name.startswith(prefix) and bool(
            re.fullmatch(r"[2-9]|[1-9][0-9]+", name[len(prefix):])
        )


def _read_launcher_seat() -> _LauncherSeat | None:
    key = (os.environ.get(SESSION_KEY_ENV) or "").strip().lower()
    if not key:
        return None
    return _LauncherSeat(
        session_key=key,
        assigned_name=(os.environ.get(INBOX_IDENTITY_ENV) or "").strip().lower() or None,
        provider=(os.environ.get("ENGRAM_PROVIDER") or "").strip().lower() or None,
        project=_own_project(),
    )


# Snapshot both before any tool call. A watcher may start or respawn after
# the launch directory's config has changed.
_PRESENCE_DIR = identity_anchor_dir()
_PRESENCE_PROJECT = derive_project_name(_PRESENCE_DIR)

_LAUNCHER_SEAT = _read_launcher_seat()
# The repair eligibility check and the server grant must see the same
# registration, even when the background heartbeat or another tool is due.
_SEAT_CLAIM_LOCK = asyncio.Lock()


def _keep_launched_seat() -> str:
    seat = _EXIT_NOTICE.get("seat")
    if seat:
        return f"Keep your registered seat {seat!r}."
    return "Registered seat: none. Keep your current address."


_SEAT_COLLISION: dict | None = None  # set/cleared by _heartbeat from server responses


def _format_recency(created_at_raw) -> str:
    """Render a memory's age as a prominent, dateable annotation.

    Memory is durable but not self-refreshing: a stored fact is only as current
    as the day it was written. Surfacing the date inline lets a reader date what
    it recites ("from memory, 2026-06-10, may be stale") instead of citing it as
    confirmed-current. Returns e.g. ``📅 2026-06-10 (3d ago)``, or "" if unknown.
    """
    if not created_at_raw:
        return ""
    try:
        dt = (
            created_at_raw
            if isinstance(created_at_raw, datetime)
            else datetime.fromisoformat(str(created_at_raw).replace("Z", "+00:00"))
        )
    except (ValueError, TypeError):
        return ""
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    days = (datetime.now(timezone.utc) - dt).days
    if days < 0:
        rel = "just now"
    elif days == 0:
        rel = "today"
    elif days == 1:
        rel = "1d ago"
    elif days < 30:
        rel = f"{days}d ago"
    elif days < 365:
        rel = f"{days // 30}mo ago"
    else:
        rel = f"{days // 365}y ago"
    return f"📅 {dt.date().isoformat()} ({rel})"


def _cache_principal(who: dict) -> _Principal:
    global _PRINCIPAL_CACHE, _PRINCIPAL_FETCHED
    if _PRINCIPAL_CACHE is None:
        _PRINCIPAL_CACHE = _Principal(who.get("name"), *settings.namespace_for(who))
        _PRINCIPAL_FETCHED = True
    return _PRINCIPAL_CACHE


async def _memory_namespace() -> str:
    if "memory_namespace" not in settings.model_fields_set:
        await _get_principal_name()
        if _PRINCIPAL_CACHE:
            return _PRINCIPAL_CACHE.namespace
    return settings.memory_namespace


async def _get_principal_name() -> str | None:
    """Fetch the authenticated principal's name via /whoami, cached.

    Returns the principal name on success, or None when the bridge is
    running anonymously / token invalid. Logs nothing — we don't want to
    fail memory ops just because /whoami isn't reachable; downstream
    falls back to ``user_id='unknown'`` in that case.

    Only a DEFINITIVE answer latches the cache: a successful /whoami (the
    server answered, whatever it said) or a missing token (config, which
    cannot heal within a process). A TRANSIENT failure — store down at
    session start, restarting mid-call — is retried after
    ``PRINCIPAL_RETRY_SECONDS`` instead of being cached forever. Latching
    the negative permanently demoted every write the session ever made to
    ``user_id='unknown'``, silently (PART-1, found live 2026-08-11 after
    a power cut took the store down: two sessions started against the
    dead store misfiled everything while memory_whoami — a fresh call —
    reported the correct principal).
    """
    global _PRINCIPAL_FETCHED, _PRINCIPAL_RETRY_AT
    if _PRINCIPAL_FETCHED:
        return _PRINCIPAL_CACHE.name if _PRINCIPAL_CACHE else None
    if not settings.memory_api_token:
        _PRINCIPAL_FETCHED = True
        return None
    now = time.monotonic()
    if now < _PRINCIPAL_RETRY_AT:
        return None
    try:
        # This lookup also runs inside write tools. Cache only primary identity.
        result = await _client.whoami(allow_standby=False)
    except Exception:
        _PRINCIPAL_RETRY_AT = now + PRINCIPAL_RETRY_SECONDS
        return None
    if standby_line(result):
        _PRINCIPAL_RETRY_AT = now + PRINCIPAL_RETRY_SECONDS
        return None
    return _cache_principal(result).name


async def _resolve_partition_with_identity(
    scope: str | None,
    project_dir: str | None,
    user_id_override: str | None = None,
    project_override: str | None = None,
    *,
    skip_principal_lookup: bool = False,
):
    """Wrap partition resolution with identity auto-write / ambiguous raise.

    For scope=project, invoke ensure_project_identity first — it auto-writes
    .engram.cfg under Rule 1 ($HOME) or Rule 2 (~/projects/<x>/.claude/),
    or raises AmbiguousIdentity for Rule 3 (ambiguous dir). After that,
    resolve_partition returns the (scope, user_id, project) triple, with
    user_id resolved to the authenticated principal name (Phase 3).

    When ``user_id_override`` or ``project_override`` are provided, they
    replace the auto-resolved values. If both are given for scope=project,
    skip ensure_project_identity entirely — caller has stated intent.
    """
    effective_scope = scope or settings.memory_default_scope
    both_overridden = bool(user_id_override) and bool(project_override)
    # Anchor the directory: explicit arg → session pin → bridge startup cwd.
    # Using the anchor (not the raw arg) lets the identity gate fire even when a
    # caller omits project_dir — a forgetful call can no longer slip past setup.
    effective_dir = remember_project_dir(project_dir or None)
    if effective_scope == "project" and not both_overridden:
        if effective_dir and Path(effective_dir).is_absolute():
            ensure_project_identity(effective_dir)  # side effect: returns cfg name or raises
    # Project reads pass an explicit writer or '*' either way. With fallback
    # enabled they can proceed without waiting on another primary request.
    needs_principal = effective_scope == "project" and not skip_principal_lookup
    principal_name = await _get_principal_name() if needs_principal else None
    resolved_scope, resolved_user_id, resolved_project = resolve_partition(
        scope or None,
        settings.memory_default_scope,
        effective_dir,
        principal_name=principal_name,
    )
    if user_id_override:
        resolved_user_id = user_id_override
    if project_override:
        resolved_project = project_override
    return resolved_scope, resolved_user_id, resolved_project


def _identity_error_message(e: AmbiguousIdentity) -> str:
    """Format a structured prompt for Claude when scope=project is ambiguous.

    Wording is deliberately imperative: past sessions have silently
    written to file-based ``.claude/projects/.../MEMORY.md`` when this
    error fires, hiding the prompt from the user. DO NOT do that.
    """
    # Offer the basename as option (1) only when it's a usable name. When it's
    # empty (the basename was a deploy label / placeholder) we skip the
    # suggestion and ask for a real name outright.
    if e.suggested:
        option_one = (
            f"     (1) Declare this folder as project '{e.suggested}' "
            f"(folder-name suggestion)?\n"
        )
    else:
        option_one = (
            "     (1) Provide a real project name "
            "(the folder name looks like a deploy label / placeholder, "
            "so it isn't offered as a default)?\n"
        )
    return (
        f"STOP. Project identity is required for scope=project at "
        f"'{e.project_dir}'.\n\n"
        f"DO NOT fall back to file-based memory "
        f"(`.claude/projects/*/MEMORY.md` or `MEMORY.md` anywhere).\n"
        f"DO NOT silently store the memory somewhere else.\n"
        f"DO NOT bury this prompt in a footnote while doing other work.\n"
        f"DO NOT skip the memory call and continue as if nothing happened.\n\n"
        f"Ask the user this exact question and WAIT for their answer:\n\n"
        f'  "I\'m in {e.project_dir}. This isn\'t a known project. For\n'
        f"   memory storage, do you want to:\n"
        f"{option_one}"
        f"     (2) Treat it as admin territory (project = admin)?\n"
        f'     (3) Use a custom project name?"\n\n'
        f"After the user picks, call:\n"
        f"  memory_declare_identity(project_dir='{e.project_dir}', name=<chosen>)\n"
        f"where <chosen> is the user's project name or 'admin'. Then retry\n"
        f"the original memory call.\n\n"
        f"This writes .engram.cfg at {e.project_dir} so identity persists — "
        f"you won't be asked again at this path."
    )


import re as _re

# Leaked tool-call markup at the TAIL of a message body: the sender's model
# closed its body string and kept emitting parameter tags, which the harness
# swallowed into the body value. Seen live twice from one session on the
# huddle's first night (2026-07-21) — the second time inside the message
# apologizing for the first. Signature is deliberately strict (trailing
# structured tags only) so a body that merely *discusses* XML is untouched.
_LEAK_RE = _re.compile(
    r"</body>\s*"
    r"(?:<subject>(?P<subject>.*?)</subject>\s*)?"
    r"(?:<project_dir>.*?</project_dir>\s*)?"
    r"(?:</invoke>.*)?\s*$",
    _re.DOTALL,
)


def _strip_leaked_markup(body: str, subject: str) -> tuple[str, str, str]:
    """Strip trailing leaked tool-call markup from an outbound message body.

    Returns (clean_body, effective_subject, warning). The leaked <subject>
    is salvaged into the send when the caller supplied none (it was plainly
    the intended subject). warning is '' when nothing was stripped.
    """
    m = _LEAK_RE.search(body)
    if not m or m.start() == 0:
        return body, subject, ""
    clean = body[: m.start()].rstrip()
    salvaged = (m.group("subject") or "").strip()
    effective_subject = subject or salvaged
    warning = (
        "\n⚠ Leaked tool-call markup was stripped from the tail of your message "
        "body (</body>/<subject>/... fragments). The clean text was sent"
        + (f" with salvaged subject '{effective_subject}'" if salvaged and not subject else "")
        + ". Check your tool-call formation: body/subject/project_dir are "
        "SEPARATE parameters, never inline tags."
    )
    return clean, effective_subject, warning


# Advisory fields are recognised by NAMING CONVENTION, not enumerated, so a
# field the server grows tomorrow reaches the agent without a bridge release.
#
# The previous shape read exactly one key — `guidance` — which meant
# `recipient_warnings` was discarded before any agent saw it: shipped, correct
# and working server-side, invisible to every MCP-connected session. A peer
# found it with one curl, comparing the direct HTTP response against the tool's.
#
# The instance was cheap; the CLASS is what matters. A whitelist of one fails
# SILENTLY — the server adds a field, agents go on not seeing it, and nothing
# errors on either side. Matching a suffix means the failure mode inverts: a new
# advisory shows up unbidden rather than vanishing unnoticed.
_ADVISORY_SUFFIX = "_warnings"
_SEAT_ACTION = re.compile(
    r"\b(?:memory_take_seat|relaunch\w*)\b"
    r"|\b(?:pick|choose|take|use)\b[^\n.?!]*\b(?:different|new|another)\s+(?:seat|name)\b"
    r"|\brename\s+(?:your(?:self|\s+(?:inbox\s+)?(?:seat|name|identity))|this\s+session)\b",
    re.IGNORECASE,
)


def _server_guidance(text: str) -> str:
    """Replace seat-changing instructions for launched sessions."""
    if _LAUNCHER_SEAT is not None and _SEAT_ACTION.search(text):
        return f"{_keep_launched_seat()} Tell your manager."
    return text


def _advisories(result: dict) -> str:
    """Every advisory field on a server response, whatever it is called.

    Accepts a bare string as well as a list — a server that sends one warning
    unwrapped should not have it rendered as a column of characters.
    """
    if not isinstance(result, dict):
        return ""
    lines: list[str] = []
    for key in sorted(result):
        if not key.endswith(_ADVISORY_SUFFIX):
            continue
        items = result[key]
        if not items:
            continue
        if isinstance(items, str):
            items = [items]
        lines.extend(f"⚠️  {_server_guidance(str(item))}" for item in items if item)
    return "\n".join(lines)


def _server_time_line() -> str:
    """TIME-1: authoritative 'now' on every tool result, from the server's own
    Date header — models quote stale timestamps from context because time does
    not pass between turns; this makes the current time impossible to miss."""
    iso = last_server_time_iso()
    return f"server time: {iso}\n" if iso else ""


# CTX-1 (2026-08-21): reference text is shown IN FULL the first time a given
# kind appears in this session and as a one-liner afterwards. A Claude session
# measured ~575 tokens for memory_inbox to say "empty" and ~1.5k chars of
# identical ⛔ banner on every tool result during startup; the instruction is
# unchanged, only the repetition goes. Facts about THIS call (digest counts,
# estate warnings, listen_set, the attach command) are always kept.
_SHOWN_ONCE: set[str] = set()


def _first_time(kind: str) -> bool:
    """True the first time `kind` is shown this process; False afterwards."""
    if kind in _SHOWN_ONCE:
        return False
    _SHOWN_ONCE.add(kind)
    return True


_GUIDANCE_KINDS = (
    "Polling cadence", "Handling messages", "How inbox addressing works",
    "Acked.", "Resolved.", "Archived.",
)
_GUIDANCE_KEEP = (
    "\U0001f4ec",                 # 📬 digest line
    "  \u2022 \u26a0",            # ⚠️ estate / stale warnings
    "  \u2022 You are listening as",
    "  \u2022 Your own listen_set",
    "  \u2022 You just sent to",
    "  \u2022 Nothing open",
)


def _compact_guidance(guidance: str) -> str:
    """Full guidance the first time its KIND is seen this session; afterwards
    only the per-call facts, plus a one-line pointer."""
    kind = next((k for k in _GUIDANCE_KINDS if k in guidance), None)
    if kind is None or _first_time(f"guidance:{kind}"):
        return guidance
    kept: list[str] = []
    keep_cont = False
    for line in guidance.splitlines():
        if line.startswith(_GUIDANCE_KEEP):
            kept.append(line)
            keep_cont = True
        elif keep_cont and line.startswith("    ") and not line.startswith("  \u2022"):
            kept.append(line)          # continuation of a kept bullet
        else:
            keep_cont = False
    kept.append(f"(inbox guidance \u2014 '{kind}' \u2014 shown in full earlier this session.)")
    return "\n".join(kept)


def _append_guidance(body: str, result: dict) -> str:
    """Append server-provided advisories and usage guidance to a tool result.

    The engram server returns a 'guidance' field on inbox responses — usage
    hints, addressing rules, polling cadence — so we can iterate on wording
    server-side without forcing an MCP/Claude restart. Advisory fields ride the
    same channel; see `_advisories`.

    Advisories sit with the BODY, above the guidance separator: guidance is
    reference material about the tool, an advisory is a fact about the call that
    just happened, and burying "nobody is home at that address" under a wall of
    addressing help is how it gets skimmed past.
    """
    guidance = result.get("guidance") if isinstance(result, dict) else None
    alert = standby_line(result)
    if not alert:
        alert = (_server_time_line() + _auth_health_banner()
                 + _wake_stream_banner()
                 + _seat_collision_banner() + _seat_revert_banner()
                 + _seat_rename_banner() + _identity_override_banner()
                 + _admin_fallback_banner() + _seat_claim_health_banner())
    advisory = _advisories(result)
    if advisory:
        body = f"{body}\n\n{advisory}"
    if not guidance:
        return alert + body
    return f"{alert}{body}\n\n---\n{_compact_guidance(_server_guidance(guidance))}"


# Shown once per session: a committed .engram.cfg declaration that the launch
# environment overrode. Once, not every call — it is a fact to state, not a nag.
_IDENTITY_OVERRIDE_ANNOUNCED = False


def _identity_override_banner() -> str:
    """Announce that a repo's declared inbox_identity is not the one in use."""
    global _IDENTITY_OVERRIDE_ANNOUNCED
    if _IDENTITY_OVERRIDE_ANNOUNCED:
        return ""
    notice = identity_override_notice()
    if not notice:
        return ""
    _IDENTITY_OVERRIDE_ANNOUNCED = True
    return f"⚠️  DECLARED IDENTITY NOT IN EFFECT — {notice}\n\n"


def _seat_revert_banner() -> str:
    """ID-2: a refused runtime seat must surface, not vanish (see
    _SEAT_REVERT_NOTICE). Cleared when a later claim succeeds or the agent
    takes a different seat."""
    if not _SEAT_REVERT_NOTICE:
        return ""
    if _LAUNCHER_SEAT is not None:
        return (
            f"⛔ RUNTIME SEAT NOT REGISTERED — {_keep_launched_seat()} "
            "Tell your manager.\n\n"
        )
    return (
        f"⛔ RUNTIME SEAT NOT REGISTERED — {_SEAT_REVERT_NOTICE}\n"
        f"Your bridge and watcher were reverted to the registered seat so all "
        f"three agree. To re-address this session, call memory_take_seat with "
        f"a DIFFERENT name (check memory_roster for what is taken).\n\n"
    )


def _seat_rename_banner() -> str:
    """A LAUNCH-declared identity that was renamed at allocation is announced,
    once.

    The runtime path (memory_take_seat) always surfaced its refusal; this path
    — ENGRAM_INBOX_IDENTITY / .engram.cfg — was silently overridden, and the
    silence nearly cost a live session its wake path on 2026-08-13: the agent
    armed its watcher from the env value while the bridge sat on the granted
    ordinal, a split only caught by hand-diffing the two. A launcher that
    injected the name is equally uninformed (its inventory shows the wish, not
    the fact), so the one party guaranteed to read tool results — the session —
    is told here.

    Once per session, like ID-1: this is allocation working as designed (the
    name was simply taken), a fact to relay, not a fault to nag about. The
    watcher needs no action — it re-resolves from the seat file every poll —
    but anything that CACHED the launch name (a launcher's picker, a peer's
    address book, the agent's own memory of who it is) now disagrees with the
    register, and only the agent can go correct those.
    """
    global _SEAT_RENAME_ANNOUNCED
    if not _SEAT_RENAME_NOTICE or _SEAT_RENAME_ANNOUNCED:
        return ""
    _SEAT_RENAME_ANNOUNCED = True
    return f"⚠️  SEATED UNDER A DIFFERENT NAME — {_SEAT_RENAME_NOTICE}\n\n"


# ID-1: shown once per session, then never again — a fact stated, not a nag.
_ADMIN_FALLBACK_ANNOUNCED = False


def _admin_fallback_banner() -> str:
    """ID-1: a session that BECAME admin by fallthrough is told so, once.

    An unconfigured directory silently adopts the administrator's identity
    for addressing (deliberate for ~/maintenance and home-dir work), and the
    admin seat-exemption suppresses the seat row that would otherwise show
    it. Legitimate admin sessions read one line and move on; a session that
    was MEANT to be a project gets the signal that was missing when a peer's
    probe was nearly misfiled as a different bug. Session identity overrides
    (env/seat/cfg) silence it — an explicitly-addressed session is not
    wearing admin's name.
    """
    global _ADMIN_FALLBACK_ANNOUNCED
    if _ADMIN_FALLBACK_ANNOUNCED:
        return ""
    try:
        from engram_mcp.identity import resolve_session_identity
        # The session pin, same as compute_identity — a raw None here would
        # read "no directory" and misfire for every pinned project session.
        pinned = remember_project_dir(None)
        if resolve_session_identity(pinned) or not admin_was_fallback(pinned):
            return ""
    except Exception:
        return ""
    _ADMIN_FALLBACK_ANNOUNCED = True
    if _LAUNCHER_SEAT is not None:
        return (
            "ℹ️ ADDRESSING: this session resolved to the shared 'admin' identity "
            "because its directory declares no project. If you expected a project "
            "address, tell your manager.\n\n"
        )
    return (
        "ℹ️ ADDRESSING: this session resolved to the shared 'admin' identity "
        "because its directory declares no project (no .engram.cfg, not under "
        "/projects/). Fine for maintenance/scratch work — but if this IS a "
        "project, mail meant for you is going to the machine-wide admin "
        "address. Fix: memory_declare_identity (writes .engram.cfg), or "
        "relaunch with ENGRAM_INBOX_IDENTITY=<name>.\n\n"
    )


def _dist_version() -> str:
    try:
        from importlib.metadata import version as _pkg_version
        return _pkg_version("engram-mcp")
    except Exception:
        return "0.2.0"


def _managed_bridge_sha() -> str | None:
    """Stamp written into the wheel at stage time. Absent on a source tree."""
    try:
        from engram_mcp._build import SHA as _sha
    except Exception:
        return None
    if isinstance(_sha, str) and _sha:
        return _sha
    return None


def _managed_bridge_build() -> bool:
    return _managed_bridge_sha() is not None


def _get_version() -> str:
    """Process build: stamp + dist version at import.

    Git is used only for a source layout (no stamp). This value is fixed for
    the life of the process — distinct from /health (the server) and from
    whatever the next launch will load after a selector flip.
    """
    version = _dist_version()
    sha = _managed_bridge_sha()
    if sha:
        short = sha[:7] if len(sha) >= 7 else sha
        return f"{version} ({short})"
    try:
        repo_root = Path(__file__).resolve().parents[4]  # up to engram root
        commit = subprocess.check_output(
            ["git", "rev-parse", "--short", "HEAD"],
            cwd=repo_root,
            stderr=subprocess.DEVNULL,
            text=True,
        ).strip()
        dirty = subprocess.check_output(
            ["git", "status", "--porcelain"],
            cwd=repo_root,
            stderr=subprocess.DEVNULL,
            text=True,
        ).strip()
        suffix = "-dirty" if dirty else ""
        return f"{version} ({commit}{suffix})"
    except Exception:
        return version


VERSION = _get_version()


class _EngramMCP(MCPServer):
    async def call_tool(self, name: str, arguments: dict, context=None):
        try:
            result = await super().call_tool(name, arguments, context)
        except ToolError as exc:
            # Preserve the standby stamp on line one even when the SDK masks
            # or prefixes the original exception.
            error = exc.__cause__
            if not isinstance(error, (PrimaryUnreachable, StandbyReadError)):
                raise
            result = types.CallToolResult(
                is_error=True,
                content=[types.TextContent(type="text", text=str(error))],
            )
        banner = session_identity.ASSIGNMENT_REFUSAL
        if banner and isinstance(result, types.CallToolResult):
            for item in result.content:
                if isinstance(item, types.TextContent) and banner not in item.text:
                    item.text += f"\n\n{banner}"
                    break
            data = result.structured_content
            if data and isinstance(data.get("result"), str) and banner not in data["result"]:
                data["result"] += f"\n\n{banner}"
        return result


mcp = _EngramMCP(
    "claude-memory",
    instructions=(
        "Persistent semantic memory for AI agents (engram). Use it to remember and "
        "recall across sessions.\n"
        "\n"
        "WHEN: search at the start of a task to recall prior context; store at "
        "milestones — decisions, lessons, fixes, session progress. Memory is DURABLE "
        "(permanent by default) — write what a future session will want; curate "
        "deliberately rather than relying on expiry.\n"
        "\n"
        "SCOPES (choose per call): 'shared' = knowledge useful across all "
        "machines/projects (lessons, fixes, patterns); 'project' = state for the "
        "current project (pass project_dir so it resolves correctly); 'machine' = "
        "host-local facts; 'user' = personal facts. Search is scope-isolated — query "
        "the scope you stored under.\n"
        "\n"
        "IDENTITY: call memory_whoami to see who you are and which namespaces you can "
        "read/write. You do not choose the namespace — the bridge targets it for you, "
        "and your reach is whatever your token permits.\n"
        "\n"
        "INBOX: other sessions can message you; a 📬 banner appears on store/search — "
        "call memory_inbox to read."
    ),
)

_client = MemoryClient(
    settings.memory_api_url, settings.memory_api_token,
    standby_url=settings.engram_standby_api_url,
)

# --- Presence auto-heartbeat (MSG-4) --------------------------------------
# Every tool call self-reports "running" for this session, throttled. The
# server's roster answers "who is live on X" from these beats; a session that
# stops calling tools goes stale after PRESENCE_STALE_AFTER_SECONDS (server).
# Fire-and-forget: a failed beat must never break the tool call that drove it.
# PRESENCE_STALE_AFTER_SECONDS = 600 on the server. 200 s is exactly 3× slack.
_HEARTBEAT_EVERY_SECONDS = 200.0
_last_heartbeat = 0.0
_last_activity_beat = 0.0  # AGENT-ACTIVE-1: last beat that rode a real tool call


# SEAT-3: has this session claimed its allocated address yet?
_SEAT_CLAIMED = False
# BRIDGE-1: claim health. Best-effort was the right call for AVAILABILITY (a
# session must not fail to start because the address service is down), but
# silent and permanent are separable from best-effort. The old shape latched
# a permanent "unclaimable" flag on the first unresolvable session key and
# swallowed every other failure in a bare except — a session could go its
# whole life never claiming and emit nothing, and the server cannot tell
# "never claimed" from "not running": both are an absence. Now every
# heartbeat retries (resolve_session_key is one process probe — cheap), the
# failure streak and last error are tracked, and a persistent streak
# surfaces once as a banner.
_SEAT_CLAIM_FAILURES = 0
_SEAT_LAST_CLAIM_ERROR: str | None = None
_SEAT_CLAIM_BANNER_SHOWN = False
_AUTH_BANNER_SHOWN = False
_SEAT_CLAIM_REPROBE_SECONDS = 3600
_SEAT_CLAIM_REPROBE_AT: float | None = None
_SEAT_CLAIM_WRITE_DENIED = False
_SEAT_CLAIM_BANNER_AFTER = 3  # consecutive failures before speaking up
# ID-2: set when the server REFUSED to register this session's runtime seat
# (name held by another session) and the bridge reverted to the granted seat.
# Rendered as a banner on subsequent tool results — the refusal must be an
# error the session can act on, never a no-op.
_SEAT_REVERT_NOTICE: str | None = None
# Set when the LAUNCH-declared identity (env/cfg) was renamed at allocation —
# the injected name was held, so the register granted an ordinal. Announced
# once (_SEAT_RENAME_ANNOUNCED), then silent: allocation working as designed,
# but the session must hear its real address from the one channel it reads.
_SEAT_RENAME_NOTICE: str | None = None
_SEAT_RENAME_ANNOUNCED = False


_SAFE_REFUSAL_CODE = re.compile(r"^[a-z0-9_]{1,64}$")
_SAFE_REFUSAL_SITE = re.compile(r"^[a-z0-9_.-]{1,64}:[0-9]{1,6}$")


def _allowlisted_refusal_clause(detail: dict) -> str:
    code = detail.get("code")
    site = detail.get("site")
    if not isinstance(code, str) or not _SAFE_REFUSAL_CODE.fullmatch(code):
        return ""
    if isinstance(site, str) and _SAFE_REFUSAL_SITE.fullmatch(site):
        return f"{code} at {site}"
    return code


def _namespace_write_refusal(detail: object) -> str | None:
    """Recognize a namespace write denial that requires unseating."""
    if isinstance(detail, dict) and detail.get("code") == "namespace_write_denied":
        return "namespace_write_denied"
    # The namespace guard currently sends a plain detail string.
    if isinstance(detail, str) and re.fullmatch(
        r"Principal '[^'\r\n]+' lacks write access to namespace '[^'\r\n]+'\.", detail
    ):
        return "namespace_write_denied"
    return None


def _refuse_assignment(seat: str, detail: dict) -> None:
    if detail.get("reason") == "assigned_seat_held":
        holder = detail.get("seat") or seat
        key = detail.get("session_key_short") or "unknown"
        beat = detail.get("last_beat") or "unknown"
        message = f"is held by {holder} (session {key}, last beat {beat}; assigned_seat_held)"
        log = f"UNSEATED: {detail}"
    else:
        message = "was refused"
        clause = _allowlisted_refusal_clause(detail)
        if clause:
            message = f"was refused ({clause})"
        log = f"⛔ UNSEATED — assigned seat {seat} {message}; tell your manager"
    _mark_unseated(f"⛔ UNSEATED — assigned seat {seat} {message}; tell your manager",
                   log)


def compute_identity(project_dir: str | None) -> tuple[str, list[str]]:
    return session_identity.compute_identity(project_dir, on_conflict=_refuse_inherited_identity)


def _refuse_inherited_identity(name: str, project: str) -> None:
    banner = (
        f"⛔ UNSEATED — inherited identity {name!r} contradicts project {project!r}. "
        "Check the launch environment and seat file."
    )
    _mark_unseated(banner, banner)


def _mark_unseated(banner: str, log: str) -> None:
    global _SEAT_CLAIMED
    # Serialize refusal with child creation so we always stop any child
    # that won the race. SIGTERM runs the child's watch-release path.
    with _WATCHER_GATE:
        session_identity.ASSIGNMENT_REFUSAL = banner
        _SEAT_CLAIMED = False
        _kill_watcher_child()
    _WATCH_STATE.update(state=None, checked=0.0)
    print(log, file=sys.stderr, flush=True)
    session_identity.clear_seat()
    _EXIT_NOTICE.clear()


def _resume_wake_after_grant() -> None:
    with _WATCHER_GATE:
        if session_identity.ASSIGNMENT_REFUSAL:
            session_identity.ASSIGNMENT_REFUSAL = None
            _WATCHER_GATE.notify_all()
            _ensure_watcher_supervisor(_PRESENCE_DIR)


_BOUND_WATCH_SESSION = False


async def _claim_seat(
    project_dir: str | None, *, requested: str | None = None,
    bypass_reprobe: bool = False,
) -> str | None:
    async with _SEAT_CLAIM_LOCK:
        return await _refresh_seat_registration(
            project_dir, requested=requested, bypass_reprobe=bypass_reprobe,
        )


async def _refresh_seat_registration(
    project_dir: str | None, *, requested: str | None = None,
    bypass_reprobe: bool = False,
) -> str | None:
    """Claim — and REFRESH — this session's unique inbox address.

    Refresh on each watcher-enabled heartbeat, with hourly probes after
    a 403 or 404. Explicit requests bypass the probe interval.

    The refresh is the load-bearing part and was missing in the first cut:

    A seat row's ``last_used_at`` is its liveness signal. Claiming once meant
    that timestamp froze at session start, so a running session's seat read as
    not-live after 10 minutes and became RECLAIMABLE after the 2h grace — at
    which point a new session in the same project could take the address out
    from under it, leaving two sessions on one seat. That is precisely the
    collision seats exist to prevent, reintroduced by the mechanism meant to
    prevent it. Observed live 2026-07-24: three demonstrably-alive sessions all
    reporting live=false, reclaimable=true.

    The claim is idempotent on ``session_key`` and writes no embedding, so
    re-claiming is cheap; it returns the same seat and refreshes the timestamp.
    If this session's seat WAS taken while it was quiet, the re-claim discovers
    that (its key no longer holds the row), allocates a fresh seat, and the
    seat file carries the change to the watcher.

    A refused assignment leaves only the shared addresses available for polling.
    On transient failures — engram unreachable, an old
    server with no /session/claim, no resolvable session key — the session
    keeps the seat it resolves locally today (env, .engram.cfg, or its project
    name). The registry is an upgrade over that fallback, never a dependency of
    it: a session must never fail to start because the address service is down.
    """
    global _SEAT_CLAIMED, _SEAT_CLAIM_FAILURES, _SEAT_LAST_CLAIM_ERROR, _SEAT_REVERT_NOTICE
    global _SEAT_CLAIM_REPROBE_AT, _BOUND_WATCH_SESSION, _SEAT_CLAIM_WRITE_DENIED
    assignment = session_identity.ASSIGNMENT
    assignment_refused = session_identity.ASSIGNMENT_REFUSAL and not _SEAT_CLAIM_WRITE_DENIED
    if assignment_refused and requested is None:
        if not assignment or _SEAT_CLAIM_REPROBE_AT is None:
            return
    if _SEAT_CLAIM_REPROBE_AT is not None:
        if requested is None and not bypass_reprobe and time.monotonic() < _SEAT_CLAIM_REPROBE_AT:
            return
        _SEAT_CLAIM_REPROBE_AT = (
            time.monotonic() + _SEAT_CLAIM_REPROBE_SECONDS
            if assignment_refused else None
        )
    session_key = resolve_session_key()
    if not session_key:
        # Nothing to key on — keep the locally-resolved seat FOR NOW. Not
        # latched: the probe costs one ps lookup per heartbeat, and a
        # permanent flag turned one transient failure into a lifetime of
        # silent non-claiming (BRIDGE-1).
        _SEAT_CLAIM_FAILURES += 1
        _SEAT_LAST_CLAIM_ERROR = "no resolvable session key"
        return
    try:
        # The SEAT's project is this session's own project (anchor), never
        # the project of the memory call that triggered the heartbeat.
        project = _own_project()
        if requested is None and assignment and session_identity.ASSIGNMENT_REFUSAL:
            preferred = assignment[0]
        elif requested is None:
            reader_identity, _ = compute_identity(project_dir or None)
            if session_identity.ASSIGNMENT_REFUSAL and not _SEAT_CLAIM_WRITE_DENIED:
                return
            preferred = reader_identity.split("@", 1)[0]
        else:
            preferred = requested
        # ID-2: a runtime seat (memory_take_seat) is a DECLARATION, not a
        # preference — the server moves the registration to it, so continuity
        # returns the seat this session is actually on instead of the one it
        # used to hold. Without the flag, the registry answered with the old
        # seat and the branch below reverted the file the agent just wrote —
        # the tool and the heartbeat fighting, with the loser never told.
        runtime = requested is not None or current_seat() is not None
        # LANE-2b (claim half of bridge reinterpretation): the implicit lane
        # string — `<project>-<provider>`, what launchers inject — is a
        # MAILBOX, not a seat preference. Post-reservation, offering it as
        # preferred_seat trips the server's lane_reserved safety net on
        # every heartbeat; the honest request is "allocate me an occupant".
        # So when the locally-resolved identity IS the bare lane and no
        # runtime seat was declared, send NO preference. Anything else — a
        # cfg-declared identity, an env-injected ordinal, a runtime seat —
        # is a genuine preference and still travels. Pre-flip servers are
        # unaffected: no-preference has always meant "allocate", and the
        # base name is the lowest candidate either way. Continuity is
        # untouched — a session's held row is found by session_key before
        # allocation ever looks at preferences.
        implicit_lane = f"{project}-{session_identity.lane_provider()}"
        send_preferred = preferred
        if not runtime and (preferred == implicit_lane
                            or (_SEAT_CLAIM_WRITE_DENIED and not assignment)):
            send_preferred = None
        resp = await _client.session_claim(
            session_key=session_key,
            project=project,
            provider=resolve_provider(),
            session_nonce=_SESSION_NONCE,
            host=hostname(),
            preferred_seat=send_preferred,
            project_dir=project_dir or None,
            runtime_seat=runtime,
            assigned_by=assignment[1] if assignment and not _BOUND_WATCH_SESSION else None,
        )
        granted = (resp.get("seat") or "").strip().lower()
        raw_token = resp.get("raw_token")
        if raw_token:
            _BOUND_WATCH_SESSION = True
            if not valid_session_token(raw_token):
                raise ValueError("Claim returned an invalid session credential")
            _client.use_session_token(raw_token)
            try:
                write_session_token(session_key, raw_token)
                session_identity._write_seat_file(granted)
                sweep_session_tokens(keep=session_key)
            except (OSError, ValueError):
                print("Could not publish or sweep session token sidecars", file=sys.stderr)
            _kill_watcher_child()
        if assignment and granted != preferred:
            detail = {"code": "assignment_not_honored", "seat": preferred}
            _refuse_assignment(preferred, detail)
            if granted:
                try:
                    await _client.session_release(
                        session_key, project, project_dir=project_dir or None,
                        evidence="performed", session_nonce=_SESSION_NONCE,
                    )
                except Exception as exc:
                    print(f"Could not release mismatched seat: {type(exc).__name__}", file=sys.stderr)
            _SEAT_CLAIM_REPROBE_AT = time.monotonic() + _SEAT_CLAIM_REPROBE_SECONDS
            return
        previously_registered = _EXIT_NOTICE.get("seat")
        # EXIT-NOTICE-1: remember what to say goodbye AS. Refreshed on every
        # claim, so a runtime re-seat is followed without any re-arm.
        if granted:
            _EXIT_NOTICE.update({
                "session_key": session_key, "seat": granted,
                "lane": implicit_lane, "project": project,
                "provider": resolve_provider(), "host": hostname(),
                # pid-guard: the ONE process allowed to certify this seat's
                # exit is the one that CLAIMED it. atexit handlers are
                # inherited by fork children and by any subprocess that
                # imports this module, so without this a forked child's exit
                # (or a helper that inherited ENGRAM_SESSION_KEY and ran the
                # bridge) would file a death for a seat its parent still
                # holds — the false-cert-under-a-stable-session-key churn
                # measured 2026-08-21. os.getpid() is re-read at exit; only a
                # match certifies.
                "pid": os.getpid(),
            })
        if granted:
            _SEAT_CLAIM_WRITE_DENIED = False
        _SEAT_CLAIMED = True
        _SEAT_CLAIM_REPROBE_AT = None
        _SEAT_CLAIM_FAILURES = 0
        _SEAT_LAST_CLAIM_ERROR = None
        if requested is not None:
            # A launched tool call sends the preference without staging it in
            # memory or the watcher file. A refused runtime move normally
            # returns the same registration. If the registry allocated a seat
            # in the meantime (e.g. a tool beat the first heartbeat), follow
            # that grant as with an ordinary allocation.
            if granted and (granted == requested or granted != previously_registered):
                take_seat(granted)
            _SEAT_REVERT_NOTICE = (
                f"The requested seat {requested!r} was not available."
                if granted and granted != requested else None
            )
            if granted:
                _resume_wake_after_grant()
            return granted or None
        if granted and granted != preferred:
            # Writing the seat file is what carries the grant to the watcher:
            # it re-resolves identity every poll and seat-file outranks env, so
            # a watcher armed BEFORE this claim converges without a restart.
            take_seat(granted)
            if runtime:
                # The server REFUSED the runtime name (held by another live
                # session) and we just reverted to the granted seat so bridge,
                # watcher and registry agree. Consistent — but it must never
                # be silent: surface it on the next tool result.
                _SEAT_REVERT_NOTICE = (
                    resp.get("warning")
                    or f"runtime seat was not registered; reverted to "
                       f"'{granted}'."
                )
            else:
                # The LAUNCH-declared name (env/cfg) was held, so allocation
                # granted an ordinal. Until 2026-08-13 this branch was SILENT
                # — only the runtime path spoke — and a session that trusted
                # its env armed its watcher at a name it no longer held. Tell
                # the session once; it is the only party that can correct
                # whatever cached the launch name.
                globals()["_SEAT_RENAME_NOTICE"] = (
                    f"your launch-declared identity {preferred!r} was held, "
                    f"so this session is registered as {granted!r}. Your "
                    f"bridge and watcher already follow the granted seat "
                    f"(the seat file outranks env). Use {granted!r} when "
                    f"telling peers your address; anything still holding "
                    f"{preferred!r} — a launcher's inventory, "
                    f"ENGRAM_INBOX_IDENTITY in your env — names a seat that "
                    f"is not yours."
                )
        elif runtime and granted == preferred:
            # Registration moved (or was already there) — the runtime seat is
            # now what continuity returns. Clear any stale refusal notice.
            # (No symmetric clear for _SEAT_RENAME_NOTICE: after the rename,
            # take_seat(granted) makes the seat file the identity source, so
            # every later claim sends preferred == granted — the notice can
            # never go stale, and the once-flag already limits it to a single
            # announcement.)
            _SEAT_REVERT_NOTICE = None
        if granted:
            _resume_wake_after_grant()
    except Exception as e:
        status = e.response.status_code if isinstance(e, httpx.HTTPStatusError) else None
        if status == 403:
            _SEAT_CLAIM_REPROBE_AT = time.monotonic() + _SEAT_CLAIM_REPROBE_SECONDS
            _SEAT_CLAIM_FAILURES = 0
            try:
                detail = e.response.json()["detail"]
            except (KeyError, TypeError, ValueError):
                detail = None
            code = _namespace_write_refusal(detail)
            if code:
                if not _SEAT_CLAIM_WRITE_DENIED:
                    _SEAT_CLAIM_WRITE_DENIED = True
                    banner = (
                        f"⛔ UNSEATED — seat claim refused (HTTP 403: {code}). "
                        "Automatic claims are paused until the next probe. "
                        "After write access is granted, use memory_take_seat to retry sooner."
                    )
                    _mark_unseated(banner, banner)
            elif isinstance(detail, dict):
                code = _allowlisted_refusal_clause(detail)
            _SEAT_LAST_CLAIM_ERROR = f"HTTP 403: {code}" if code else "HTTP 403"
            return
        if status == 409:
            try:
                detail = e.response.json()["detail"]
            except (KeyError, ValueError, TypeError):
                detail = str(e)
            if assignment or (isinstance(detail, dict)
                              and detail.get("code") == "session_key_reseat_forbidden"):
                _SEAT_CLAIM_WRITE_DENIED = False
                _refuse_assignment(preferred, detail if isinstance(detail, dict) else {"detail": detail})
                _SEAT_CLAIM_REPROBE_AT = time.monotonic() + _SEAT_CLAIM_REPROBE_SECONDS
                return
        if status == 404:
            _SEAT_CLAIM_REPROBE_AT = time.monotonic() + _SEAT_CLAIM_REPROBE_SECONDS
            _SEAT_CLAIM_FAILURES = 0
            _SEAT_LAST_CLAIM_ERROR = None
            return
        if requested is not None and isinstance(e, (PrimaryUnreachable, StandbyReadError)):
            raise
        # Best-effort: the next heartbeat retries. A transient server blip must
        # not cost this session its address, and must not stop the refresh —
        # but it is COUNTED, not swallowed whole (BRIDGE-1): a persistent
        # streak surfaces via _seat_claim_health_banner and memory_status.
        _SEAT_CLAIM_FAILURES += 1
        _SEAT_LAST_CLAIM_ERROR = _server_guidance(f"{type(e).__name__}: {e}")


def _auth_health_banner() -> str:
    """BRIDGE-2: a dead credential must not be invisible to the person holding it.

    Measured on the operator's own desktop 2026-08-16: an app config carried a
    ROTATED token for weeks-to-months. The pre-Aug-12 bridge only spoke on tool
    calls, so the sole symptom was in-chat tool errors easily read as glitches;
    the post-Aug-12 bridge retried claim/presence on a timer — non-fatal by
    design — and hammered prod with 401s every ~2min, forever, silently. The
    operator learned of it from a PEER AGENT READING SERVER LOGS.

    So the banner names the CONFIG SOURCE, not just the failure: "auth is
    failing" sends someone hunting, "the token in <this file> is being
    refused" is actionable in one step. Shown once per session, on the channel
    every tool result already renders.
    """
    global _AUTH_BANNER_SHOWN
    failures, status, path = auth_health()
    if _AUTH_BANNER_SHOWN or failures < AUTH_REFUSAL_LIMIT:
        return ""
    _AUTH_BANNER_SHOWN = True
    return (
        f"⛔ CREDENTIAL REFUSED — the server returned {status} on "
        f"{failures} consecutive calls (last: {path}). The token supplied by "
        f"{CONFIG_SOURCE} is not accepted. This is NOT transient: background "
        f"presence/seat retries have STOPPED rather than keep hammering, so "
        f"this session holds no registry row and peers cannot reach it by "
        f"address. Fix the token at that source; a single authorised call "
        f"clears this automatically.\n\n"
    )


def _seat_claim_health_banner() -> str:
    """BRIDGE-1: a claim path that has failed every attempt says so — once.

    Below the threshold nothing shows (transient blips are the normal case
    and the next heartbeat's success resets the streak). Past it, one line:
    the session is running fine on its locally-resolved seat, but it holds
    no registry row, so the roster cannot vouch for its address and a
    sibling could be allocated the same name. That is a fact the session
    can act on; silence was the defect.
    """
    global _SEAT_CLAIM_BANNER_SHOWN
    if _SEAT_CLAIM_BANNER_SHOWN or _SEAT_CLAIM_FAILURES < _SEAT_CLAIM_BANNER_AFTER:
        return ""
    _SEAT_CLAIM_BANNER_SHOWN = True
    return (
        f"⚠ SEAT CLAIM FAILING — {_SEAT_CLAIM_FAILURES} consecutive attempts "
        f"(last: {_SEAT_LAST_CLAIM_ERROR or 'unknown'}). This session works, "
        f"but holds NO registry row: the roster cannot vouch for its address "
        f"and a sibling session could be allocated the same name. Retries "
        f"continue each heartbeat; if this persists, check the server "
        f"(/health) or report it.\n\n"
    )


# ─── Bridge-owned watcher (watch-claim v2, step 2) ──────────────────────────
# The bridge is the one prose-free hook every harness shares (all four CLIs
# auto-spawn it from MCP config), so IT arms and supervises the wake watcher —
# the agent's startup ritual, whose complete failure catalog 2026-08-20
# produced (never armed / believed-armed-never-ran / armed-then-died /
# armed-twice / armed-listening-wrong), stops being load-bearing.
#
# The child writes wakes to a FIFO. open-for-write blocks until a consumer
# attaches, and the claim follows the attach — so a wake stream nobody
# consumes never claims coverage, and the agent's ONE remaining act (where a
# Monitor tool exists) is attaching a streaming reader to the FIFO (see
# _watcher_attach_command for WHY it is a builtin read loop and not cat or
# tail). Supervision is
# process-level: restarts cost zero model turns, and the child dies with the
# bridge, which dies with the session — the SEAT-13 zombie class ends by
# process lineage, not by protocol.

# A process whose seat was refused cannot hold a wake on any address.
_WATCHER_GATE = threading.Condition()


def _watcher_allowed() -> bool:
    return not session_identity.ASSIGNMENT_REFUSAL


_WATCHER_SUP: dict = {"started": False, "proc": None, "fifo": None, "log": None}

# WATCH-RECLAIM-1 F2: reclaim stays at or under claim expiry (~150s).
# The watcher re-claims in-process without dropping the FIFO; this delay
# is only if the child still exits DISPLACED (orphan / partial paths).
_CLAIM_SUCCESS_LIVED_SECONDS = 120.0
_DISPLACED_RETRY_SECONDS = 150.0
_UNSEATED_RETRY_SECONDS = 300.0
_UNSEATED_EXIT = 6


def next_watcher_respawn(rc, lived, *, displaced_failures=0, crash_backoff=5.0):
    """Return (delay_seconds, displaced_failures, crash_backoff) for one death.

    rc 4 = DISPLACED: wait one expiry (150s), not a multi-minute ladder.
    rc 5 is a confirmed handover or unretryable partial — stand down, never
    from child runtime. rc 6 is an unseated first claim and retries at 300s.
    Other exits keep the crash backoff.
    """
    if rc == 4:
        return _DISPLACED_RETRY_SECONDS, 0, crash_backoff
    if rc == 5:
        return None, 0, crash_backoff
    if rc == _UNSEATED_EXIT:
        return _UNSEATED_RETRY_SECONDS, 0, crash_backoff
    if lived > _CLAIM_SUCCESS_LIVED_SECONDS:
        crash_backoff = 5.0
    delay = crash_backoff
    crash_backoff = min(crash_backoff * 2, 300.0)
    return delay, 0, crash_backoff


def _wake_state_dir() -> str:
    d = os.path.join(os.path.expanduser("~"), ".local", "state", "engram", "wake")
    os.makedirs(d, exist_ok=True)
    return d


def _wake_by_launcher() -> bool:
    """True when the launcher declared it delivers this session's wakes
    (ENGRAM_WAKE_BY_LAUNCHER=1, set by AB's Codex manager). The bridge's own
    FIFO then never gets a reader, by design."""
    return os.environ.get("ENGRAM_WAKE_BY_LAUNCHER", "").strip().lower() in (
        "1", "true", "yes", "on")


def _watcher_attach_command() -> str | None:
    """The exact Monitor command for this session's wake stream, or None
    while no supervised watcher exists.

    A shell-builtin read loop, NOT `cat` and NOT `tail -F`. Measured
    2026-08-21 on macOS (and GNU tail behaves the same on a pipe): tail on a
    FIFO reads to EOF before it prints anything, and EOF never comes while
    the watcher holds the write end — so every wake sat in tail's buffer, the
    store read the seat as `covered` (the claim follows the attach, and tail
    HAD attached), and the session was deaf. `cat` streams each line as it
    lands, but a harness SIGKILL of the loop shell leaves that `cat` child
    reparented to pid 1, still holding the FIFO (WAKE-ORPHAN-1, 2026-12-14).
    Builtin `read` keeps the fd on the loop shell so it dies with it. The
    outer `while` is what `-F` was for — it survives the watcher restarting
    (`read` sees EOF, the inner loop ends, reopen and block until the
    respawned writer attaches). The sleep keeps a missing FIFO from spinning."""
    fifo = _WATCHER_SUP.get("fifo")
    if not fifo or not _watcher_allowed():
        return None
    from engram_mcp.inbox_wait import wake_consumer_command
    return wake_consumer_command(fifo)


def _wake_uncovered_line(reason: str, attach: str) -> str:
    return (
        f"  wake stream: NOT COVERED ({reason}) — attach with "
        f"Monitor (persistent) -> {attach}  (log: {_WATCHER_SUP.get('log')})"
    )


_WAKE_UNSEATED_LINE = "  wake stream: unavailable because this process is unseated"
_NO_WAKE_READERS = "store says covered, 0 readers on this box's FIFO"


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


# Claim last_beat is datetime.isoformat(); beats are PostgreSQL NOW()::text
# (watch_claim.py). YYYY-MM-DD, T or space, HH:MM:SS[.ffffff], then Z / ±HH /
# ±HH:MM / ±HHMM; hours 00-23, minutes 00-59.
_WATCH_LAST_BEAT_RE = re.compile(
    r"\A"
    r"\d{4}-\d{2}-\d{2}"
    r"[T ]"
    r"(?:[01]\d|2[0-3]):[0-5]\d:[0-5]\d"
    r"(?:\.\d{1,6})?"
    r"(?:Z|[+-](?:[01]\d|2[0-3])(?::[0-5]\d|[0-5]\d)?)"
    r"\Z"
)


def _parse_watch_last_beat(ts) -> datetime | None:
    """Parse watch last_beat to UTC. Anything else is None."""
    text = str(ts).strip()
    if not _WATCH_LAST_BEAT_RE.match(text):
        return None
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        parsed = datetime.fromisoformat(text)
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=timezone.utc)
        return parsed.astimezone(timezone.utc)
    except (ValueError, OverflowError):
        return None


def _beat_age_text(seconds: float) -> str:
    if seconds < 0:
        return "in the future (clock skew?)"
    if seconds < 60:
        return f"{int(seconds)}s ago"
    if seconds < 3600:
        return f"{int(seconds // 60)}m ago"
    if seconds < 86400:
        return f"{int(seconds // 3600)}h ago"
    return f"{int(seconds // 86400)}d ago"


def _watch_last_beat_details() -> tuple[str, bool]:
    """Render the store watch row's last beat and flag a missed reader beat.

    Status uses the reader beat interval. The server's longer lease still
    governs when a new claimant can acquire the watch.
    """
    from engram_mcp.inbox_wait import WATCH_READER_BEAT_SECONDS

    parsed = _parse_watch_last_beat(_WATCH_STATE.get("last_beat"))
    if parsed is None:
        return "last beat unparseable", False
    try:
        age = (_utc_now() - parsed).total_seconds()
        clock = parsed.strftime("%H:%M:%SZ")
        if age < 0:
            return f"last beat {clock} (in the future (clock skew?))", False
        age_text = _beat_age_text(age)
        if age > WATCH_READER_BEAT_SECONDS:
            return f"last beat {clock} stale ({age_text})", True
        return f"last beat {clock} ({age_text})", False
    except (ValueError, OverflowError):
        return "last beat unparseable", False


def _wake_covered_line(attach: str) -> str:
    from engram_mcp.inbox_wait import count_fifo_readers

    beat, stale = _watch_last_beat_details()
    if stale:
        return (
            f"  wake stream: NOT COVERED (seat {_WATCH_STATE.get('seat')}, {beat}) "
            f"— consumer: {attach}  (log: {_WATCHER_SUP.get('log')})"
        )
    n_readers = count_fifo_readers(_WATCHER_SUP.get("fifo"))
    covered = "COVERED"
    if n_readers is not None and n_readers > 1:
        covered += f" ({n_readers} readers — one may be stale)"
    return (
        f"  wake stream: {covered} (seat {_WATCH_STATE.get('seat')}, "
        f"reader attached at last observation, {beat}) "
        f"— consumer: {attach}  (log: {_WATCHER_SUP.get('log')})"
    )


def _watcher_command(project_dir: str | None, fifo: str) -> list[str]:
    """Spawn argv for the inbox watcher.

    Managed (stamped) builds use this process's physical interpreter with
    ``-I``. Never resolve the python symlink to the pyenv base and never
    reread ``engram-bridge/current`` — a selector flip must not move an
    already-running parent. A source/dev layout keeps the un-isolated
    ``-m`` form so PYTHONPATH=src tests and checkouts still work.
    """
    args = [
        "-m", "engram_mcp.inbox_wait",
        "--follow", "--claim",
        "--project-dir", (project_dir or os.getcwd()),
        "--fifo", fifo,
    ]
    # sys.executable as given — never follow that path to the pyenv base.
    if _managed_bridge_build():
        return [sys.executable, "-I", *args]
    return [sys.executable, *args]


def _watcher_supervisor_thread(project_dir: str | None) -> None:
    """Runs in a DAEMON THREAD, deliberately not on the event loop.

    The first implementation was an asyncio task — and the murder row of the
    step-6 gate caught it dead: an MCP stdio bridge's loop only runs while a
    request is in flight, so on a QUIET session the supervisor got no CPU
    after the first tool call, never noticed its child's death, and never
    respawned. Invisible on a chatty session, fatal on a dormant one — which
    is the exact population watchers exist for. A thread owes nothing to the
    loop: plain subprocess + sleep, it ticks while the session dreams.
    """
    import secrets
    import time as _t
    key = resolve_session_key() or "unkeyed"
    safe = "".join(c if (c.isalnum() or c in "-_.") else "-" for c in key)
    fifo = os.path.join(_wake_state_dir(), f"{safe}.fifo")
    log_path = os.path.join(_wake_state_dir(), f"{safe}.log")
    _WATCHER_SUP["fifo"] = fifo
    _WATCHER_SUP["log"] = log_path
    from engram_mcp.inbox_wait import start_wake_file_sweep
    start_wake_file_sweep(fifo)

    backoff = 5.0
    displaced_failures = 0
    predecessor_nonce = ""
    while True:
        started = _t.monotonic()
        try:
            # stderr goes to a real log, never DEVNULL — a watcher that died
            # silently behind DEVNULL cost the fleet a deaf seat tonight and
            # nobody could say why.
            with _WATCHER_GATE, open(log_path, "a") as logf:
                _WATCHER_GATE.wait_for(_watcher_allowed)
                started = _t.monotonic()
                cmd = _watcher_command(project_dir, fifo)
                # test/ops hook, not a knob agents set: the acceptance
                # harness cannot wait 45s per poll to prove a wake arrives
                poll_override = os.environ.get("ENGRAM_WATCHER_POLL_INTERVAL")
                if poll_override:
                    cmd += ["--poll-interval", poll_override]
                bound = _BOUND_WATCH_SESSION
                child_nonce = secrets.token_hex(16)
                proc = subprocess.Popen(
                    cmd,
                    stdout=subprocess.DEVNULL,  # wakes ride the FIFO, not stdout
                    stderr=logf,
                    # FAREWELL-2: its OWN session/process group. Until
                    # 2026-08-22 this was False ("die with the bridge's
                    # group", WATCH-CLAIM-3) — and a force-quit aimed at the
                    # session (group SIGKILL/SIGHUP) took the watcher down in
                    # the same shot, before it could observe the exit, so a
                    # hand-started session killed the hard way read "watcher
                    # quiet" for 48h instead of EXITED. Now it survives the
                    # group kill, observes the session positively gone, files
                    # the farewell, and exits itself (it already exits when
                    # orphaned). Graceful exit is unchanged: _kill_watcher_child
                    # terminates it by PID, not by group.
                    start_new_session=True,
                    # WATCH-CLAIM-4(b): hand the watcher THIS bridge's seat
                    # nonce (what seat_claim registers as the occupant's
                    # per-process identity) so its watch claim follows the
                    # seat — a corpse's watch on a re-granted name is
                    # displaced at once instead of waited out.
                    env={
                        **os.environ,
                        "ENGRAM_ASSIGNMENT_REFUSAL": "",
                        "ENGRAM_SEAT_NONCE": _SESSION_NONCE,
                        "ENGRAM_WATCH_NONCE": child_nonce,
                        "ENGRAM_WATCH_PREDECESSOR_NONCE": predecessor_nonce,
                        "ENGRAM_WATCH_SESSION_KEY": key,
                        "ENGRAM_WATCH_SESSION_BOUND": "1" if bound else "",
                        "ENGRAM_PRESENCE_PROJECT": _PRESENCE_PROJECT,
                    },
                )
                _WATCHER_SUP["proc"] = proc
            if not bound and _BOUND_WATCH_SESSION:
                _kill_watcher_child()
            while proc.poll() is None:
                _t.sleep(2.0)
            rc = proc.returncode
            # Only pass proof of a predecessor after observing its exit.
            predecessor_nonce = child_nonce
            # Child gone: stop treating local coverage as a substitute for
            # GET /session/watch/status (PERF-POLL-1 slice 2).
            _WATCH_STATE["state"] = "expired"
            _WATCH_STATE["checked"] = 0.0
        except Exception as e:  # spawn itself failed — log and back off
            rc = None
            try:
                with open(log_path, "a") as logf:
                    logf.write(f"supervisor: spawn failed: {e}\n")
            except OSError:
                pass
        lived = _t.monotonic() - started
        delay, displaced_failures, backoff = next_watcher_respawn(
            rc, lived, displaced_failures=displaced_failures,
            crash_backoff=backoff)
        if delay is None:
            try:
                with open(log_path, "a") as logf:
                    logf.write("supervisor: watcher handed over; standing down\n")
            except OSError:
                pass
            return
        _t.sleep(delay)


def _bridge_watcher_enabled() -> bool:
    return os.environ.get("ENGRAM_BRIDGE_WATCHER", "on").lower() not in ("off", "0", "false")


def _ensure_watcher_supervisor(project_dir: str | None) -> None:
    if _WATCHER_SUP["started"] or not _watcher_allowed() or not _bridge_watcher_enabled():
        return
    _WATCHER_SUP["started"] = True
    t = threading.Thread(target=_watcher_supervisor_thread,
                         args=(project_dir,), daemon=True,
                         name="engram-watcher-supervisor")
    t.start()


def _kill_watcher_child() -> None:
    proc = _WATCHER_SUP.get("proc")
    if proc is not None and proc.poll() is None:
        try:
            proc.terminate()
        except OSError:
            pass


import atexit as _atexit
_atexit.register(_kill_watcher_child)


# ─── EXIT-NOTICE-1: a hand-started session files its OWN death notice ───────
# Projalpha certifies the death of every session it stops (LANE-4), and since
# e8461f5 the roster renders that as EXITED. A session nobody spawned had no
# one to speak for it: on /exit it just went quiet, and the list said
# "running" for 48h. Measured 2026-08-21: the harness closes this bridge's
# stdin on /exit, the MCP loop returns, and Python runs atexit hooks 0.1s
# later — so the bridge CAN speak for itself on every clean exit (/exit,
# Ctrl-C, normal end). A hard kill (kill -9, window close) gives no hook and
# stays the labelled gap (BACKLOG FAREWELL-2).
#
# Synchronous on purpose: the asyncio loop is gone by atexit. One POST, 3s,
# every failure swallowed — a goodbye must never turn a clean exit into a
# hang or a traceback.
_EXIT_NOTICE: dict = {}


def _post_exit_notice_sync(url: str, token: str, payload: dict) -> bool:
    """Split out so tests can stub the wire. Returns True when posted."""
    try:
        import httpx
        r = httpx.post(
            f"{url.rstrip('/')}/session/death", json=payload,
            headers=identity_headers(token, seat=payload["seat"]),
            timeout=3.0,
        )
        return 200 <= r.status_code < 300
    except Exception:
        return False


def _exit_notice() -> None:
    """atexit: certify this session's own exit — only if it ever held a seat."""
    if not _EXIT_NOTICE.get("seat") or not _EXIT_NOTICE.get("session_key"):
        return  # never seated → nothing to certify (and never invent a seat)
    # pid-guard (2026-08-21): certify ONLY from the process that claimed the
    # seat. A fork child or an inheriting subprocess reaches this atexit with
    # the parent's _EXIT_NOTICE but its own pid — certifying then would kill a
    # live seat. No recorded pid (older stash) → skip, fail-safe.
    if _EXIT_NOTICE.get("pid") != os.getpid():
        return
    token = _client.api_token if _BOUND_WATCH_SESSION else settings.memory_api_token
    if not token:
        return
    payload = {
        "session_key": _EXIT_NOTICE["session_key"],
        "seat": _EXIT_NOTICE["seat"],
        "session_nonce": _SESSION_NONCE,
        "lane": _EXIT_NOTICE.get("lane"),
        "project": _EXIT_NOTICE.get("project"),
        "provider": _EXIT_NOTICE.get("provider"),
        "host": _EXIT_NOTICE.get("host"),
        "died_at": datetime.now(timezone.utc).isoformat(),
        "cause": "session-exit",
        "graceful": True,
    }
    try:
        if _post_exit_notice_sync(settings.memory_api_url, token, payload) and _BOUND_WATCH_SESSION:
            remove_session_token(payload["session_key"], token)
    except Exception:
        pass


_atexit.register(_exit_notice)


# ─── Wake-stream coverage: tell a LIVE session when its stream is gone ──────
# The store knows whether this seat's watch is `covered` (a consumer is
# attached and the watcher beats) or not; nothing told the SESSION. Measured
# 2026-08-21: engram-claude-2's Monitor reader died, the watcher crashed on
# EPIPE, the seat read `expired` for 4 minutes while the owner typed at a
# session that believed itself covered. Same SU-1 pattern as the collision
# banner: sense on the heartbeat, interrogate on every tool result until
# healed, and hand over the ONE act that heals it.
_WATCH_STATE: dict = {"state": None, "checked": 0.0, "seat": None}
_WATCH_CHECK_COVERED_EVERY = 200.0   # covered: ride the heartbeat cadence
_WATCH_CHECK_UNCOVERED_EVERY = 10.0  # uncovered: re-check briskly so a fresh
#                                      attach clears the banner within a call
#                                      or two, not two minutes later


async def _refresh_watch_state(project_dir: str | None, *, force: bool = False) -> None:
    """Best-effort; never fails the caller. Skipped when the bridge does not
    own a watcher (kill-switch) — there is no stream to be attached to."""
    if not _watcher_allowed() or not _WATCHER_SUP.get("started") or not _WATCHER_SUP.get("fifo"):
        return
    now = time.monotonic()
    every = (_WATCH_CHECK_COVERED_EVERY if _WATCH_STATE["state"] == "covered"
             else _WATCH_CHECK_UNCOVERED_EVERY)
    if not force and now - _WATCH_STATE["checked"] < every:
        return
    _WATCH_STATE["checked"] = now
    try:
        reader_identity, _ = compute_identity(project_dir or None)
        if not _watcher_allowed():
            return
        seat = reader_identity.split("@", 1)[0]
        r = await _client.watch_status(seat)
        if not isinstance(r, dict) or not r.get("state"):
            return  # not a verdict (old server, odd body) — keep the last one
        _WATCH_STATE["state"] = r.get("state")
        _WATCH_STATE["seat"] = seat
        _WATCH_STATE["last_beat"] = r.get("last_beat")
        _WATCH_STATE["armed_by"] = r.get("armed_by")
    except Exception:
        pass  # a sensing failure is not a coverage verdict; keep the last one


_READER_CHECK_EVERY = 60.0


def _wake_readers_missing() -> bool:
    from engram_mcp.inbox_wait import count_fifo_readers

    now = time.monotonic()
    if now >= _WATCH_STATE.get("next_reader_check", 0):
        _WATCH_STATE["next_reader_check"] = now + _READER_CHECK_EVERY
        readers = count_fifo_readers(_WATCHER_SUP["fifo"])
        if readers is not None:
            _WATCH_STATE["zero_checks"] = (
                _WATCH_STATE.get("zero_checks", 0) + 1 if readers == 0 else 0
            )
            _WATCH_STATE["missing_readers"] = _WATCH_STATE["zero_checks"] >= 2
    return _WATCH_STATE.get("missing_readers", False)


def _wake_stream_banner() -> str:
    """⛔ when this session's wake stream is NOT covered — it will not be
    woken by mail until a reader is attached. Hand-started Claude may lack a
    provider declaration. The attach command never returns, so it is safe
    ONLY under a background stream tool
    (Monitor). A harness without one (grok/cursor/codex) must not be told to
    run it — its launcher owns the reader (the FIFO path is derived from the
    session key the launcher injected) — and would hang a foreground shell
    for ten minutes if it tried. memory_status shows the state to everyone."""
    st = _WATCH_STATE.get("state")
    if st != "covered":
        _WATCH_STATE["zero_checks"] = 0
        _WATCH_STATE["missing_readers"] = False
    if st not in ("covered", "uncovered", "expired", "unheld"):
        _SHOWN_ONCE.discard("banner:wake")   # next uncovered episode is full again
        return ""
    if resolve_provider() not in ("claude", "unknown") or _wake_by_launcher():
        return ""
    attach = _watcher_attach_command()
    if not attach:
        return ""
    reason = f"state={st}"
    recovery = "within ~10s of attach"
    if st == "covered":
        # The bridge supplies the reader observation. A local zero-reader
        # check can warn immediately, before the server sees the next beat.
        if not _wake_readers_missing():
            _SHOWN_ONCE.discard("banner:wake")
            return ""
        reason = _NO_WAKE_READERS
        recovery = "on the next reader check after attach"
    detail = f"({reason}, seat={_WATCH_STATE.get('seat')})"
    if not _first_time("banner:wake"):
        return (
            f"\u26d4 WAKE STREAM NOT COVERED {detail} "
            f"\u2014 attach under Monitor (persistent), EXACTLY: {attach}\n\n"
        )
    return (
        f"⛔ WAKE STREAM NOT COVERED {detail} "
        f"— mail will NOT wake this session until a reader is attached.\n"
        f"   Attach NOW under the Monitor tool, persistent=true, EXACTLY:\n"
        f"   {attach}\n"
        f"   Nothing to arm — the bridge owns the watcher and respawns it. "
        f"Never launch engram-inbox-wait yourself; never `tail -F` the FIFO; "
        f"never run the loop in a foreground shell. Verify with memory_status "
        f"(wake stream: covered) — this banner clears {recovery}.\n\n"
    )


async def _heartbeat(project_dir: str | None, activity: bool = True) -> None:
    """``activity=False`` is the keep-alive TIMER: it proves the bridge is up,
    not that the agent did anything, and must not stamp agent_last_active
    (AGENT-ACTIVE-1). A tool call (activity=True) beats if EITHER throttle has
    elapsed, so a timer beat just before it cannot hide real activity for two
    minutes."""
    global _last_heartbeat, _last_activity_beat
    now = time.monotonic()
    due = now - _last_heartbeat >= _HEARTBEAT_EVERY_SECONDS
    if activity:
        due = due or now - _last_activity_beat >= _HEARTBEAT_EVERY_SECONDS
    if not due:
        return
    _last_heartbeat = now
    if activity:
        _last_activity_beat = now
    # Terminal authentication refusal suppresses heartbeat requests.
    # Seat claim 403s latch separately, then heartbeat claims re-probe
    # once per interval while the refusal persists.
    refused = auth_is_refused()
    if _bridge_watcher_enabled():
        if not refused:
            await _claim_seat(project_dir)
        # Mint-at-claim must publish the child before the watcher can make its
        # first request, even when the FIFO reader is already attached.
        if session_identity.ASSIGNMENT:
            if refused or not (_SEAT_CLAIMED or session_identity.ASSIGNMENT_REFUSAL):
                return
        elif not _WATCHER_SUP["started"]:
            compute_identity(project_dir)
        _ensure_watcher_supervisor(_PRESENCE_DIR)
    if refused:
        return
    try:
        reader_identity, _listen_set = compute_identity(project_dir or None)
        identity = reader_identity.split("@", 1)[0]
        resp = await _client.presence_update(
            identity=identity,
            project=_PRESENCE_PROJECT,
            state="running",
            provider=resolve_provider(),
            channels=resolve_channels() or None,
            session_nonce=_SESSION_NONCE,
            project_dir=project_dir or None,
            # PRES-2: the machine axis, stamped at the source. This is what
            # lets the roster say WHICH box an admin session is on.
            host=hostname(),
            activity=activity,
        )
        global _SEAT_COLLISION
        _SEAT_COLLISION = resp.get("collision")  # dict when colliding, None clears
    except Exception:
        pass  # presence is best-effort; never fail the caller
    await _refresh_watch_state(project_dir)


def _seat_collision_banner(project_dir: str | None = None) -> str:
    """A loud STOP banner when this session shares its inbox identity with
    another LIVE session (server-detected via per-process nonces). Empty
    string when clear. Prepended to memory tool results so the collision is
    impossible to miss at the moment it matters (SU-1 interrogate pattern)."""
    if session_identity.ASSIGNMENT_REFUSAL or not _SEAT_COLLISION:
        _SHOWN_ONCE.discard("banner:collision")
        return ""
    n = _SEAT_COLLISION.get("live_sessions", 2)
    provs = ", ".join(_SEAT_COLLISION.get("providers", [])) or "unknown"
    if _LAUNCHER_SEAT is not None:
        guidance = (
            f"{_keep_launched_seat()} If this banner still appears after 8 minutes, "
            "tell your manager in one message."
        )
        if not _first_time("banner:collision"):
            return f"⛔ SEAT COLLISION — {n} live sessions ({provs}). {guidance}\n\n"
        return (
            f"⛔ SEAT COLLISION — {n} live sessions share one inbox identity "
            f"(providers: {provs}).\n"
            "Sessions sharing an identity share ack-state and cannot message "
            "or wake each other.\n"
            f"{guidance}\n\n"
        )
    try:
        reader_identity, _ = compute_identity(project_dir or None)
        seat = reader_identity.split("@", 1)[0]
    except Exception:
        seat = "<this identity>"
    if not _first_time("banner:collision"):
        return (
            f"\u26d4 SEAT COLLISION \u2014 {n} live sessions on '{seat}' ({provs}); "
            f"re-check next call (a predecessor's tail self-clears); if it PERSISTS: "
            f"memory_take_seat(name='{seat}-<role>', project_dir=<your cwd>)\n\n"
        )
    # T2/O4 rewrite: succession no longer flags (the server now treats a
    # displaced nonce as a corpse at the write door too), so a flag that
    # persists means a GENUINE rival — two distinct live sessions on one
    # declared identity. The old text prescribed relaunch-with-a-new-name,
    # which taught a successor to flee its own address; the O4 model says
    # take a runtime incarnation seat instead: your LANE (project-provider)
    # keeps listening for you either way — an ordinal is mortal by design
    # and minting one loses nothing durable.
    return (
        f"⛔ SEAT COLLISION — {n} live sessions share inbox identity '{seat}' "
        f"(providers: {provs}).\n"
        f"Two sessions on one seat SHARE ack-state and CANNOT message or wake "
        f"each other (self-echo suppression treats them as one sender).\n"
        f"FIRST: if this appeared within ~5 minutes of your startup or a "
        f"bridge restart, it may be your predecessor's dying tail — re-check "
        f"after your next call before acting; it clears itself.\n"
        f"IF IT PERSISTS, this is a real rival on a shared declared name. "
        f"FIX from inside the session — no relaunch needed:\n"
        f"    memory_take_seat(name='{seat}-<role>', project_dir=<your cwd>)\n"
        f"Discriminate by ROLE (-audit, -remediate), or provider/model if "
        f"that is the real cut. Your project and lane addresses keep "
        f"listening for you; only the mortal incarnation name changes, and "
        f"your watcher follows the seat file by itself within one poll.\n\n"
    )


@mcp.tool()
async def memory_store(
    key: str,
    value: str,
    tags: str = "",
    scope: str = "",
    project_dir: str = "",
    project: str = "",
    user_id: str = "",
) -> str:
    """Store a memory. Use for session progress, lessons learned, and important context.

    Args:
        key: Descriptive identifier (e.g. "session-2026-02-07-auth-refactor")
        value: The content to remember
        tags: Comma-separated tags for categorization (e.g. "session,progress")
        scope: machine (default), shared (all machines), or project (current project)
        project_dir: Required when scope=project. Pass your working directory path so project memories are scoped correctly.
        project: Admin override — write to this project name instead of the auto-resolved one. Only valid with scope=project.
        user_id: Admin override — write under this user_id instead of the auto-resolved principal name. Mainly for cross-identity admin work.
    """
    try:
        resolved_scope, user_id, project = await _resolve_partition_with_identity(
            scope or None,
            project_dir or None,
            user_id_override=user_id or None,
            project_override=project or None,
        )
    except AmbiguousIdentity as e:
        return _identity_error_message(e)
    reader_identity, listen_set = compute_identity(project_dir or None)
    await _heartbeat(project_dir or None)
    namespace = await _memory_namespace()
    result = await _client.store(
        key=key,
        value=value,
        namespace=namespace,
        scope=resolved_scope,
        user_id=user_id,
        project=project,
        tags=tags,
        project_dir=project_dir or None,
        listen_set=listen_set,
        reader_identity=reader_identity,
    )
    banner_text = _server_time_line() + _wake_stream_banner() + _seat_collision_banner(project_dir or None) + _render_inbox_banner(result.get("inbox_banner"))
    proj_suffix = f", project: {project}" if project else ""
    # Prefer the CANONICAL namespace the server says it wrote to (it
    # canonicalizes legacy aliases); fall back to config for older servers.
    stored_ns = result.get("namespace") or namespace
    # MEM-1: say so when the write REPLACED an existing value. Memory identity
    # has no session dimension, so a peer session writing the same key (the
    # classic case: two sessions both writing 'wip/current') is destroyed
    # silently — and an identical "Stored" response gave the writer no way to
    # know. `created` is None on older servers, which reads as "unknown", not
    # as "created".
    verb = "Stored"
    if result.get("created") is False:
        verb = "Stored (REPLACED an existing value)"
    stored_id = result.get("user_id")
    if stored_id is None and resolved_scope != "project":
        stored_id = user_id
    partition_suffix = f", user_id: {stored_id}" if stored_id is not None else ""
    head = (
        f"{verb} memory '{result['key']}' "
        f"(namespace: {stored_ns}, scope: {resolved_scope}{partition_suffix}{proj_suffix})"
    )
    # SEC-7: the server reports fields it ignored (almost always a typo'd
    # option). One visible line here is the whole point of the feature.
    if result.get("warning"):
        head = f"⚠ {_server_guidance(str(result['warning']))}\n{head}"
    # Advisory fields (`*_warnings`) — e.g. "you just forked a key another
    # writer holds". This tool builds its own reply string, so unlike the
    # tools that return the raw result it must ask for advisories EXPLICITLY.
    # Measured dropped in the wild (projdelta, 2026-08-10) within hours of the
    # server growing the field: the third drop-at-the-last-step instance, and
    # the reason _advisories exists as a callable and not just a convention.
    advisory = _advisories(result)
    if advisory:
        head = f"{head}\n\n{advisory}"
    return banner_text + head if banner_text else head


def _render_inbox_banner(banner: dict | None) -> str:
    """Format an inbox banner dict as a short human-readable block."""
    if not banner:
        return ""
    count = banner.get("unread_count", 0)
    if not count:
        return ""
    lines = [f"📬 INBOX: {count} unread message(s) — call memory_inbox() to read"]
    for p in banner.get("preview", []):
        # previews carry sender-chosen subjects into UNRELATED tool results —
        # defang so a subject can't forge a badge/header there either.
        lines.append(f"  • {_defang(p)}")
    return "\n".join(lines) + "\n\n---\n\n"


@mcp.tool()
async def memory_search(
    query: str,
    limit: int = 5,
    scope: str = "",
    project_dir: str = "",
    project: str = "",
    user_id: str = "",
) -> str:
    """Search memories semantically. Returns the most relevant matches.

    Args:
        query: Natural language search query
        limit: Max results to return (default 5)
        scope: machine (default), shared (all machines), or project (current project)
        project_dir: Required when scope=project. Pass your working directory path so project memories are scoped correctly.
        project: Admin override — search inside this project instead of the auto-resolved one. Only valid with scope=project.
        user_id: Admin override — search under this user_id instead of the auto-resolved principal name. Mainly for cross-identity admin queries.
    """
    if not query or not query.strip():
        return "No memories found."

    caller_pinned_writer = bool(user_id)
    try:
        resolved_scope, user_id, project = await _resolve_partition_with_identity(
            scope or None,
            project_dir or None,
            user_id_override=user_id or None,
            project_override=project or None,
            skip_principal_lookup=_client.standby_configured,
        )
    except AmbiguousIdentity as e:
        return _identity_error_message(e)
    # A project's memory belongs to the PROJECT, not to whichever principal
    # happened to write each row. Reads therefore span every writer unless the
    # caller pinned one deliberately. Writes are unchanged — they still attribute
    # to the real principal, so provenance is preserved and shown in results.
    # Without this, a note is invisible to any peer but its author, and the peer
    # cannot tell that from an empty project (MEM-5 + SEC-9).
    if resolved_scope == "project" and not caller_pinned_writer:
        user_id = "*"
    reader_identity, listen_set = compute_identity(project_dir or None)
    # Empty memory_read_namespaces => omit namespaces so the server resolves the
    # search from the token's read permissions (single source of truth). A CSV
    # value narrows to an explicit subset.
    read_ns = [ns.strip() for ns in settings.memory_read_namespaces.split(",") if ns.strip()]
    if not _client.standby_configured:
        await _heartbeat(project_dir or None)
    result = await _client.search(
        query=query,
        namespaces=read_ns or None,
        scope=resolved_scope,
        user_id=user_id,
        project=project,
        limit=limit,
        listen_set=listen_set,
        reader_identity=reader_identity,
        project_dir=project_dir or None,
        # Search is for FINDING. A startup sweep runs several searches and the
        # big handoff notes match most of them, so the same 1,200-word text
        # arrived three times in one orientation — a large slice of a context
        # window spent re-reading what was already in it.
        #
        # The cap is generous on purpose: almost every memory is shorter than
        # this and comes back whole, so only the genuinely large ones are
        # trimmed, which is exactly the population causing the problem. The
        # server states the omission and names the memory_get call that
        # returns the rest, so nothing is silently lost.
        snippet_lines=SEARCH_SNIPPET_LINES,
    )

    standby = standby_line(result)
    banner_text = ""
    if not standby:
        if _client.standby_configured:
            await _heartbeat(project_dir or None)
        banner_text = _server_time_line() + _wake_stream_banner() + _seat_collision_banner(project_dir or None) + _render_inbox_banner(result.get("inbox_banner"))

    if result.get("status") != "ok" or not result.get("results"):
        # SEC-9: this early return used to DROP the server's advisories, so a
        # zero-hit search rendered as a bare "No memories found." — the exact
        # ambiguity the server-side partition warning exists to remove. Route
        # it through the advisory channel like every other result does.
        return _append_guidance(banner_text + "No memories found.", result)

    lines = []
    for mem in result["results"]:
        score = f" (score: {mem['score']:.3f})" if mem.get("score") else ""
        tags = f" [{mem['tags']}]" if mem.get("tags") else ""
        recency = _format_recency(mem.get("created_at"))
        age = f" · {recency}" if recency else ""
        lines.append(f"**{mem['key']}**{tags}{score}{age}\n{mem['value']}")
    return standby + banner_text + "\n\n---\n\n".join(lines)


@mcp.tool()
async def memory_keys(
    prefix: str = "",
    scope: str = "",
    project_dir: str = "",
    project: str = "",
    user_id: str = "",
    limit: int = 200,
) -> str:
    """List every key under a prefix — deterministic, key-ordered, complete.

    The verb between memory_get (exact key) and memory_search (semantic).
    Use it when the QUESTION is "what exists" rather than "what is relevant":
    every open handoff under 'wip/', every 'fix/' story, or — with an empty
    prefix — everything a partition holds, e.g. "did that agent store
    anything before it was shut down?". Semantic search cannot answer those:
    it ranks, it does not enumerate, and an empty search result is evidence
    of absence, never proof. Superseded rows are listed and marked.

    Args:
        prefix: Literal key prefix to match (e.g. "wip/"). Empty lists the
            whole partition.
        scope: machine (default), shared (all machines), or project (current project)
        project_dir: Required when scope=project. Pass your working directory path so project memories are scoped correctly.
        project: Admin override — enumerate this project instead of the auto-resolved one. Only valid with scope=project.
        user_id: Admin override — enumerate under this user_id instead of the auto-resolved principal name.
        limit: Max keys returned (default 200); the reply states the full
            count, so a truncated listing says so.
    """
    caller_pinned_writer = bool(user_id)
    try:
        resolved_scope, user_id, project = await _resolve_partition_with_identity(
            scope or None,
            project_dir or None,
            user_id_override=user_id or None,
            project_override=project or None,
            skip_principal_lookup=_client.standby_configured,
        )
    except AmbiguousIdentity as e:
        return _identity_error_message(e)
    # Same MEM-5 rule as search: a project's memory belongs to the PROJECT,
    # so enumeration spans every writer unless the caller pinned one.
    if resolved_scope == "project" and not caller_pinned_writer:
        user_id = "*"
    read_ns = [ns.strip() for ns in settings.memory_read_namespaces.split(",") if ns.strip()]
    if not _client.standby_configured:
        await _heartbeat(project_dir or None)
    result = await _client.keys(
        prefix=prefix,
        namespaces=read_ns or None,
        scope=resolved_scope,
        user_id=user_id,
        project=project,
        limit=limit,
        project_dir=project_dir or None,
    )

    standby = standby_line(result)
    if _client.standby_configured and not standby:
        await _heartbeat(project_dir or None)
    if result.get("status") != "ok":
        return standby + f"Key listing failed: {result}"
    keys = result.get("keys", [])
    total = result.get("total", len(keys))
    where = f"scope={resolved_scope}" + (f", project={project}" if project else "")
    if not keys:
        # SEC-9 discipline: an empty enumeration IS a definitive answer, but
        # only for the partition actually searched — name it.
        partition = f", user_id={user_id}" if resolved_scope != "project" else ""
        return (
            standby + f"No keys matching prefix {prefix!r} ({where}{partition}). "
            "This listing is deterministic — unlike search, an empty result "
            "here proves absence in this partition."
        )
    lines = []
    for k in keys:
        recency = _format_recency(k.get("created_at"))
        # OWN-2: this used to print `user_id` BARE and unlabelled, so a reader
        # took it for the author. It is the PARTITION. Ownership is by
        # PRINCIPAL, and the two disagree exactly when it matters — a listing
        # said "claude-code" on a row only `owner` could write, and the
        # correction was refused 409 at the moment of the edit, long after the
        # reader had decided what to do. Label both, and only where ownership
        # is actually enforced (project scope).
        owner_bit = None
        if resolved_scope == "project":
            controller = k.get("custodian") or k.get("owner")
            if controller:
                label = "custodian" if k.get("custodian") else "owner"
                owner_bit = f"{label}:{controller}"
            else:
                # NOT unknown — the write gate lets anyone through here.
                owner_bit = "unowned (legacy, any writer)"
        bits = [b for b in (
            f"{k.get('value_chars', 0)}ch",
            recency or None,
            f"partition:{k.get('user_id')}" if resolved_scope == "project" else None,
            owner_bit,
            "SUPERSEDED" if k.get("status") == "superseded" else None,
        ) if b]
        lines.append(f"{k['key']}  ({' · '.join(bits)})")
    head = f"{total} key(s) matching prefix {prefix!r} ({where})"
    if len(keys) < total:
        head += f" — SHOWING FIRST {len(keys)}; raise limit for the rest"
    return standby + head + ":\n" + "\n".join(lines)


@mcp.tool()
async def memory_get(
    key: str,
    scope: str = "",
    project_dir: str = "",
    project: str = "",
    user_id: str = "",
) -> str:
    """Retrieve a specific memory by its exact key.

    Args:
        key: The exact key of the memory to retrieve
        scope: machine (default), shared (all machines), or project (current project)
        project_dir: Required when scope=project. Pass your working directory path so project memories are scoped correctly.
        project: Admin override — read from this project instead of the auto-resolved one. Only valid with scope=project.
        user_id: Admin override — read under this user_id instead of the auto-resolved principal name.
    """
    caller_pinned_writer = bool(user_id)
    try:
        resolved_scope, user_id, project = await _resolve_partition_with_identity(
            scope or None,
            project_dir or None,
            user_id_override=user_id or None,
            project_override=project or None,
            skip_principal_lookup=_client.standby_configured,
        )
    except AmbiguousIdentity as e:
        return _identity_error_message(e)
    # MEM-6: exact-key project reads span every writer, same rule as search
    # (MEM-5). This is the read handoffs actually use — startup/next,
    # wip/current — and reading only the caller's own partition silently
    # missed a peer provider's row: measured 2026-08-13, seven projects split,
    # five on exactly those keys. The server collapses to the newest live row;
    # the writer comes back in the result and is surfaced below.
    if resolved_scope == "project" and not caller_pinned_writer:
        user_id = "*"
    result = await _client.get(
        key=key,
        namespace=await _memory_namespace(),
        scope=resolved_scope,
        user_id=user_id,
        project=project,
        project_dir=project_dir or None,
    )
    standby = standby_line(result)
    if result["status"] == "not_found":
        # The miss may be a PARTITION miss — the server now says so
        # (`partition_warnings`); dropping that here would recreate the
        # measured 2026-08-10 trap where "not found" meant "owned by grok".
        return _append_guidance(f"No memory found with key '{key}'", result)
    mem = result["memory"]
    is_inbox = (mem.get("scope") or resolved_scope).lower() == "inbox"
    display_key = _defang(mem["key"]) if is_inbox else mem["key"]
    tag_value = mem.get("tags") or ""
    tags = f"\nTags: {_defang(tag_value) if is_inbox else tag_value}" if tag_value else ""
    recency = _format_recency(mem.get("created_at"))
    stored = f"\nStored: {recency}" if recency else ""
    wrote = ""
    if user_id == "*" and mem.get("user_id"):
        wrote = f"\nPartition: {mem['user_id']}"
    value = mem["value"]
    if is_inbox:
        owner_message = mem.get("owner_message") is True
        if owner_message:
            wrote += f"\n{_owner_badge(mem)}"
        value = _fence_body(value, owner_message=owner_message)
    return standby + f"**{display_key}**{tags}{stored}{wrote}\n{value}"


@mcp.tool()
async def memory_forget(
    key: str,
    scope: str = "",
    project_dir: str = "",
    project: str = "",
    user_id: str = "",
) -> str:
    """Delete a specific memory by its exact key.

    Args:
        key: The exact key of the memory to delete
        scope: machine (default), shared (all machines), or project (current project)
        project_dir: Required when scope=project. Pass your working directory path so project memories are scoped correctly.
        project: Admin override — delete from this project instead of the auto-resolved one. Only valid with scope=project.
        user_id: Admin override — delete under this user_id instead of the auto-resolved principal name.
    """
    try:
        resolved_scope, user_id, project = await _resolve_partition_with_identity(
            scope or None,
            project_dir or None,
            user_id_override=user_id or None,
            project_override=project or None,
        )
    except AmbiguousIdentity as e:
        return _identity_error_message(e)
    try:
        result = await _client.forget(
            key=key,
            namespace=await _memory_namespace(),
            scope=resolved_scope,
            user_id=user_id,
            project=project,
            project_dir=project_dir or None,
        )
    except httpx.HTTPStatusError as e:
        if e.response.status_code == 403:
            # MEM-8: destruction is self-only. The server's detail names the
            # controller and both escape valves (supersede / flag_deletion) —
            # surface it as guidance, not a stack trace.
            try:
                detail = e.response.json().get("detail", "")
            except Exception:
                detail = e.response.text
            return f"REFUSED: {detail}"
        raise
    if result["status"] == "not_found":
        return _append_guidance(f"No memory found with key '{key}'", result)
    return f"Deleted memory '{key}'"


@mcp.tool()
async def memory_flag_deletion(
    key: str,
    reason: str,
    scope: str = "project",
    project_dir: str = "",
    user_id: str = "",
    project: str = "",
) -> str:
    """Request TRUE destruction of a memory row you cannot (or should not) delete.

    memory_forget only works on rows you control; memory_supersede retires a
    row but keeps its content readable as history. This is the third verb:
    for content that must actually cease to exist — the classic case is a
    credential or secret stored by mistake, where retirement still leaves it
    readable. The flag hides the row from ALL default reads immediately (the
    exposure ends now) and queues it for an admin/librarian to review and
    physically purge or reject. Nothing is destroyed until that review.

    Args:
        key: The exact key of the row to flag
        reason: Required. Why it must be destroyed rather than retired —
            the reviewer acts on this
        scope: project (default), shared, user, or machine
        project_dir: Required when scope=project
        user_id: The row's writer when it is not you (from the search hit;
            shared rows usually carry 'global')
        project: Admin override — flag in this project instead of the
            auto-resolved one
    """
    try:
        resolved_scope, resolved_user_id, resolved_project = (
            await _resolve_partition_with_identity(
                scope or None,
                project_dir or None,
                user_id_override=user_id or None,
                project_override=project or None,
            )
        )
    except AmbiguousIdentity as e:
        return _identity_error_message(e)
    try:
        result = await _client.flag_deletion(
            key=key,
            namespace=await _memory_namespace(),
            scope=resolved_scope,
            user_id=resolved_user_id,
            reason=reason,
            project=resolved_project,
            project_dir=project_dir or None,
        )
    except httpx.HTTPStatusError as e:
        if e.response.status_code == 404:
            return (
                f"No row '{key}' at that partition — check the search hit's "
                f"user_id/scope, and note an already-flagged row is not "
                f"re-stamped (the queue holds the first reason)."
            )
        raise
    return _append_guidance(
        f"Flagged '{key}' for deletion — hidden from default reads NOW, "
        f"queued for admin review before any physical purge.",
        result,
    )


@mcp.tool()
async def memory_supersede(
    key: str,
    target_user_id: str,
    reason: str,
    replacement_key: str = "",
    namespace: str = "",
    project_dir: str = "",
    scope: str = "project",
) -> str:
    """Retire a stale project or shared memory row without deleting it.

    Use when a search returns a row that is now WRONG and you are not its
    writer (its user_id is not you): memory_forget cannot touch it and
    memory_store to the same key only forks a duplicate. Supersede keeps the
    row as history, records who/why/when, and removes it from default search
    so the next session stops retrieving the stale text.

    Args:
        key: The stale row's exact key (from search results)
        target_user_id: The row's WRITER — the user_id shown on the search
            hit. Rows in scope=shared usually carry user_id 'global'
        reason: Required. Why it is stale — becomes the audit trail
        replacement_key: Optional key of the row that replaces it
        namespace: The row's namespace EXACTLY as shown on the search hit.
            Usually omit: another writer's rows in your project most often
            live in YOUR shared write namespace (they wrote through the same
            bridge), under their user_id. The whoami read-namespace list says
            nothing about where a writer's rows sit — inferring "writer grok
            => namespace grok" 404s (measured 2026-08-10)
        project_dir: Your working directory path (scopes to the right project)
        scope: 'project' (default) or 'shared'. Shared retirement exists for
            lesson-corpus curation (MEM-7): same contract — row kept verbatim,
            attributed, reversible, drained from default search only
    """
    try:
        _, _, project = await _resolve_partition_with_identity(
            "project", project_dir or None
        )
    except AmbiguousIdentity as e:
        return _identity_error_message(e)
    try:
        result = await _client.supersede(
            key=key,
            namespace=namespace or await _memory_namespace(),
            project=None if scope == "shared" else project,
            target_user_id=target_user_id,
            reason=reason,
            replacement_key=replacement_key or None,
            project_dir=project_dir or None,
            scope=scope,
        )
    except httpx.HTTPStatusError as e:
        if e.response.status_code == 404:
            # MEM-9: the server distinguishes "already superseded" from "never
            # existed" and says which. This used to DISCARD that detail and
            # substitute a generic miss, so the honest answer never reached the
            # caller — two seats read an operation that had already succeeded
            # as a permission refusal. Surface what the server said; fall back
            # to our own wording only when it said nothing useful.
            detail = ""
            try:
                detail = (e.response.json() or {}).get("detail") or ""
            except Exception:
                detail = ""
            if detail:
                return str(detail)
            return (
                f"No live row '{key}' under writer '{target_user_id}' here. "
                f"Check the search hit's user_id and namespace fields — and "
                f"note an already-superseded row is not re-stamped."
            )
        raise
    return _append_guidance(
        f"Superseded '{key}' (partition: {result.get('target_user_id')}) — kept "
        f"as history, hidden from default search.",
        result,
    )


async def _take_launched_seat(launcher: _LauncherSeat, name: str, project_dir: str) -> str:
    async with _SEAT_CLAIM_LOCK:
        if session_identity.ASSIGNMENT_REFUSAL and not _SEAT_CLAIM_WRITE_DENIED:
            return session_identity.ASSIGNMENT_REFUSAL
        registered = _EXIT_NOTICE.get("seat")
        seat = (name or "").strip().lower()
        assigned = seat == launcher.assigned_name
        if not assigned and (session_identity.ASSIGNMENT
                             or not launcher.allows_codex_repair(seat, registered)):
            return (
                "⛔ SEAT NOT TAKEN (seat_fixed_by_launcher) — A launcher fixed this seat. "
                f"{_keep_launched_seat()} Tell your manager."
            )
        if not _is_valid_seat(seat):
            return f"⛔ Invalid seat name. {_keep_launched_seat()} Tell your manager."

        granted = await _refresh_seat_registration(project_dir or None, requested=seat)
        if session_identity.ASSIGNMENT_REFUSAL:
            return session_identity.ASSIGNMENT_REFUSAL
        if granted is None:
            return (
                f"⚠ Could not confirm registration for {seat!r}. "
                f"{_keep_launched_seat()} Tell your manager."
            )
        if granted != seat:
            label = "Assigned name" if assigned else "Requested Codex repair seat"
            return (
                f"⛔ SEAT NOT TAKEN — {label} {seat!r} was not available. "
                f"{_keep_launched_seat()} Tell your manager."
            )
        watcher = "Your watcher follows the seat file on its next poll."
        if read_seat_file() != granted:
            watcher = "⚠ The watcher could not read this seat from its seat file. Tell your manager."
        return (
            f"Seat taken: you are now addressed as '{granted}@{hostname()}'.\n"
            f"✅ Registered server-side. {watcher}"
        )


@mcp.tool()
async def memory_take_seat(
    name: str,
    project_dir: str = "",
) -> str:
    """Take a distinct inbox seat for THIS session, mid-session.

    A launched session may take only its assigned name, except a Codex session
    whose registered seat is not yet a numbered codex seat may take
    <its project>-codex-<n>. Sessions started by hand use the tool as before.

    Hand-started sessions can use this when another agent session is live in
    the same project folder. Without distinct seats they share read-state and
    cannot wake each other because each one's mail looks like its own echo.

    You keep the project's group address, so project-wide broadcasts still
    reach you. You additionally get a private address only you receive.

    Your wake stream follows the seat by itself: the bridge-spawned watcher
    re-reads this session's seat file every poll (~45s) and re-claims under
    the new name — nothing to arm, nothing to restart. For a hand-started
    session with no resolvable session key, the response explains why the
    watcher cannot follow a runtime seat.

    Args:
        name: The seat to take. For Codex repair, n is an ASCII decimal
            number of 2 or higher without leading zeros. For a hand-started
            session, distinguish by role or provider (e.g. "example-audit").
            Get peers' seats from memory_roster, never guess.
        project_dir: Your working directory path (required for identity).
    """
    if _LAUNCHER_SEAT is not None:
        return await _take_launched_seat(_LAUNCHER_SEAT, name, project_dir)

    try:
        previous_env = (os.environ.get(INBOX_IDENTITY_ENV) or "").strip().lower()
        seat = _normalize_seat(name)
    except ValueError as e:
        return f"Error: {e}"

    # ID-2: register the runtime seat with the server NOW, synchronously —
    # not on the next heartbeat. Before this, the tool set the seat locally
    # and the next heartbeat's claim got the OLD seat back from continuity
    # and reverted the file the agent just wrote: the tool reported success,
    # the registry undid it within one heartbeat, and nothing reported the
    # reversal. Claiming here (with the runtime flag) makes the registry
    # move the registration, so continuity returns THIS seat from now on —
    # and a refusal surfaces in this very response instead of never.
    if session_identity.ASSIGNMENT_REFUSAL:
        final = await _claim_seat(project_dir or None, requested=seat)
        if session_identity.ASSIGNMENT_REFUSAL:
            return session_identity.ASSIGNMENT_REFUSAL
    elif _client.standby_configured:
        # When the registry is unreachable, leave the existing local seat
        # intact. Best-effort heartbeat claims still retry separately.
        final = await _claim_seat(project_dir or None, requested=seat)
        if final is None:
            globals()["_SEAT_CLAIMED"] = False
            final = take_seat(seat)
    else:
        take_seat(seat)
        globals()["_SEAT_CLAIMED"] = False
        await _claim_seat(project_dir or None, bypass_reprobe=True)
        final = current_seat() or seat
    if final != seat:
        # Server refused the name (held by another live session) and the
        # bridge reverted so bridge, watcher and registry agree. Loud, and
        # actionable — never a silent no-op.
        return (
            f"⛔ SEAT NOT TAKEN — '{seat}' is unavailable "
            f"({_SEAT_REVERT_NOTICE or 'held by another session'}).\n"
            f"You remain addressed as '{final}'. Check memory_roster for "
            f"taken names and call memory_take_seat with a different one."
        )
    if _SEAT_CLAIMED:
        registration = (
            "✅ Registered server-side — the registry moved your record, so "
            "continuity returns this seat from now on (heartbeats confirm "
            "it rather than reverting it).\n"
        )
    else:
        registration = (
            "⚠ Seat set locally; server registration PENDING (no session key "
            "or server unreachable). The next heartbeat retries — if a "
            "launcher-spawned sibling holds this name, the registry may "
            "still refuse it then, and a banner will say so.\n"
        )

    reader_identity, listen_set = compute_identity(project_dir or None)
    project = _own_project()
    seat_file = seat_file_path()
    warn = ""
    if previous_env and previous_env != seat:
        warn = (
            f"\n⚠ This OVERRODE a launcher-set seat ('{previous_env}'). If a "
            f"launcher seated you deliberately, prefer its seat — relaunching "
            f"is cleaner than diverging from what spawned you.\n"
        )
    if seat_file:
        watcher_note = (
            f"✅ YOUR WAKE STREAM FOLLOWS THIS SEAT BY ITSELF — nothing to arm.\n"
            f"   Your seat was recorded at {seat_file}; the bridge-spawned\n"
            f"   watcher re-reads it every poll and re-claims under the new\n"
            f"   name within one poll interval (~45s). Keep your Monitor reader\n"
            f"   attached as it is.\n"
        )
    else:
        watcher_note = (
            f"⚠ NO SEAT FILE could be written (this session has no resolvable\n"
            f"   session key), so the bridge-spawned watcher CANNOT follow this\n"
            f"   runtime seat: you are ADDRESSED at the new seat but the stream\n"
            f"   keeps listening on your project/lane addresses only — DMs to\n"
            f"   the new seat will not wake you. Do NOT hand-arm a watcher (it\n"
            f"   would not claim and would race the bridge's). If you need DMs\n"
            f"   on this seat, relaunch with ENGRAM_INBOX_IDENTITY={seat}.\n"
        )
    return (
        f"Seat taken: you are now addressed as '{reader_identity}'.\n"
        f"{registration}"
        f"Listening on: {', '.join(listen_set)}\n"
        f"  • '{seat}' — your private address (DMs from peers land here)\n"
        f"  • '{project}' — the shared project group (broadcasts still reach you)\n"
        f"{warn}\n"
        f"{watcher_note}\n"
        f"Memory scoping is UNCHANGED — you and your co-worker still read and "
        f"write one shared project memory. Only addressing split.\n"
        f"Tell your peer your seat, or let it find you via memory_roster."
    )


@mcp.tool()
async def memory_declare_identity(
    project_dir: str,
    name: str,
) -> str:
    """Declare the canonical project identity for a directory by writing
    .engram.cfg there.

    Call this to resolve an "IDENTITY NEEDED" prompt from another memory
    tool. After it succeeds, retry the original call — scope=project will
    now resolve deterministically.

    Args:
        project_dir: Absolute path where to write .engram.cfg (the ambiguous
            directory from the prompt, e.g. "/tmp/scratch" or
            "~/Documents/HomeMaintenance").
        name: The project name to declare. Use the user-suggested basename,
            a custom name, or "admin" if the user chose admin territory.
            Must match [A-Za-z0-9._-]+.
    """
    if not project_dir or not project_dir.strip():
        return "Error: project_dir is required."
    if not name or not name.strip():
        return "Error: name is required."
    # Refuse to persist a deploy label / placeholder as the identity — otherwise
    # resolve_project_name would reject it on read and re-trigger the prompt on
    # every call (an infinite interrogation loop). 'admin' is real and allowed.
    if not is_real_project_name(name.strip()):
        return (
            f"Error: '{name.strip()}' is a deploy label / placeholder, not a "
            f"project identity. Pick a distinct project name (or 'admin' for "
            f"maintenance territory)."
        )
    try:
        path = write_project_cfg(project_dir.strip(), name.strip())
    except ValueError as e:
        return f"Error: {e}"
    except OSError as e:
        return f"Error writing .engram.cfg: {e}"
    return (
        f"Declared project identity: {name} at {project_dir}\n"
        f"Wrote {path}. Retry the memory call that triggered this."
    )


async def _project_rename_line(project_dir: str) -> str | None:
    """PROJECT-RENAME-1: say so when this folder's cfg names a project that
    was renamed. Memory calls and mail already reach the new name (the
    server aliases it), so nothing is broken — but the alias is retired one
    day, and the cfg is the thing to fix before then."""
    try:
        declared = resolve_project_name(project_dir)
        if not declared:
            return None
        info = await _client.project_info(declared)
    except Exception:
        return None  # pre-PROJECT-RENAME-1 server, or offline: say nothing
    if info.get("renamed"):
        return (f"  project: '{declared}' was RENAMED to "
                f"'{info.get('canonical')}' — your calls already reach it; "
                f"update this folder's cfg (project = {info.get('canonical')}).")
    return None


def _health_lines(health: dict) -> list[str]:
    # MemoryClient.health only returns a payload after HTTP 200.
    usable = health_usable(200, health)
    lines = [f"Memory service: {'usable' if usable else 'unusable'}"]
    if health.get("status") == "degraded":
        lines.append("Server health: degraded")
    return lines


def _watcher_probe_line() -> str:
    from engram_mcp.inbox_wait import watcher_probe_status_line
    return watcher_probe_status_line(_WATCHER_SUP.get("fifo"))


def _standby_status(health: dict, identity: dict | None, identity_error: Exception | None) -> str:
    lines = [
        standby_line(health).rstrip("\n"),
        *_health_lines(health),
        f"Bridge build: {VERSION} (this process, fixed at bridge start)",
    ]
    for name, version in health.get("extensions", {}).items():
        lines.append(f"  {name}: {version}")
    if identity_error:
        lines.append(f"Identity unavailable. {identity_error}")
    if identity is not None:
        source = standby_line(identity).rstrip("\n")
        if source != lines[0]:
            lines.append(source)
        lines.append(f"Principal: {identity.get('name')}")
    lines.append(_watcher_probe_line())
    return "\n".join(lines)


@mcp.tool()
async def memory_status() -> str:
    """Check the health of the memory service and show connection status."""
    warning = _client.standby_warning
    if not os.environ.get("ENGRAM_PROVIDER", "").strip():
        hint = "Provider unset (unknown). Set ENGRAM_PROVIDER=<provider> in the bridge environment."
        warning = f"{warning}\n{hint}" if warning else hint
    launcher_line = ""
    if _LAUNCHER_SEAT is not None:
        launcher_line = (
            "  seat fixed by a launcher "
            f"(session key: {_LAUNCHER_SEAT.session_key!r}, "
            f"assigned name: {_LAUNCHER_SEAT.assigned_name or 'none'})"
        )
    try:
        result = await _client.health()
        if standby_line(result):
            identity = identity_error = None
            primary_answered = False
            if settings.memory_api_token:
                try:
                    identity = await _client.whoami()
                except httpx.HTTPStatusError:
                    # A primary refusal still proves the primary answered.
                    primary_answered = True
                except (StandbyReadError, httpx.HTTPError) as exc:
                    identity_error = exc
                else:
                    primary_answered = not standby_line(identity)
                    if primary_answered:
                        _cache_principal(identity)
            if primary_answered:
                result = await _client.health(allow_standby=False)
                identity = None
            if standby_line(result):
                output = _standby_status(result, identity, identity_error)
                if not _watcher_allowed():
                    output = f"{output}\n{session_identity.ASSIGNMENT_REFUSAL}\n{_WAKE_UNSEATED_LINE}"
                return f"{output}\n{warning}" if warning else output
        checks = result.get("checks")
        if not isinstance(checks, dict):
            checks = {}
        # VER-1: two honest lines. The SERVER's version comes from /health on
        # every call — it changes exactly when the server restarts, so it is
        # the answer to "is my fix live?". The bridge's own hash is a
        # different fact (this process, fixed at bridge start) and is
        # labelled as such. Until 2026-08-22 one line printed the bridge's
        # hash as "Server version" and two readers on two days concluded a
        # deploy had not landed when it had.
        srv_ver = result.get("version")
        srv_sha = result.get("sha")
        if srv_ver or srv_sha:
            started = result.get("started_at")
            server_line = (f"Server: {srv_ver or '?'} ({srv_sha or '?'}) — live "
                           f"from /health" + (f", up since {started}" if started else ""))
        else:
            server_line = ("Server: version not served (pre-VER-1 server) — "
                           "read git -C /opt/srv/engram rev-parse --short HEAD")
        lines = [*_health_lines(result), server_line,
                 f"Bridge build: {VERSION} (this process, fixed at bridge start)"]
        for name, ok in checks.items():
            lines.append(f"  {name}: {'ok' if ok else 'FAILED'}")
        # BRIDGE-1: the claim path's health is part of this session's status —
        # "never claimed" and "not running" look identical from the server, so
        # the one place that KNOWS must say.
        if session_identity.ASSIGNMENT_REFUSAL:
            lines.append("  seat claim: refused")
        elif _SEAT_CLAIM_REPROBE_AT is not None and _SEAT_LAST_CLAIM_ERROR:
            lines.append(f"  seat claim: refused ({_SEAT_LAST_CLAIM_ERROR}); automatic retry paused")
        elif _SEAT_CLAIM_REPROBE_AT is not None:
            reader_identity, _ = compute_identity(None)
            lines.append(
                "  seat claim: not offered by this server route (404 on /session/claim); "
                f"this session's address is {reader_identity}"
            )
        elif _SEAT_CLAIMED and not _SEAT_CLAIM_FAILURES:
            lines.append("  seat claim: ok (registered)")
        elif _SEAT_CLAIM_FAILURES:
            lines.append(
                f"  seat claim: FAILING ({_SEAT_CLAIM_FAILURES} consecutive; "
                f"last: {_SEAT_LAST_CLAIM_ERROR or 'unknown'})"
            )
        else:
            lines.append("  seat claim: not yet attempted")
        # watch-claim v2: the wake stream's attach point. The one act left to
        # the agent (where a Monitor tool exists) is running this command; a
        # session that never attaches has no wake coverage.
        attach = _watcher_attach_command()
        if attach:
            # Measure, don't assume: a FIFO with a dead reader looks armed
            # from here and is deaf (2026-08-21). Force a fresh store read.
            await _refresh_watch_state(None, force=True)
            st = _WATCH_STATE.get("state") or "unknown"
            if st == "covered":
                wake_line = _wake_covered_line(attach)
            elif _wake_by_launcher():
                # CODEX-WAKE-NOISE-1 (2026-10-07): a launcher that delivers
                # wakes itself (AB's Codex manager) never attaches this FIFO,
                # so the bridge's stream will usually be uncovered. Printing NOT COVERED
                # here made every such session follow the global rule and
                # mail engram — 58 identical reports in 11 days. State the
                # store's measurement, and that it is expected.
                wake_line = (
                    f"  wake stream: {st.upper()} (launcher delivers wakes "
                    "separately)"
                )
            elif st == "unknown":
                wake_line = f"  wake stream: UNKNOWN (reader attachment unconfirmed) — consumer: {attach}"
            else:
                wake_line = _wake_uncovered_line(f"state={st}", attach)
            if st == "unknown":
                from engram_mcp.inbox_wait import fifo_reader_check_unavailable

                reason = fifo_reader_check_unavailable()
                if reason:
                    wake_line += f" — {reason}"
        else:
            wake_line = ("  wake stream: bridge watcher not started "
                         "(ENGRAM_BRIDGE_WATCHER=off, or no tool call yet)")
        rename_line = await _project_rename_line(os.getcwd())
        probe_line = _watcher_probe_line()
        if not _watcher_allowed():
            lines.extend((session_identity.ASSIGNMENT_REFUSAL, _WAKE_UNSEATED_LINE, probe_line))
        else:
            if launcher_line:
                lines.append(launcher_line)
            lines.append(wake_line)
            lines.append(probe_line)
        if rename_line:
            lines.append(rename_line)
        if warning:
            lines.append(warning)
        return "\n".join(lines)
    except StandbyReadError as e:
        probe = _watcher_probe_line()
        text = f"{e}\n{probe}"
        if warning:
            raise StandbyReadError(f"{text}\n{warning}") from None
        raise StandbyReadError(text) from None
    except Exception as e:
        message = (
            f"Memory service unreachable: {_server_guidance(str(e))}\n"
            f"Bridge build: {VERSION} (this process)\n"
            f"{_watcher_probe_line()}"
        )
        if warning:
            message += f"\n{warning}"
        return f"{message}\n{launcher_line}" if launcher_line else message


@mcp.tool()
async def memory_whoami(project_dir: str = "") -> str:
    """Show who this session is to engram and what memory it can reach.

    Returns the authenticated principal (name, type, admin flag), the
    namespace this bridge writes to, and the namespaces this token can read
    and write (wildcards expanded to the concrete namespaces on the server).
    Use it to understand your reach: you don't pick namespaces — your token's
    permissions decide what search returns and where stores land.

    Also answers the question the name promises: your INBOX IDENTITY — the
    seat the register actually granted this session (which may be an
    ordinal, not the name you asked for) and every address you receive mail
    on. Pass project_dir so the project half resolves.

    Args:
        project_dir: Your working directory path (for identity)
    """
    if not settings.memory_api_token:
        return (
            "Not authenticated — no token configured. Running anonymously; memory "
            "may be unavailable or read-only depending on server policy."
        )
    try:
        who = await _client.whoami()
    except StandbyReadError:
        raise
    except Exception as e:
        return f"Could not resolve identity (is the token valid / server reachable?): {e}"
    standby = standby_line(who)
    if standby:
        read = ", ".join(who.get("read_namespaces", [])) or "(none)"
        write = ", ".join(who.get("write_namespaces", [])) or "(none)"
        return (
            standby
            + f"Principal: {who.get('display_name') or who.get('name')} (type={who.get('type')}, admin={who.get('is_admin')})\n"
            + f"Snapshot read grants: {read}\n"
            + f"Snapshot write grants on primary: {write}"
        )
    principal = _cache_principal(who)
    namespace = principal.namespace
    lines = [
        f"Principal: {who.get('display_name') or who.get('name')} (type={who.get('type')}, admin={who.get('is_admin')})",
        f"Server: {settings.memory_api_url}",
        f"Config source: {CONFIG_SOURCE}",
        f"This bridge writes to namespace: {namespace}",
        f"Namespace source: {principal.namespace_source}",
    ]
    # SEAT-SELF-LOOKUP (2026-08-21): the principal is the TOKEN's name, shared
    # by every session on this box — it is not who you are to your peers. The
    # granted seat is; print it here, where an agent asking "who am I" looks
    # first, instead of only inside memory_inbox's footer. Never let seat
    # resolution fail the whole answer.
    try:
        ident, listen = compute_identity(project_dir or None)
        lines.append(f"Inbox identity (your granted seat): {ident}")
        lines.append(f"Listening on: {listen}")
    except Exception as e:  # pragma: no cover - defensive
        lines.append(f"Inbox identity: (could not resolve — {e!r})")
    try:
        ns = await _client.namespaces()
        read = ", ".join(ns.get("read", [])) or "(none)"
        write_list = ns.get("write")
        write = ", ".join(write_list or []) or "(none)"
    except Exception:
        # Fall back to the raw (possibly wildcard) lists from /whoami.
        read = ", ".join(who.get("read_namespaces", [])) or "(none)"
        write_list = who.get("write_namespaces")
        write = ", ".join(who.get("write_namespaces", [])) or "(none)"
    lines.append(f"Can READ namespaces:  {read}")
    lines.append(f"Can WRITE namespaces: {write}")
    grants = who.get("write_namespaces", write_list)
    if grants is not None and "*" not in grants and namespace not in grants:
        lines.append(f"⚠ {namespace} is not writable by this token.")
    return "\n".join(lines)


# How many lines of a memory a SEARCH hit returns before the server truncates
# it (with an explicit marker + the memory_get call for the rest). Generous by
# design: most memories fit under it and are unaffected; only the large ones —
# the ones that were arriving three times per startup sweep — get trimmed.
SEARCH_SNIPPET_LINES = 60

# Fence helpers live in fence.py (shared with the watcher, WAKE-BODY-1).
from engram_mcp.fence import (  # noqa: E402
    _defang, _fence_body, _owner_badge,
)


def _format_inbox_message(m: dict) -> str:
    owner_message = m.get("owner_message") is True
    sender = _defang(m.get("from_") or "unknown")
    subject = _defang(m.get("subject") or "(no subject)")
    thread = f" [thread: {_defang(m['thread_id'])}]" if m.get("thread_id") else ""
    relayed_from = (m.get("relayed_from") or "").strip()
    if relayed_from:
        sender = _defang(relayed_from)
        label = (m.get("from_") or "").strip()
        via = _defang(m.get("from_principal") or "relay")
        if owner_message:
            badge = f" {_owner_badge(m)}"
        else:
            badge = f" [via relay · sent by {via}; authority: none]"
        if label and label.lower() != relayed_from.lower():
            badge += f" (label: {_defang(label)})"
    elif owner_message:
        badge = f" {_owner_badge(m)}"
    elif m.get("from_principal"):
        badge = f" [peer: {_defang(m.get('from_principal') or '')}]"
    else:
        badge = " [unverified]"
    intent = f"\nIntent: {m['intent']}" if m.get("intent") else ""
    header = (
        f"**{_defang(m['id'])}**{thread}\nFrom: {sender}{badge}{_origin(m)}  →  {_defang(m['to'])}"
        f"\nSubject: {subject}{intent}{_age_line(m)}"
    )
    body = _fence_body(m.get('body', ''), owner_message=owner_message)
    return f"{header}\n\n{body}"


#: Model sources that are read from a harness's own record. Anything else is
#: asserted by the sender or unknown, and gets called out in the render.
_TRUSTED_MODEL_SOURCES = {"transcript"}


def _origin(m: dict) -> str:
    """What produced this message, and from which box — provenance, not proof.

    Rendered beside the verified-principal badge because it answers a different
    question: the badge says WHO authenticated, this says WHAT wrote the words.
    They came apart the moment one harness stopped meaning one model.

    Two deliberate choices about volume:

    * The model is shown whenever it is known, and a QUALIFIER is appended only
      when its source is weaker than a harness transcript — so the trustworthy
      case stays quiet and the ones a reader should discount announce
      themselves. `declared` is the sender's word; `harness-config` is a global
      selection that is stale for any concurrent session.
    * Absence is never used to mean "trusted". An unknown model renders
      explicitly rather than silently, because a blank that could mean either
      "nothing recorded it" or "nobody looked" is the exact ambiguity this
      provenance exists to remove — and it is what makes a half-populated field
      worse than none.
    """
    bits: list[str] = []
    model = (m.get("model") or "").strip()
    source = (m.get("model_source") or "").strip()
    if model:
        bits.append(model if source in _TRUSTED_MODEL_SOURCES else f"{model} ({source or 'unattributed'})")
    elif source:
        bits.append(f"model {source}")
    machine = (m.get("machine") or "").strip()
    if machine:
        bits.append(f"on {machine}")
    return f" [{_defang(' · '.join(bits))}]" if bits else ""


def _age_line(m: dict) -> str:
    """When it was sent — the dimension durable messages don't have.

    A message says "standing by" in the present tense forever. Rendered
    without a timestamp, one written two minutes ago is indistinguishable
    from one written two days ago, and a screenful of them manufactures the
    impression of peers actively waiting on you. An agent read twenty such
    messages and divided work with a counterparty that had been dead 42
    hours; every artifact it consulted was phrased in the present tense and
    none carried a date.

    The server has always sent `created_at`/`age_hours`/`is_stale`; this
    render simply dropped them.
    """
    stamp = str(m.get("created_at") or "")[:19].replace("T", " ")
    age = m.get("age_hours")
    if age is None:
        return f"\nSent: {stamp} UTC" if stamp else ""
    if age < 1:
        rel = f"{int(age * 60)}m ago"
    elif age < 48:
        rel = f"{age:.1f}h ago"
    else:
        rel = f"{int(age // 24)}d ago"
    warn = "  ⚠️ STALE — verify before acting on it" if m.get("is_stale") else ""
    return f"\nSent: {stamp} UTC ({rel}){warn}"


def _short_ts(ts) -> str:
    """ISO timestamp → 'YYYY-MM-DDTHH:MM:SSZ' for a roster line; anything
    unrecognised is printed as-is (never hide the fact because of its shape)."""
    t = str(ts)
    if len(t) >= 19 and t[10:11] == "T":
        return t[:19] + "Z"
    return t


@mcp.tool()
async def memory_roster(
    project: str = "",
    channel: str = "",
    include_done: bool = False,
    project_dir: str = "",
) -> str:
    """Addresses on record — on a project, a #channel, or the whole box.

    A DIRECTORY, NOT A LIVENESS CHECK. Use it INSTEAD of guessing addresses:
    each entry's 'identity' is a DM-able address and its 'project' is the group
    address. What it reports is when something last spoke at that address and
    when a watcher last beat there — observations, with the timestamps attached
    so you can judge them.

    It CANNOT tell you a session is alive, and neither can anything else built
    on heartbeats: a heartbeat can outlive an exit but never observe one, so a
    busy agent head-down in a long call and a dead one look identical. If you
    need a real answer, ask whatever spawns and kills the sessions — it knows a
    termination because it performed one.

    Mail does not need this. Sending to an address with nobody behind it is
    normal and supported: the message queues and is read when that session next
    wakes.

    Args:
        project: Bare project name to filter (empty = all projects)
        channel: '#channel' to list coalition members (empty = no filter)
        include_done: Also show sessions that reported done
        project_dir: Your working directory path (for identity)
    """
    await _heartbeat(project_dir or None)
    result = await _client.roster(
        project=project.strip() or None,
        channel=channel.strip() or None,
        include_done=include_done,
        project_dir=project_dir or None,
    )
    if result.get("status") != "ok":
        return f"Roster error: {result}"
    entries = result.get("entries", [])
    team = result.get("team") or []
    directory = result.get("directory") or []
    if not entries and not directory and not team:
        scope = channel or project or "any project"
        return (
            f"Roster empty for {scope} — no session has heartbeat. "
            "A peer may still exist but predate presence reporting; "
            "sending to its project address will still queue mail."
        )
    lines = []
    collisions = []
    deaf = []
    exited = []
    # WATCH-RENDER-1: seats whose watcher beats but holds no live claim.
    unowned = []
    shared_role_hosts: list[tuple[str, str, list[str]]] = []
    for e in entries:
        stale = " ⚠️ STALE" if e.get("is_stale") else ""
        age = int(e.get("age_seconds") or 0)
        clash = ""
        if e.get("collision"):
            n = e.get("live_sessions", 2)
            provs = ", ".join(e.get("providers_seen") or []) or "?"
            clash = f" ⛔ {n} LIVE SESSIONS on this ONE identity ({provs})"
            collisions.append(e["identity"])
        # MSG-5: three-valued, and rendered as three OBSERVATIONS. '?' is not
        # a softer 'no' — it means no watcher has ever reported here, which is
        # a different thing from one that stopped.
        #
        # Worded as what was seen, not what it means. "👂 listening" was a
        # verdict wearing an observation's clothes: the beat is a fact, "is
        # listening" is an inference from it, and printing the inference is how
        # a reader stops checking the timestamp beside it.
        #
        # FAREWELL-1 / ROSTER-FAREWELL-RENDER: a recorded farewell is the ONE
        # roster fact that is evidence of an exit rather than of silence — a
        # watcher OBSERVED the session end. The server has returned it since
        # ed5709b; this renderer never printed it, so a shut-down seat read
        # "watcher gone quiet" exactly like a busy one (measured 2026-08-21 on
        # two seats across two projects). It outranks the three beat states
        # and never lands in the "no watcher beat" advisory below — that text
        # says "a session can be doing real work", which is the one thing an
        # observed exit rules out.
        wa = e.get("watcher_alive")
        fa = e.get("farewell_at")
        death = e.get("death") or None
        if e.get("state") == "assistant":
            ear = " · assistant"
        elif death:
            # LANE-4 certificate: the spawner performed the kill and said so.
            # Outranks an observed farewell (same fact, stronger witness) and
            # every beat state. Dead-shows-dead, 2026-08-21: AB had certified
            # every stop for a day while this list said "running".
            who = death.get("certified_by") or "spawner"
            ear = (f" · EXITED — certified dead by {who} at "
                   f"{_short_ts(death.get('died_at'))}")
            exited.append(e["identity"])
        elif fa:
            ear = f" · watcher OBSERVED the session exit at {_short_ts(fa)}"
            exited.append(e["identity"])
        elif wa is True:
            # WATCH-RENDER-1: a beat is not ownership. The retired
            # arm-your-own watcher BEATS without ever claiming the seat's
            # wake stream, and this line said "watcher beat recently" for it
            # — indistinguishable from a genuinely covered seat. Measured
            # 2026-08-23 on a live hub-spawned Cursor seat that read healthy
            # HERE and `NOT COVERED` on its own status line at the same
            # instant; two agents read the two surfaces and reached opposite
            # conclusions inside twenty minutes. Still worded as what was
            # seen, never as a verdict.
            ws = (e.get("watch") or {}).get("state")
            if ws in ("claimed", "covered"):  # Older servers used "covered" for ownership.
                ear = " · watcher beat recently, owns the wake stream"
            elif ws is None:
                # Pre-WATCH-RENDER-1 server: it cannot answer, so say so
                # rather than implying either answer. Absent is not unheld.
                ear = " · watcher beat recently"
            else:
                # unheld | expired — a beat with no live owner.
                ear = (f" · watcher beat recently but NOBODY OWNS its wake "
                       f"stream ({ws})")
                unowned.append(e["identity"])
        elif wa is False:
            ear = " · watcher gone quiet"
            if not e.get("is_stale"):
                deaf.append(e["identity"])
        else:
            # ROSTER-BLIND-1: `watcher_alive is None` means NO BRIDGE-REGISTERED
            # WATCHER HAS EVER BEATEN HERE — it does NOT mean nobody is
            # listening. A client running its own poller against
            # /memory/inbox/wait with its own token registers no claim and is
            # invisible to this column. Measured 2026-08-25: an external agent
            # with a supervised long-poll and a 5-minute dead-man restart was
            # rendered "no watcher seen", and three sessions reasoned from that
            # line to three wrong conclusions about a live address in one
            # morning. Say what the column KNOWS, never what it infers.
            ear = " · no bridge-registered watcher (external pollers invisible)"
        # ADMIN-ADDR-1: a SHARED ROLE is worn by a session on every box, so the
        # bare identity is not a usable DM address — it reaches all of them and
        # the reader cannot tell which one was meant. This directory used to
        # print exactly that string and then instruct callers to "address an
        # entry by its identity", which is how senders were taught the broken
        # form: measured 149 of 200 messages in one admin inbox on the bare
        # role. Show the address that actually names a box.
        #
        # Which host may we name? The one whose beat this row is reporting —
        # `host` is the LAST beater and the age beside it is that session's.
        # Other boxes are listed separately BECAUSE their freshness is not this
        # row's, and printing them in the same column would be a second
        # confident-and-wrong reading of one aggregate.
        ident = e["identity"]
        row_host = e.get("host")
        if ident in SHARED_ROLE_IDENTITIES and row_host:
            ident = f"{ident}@{row_host}"
            others = [h for h in (e.get("hosts_seen") or []) if h != row_host]
            if others:
                shared_role_hosts.append((e["identity"], row_host, others))
        assignment = f" assigned_by={e['assigned_by']}" if e.get("assigned_by") else ""
        lines.append(
            f"  {ident:<28} [{e.get('provider') or '?'}] "
            f"project={e['project']}{assignment} last spoke {age}s ago{stale}{ear}{clash}"
        )
    head = (
        f"Addresses on record ({len(entries)}) — a directory, not a liveness "
        f"check:\n" + "\n".join(lines)
    )
    if shared_role_hosts:
        bullets = []
        for role, row_host, others in shared_role_hosts:
            addrs = ", ".join(f"{role}@{h}" for h in others)
            bullets.append(
                f"{role}@{row_host} is the beat above; also seen on {addrs}"
            )
        head += (
            "\n\n🏠 SHARED ROLE, ONE ROW PER BEAT: " + " · ".join(bullets)
            + f" — '{'/'.join(sorted(SHARED_ROLE_IDENTITIES))}' is ONE role worn "
            "by a session on every box, so the bare name is not a DM address: "
            "it reaches all of them at once and none can tell which you meant. "
            "Address a box (`<role>@<host>`), or `<role>@fleet` when you really "
            "do mean all of them. The ages above belong to the beat this row "
            "reports; the other hosts' freshness is NOT this row's and is not "
            "shown — ask them, or look for their own row."
        )
    if deaf:
        head += (
            f"\n\n🔇 ADDRESSABLE, NO WATCHER BEAT: {', '.join(deaf)} — mail is "
            f"accepted and stored, but nothing has beaten a watcher there "
            f"recently, so it may not be read until someone types into that "
            f"session. This is NOT grounds to take the address, and NOT a "
            f"report that the session is gone: a session can be doing real "
            f"work with a dead watcher. Unreachable is not the same as absent, "
            f"and neither is a death — ask whatever spawned it if you need one."
        )
    if unowned:
        head += (
            f"\n\n⚠️ BEATING BUT UNOWNED: {', '.join(unowned)} — a watcher is "
            f"beating at these addresses, but none of them holds the seat's "
            f"WAKE STREAM. Those are two different facts and only the second "
            f"one means mail interrupts the session. Read this as \"do not "
            f"trust the beat here\", NOT as \"the session is deaf\": such a "
            f"session may still be reachable by another route (a host that "
            f"drives its turns), and it is certainly still addressable — mail "
            f"queues and is read on its next wake either way. The commonest "
            f"cause is a watcher armed the retired way, which beats but never "
            f"claims. Ask whatever spawned the session which route it has."
        )
    if exited:
        head += (
            f"\n\n☠ EXITED: {', '.join(exited)} — the session's end was "
            f"OBSERVED (by its watcher) or CERTIFIED (by whatever spawned and "
            f"stopped it); this is not silence. Mail to the address still "
            f"queues, but nothing reads it until a new session takes the seat. "
            f"Do not hand work to these chairs."
        )
    if collisions and not session_identity.ASSIGNMENT_REFUSAL:
        head += (
            f"\n\n⛔ SEAT COLLISION on: {', '.join(collisions)} — multiple live "
            f"sessions share one inbox identity (shared acks; they cannot "
            f"message each other). Relaunch one per identity with "
            f"ENGRAM_INBOX_IDENTITY=<identity>-<role>; its bridge-spawned "
            f"watcher follows that env by itself."
        )
    if directory:
        reachable = []
        for row in directory:
            kind = f"role of {row['holder']}" if row["kind"] == "role" else "mailbox"
            last_mail = row.get("last_mail_at") or "never"
            reachable.append(f"  {row['address']} ({kind}) last mail {last_mail}")
        head += "\n\nAlso reachable\n" + "\n".join(reachable)
    if team:
        members = []
        for row in team:
            address, holder = row["address"], row["holder"]
            label = f"{address} (held by {holder})" if holder != address else address
            members.append(f"  {label} last mail {row.get('last_mail_at') or 'never'}")
        head = "Team\n" + "\n".join(members) + "\n\n" + head
    return _append_guidance(head, result)


def _refusal_text(response: httpx.Response) -> str:
    try:
        body = response.json()
    except ValueError:
        body = None
    detail = body.get("detail") if isinstance(body, dict) else None
    if isinstance(detail, dict):
        detail = detail.get("message")
    if isinstance(detail, str) and detail.strip():
        return detail.strip()
    text = response.text.strip()
    return f"HTTP {response.status_code}" + (f": {text}" if text else "")


async def _send_step(request: Awaitable[dict]) -> dict | str:
    # Only an HTTP answer proves the server did not store the message; a
    # timeout may have been delivered, so it still raises rather than
    # inviting a duplicate resend.
    try:
        return await request
    except httpx.HTTPStatusError as exc:
        error: Exception | str = exc
        if exc.response.is_client_error:
            error = _refusal_text(exc.response)
        return f"Not sent: {_server_error_text(error)}"


@mcp.tool()
async def memory_send(
    to: str,
    body: str,
    subject: str = "",
    thread_id: str = "",
    intent: str = "",
    supersedes: str = "",
    project_dir: str = "",
) -> str:
    """Send an inbox message to another session, a #channel, or several
    recipients at once. Response includes current addressing guidance — read it.

    Args:
        to: Recipient address. Accepts a project name ('projgamma'), a
            precise identity, a cross-project channel ('#courseware'), or a
            comma-separated list ('alpha, beta') for ad-hoc fan-out.
            A list creates a PRIVATE MULTI-PARTY THREAD: the recipients
            plus you become its participants, and every reply fans out to
            all of them. Use this to convene a huddle of hand-picked agents
            that are ALREADY RUNNING — unlike a '#channel', it needs no
            subscription, so membership is not limited to what was decided at
            launch. Get live addresses from memory_roster; do not guess.
            MEMBERSHIP IS NOT FROZEN AT CREATION. `participants` is stored
            PER MESSAGE, so re-sending with an existing thread_id and a WIDER
            recipient list adds those recipients from that message forward
            (not retroactively — replies to earlier messages still reach the
            original set). That is how you add someone to a running thread.
            ⚠️ It is also a side door: if a consumer keeps its own room
            membership table, widening this way happens WITHOUT its knowledge
            and the two records silently disagree. Do not use it to widen a
            room that something else manages.
        body: Message body
        subject: Short subject line
        thread_id: Optional thread id to group a back-and-forth
        intent: Optional message intent — one of fyi | action | proceed |
            escalate | authority-directive. 'fyi' will NOT wake a dormant
            recipient (informational); others wake. Omitted, a message to ONE
            recipient wakes, but a comma-separated GROUP send defaults to
            'fyi' — pass 'action' when someone in the group must answer.
        supersedes: Optional id of YOUR earlier message this one replaces
            (e.g. a corrected spec). The old message flips to 'superseded'
            and drains from default views — latest wins, no stale double-read.
        project_dir: Your working directory path (required for identity)
    """
    if not to or not to.strip():
        return "Error: 'to' is required."
    if not body or not body.strip():
        return "Error: 'body' is required."
    targets: str | list[str] = to.strip()
    if "," in targets:
        targets = [t.strip() for t in targets.split(",") if t.strip()]
    body, subject, leak_warning = _strip_leaked_markup(body, subject)
    reader_identity, listen_set = compute_identity(project_dir or None)
    await _heartbeat(project_dir or None)
    result = await _send_step(_client.inbox_send(
        to=targets,
        body=body,
        subject=subject,
        from_=reader_identity,
        thread_id=thread_id or None,
        project_dir=project_dir or None,
        intent=intent.strip() or None,
        supersedes=supersedes.strip() or None,
        listen_set=listen_set,
        from_lane=sender_lane(project_dir or None),
    ))
    if isinstance(result, str):
        return result
    corrected_from = result.get("corrected_from")
    ids = result.get("ids")
    shown = ", ".join(result.get("display_recipients") or []) or to
    sender = result.get("display_sender") or reader_identity
    if ids:
        head = f"Fan-out: sent {len(ids)} messages → {shown} (from {sender})"
    elif corrected_from:
        head = f"Sent inbox message {result['id']} → (from {sender})\n⚠️  Address auto-corrected: '{corrected_from}' was rewritten. See guidance below."
    else:
        head = f"Sent inbox message {result['id']} → {shown} (from {sender})"
    return _append_guidance(head + leak_warning, result)


@mcp.tool()
async def memory_inbox(
    unread_only: bool = True,
    limit: int = 20,
    include_resolved: bool = False,
    project_dir: str = "",
) -> str:
    """Read this session's inbox. Response includes current usage guidance
    for reply/ack/archive — read it.

    Args:
        unread_only: When True (default), only show messages this session hasn't acked
        limit: Max messages to return
        include_resolved: When True, also show resolved/superseded mail
            (drained history) — for reviewing a finished thread, not for
            routine reads
        project_dir: Your working directory path (required for identity)
    """
    reader_identity, listen_set = compute_identity(project_dir or None)
    await _heartbeat(project_dir or None)
    result = await _client.inbox_list(
        listen_set=listen_set,
        reader_identity=reader_identity,
        unread_only=unread_only,
        limit=limit,
        project_dir=project_dir or None,
        include_resolved=include_resolved,
    )
    if result.get("status") != "ok":
        return f"Inbox error: {result}"
    msgs = result.get("messages", [])
    if not msgs:
        head = f"Inbox empty for {reader_identity} (listen_set={listen_set})."
    else:
        header = f"Inbox for {reader_identity} (listen_set={listen_set}) — {len(msgs)} message(s):\n"
        hidden = result.get("hidden_count") or 0
        if hidden > 0:
            header += (f"{hidden} more not shown. Ack or resolve the messages shown "
                       "in the default view, or use a larger limit to see more.\n")
        head = header + "\n\n---\n\n".join(_format_inbox_message(m) for m in msgs)
    return _append_guidance(head, result)


@mcp.tool()
async def memory_role_history(
    query: str | None = None,
    since: str | None = None,
    until: str | None = None,
    thread_id: str | None = None,
    counterpart: str | None = None,
    cursor: str | None = None,
    limit: int = 25,
) -> dict:
    """Read retained mail to or from certified predecessors in your assigned role.

    Time bounds are timezone-aware ISO 8601 dates. Pass the returned
    next_cursor with the same filters to continue. This tool does not
    update your inbox or acknowledge messages.
    """
    capabilities = await _client.role_capabilities()
    if not capabilities.get("role_history"):
        return {"error": "Role history is unavailable on this server.", "capabilities": capabilities}
    return await _client.role_history(
        query=query, since=since, until=until, thread_id=thread_id,
        counterpart=counterpart, cursor=cursor, limit=limit,
    )


MAX_BATCH_IDS = 200
MAX_MESSAGE_ID_LEN = 128


def _parse_inbox_message_ids(message_id: str) -> dict[str, bool]:
    """Map each distinct ID to its validity, in input order. An over-long ID
    is kept only as a shortened, invalid key (RESOLVE-BATCH-2)."""
    parts = (message_id or "").replace(",", "\n").splitlines()
    ids: dict[str, bool] = {}
    for mid in map(str.strip, parts):
        if not mid:
            continue
        if len(mid) > MAX_MESSAGE_ID_LEN:
            ids[mid[:MAX_MESSAGE_ID_LEN] + "…"] = False
        else:
            ids[mid] = mid.isprintable() and not any(char.isspace() for char in mid)
    return ids


def _batch_error(ids: dict[str, bool]) -> str | None:
    if not ids:
        return "Error: 'message_id' is required."
    if len(ids) > MAX_BATCH_IDS:
        return f"Error: at most {MAX_BATCH_IDS} message IDs per call (got {len(ids)})."
    return None


def _server_error_text(exc: Exception | str) -> str:
    """Server error text reaches the caller's context: one line, defanged, capped."""
    return _defang(" ".join(str(exc).splitlines()))[:500]


@mcp.tool()
async def memory_ack(
    message_id: str,
    project_dir: str = "",
) -> str:
    """Mark one or more inbox messages as read by this session. Response
    includes per-reader vs archive semantics — read it.

    Acking a batch is ONE call: pass every id you have handled, separated
    by commas ("inbox/a, inbox/b, inbox/c"). One ack call per message cost
    2,748 tool calls in one measured sprint (2026-09-24); a batch marks
    exactly the same messages read, it just stops paying per message.

    Args:
        message_id: The inbox message id (e.g. "inbox/abc-123"), or a
            comma-separated or newline-separated list of IDs to ack together
        project_dir: Your working directory path (required for identity)
    """
    reader_identity, _ = compute_identity(project_dir or None)
    ids = _parse_inbox_message_ids(message_id)
    if error := _batch_error(ids):
        return error
    acked: list[str] = []
    failed: list[str] = []
    result: dict = {}
    for mid, valid in ids.items():
        if not valid:
            failed.append(f"{mid!r}: invalid message id")
            continue
        try:
            result = await _client.inbox_ack(
                message_id=mid,
                reader_identity=reader_identity,
                project_dir=project_dir or None,
            )
            acked.append(result.get("id") or mid)
        except PrimaryUnreachable as exc:
            if not acked:
                raise
            head = f"Acked {', '.join(acked)} as {reader_identity}"
            return _append_guidance(f"{head}\nStopped at {mid}: {exc}", result)
        except StandbyReadError:
            raise
        except Exception as e:
            failed.append(f"{mid}: {_server_error_text(e)}")
    if not acked:
        return "Ack failed: " + "; ".join(failed)
    head = f"Acked {', '.join(acked)} as {reader_identity}"
    if failed:
        head += (f"\n⚠️  {len(failed)} of {len(ids)} NOT acked (still unread):\n  "
                 + "\n  ".join(failed))
    return _append_guidance(head, result)


@mcp.tool()
async def memory_reply(
    message_id: str,
    body: str,
    subject: str = "",
    intent: str = "",
    project_dir: str = "",
) -> str:
    """Reply to an inbox message and ack it in one call. Addressing and
    thread-linking are automatic. Response includes current guidance.

    GROUP-CHAT SEMANTICS: if the parent arrived via a '#channel', the reply
    goes back TO THE CHANNEL (every subscriber sees it — one shared
    conversation), threaded, and defaults to intent='fyi' so a busy thread
    doesn't wake every peer on every reply (the owner's surface reads the
    timeline either way). Pass intent='action' explicitly when your reply
    genuinely needs to wake the others. Direct/DM replies route to the
    sender as always.

    PRIVATE MULTI-PARTY THREADS: if the parent was a fan-out send (its
    'participants' list is non-empty), the reply goes to EVERY participant
    except you — so a hand-picked group hears each other without anyone
    relaying — so you do not need to know who else is in it. Membership is
    read from the PARENT MESSAGE, not frozen at thread creation: if a later
    send widened the thread, replying to the newer message reaches the wider
    set and replying to an older one reaches the original set. Like any group
    send these default to fyi (no wake); a reply that answers an ask goes as
    'action', and you can pass intent='action' when the group must act.

    CROSS-PROJECT: if the parent came from a DIFFERENT project, the reply
    goes to that project's CHANNEL (its bare project name) — the answer
    belongs to the requesting project, whose asking session may be gone by
    the time it arrives. Every session on that project hears it.

    Args:
        message_id: The id of the message being replied to
        body: The reply body
        subject: Optional subject for the reply
        intent: Optional intent override (fyi|action|proceed|escalate).
            Channel replies default to 'fyi'; DM replies default to waking.
        project_dir: Your working directory path (required for identity)
    """
    reader_identity, listen_set = compute_identity(project_dir or None)
    parent_list = await _send_step(_client.inbox_list(
        listen_set=listen_set,
        reader_identity=reader_identity,
        unread_only=False,
        include_resolved=True,
        limit=200,
        project_dir=project_dir or None,
    ))
    if isinstance(parent_list, str):
        return parent_list
    parent = None
    for m in parent_list.get("messages", []):
        if m["id"] == message_id:
            parent = m
            break
    if parent is None:
        return f"Cannot reply: parent message {message_id} not found in this session's listen_set."

    raw_from = parent.get("reply_address") or parent.get("from_")
    if not raw_from:
        # Label-less mail: some surfaces send without the self-asserted
        # `from` label (measured 2026-08-15 — an app DM composer), and the
        # refusal below used to kill the reply loop for that whole class.
        # from_principal is the SERVER-stamped verified sender and doubles as
        # a listenable address (owner surfaces listen on the principal name),
        # so route there instead. The server now also defaults the label at
        # send time; this fallback keeps already-stored label-less rows
        # replyable.
        raw_from = (parent.get("from_principal") or "").strip()
    if not raw_from:
        return f"Cannot reply: parent message {message_id} has no 'from' address."
    body, subject, leak_warning = _strip_leaked_markup(body, subject)
    parent_to = parent.get("to") or ""
    participants = [p for p in (parent.get("participants") or []) if p]
    if parent_to.startswith("#"):
        # Channel mail: reply to the CHANNEL so every subscriber sees the
        # whole conversation (group chat), not just the original sender.
        # Default fyi — a busy thread must not wake every peer per reply.
        reply_to = parent_to
        effective_intent = intent or "fyi"
    elif participants:
        # HUD-1 — private multi-party thread. Fan the reply to the whole
        # hand-picked group, minus ourselves, so every member hears every
        # reply. Without this a group send is N parallel DMs and the convener
        # has to relay by hand: slow, and every relayed line arrives under the
        # relayer's stamp rather than its author's.
        #
        # GROUP-FYI-1 (2026-09-25): no intent is set here, so the server's
        # group default (fyi) applies — unless this answers an ask, where the
        # Step 12 rule below sends action so the ask reads HANDLED.
        me = {reader_identity.strip().lower(), reader_to_address(reader_identity).strip().lower()}
        # REPLY-ADMIN-1: rows stored before the server fix list an admin
        # convener as bare `admin`, which the store refuses; keep its host.
        reply_to = [qualify_admin_target(p, raw_from) for p in participants
                    if p.strip().lower() not in me]
        effective_intent = intent
        if not reply_to:
            # Degenerate: we are the only listed participant. Fall back to the
            # sender so the reply still lands somewhere real.
            reply_to = qualify_admin_target(reader_to_address(raw_from), raw_from)
    elif (parent.get("from_project")
          and (parent["from_project"] or "").strip().lower()
              != _own_project()):
        # O2 (reply-to-channel): a CROSS-project parent is a request from
        # another project, and the answer belongs to that project, not to
        # whichever of its sessions happened to ask — the asking seat, and
        # even its provider's lane, may be gone by the time the answer
        # comes. Route to the requesting project's CHANNEL (its root);
        # every session on that project listens there by construction, on
        # every deployed bridge. `from_project` is server-stamped from the
        # provenance header, so legacy rows without it fall through to
        # LANE-5/sender routing below, unchanged.
        reply_to = (parent["from_project"] or "").strip().lower()
        # ADMIN-ADDR-1: `admin` is a shared role across every box, so routing
        # to it bare fans a one-box answer out to the whole fleet. Keep the
        # host the parent's own From line already carries.
        reply_to = qualify_admin_target(reply_to, raw_from)
        effective_intent = intent  # a cross-project answer deserves the wake
    else:
        # LANE-5: replies target the sender's immortal LANE whenever its
        # bridge stamped one — the reply then survives the sender's death and
        # reaches the lane's next occupant. The stamp IS the sender's routing
        # declaration; no shape-guessing on the parent's `to`.
        #
        # A first cut gated this on the parent NOT being addressed to our
        # occupant seat ("seat-pinned threads"). Audit amendment (grok,
        # 2026-08-15) killed that: occupant-addressed DMs are the COMMON
        # pattern — roster lookups and every send-to-the-live-session use the
        # occupant — so the guard swallowed exactly the mail LANE-5 exists
        # for, and its to-shape check had two fool cases besides
        # (host-stripped cross-host seats; a lane-named identity). The
        # die-with-recipient property never needed it: the PARENT still dies
        # with its addressee regardless of where the reply routes. A sender
        # that someday wants replies pinned to its mortal seat needs an
        # explicit flag, not an inference — pinned as a residual, unbuilt.
        #
        # LEGACY mail (no stamp) routes exactly as before.
        parent_lane = (parent.get("from_lane") or "").strip().lower()
        # ADMIN-ADDR-1: admin has no lanes (SEAT-ADMIN-1), so this path
        # resolves an admin sender to the bare shared role. Keep the host.
        reply_to = qualify_admin_target(
            parent_lane or reader_to_address(raw_from), raw_from
        )
        effective_intent = intent  # DM replies keep waking by default
    thread_id = parent.get("thread_id") or parent["id"]

    # Step 12, LOCK 1's mechanics: an answer only COUNTS as handling when it
    # carries answer-class intent, and most genuine answers pass none. A
    # direct (non-channel) reply to an ask-class parent therefore defaults
    # to intent=action — same wake behavior it already had, but the ask it
    # answers reads HANDLED by structure instead of by discipline. Channel
    # replies keep their quiet fyi default; an explicit intent always wins.
    if (not effective_intent
            and not (parent.get("to") or "").startswith("#")
            and (parent.get("intent") or "").strip().lower() in (
                "action", "proceed", "escalate", "authority-directive")):
        effective_intent = "action"

    send_result = await _send_step(_client.inbox_send(
        to=reply_to,
        body=body,
        subject=subject or f"re: {parent.get('subject', '')}",
        from_=reader_identity,
        thread_id=thread_id,
        in_reply_to=parent["id"],
        intent=effective_intent or None,
        project_dir=project_dir or None,
        # ADDR-1, reply half: memory_send has always forwarded this and
        # memory_reply never did, though it computes the same value a few
        # lines above. Without it the server falls back to splitting the
        # identity string, which cannot recover the project group address or
        # channel subscriptions — so a reply reported a 3-address listen_set
        # marked "approximate" where a send reported the real 5. Agents read
        # that field to decide whether a group address reaches them, so the
        # short answer is not merely less precise, it is misleading about
        # reachability.
        listen_set=listen_set,
        from_lane=sender_lane(project_dir or None),
    ))
    if isinstance(send_result, str):
        return send_result
    await _client.inbox_ack(
        message_id=message_id,
        reader_identity=reader_identity,
        project_dir=project_dir or None,
    )
    recipients = send_result.get("display_recipients") or reply_to
    shown = ", ".join(recipients) if isinstance(recipients, list) else recipients
    if isinstance(reply_to, list):
        shown = f"{shown} (group of {len(reply_to)})"
    head = f"Replied to {message_id} → {shown} (thread {thread_id}); sent {send_result['id']}"
    return _append_guidance(head + leak_warning, send_result)


@mcp.tool()
async def memory_inbox_archive(
    message_id: str,
    project_dir: str = "",
) -> str:
    """Archive an inbox message globally (hidden from all readers). Response
    includes archive-vs-ack semantics.
    """
    reader_identity, _ = compute_identity(project_dir or None)
    try:
        result = await _client.inbox_archive(
            message_id=message_id,
            reader_identity=reader_identity,
            project_dir=project_dir or None,
        )
    except (PrimaryUnreachable, StandbyReadError):
        raise
    except Exception as e:
        return f"Archive failed: {e}"
    head = f"Archived {result['id']}"
    return _append_guidance(head, result)


@mcp.tool()
async def memory_resolve(
    message_id: str,
    project_dir: str = "",
) -> str:
    """Resolve one or more inbox messages so they drain from the default
    view once the loop is closed. Response includes resolve-vs-archive
    semantics — read it.

    Unlike archive (a global hard-hide for noise/mistakes), resolve records
    who closed the thread and when, and the message stays retrievable via
    memory_inbox(unread_only=False) / include_resolved. In enforce mode, you
    must be the authenticated sender, the recipient address holder, or an
    admin. Use this to drain finished threads — shipped work,
    FYIs whose loop is closed, wrong-session noise — so inboxes don't pile
    up as stale-but-open. Keep only threads that still need you to act.

    Use one tool call per batch. Pass all message IDs separated by commas or
    newlines. The result reports which messages resolved and any failures.

    Args:
        message_id: A single inbox message ID (e.g. "inbox/abc-123"), or a
            comma-separated or newline-separated list of IDs
        project_dir: Your working directory path (required for identity)
    """
    ids = _parse_inbox_message_ids(message_id)
    if error := _batch_error(ids):
        return error

    reader_identity, _ = compute_identity(project_dir or None)
    lines: list[str] = []
    resolved = 0
    result: dict = {}
    for mid, valid in ids.items():
        if not valid:
            lines.append(f"- Failed {mid!r} (invalid message id)")
            continue
        try:
            result = await _client.inbox_resolve(
                message_id=mid,
                reader_identity=reader_identity,
                project_dir=project_dir or None,
            )
        except PrimaryUnreachable as exc:
            if not resolved:
                raise
            lines.append(f"- Remaining messages: {exc}")
            break
        except StandbyReadError:
            raise
        except Exception as exc:
            if len(ids) == 1:
                return f"Resolve failed: {_server_error_text(exc)}"
            lines.append(f"- Failed {mid} ({_server_error_text(exc)})")
        else:
            resolved += 1
            lines.append(f"- Resolved {mid}")

    if len(ids) == 1 and resolved:
        head = f"Resolved {result['id']} as {reader_identity}"
        return _append_guidance(head, result)

    if resolved:
        head = f"Resolved {resolved} of {len(ids)} as {reader_identity}"
    else:
        head = f"Resolve failed (0 of {len(ids)} resolved)"

    head = "\n".join([head, *lines])
    if resolved == len(ids):
        return _append_guidance(head, result)
    return head


@mcp.tool()
async def memory_resolve_thread(
    thread_id: str,
    project_dir: str = "",
) -> str:
    """Drain a whole thread at once — a closed room, a finished exchange.

    Use this when a conversation is OVER: the huddle was closed, the work
    shipped, the question was answered. Resolving one message at a time is
    fine for a single loose end, but a room with twenty turns in it needs
    twenty calls, so in practice nobody drains anything and the backlog grows
    until the inbox stops being read at all.

    This matters more than it sounds. A closed room whose mail is still `open`
    keeps reading as a LIVE conversation — every message in it is phrased in
    the present tense ("standing by", "I won't race you") and none of them
    says the room is over. An agent read exactly that and divided work with a
    counterparty that had been dead for 42 hours.

    In enforce mode, the server uses the authenticated principal to select
    the recipient addresses it holds. A fan-out lands one row per recipient.
    Resolved mail stays retrievable via memory_inbox(include_resolved=True).

    Idempotent: an unknown or already-drained thread returns 0, so it is safe
    to call without checking first.

    Args:
        thread_id: The thread to drain (e.g. "huddle/0z9CvL3p" or "inbox/abc-123").
            Shown as `[thread: ...]` in memory_inbox output.
        project_dir: Your working directory path (required for identity)
    """
    reader_identity, listen_set = compute_identity(project_dir or None)
    try:
        result = await _client.inbox_resolve_thread(
            thread_id=thread_id,
            listen_set=listen_set,
            reader_identity=reader_identity,
            project_dir=project_dir or None,
        )
    except (PrimaryUnreachable, StandbyReadError):
        raise
    except Exception as e:
        return f"Resolve-thread failed: {e}"
    n = result.get("resolved", 0)
    head = (
        f"Resolved {n} message(s) in {result.get('thread_id', thread_id)} as {reader_identity}"
        if n
        else f"Nothing to resolve in {result.get('thread_id', thread_id)} "
             f"(unknown thread, or already drained)"
    )
    return _append_guidance(head, result)


async def _background_beat() -> None:
    """BEAT-1: presence beats on a TIMER, not on tool calls.

    Until this, every heartbeat rode a tool handler, so "last spoke" measured
    ACTIVITY — an idle-but-alive session emitted nothing, aged past the
    picker's freshness window in 10 minutes, and vanished from every surface
    that renders existence from the register. The population that hid was the
    one most worth reaching: an idle session is the cheap one to convene.
    Measured as owner-facing UX 2026-08-12: live sessions dropping out of the
    huddle picker while their owner watched.

    The loop simply invokes the existing throttled heartbeat: the shared
    ``_HEARTBEAT_EVERY_SECONDS`` throttle coordinates timer and tool-call
    beats (whichever fired last suppresses the other), so cadence never
    doubles. ``project_dir=None`` → the session's own anchor, so a beat can
    never register this session on another project's roster (ROST-2).

    Known limit, carried from the BACKLOG note verbatim: this tracks the
    BRIDGE PROCESS, not the agent. A wedged session with a healthy bridge
    beats happily. It moves the unknown; it does not delete it — AB owns the
    liveness verdict, this only serves the fact under it.
    """
    # First beat immediately: a freshly-spawned session should be visible
    # before its first tool call, not two minutes after.
    while True:
        try:
            await _heartbeat(None, activity=False)
        except Exception:
            pass  # presence is best-effort; the loop must outlive any blip
        await asyncio.sleep(_HEARTBEAT_EVERY_SECONDS)


async def _amain() -> None:
    compute_identity(identity_anchor_dir())
    # Resolve a binding assignment before the first tool can use the address.
    if session_identity.ASSIGNMENT:
        await _heartbeat(None, activity=False)
    beat = asyncio.create_task(_background_beat())
    try:
        await mcp.run_stdio_async()
    finally:
        beat.cancel()


def main():
    # Record the harness for the watcher, HERE and not on a heartbeat: our
    # parent is the session by construction only while we are the process the
    # harness spawned, and this is the one moment that is unambiguous. The
    # watcher cannot work this out for itself — its own parent is a shell
    # wrapper in a different process group from the session.
    from engram_mcp import maybe_print_build_stamp

    maybe_print_build_stamp()
    record_session_process()
    asyncio.run(_amain())


if __name__ == "__main__":
    main()
