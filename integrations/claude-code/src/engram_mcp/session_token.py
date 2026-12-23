"""Private credential handoff between a bridge and its watcher."""

import fcntl
import hashlib
import os
import re
import secrets
import stat
import time
from contextlib import contextmanager
from pathlib import Path

from engram_mcp.identity import (
    _read_proc_at, discover_seat_file, process_is_gone,
    resolve_session_key, seats_dir,
)

SESSION_TOKEN_PREFIX = "engram_session."
_TOKEN = re.compile(r"engram_session\.[A-Za-z0-9_-]{42}[AEIMQUYcgkosw048]")
_STALE_SECONDS = 7 * 86400


def valid_session_token(token: str) -> bool:
    return bool(_TOKEN.fullmatch(token))


def _stem(session_key: str) -> str:
    if re.fullmatch(r"[a-zA-Z0-9._-]{1,128}", session_key):
        return session_key
    return "~" + hashlib.sha256(session_key.encode()).hexdigest()


@contextmanager
def _directory(*, create=False, locked=False):
    directory = Path(seats_dir())
    if create:
        directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    fd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        info = os.fstat(fd)
        if info.st_uid != os.getuid() or stat.S_IMODE(info.st_mode) != 0o700:
            raise PermissionError("Seat directory must be private and owned by this user")
        if locked:
            fcntl.flock(fd, fcntl.LOCK_EX)
        yield fd
    finally:
        os.close(fd)


def _read(fd, name):
    token_fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=fd)
    with os.fdopen(token_fd, "rb") as handle:
        info = os.fstat(handle.fileno())
        if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid()
                or stat.S_IMODE(info.st_mode) != 0o600 or info.st_nlink != 1):
            raise PermissionError("Unsafe session token sidecar")
        token = handle.read(128).decode("ascii")
    if not valid_session_token(token):
        raise ValueError("Invalid session token sidecar")
    return token


def _unlink(fd, name):
    try:
        os.unlink(name, dir_fd=fd)
    except FileNotFoundError:
        pass


def write_session_token(session_key: str, token: str) -> None:
    if not valid_session_token(token):
        raise ValueError("Invalid session token")
    stem = _stem(session_key)
    with _directory(create=True, locked=True) as fd:
        try:
            marker = os.open(stem + ".bound", os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW,
                             0o600, dir_fd=fd)
        except FileExistsError:
            pass
        else:
            os.close(marker)

        name = stem + ".token"
        try:
            info = os.stat(name, dir_fd=fd, follow_symlinks=False)
        except FileNotFoundError:
            pass
        else:
            if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid():
                raise PermissionError("Unsafe session token sidecar")

        tmp = stem + ".token-tmp-" + secrets.token_hex(8)
        tmp_fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600, dir_fd=fd)
        try:
            with os.fdopen(tmp_fd, "wb") as handle:
                handle.write(token.encode("ascii"))
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(tmp, name, src_dir_fd=fd, dst_dir_fd=fd)
        finally:
            _unlink(fd, tmp)


def remove_session_token(session_key: str, token: str) -> None:
    try:
        with _directory(locked=True) as fd:
            name = _stem(session_key) + ".token"
            if _read(fd, name) == token:
                _unlink(fd, name)
    except (OSError, ValueError):
        pass


def sweep_session_tokens(*, keep: str) -> None:
    keep = _stem(keep)
    cutoff = time.time() - _STALE_SECONDS
    with _directory(locked=True) as fd:
        for name in os.listdir(fd):
            if ".token-tmp-" in name:
                if os.stat(name, dir_fd=fd, follow_symlinks=False).st_mtime < cutoff:
                    _unlink(fd, name)
                continue
            stem, ext = os.path.splitext(name)
            if ext not in {".bound", ".token"}:
                continue
            if stem == keep:
                continue
            process = _read_proc_at(str(Path(seats_dir()) / (stem + ".proc")))
            if process:
                stale = process_is_gone(*process)
            else:
                try:
                    stale = os.stat(name, dir_fd=fd, follow_symlinks=False).st_mtime < cutoff
                except FileNotFoundError:
                    continue
            if stale:
                _unlink(fd, stem + ".token")
                _unlink(fd, name)


def watcher_token_source(configured: str):
    explicit = os.environ.get("ENGRAM_WATCH_SESSION_KEY")
    required = bool(os.environ.get("ENGRAM_WATCH_SESSION_BOUND"))
    selected = None

    def token():
        nonlocal selected
        if configured.startswith(SESSION_TOKEN_PREFIX):
            return configured
        if selected is not None:
            with _directory() as fd:
                return _read(fd, selected + ".token")
        key = explicit or resolve_session_key()
        stems = [_stem(key)] if key else []
        if not explicit:
            discovered = discover_seat_file()
            if discovered:
                stem = Path(discovered).stem
                if stem not in stems:
                    stems.append(stem)

        directory = Path(seats_dir())
        for stem in stems:
            # The marker survives release so a still-running watcher fails closed.
            if (required or os.path.lexists(directory / (stem + ".bound"))
                    or os.path.lexists(directory / (stem + ".token"))):
                selected = stem
                with _directory() as fd:
                    return _read(fd, stem + ".token")
        if required:
            raise FileNotFoundError("Missing session token sidecar")
        return configured

    return token
