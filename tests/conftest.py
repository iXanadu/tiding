import asyncio
import os
import pathlib
import re

# The embedding model is pinned to a revision and loaded from the local HF
# cache; the test suite must never reach the network for it. Without this, a
# stale ~/.cache/huggingface/token turns every test that touches embeddings
# into a HuggingFace 401 (measured 2026-08-25: 21 errors, zero code defects).
# Prod already runs HF_HUB_OFFLINE=1 (launchd + systemd); the suite matches it.
os.environ.setdefault("HF_HUB_OFFLINE", "1")

import asyncpg
import pytest
import pytest_asyncio
from httpx import ASGITransport, AsyncClient

import server
from server.config import settings
from server.db import init_pool, close_pool
from server.embeddings import init_client, close_client

TEST_DB_NAME = os.environ.get("ENGRAM_TEST_DB_NAME", "engram_test")
if len(TEST_DB_NAME) > 63 or not re.fullmatch(r"engram_test[a-z0-9_]*", TEST_DB_NAME):
    raise pytest.UsageError(
        "ENGRAM_TEST_DB_NAME must start with engram_test and contain only "
        "lowercase ASCII letters, digits and underscores (63 characters maximum)."
    )
if TEST_DB_NAME == settings.db_name:
    raise pytest.UsageError("ENGRAM_TEST_DB_NAME must differ from the configured database name.")

_REPO_ROOT = pathlib.Path(__file__).resolve().parent.parent


def _assert_testing_this_checkout() -> None:
    """TEST-1: fail loudly if `server` resolves outside this repo.

    Dev (`~/projects/engram`) and prod (`/opt/srv/engram`) are both
    `pip install -e` into the same pyenv virtualenv, so `server.*` resolves to
    whichever was installed LAST. On 2026-07-27 that was prod: pytest reported
    255 passed while importing `/opt/srv/engram`, and edits to the working
    tree had no effect on any run.

    That is worse than a stale import, because it defeats falsification. A fix
    was run with its change stashed (failed) and restored (failed) — the same
    result twice, which only read as suspicious because the failure was
    inspected. Had the existing code happened to satisfy the new test, the
    sequence would have read as a clean PASS for a change that was never
    loaded. Green tests for code you did not write, with nothing in the output
    naming which tree it used.

    A comment in CLAUDE.md cannot fix a silent failure — the remedy
    (`pip install -e .` from the dev dir) has to be applied BEFORE you know
    you need it. So assert it on every run instead.
    """
    resolved = pathlib.Path(server.__file__).resolve()
    try:
        resolved.relative_to(_REPO_ROOT)
    except ValueError:
        raise RuntimeError(
            "\n"
            "══════════════════════════════════════════════════════════════\n"
            " TEST-1: pytest is testing a DIFFERENT CHECKOUT than this one.\n"
            "══════════════════════════════════════════════════════════════\n"
            f"  tests live in : {_REPO_ROOT}\n"
            f"  `server` came from: {resolved.parent}\n"
            "\n"
            "  Dev and prod are both editable-installed into this virtualenv\n"
            "  and the other one won. Every result from this run would\n"
            "  describe code you are not editing — including any test you\n"
            "  just 'verified failing against the old code'.\n"
            "\n"
            "  Fix:  pip install -e .   (from this repo root)\n"
            "══════════════════════════════════════════════════════════════"
        )


_assert_testing_this_checkout()


async def _ensure_test_db_exists() -> None:
    """Create the test database if missing. Tests are destructive (DELETE
    fixtures, raw INSERTs) and MUST NOT run against the production DB.

    Connects to the 'postgres' maintenance DB to issue CREATE DATABASE,
    then installs the pgvector extension on the new DB (asyncpg's
    register_vector codec fails to introspect the type otherwise).
    """
    admin_dsn = (
        f"postgresql://{settings.db_user}"
        + (f":{settings.db_password}" if settings.db_password else "")
        + f"@{settings.db_host}:{settings.db_port}/postgres"
    )
    conn = await asyncpg.connect(admin_dsn)
    try:
        exists = await conn.fetchval(
            "SELECT 1 FROM pg_database WHERE datname = $1", TEST_DB_NAME
        )
        if not exists:
            await conn.execute(f'CREATE DATABASE "{TEST_DB_NAME}"')
    finally:
        await conn.close()

    # Install pgvector on the test DB before the pool starts handing out
    # connections (init_connection registers the vector codec on every
    # connection, which requires the extension to already exist).
    test_dsn = (
        f"postgresql://{settings.db_user}"
        + (f":{settings.db_password}" if settings.db_password else "")
        + f"@{settings.db_host}:{settings.db_port}/{TEST_DB_NAME}"
    )
    conn = await asyncpg.connect(test_dsn)
    try:
        await conn.execute("CREATE EXTENSION IF NOT EXISTS vector")
        await conn.execute("CREATE EXTENSION IF NOT EXISTS pg_trgm")
    finally:
        await conn.close()


@pytest_asyncio.fixture(scope="session")
async def services():
    """Initialize DB pool and embedding client once for the entire test session.

    The fixture creates the selected test DB on first use. Schema and
    migrations run on connect via init_pool.

    Tests are destructive (``_cleanup_inbox`` etc.) and would obliterate
    real data if pointed at prod — see lesson/tests-shared-db-destructive.
    The assertion below is a hard safety rail.
    """
    # TEST-PG-2: without an explicit test port the suite would fall back to the
    # configured (possibly production) port and issue CREATE DATABASE there.
    if settings.test_db_port is None:
        pytest.exit(
            "TEST-PG-2: set ENGRAM_TEST_DB_PORT (and ENGRAM_TEST_DB_HOST/USER/"
            "PASSWORD as needed) to a disposable Postgres instance. The suite "
            "never falls back to the configured database port.",
            returncode=2,
        )
    if (
        settings.test_db_port == settings.db_port
        and os.environ.get("ENGRAM_TEST_DB_ALLOW_PORT") != str(settings.test_db_port)
    ):
        pytest.exit(
            f"ENGRAM_TEST_DB_PORT={settings.test_db_port} matches the configured "
            f"database port {settings.db_port}. Only if this instance is disposable, "
            f"set ENGRAM_TEST_DB_ALLOW_PORT={settings.test_db_port}.",
            returncode=2,
        )
    # TEST-PG-1: run against the non-archived test instance.
    for field in ("host", "port", "user", "password"):
        val = getattr(settings, f"test_db_{field}")
        if val is not None:
            setattr(settings, f"db_{field}", val)
    await _ensure_test_db_exists()
    settings.db_name = TEST_DB_NAME
    settings.db_pool_max_size = 2
    assert settings.db_name == TEST_DB_NAME, (
        f"Refusing to run destructive tests against {settings.db_name!r}. "
        f"Tests must target {TEST_DB_NAME!r}."
    )
    # Pin the baseline auth posture regardless of the developer's .env
    # (a dev ENGRAM_HOST=0.0.0.0 must not flip the anonymous-admin gate for
    # every plain-client test). Gate tests patch host/tokens explicitly.
    settings.host = "127.0.0.1"
    settings.api_token = ""
    settings.require_auth = False
    primary = await init_pool()
    await init_client()

    # Both await and async with go through _acquire. Passing asyncpg a
    # timeout directly would also change its default release timeout.
    acquire = asyncpg.Pool._acquire
    wait_seconds = 1.0

    async def bounded_acquire(pool, timeout):
        if pool is not primary:
            return await acquire(pool, timeout)
        deadline = asyncio.timeout(wait_seconds)
        try:
            async with deadline:
                return await acquire(pool, timeout)
        except TimeoutError:
            if not deadline.expired():
                raise
            pytest.fail(
                f"Test pool (size {pool.get_max_size()}) exhausted after {wait_seconds:g}s. "
                "Check for held connections and settings.db_pool_max_size in services."
            )

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(asyncpg.Pool, "_acquire", bounded_acquire)
        yield
    await close_client()
    await close_pool()


@pytest_asyncio.fixture
async def client(services):
    """Async HTTP client wired to the FastAPI app (with services initialized)."""
    from server.main import app
    # base_url host must be in settings.trusted_hosts (TrustedHostMiddleware) —
    # 'localhost' is allowed by default, like a real loopback client.
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://localhost") as c:
        yield c


@pytest_asyncio.fixture
async def db_pool(services):
    """Raw database pool for direct SQL in tests."""
    from server.db import get_pool
    return await get_pool()
