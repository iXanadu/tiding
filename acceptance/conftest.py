"""ACCEPT-1 harness fixtures: a real server on a scratch port + scratch DB.

Deliberately NOT part of the unit suite (`pytest tests/`): this spawns
processes and takes tens of seconds. Run via `scripts/accept.sh` or
`pytest acceptance/`.

R-c: every fixture that creates world state asserts residue == NONE on the
way out — a harness that litters the register becomes the next session's
ghost.
"""

from __future__ import annotations

import os
import pathlib
import re
import socket
import subprocess
import sys
import time

import asyncpg
import httpx
import pytest

from .driver import ACCEPT_TOKEN

REPO_ROOT = pathlib.Path(__file__).resolve().parent.parent

_AUTH = {"Authorization": f"Bearer {ACCEPT_TOKEN}"}


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def settings_target() -> dict:
    from server.config import settings

    # Match the server suite's TEST-PG-2 port guard, including host aliases.
    if settings.test_db_port is None:
        raise pytest.UsageError(
            "Set ENGRAM_TEST_DB_PORT (and ENGRAM_TEST_DB_HOST, ENGRAM_TEST_DB_USER, "
            "ENGRAM_TEST_DB_PASSWORD as needed) to a disposable Postgres instance."
        )
    if (
        settings.test_db_port == settings.db_port
        and os.environ.get("ENGRAM_TEST_DB_ALLOW_PORT") != str(settings.test_db_port)
    ):
        raise pytest.UsageError(
            f"ENGRAM_TEST_DB_PORT={settings.test_db_port} matches the configured "
            f"database port {settings.db_port}. Only if this instance is disposable, "
            f"set ENGRAM_TEST_DB_ALLOW_PORT={settings.test_db_port}."
        )

    name = os.environ.get("ENGRAM_TEST_DB_NAME", "engram_accept")
    if not re.fullmatch(r"[a-zA-Z0-9_]{1,63}", name) or name == settings.db_name:
        raise pytest.UsageError(
            "ENGRAM_TEST_DB_NAME must differ from the configured database name "
            "and contain 1–63 ASCII letters, digits or underscores."
        )
    return {
        "host": settings.test_db_host or "localhost",
        "port": settings.test_db_port,
        "user": settings.test_db_user or "engram",
        "password": settings.test_db_password or "",
        "database": name,
    }


async def _ensure_db(target: dict):
    name = target["database"]
    conn = await asyncpg.connect(**{**target, "database": "postgres"})
    try:
        exists = await conn.fetchval("SELECT 1 FROM pg_database WHERE datname = $1", name)
        if not exists:
            await conn.execute(f'CREATE DATABASE "{name}"')
    finally:
        await conn.close()
    conn = await asyncpg.connect(**target)
    try:
        await conn.execute("CREATE EXTENSION IF NOT EXISTS vector")
        await conn.execute("CREATE EXTENSION IF NOT EXISTS pg_trgm")
    finally:
        await conn.close()


@pytest.fixture(scope="session")
def accept_server():
    """A real uvicorn server, this checkout, scratch DB, scratch port."""
    import asyncio

    target = settings_target()
    asyncio.run(_ensure_db(target))
    port = _free_port()
    env = {
        **os.environ,
        "ENGRAM_DB_NAME": target["database"],
        "ENGRAM_DB_HOST": target["host"],
        "ENGRAM_DB_PORT": str(target["port"]),
        "ENGRAM_DB_USER": target["user"],
        "ENGRAM_DB_PASSWORD": target["password"],
        # Match launchd even when the parent allows online model lookups.
        "HF_HUB_OFFLINE": "1",
        "TRANSFORMERS_OFFLINE": "1",
        # PROD-SHAPED, not merely convenient: require_auth=true makes the
        # server bootstrap a '_bootstrap' admin principal from
        # ENGRAM_API_TOKEN. Legacy-token mode looked simpler but 401s on
        # every namespace-resolving read (resolve_read_namespaces correctly
        # refuses an anonymous caller) — the shape prod actually runs is
        # also the shape that works.
        "ENGRAM_REQUIRE_AUTH": "true",
        "ENGRAM_API_TOKEN": ACCEPT_TOKEN,
        "ENGRAM_PORT": str(port),
        # Loopback in CONFIG, not just on the uvicorn arg: the bind-security
        # guard reads settings.host, and an open store on 0.0.0.0 is exactly
        # what it exists to refuse.
        "ENGRAM_HOST": "127.0.0.1",
    }
    proc = subprocess.Popen(
        [sys.executable, "-m", "uvicorn", "server.main:app",
         "--host", "127.0.0.1", "--port", str(port)],
        cwd=str(REPO_ROOT), env=env,
        stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
    )
    url = f"http://127.0.0.1:{port}"
    deadline = time.monotonic() + 90  # first boot loads the embedding model
    last_err = None
    while time.monotonic() < deadline:
        if proc.poll() is not None:
            raise RuntimeError(
                f"accept server died on boot:\n{proc.stdout.read()}"
            )
        try:
            r = httpx.get(f"{url}/health", timeout=2)
            if r.status_code == 200 and r.json().get("status") == "ok":
                break
        except Exception as e:  # noqa: BLE001 — boot poll
            last_err = e
        time.sleep(0.5)
    else:
        proc.kill()
        raise RuntimeError(f"accept server never became healthy: {last_err}")

    yield {"url": url, "target": target, "proc": proc}

    proc.kill()
    proc.wait(timeout=15)


@pytest.fixture()
def registry(accept_server):
    """Direct world-observation helpers against the scratch server."""

    class Registry:
        url = accept_server["url"]

        def seats(self, project: str) -> list[dict]:
            r = httpx.post(f"{self.url}/session/seats",
                           json={"project": project}, headers=_AUTH, timeout=15)
            r.raise_for_status()
            return r.json()["seats"]

        def release(self, session_key: str, project: str) -> str | None:
            r = httpx.post(f"{self.url}/session/release",
                           json={"session_key": session_key,
                                 "project": project}, headers=_AUTH, timeout=15)
            r.raise_for_status()
            return r.json().get("released")

        def send(self, to: str, subject: str, body: str) -> str:
            r = httpx.post(f"{self.url}/memory/send",
                           json={"to": to, "subject": subject, "body": body},
                           headers=_AUTH, timeout=15)
            r.raise_for_status()
            return r.json()["id"]

        def residue(self, marker: str) -> list[tuple]:
            """Anything left in the store that mentions the run marker."""
            import asyncio

            async def _q():
                conn = await asyncpg.connect(**accept_server["target"])
                try:
                    return await conn.fetch(
                        """
                        SELECT scope, user_id, project, key FROM memories
                        WHERE project LIKE $1 OR user_id LIKE $1
                        """,
                        f"%{marker}%",
                    )
                finally:
                    await conn.close()

            return [tuple(r) for r in asyncio.run(_q())]

        def purge_all_watches(self) -> None:
            """Scratch-DB reset for watch rows: previous runs' claims (fresh
            beats, wrong-seat strings — both found by the step-6 gate) must
            not leak into this run's verdicts."""
            import asyncio

            async def _q():
                conn = await asyncpg.connect(**accept_server["target"])
                try:
                    await conn.execute(
                        "DELETE FROM memories WHERE key LIKE 'watch/%'")
                finally:
                    await conn.close()

            asyncio.run(_q())

        def purge_watch(self, seat: str) -> None:
            """watch/<seat> rows sit outside the marker sweep (user_id=global,
            empty project) — delete by exact key so the scratch DB stays
            zero-residue in spirit, not just by the sweep's measure."""
            import asyncio

            async def _q():
                conn = await asyncpg.connect(**accept_server["target"])
                try:
                    await conn.execute(
                        "DELETE FROM memories WHERE key = $1", f"watch/{seat}")
                finally:
                    await conn.close()

            asyncio.run(_q())

        def purge(self, marker: str) -> int:
            import asyncio

            async def _q():
                conn = await asyncpg.connect(**accept_server["target"])
                try:
                    return await conn.execute(
                        """
                        DELETE FROM memories
                        WHERE project LIKE $1 OR user_id LIKE $1
                        """,
                        f"%{marker}%",
                    )
                finally:
                    await conn.close()

            out = asyncio.run(_q())
            return int(out.split()[-1])

    return Registry()


# ─────────────────────────────────────────────────────────────────────────────
# UNRUNNABLE MUST NOT EXIT 0.
#
# Adopted from projalpha-app-grok-2's audit of Projalpha's arrival matrix
# (huddle DfNRCl6x, 2026-08-20), applied here because the criticism lands on
# THIS suite identically and nobody had said so: "printing OWED WORK and
# returning 0 is the reader census in a new costume. A missing capability is
# not a FAIL row; it is also not a green badge."
#
# An UNRUNNABLE arrival row means a claim we cannot observe — the exact state
# that let 10c ship. If the runner exits 0 on it, the gap reads as coverage,
# which is this suite's own disease turned on itself. Distinct exit code 2:
# not a regression (that is 1), not clean (that is 0), OWED.
# ─────────────────────────────────────────────────────────────────────────────

_UNRUNNABLE_MARK = "UNRUNNABLE"


def pytest_terminal_summary(terminalreporter, exitstatus, config):
    owed = [
        r for r in terminalreporter.stats.get("skipped", [])
        if _UNRUNNABLE_MARK in str(getattr(r, "longrepr", "") or "")
    ]
    if not owed:
        return
    terminalreporter.write_sep("=", "OWED WORK — unrunnable arrival claims", red=True)
    for r in owed:
        terminalreporter.write_line(f"  · {r.nodeid}")
    terminalreporter.write_line(
        "\nThese rows name a claim this harness CANNOT observe. That is not a "
        "pass and not a failure — it is coverage we do not have. Exiting 2 so "
        "it cannot be mistaken for green."
    )
    if exitstatus == 0:
        session = config.pluginmanager.get_plugin("session")
        if session is not None:
            session.exitstatus = 2
