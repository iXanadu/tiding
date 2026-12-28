"""Check the acceptance launcher without starting a server or a database."""

from unittest.mock import patch

import httpx
import pytest

from acceptance import conftest


def test_scratch_server_forces_offline_model_loading(monkeypatch, target):
    target.db_port = 6000
    monkeypatch.setenv("HF_HUB_OFFLINE", "0")
    monkeypatch.setenv("TRANSFORMERS_OFFLINE", "0")
    with (
        patch.object(conftest, "_ensure_db"),
        patch.object(conftest.subprocess, "Popen", side_effect=OSError("stop at spawn")) as spawn,
        pytest.raises(OSError, match="stop at spawn"),
    ):
        next(conftest.accept_server.__wrapped__())

    env = spawn.call_args.kwargs["env"]
    assert env["HF_HUB_OFFLINE"] == env["TRANSFORMERS_OFFLINE"] == "1"


def test_scratch_server_waits_for_core_health(target):
    target.db_port = 6000
    responses = [
        httpx.Response(200, json={"status": "ok", "checks": {"postgres": False, "embeddings": True}}),
        httpx.Response(200, json={"status": "degraded", "checks": {"postgres": True, "embeddings": True}}),
    ]
    with (
        patch.object(conftest, "_ensure_db"),
        patch.object(conftest, "_free_port", return_value=9999),
        patch.object(conftest.subprocess, "Popen") as spawn,
        patch.object(conftest.httpx, "get", side_effect=responses) as health,
        patch.object(conftest.time, "sleep"),
    ):
        spawn.return_value.poll.return_value = None
        server = conftest.accept_server.__wrapped__()
        assert next(server)["url"] == "http://127.0.0.1:9999"
        assert health.call_count == 2
        with pytest.raises(StopIteration):
            next(server)


@pytest.fixture
def target(monkeypatch):
    from server import config

    settings = config.settings.model_copy(update=dict(
        test_db_host="localhost", test_db_port=5433, test_db_user="engram",
        test_db_password=None, db_port=5433,
    ))
    monkeypatch.setattr(config, "settings", settings)
    monkeypatch.delenv("ENGRAM_TEST_DB_ALLOW_PORT", raising=False)
    return settings


def test_missing_test_target_refuses_before_connect(target):
    target.test_db_host = target.test_db_port = target.test_db_user = None
    with (
        patch.object(conftest.asyncpg, "connect", side_effect=AssertionError("connected")),
        pytest.raises(pytest.UsageError, match="ENGRAM_TEST_DB_PORT"),
    ):
        next(conftest.accept_server.__wrapped__())


def test_matching_port_requires_exact_allow_port(target, monkeypatch):
    monkeypatch.setenv("ENGRAM_TEST_DB_ALLOW_PORT", "1")
    with (
        patch.object(conftest.asyncpg, "connect", side_effect=AssertionError("connected")),
        pytest.raises(pytest.UsageError, match="ENGRAM_TEST_DB_ALLOW_PORT=5433"),
    ):
        next(conftest.accept_server.__wrapped__())


def test_allowed_port_uses_scratch_name_for_setup_and_server(target, monkeypatch):
    monkeypatch.setenv("ENGRAM_TEST_DB_ALLOW_PORT", "5433")
    monkeypatch.setenv("ENGRAM_TEST_DB_NAME", "engram_test_1")
    with (
        patch.object(conftest.asyncpg, "connect") as connect,
        patch.object(conftest.subprocess, "Popen", side_effect=OSError("stop at spawn")) as spawn,
        pytest.raises(OSError, match="stop at spawn"),
    ):
        next(conftest.accept_server.__wrapped__())

    assert connect.return_value.fetchval.call_args.args[1] == "engram_test_1"
    assert spawn.call_args.kwargs["env"]["ENGRAM_DB_NAME"] == "engram_test_1"
