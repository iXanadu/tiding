import logging
import subprocess
from datetime import datetime, timezone
from pathlib import Path

from fastapi import APIRouter

from server.config import settings
from server.db import all_index_status, get_pool
from server.embeddings import check_health as check_embeddings
from server.services.seat_act_check import health_snapshot as seat_act_check_health

logger = logging.getLogger(__name__)
router = APIRouter(tags=["health"])

SERVER_VERSION = "0.2.0"


def _head_commit(root: Path) -> str:
    """Resolve HEAD from the git files directly. A git subprocess at host boot
    can fail where file reads do not (VER-BOOT-1)."""
    gitdir = root / ".git"
    if gitdir.is_file():  # a worktree: ".git" names the real git dir
        gitdir = (root / gitdir.read_text().split(":", 1)[1].strip()).resolve()
    common = gitdir
    if (gitdir / "commondir").is_file():
        common = (gitdir / (gitdir / "commondir").read_text().strip()).resolve()
    head = (gitdir / "HEAD").read_text().strip()
    if not head.startswith("ref: "):
        return head
    ref = head[5:]
    for base in (gitdir, common):
        if (base / ref).is_file():
            return (base / ref).read_text().strip()
    packed = common / "packed-refs"
    for line in packed.read_text().splitlines() if packed.is_file() else []:
        if line.endswith(" " + ref):
            return line.split(" ", 1)[0]
    raise LookupError(f"ref {ref} not found")


def _server_sha() -> str:
    """The git hash of the tree THIS server process imported, computed once
    at process start. That is exactly right for the question "is my fix
    live?": the server must restart to run new code, and a restart recomputes
    this. (VER-1, 2026-08-22: until now /health served no version at all, and
    the bridge's memory_status printed its OWN import-time hash labelled
    "Server version" — two readers on two days concluded a deploy had not
    landed when it had.) Never recomputed later: a pulled but not restarted
    tree must not report code the process is not running."""
    root = Path(__file__).resolve().parents[2]
    if not (root / ".git").exists():
        # VER-ARCHIVE-1: an install from a source archive has no git. Whoever
        # builds the archive writes its commit to BUILD_SHA at the root.
        stamp = root / "BUILD_SHA"
        if stamp.is_file() and (value := stamp.read_text().strip()):
            return f"{value[:7]}-archive"
        logger.warning("VER-ARCHIVE-1: %s has no .git and no BUILD_SHA file", root)
        return "unknown"
    try:
        sha = _head_commit(root)[:7]
    except Exception as exc:
        logger.warning("VER-BOOT-1: cannot read the git HEAD of %s: %r", root, exc)
        return "unknown"
    try:
        dirty = subprocess.check_output(
            ["git", "status", "--porcelain", "--untracked-files=no"], cwd=root,
            stderr=subprocess.DEVNULL, text=True, timeout=5).strip()
    except Exception as exc:
        logger.warning("VER-BOOT-1: git status failed in %s: %r", root, exc)
        return f"{sha}-unverified"
    return f"{sha}-dirty" if dirty else sha


SERVER_SHA = _server_sha()
SERVER_STARTED_AT = datetime.now(timezone.utc).isoformat(timespec="seconds")


@router.get("/health")
async def health():
    checks = {"postgres": False, "embeddings": False}

    role_indexes = None
    mem_indexes = None
    role_reason = None
    mem_reason = None
    try:
        pool = await get_pool()
        async with pool.acquire() as conn:
            await conn.fetchval("SELECT 1")
        checks["postgres"] = True
    except Exception:
        if settings.standby_mode:
            raise

    if checks["postgres"]:
        try:
            role_indexes, mem_indexes = await all_index_status()
        except Exception:
            logger.exception("index verification failed")
            role_reason = mem_reason = "verify_unavailable"

    checks["role_mail_indexes"] = (
        role_indexes is not None
        and all(status == "valid" for status in role_indexes.values())
    )
    checks["memories_indexes"] = (
        mem_indexes is not None
        and all(status == "valid" for status in mem_indexes.values())
    )
    checks["embeddings"] = await check_embeddings()
    # Informational only — never part of status or usable.
    checks["seat_act_check"] = seat_act_check_health()

    # Missing memories indexes (including HNSW) degrade primary status because
    # plans fall back to sequential scans, but they do not make the service
    # unusable: results stay correct. health_usable still requires only
    # postgres+embeddings. Standby reports both index checks and omits them
    # from readiness; only the primary serves those query plans.
    ok = checks["postgres"] and checks["embeddings"] and (
        settings.standby_mode
        or (checks["role_mail_indexes"] and checks["memories_indexes"])
    )
    return {
        "status": "ok" if ok else "degraded",
        "checks": checks,
        # VER-1: the running server's own identity, additive (WIRE-1).
        "version": SERVER_VERSION,
        "sha": SERVER_SHA,
        "started_at": SERVER_STARTED_AT,
        "inbox_authz_mode": settings.inbox_authz_mode,
        **({"role_mail_indexes": role_indexes} if role_indexes is not None else {}),
        **({"memories_indexes": mem_indexes} if mem_indexes is not None else {}),
        **({"role_mail_indexes_reason": role_reason} if role_reason else {}),
        **({"memories_indexes_reason": mem_reason} if mem_reason else {}),
    }
