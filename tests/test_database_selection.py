import runpy
from pathlib import Path
from unittest.mock import AsyncMock

import asyncpg
import pytest

import conftest
from conftest import resolve_test_db_target
from server import db
from server.config import Settings, settings


def load_test_db_name(monkeypatch, name=None, configured="engram"):
    monkeypatch.setattr(settings, "db_name", configured)
    if name is None:
        monkeypatch.delenv("ENGRAM_TEST_DB_NAME", raising=False)
    else:
        monkeypatch.setenv("ENGRAM_TEST_DB_NAME", name)
    return runpy.run_path(str(Path(__file__).with_name("conftest.py")))["TEST_DB_NAME"]


def test_database_name_default_and_override(monkeypatch):
    assert load_test_db_name(monkeypatch) == "engram_test"
    name = "engram_test_" + "9" * 51
    assert load_test_db_name(monkeypatch, name) == name


@pytest.mark.parametrize("name", [
    "", "other_test", "engram", "engram_test-b", 'engram_test"', "engram_test_A",
    "engram_test_" + "a" * 52,
])
def test_invalid_test_db_name(monkeypatch, name):
    with pytest.raises(pytest.UsageError, match="ENGRAM_TEST_DB_NAME.*engram_test.*63"):
        load_test_db_name(monkeypatch, name)


def test_configured_database_is_refused(monkeypatch):
    name = "engram_test_live"
    with pytest.raises(pytest.UsageError, match="configured database"):
        load_test_db_name(monkeypatch, name, configured=name)


@pytest.mark.parametrize(("app_port", "override", "allowed"), [
    (5433, None, False),
    (5433, "5434", False),
    (5433, "5433", True),
    (5434, None, True),
])
def test_database_port(monkeypatch, app_port, override, allowed):
    monkeypatch.setattr(conftest, "_CONFIGURED_DB_PORT", app_port)
    # Simulate services having redirected the mutable port away from the original.
    monkeypatch.setattr(settings, "db_port", 5434)
    monkeypatch.setattr(settings, "test_db_port", 5433)
    for field in ("host", "user", "password"):
        monkeypatch.setattr(settings, f"test_db_{field}", None)
    if override is None:
        monkeypatch.delenv("ENGRAM_TEST_DB_ALLOW_PORT", raising=False)
    else:
        monkeypatch.setenv("ENGRAM_TEST_DB_ALLOW_PORT", override)

    if allowed:
        target = resolve_test_db_target()
        assert target["port"] == 5433
        for field in ("host", "user", "password"):
            assert target[field] == getattr(settings, f"db_{field}")
    else:
        with pytest.raises(pytest.exit.Exception, match="5433.*5433.*ENGRAM_TEST_DB_ALLOW_PORT"):
            resolve_test_db_target()


async def test_resolves_database_target_after_services_start(services, db_test_target):
    assert settings.db_port == db_test_target["port"]
    assert resolve_test_db_target() == db_test_target


async def test_primary_pool_max_size(monkeypatch):
    monkeypatch.delenv("ENGRAM_DB_POOL_MAX_SIZE", raising=False)
    assert Settings(_env_file=None).db_pool_max_size == 10

    monkeypatch.setenv("ENGRAM_DB_POOL_MAX_SIZE", "1")
    monkeypatch.setattr(db, "settings", Settings(_env_file=None))
    monkeypatch.setattr(db, "bootstrap_extensions", AsyncMock())
    create_pool = AsyncMock(side_effect=ConnectionError("mock pool"))
    monkeypatch.setattr(asyncpg, "create_pool", create_pool)
    with pytest.raises(ConnectionError, match="mock pool"):
        await db.init_pool()
    assert create_pool.await_args.kwargs["max_size"] == 1
    assert create_pool.await_args.kwargs["min_size"] <= 1


@pytest.mark.parametrize(("test_port", "override", "expected_error"), [
    (5433, None, "matches the configured database port"),
    (5434, None, None),
    (5433, "5433", None),
    (5433, "5434", "matches the configured database port"),
    (None, None, "missing port"),
])
def test_pg_port_guard(monkeypatch, test_port, override, expected_error):
    from acceptance._pg_guard import pg_port_error

    target = Settings(_env_file=None, db_host="localhost", test_db_host="127.0.0.1",
                      db_port=5433, test_db_port=test_port)
    if override is None:
        monkeypatch.delenv("ENGRAM_TEST_DB_ALLOW_PORT", raising=False)
    else:
        monkeypatch.setenv("ENGRAM_TEST_DB_ALLOW_PORT", override)

    error = pg_port_error(
        target.test_db_port, configured_port=target.db_port, missing_port="missing port"
    )
    if expected_error is None:
        assert error is None
    else:
        assert expected_error in error
