import asyncio
import logging
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from server import main
from server.config import Settings
from server.services import cleanup_task, session_registry


def test_inbox_janitor_settings(monkeypatch):
    for env in ("ENGRAM_INBOX_JANITOR_ENABLED", "ENGRAM_INBOX_JANITOR_INTERVAL_SECONDS"):
        monkeypatch.delenv(env, raising=False)
    defaults = Settings(_env_file=None)
    assert defaults.inbox_janitor_enabled is True
    assert defaults.inbox_janitor_interval_seconds == 3600

    monkeypatch.setenv("ENGRAM_INBOX_JANITOR_ENABLED", "false")
    monkeypatch.setenv("ENGRAM_INBOX_JANITOR_INTERVAL_SECONDS", "1200")
    configured = Settings(_env_file=None)
    assert configured.inbox_janitor_enabled is False
    assert configured.inbox_janitor_interval_seconds == 1200


@pytest.mark.parametrize("enabled", [True, False])
async def test_inbox_janitor_lifespan(monkeypatch, caplog, enabled):
    for name in (
        "init_pool", "init_client", "_bootstrap_admin", "close_client",
        "close_pool", "seat_sweep_loop", "smoke_expiry_sweep_loop",
    ):
        monkeypatch.setattr(main, name, AsyncMock())
    monkeypatch.setattr(main, "install_signal_hook", lambda: None)
    monkeypatch.setattr(main.seat_homes, "prepare_mode", AsyncMock())
    monkeypatch.setattr(main.project_alias, "refresh", AsyncMock())
    monkeypatch.setattr(main.address_roles, "refresh", AsyncMock())
    for flag in ("cleanup_enabled", "inbox_autoresolve_enabled", "request_log_enabled", "standby_mode"):
        monkeypatch.setattr(main.settings, flag, False)
    monkeypatch.setattr(main.settings, "host", "127.0.0.1")
    monkeypatch.setattr(main.settings, "inbox_janitor_enabled", enabled)
    monkeypatch.setattr(main.settings, "inbox_janitor_interval_seconds", 1200)

    calls = []
    finished = asyncio.Event()

    async def sleep(seconds):
        calls.append(seconds)
        if calls.count(1200) == 2:
            finished.set()
            await asyncio.Event().wait()

    async def climb():
        calls.append("climb")
        if calls.count("climb") == 1:
            raise RuntimeError("climb failed")
        return {"climbed": ["ask"]}

    async def sweep(principal):
        calls.append(principal)
        return {"swept": ["chatter"]}

    monkeypatch.setattr(cleanup_task, "asyncio", SimpleNamespace(sleep=sleep))
    monkeypatch.setattr(session_registry, "climb_pass", climb)
    monkeypatch.setattr(session_registry, "sweep_pass", sweep)
    with caplog.at_level(logging.INFO, logger=cleanup_task.__name__):
        async with main.lifespan(main.app):
            if enabled:
                await asyncio.wait_for(finished.wait(), timeout=2)
            else:
                await asyncio.sleep(0)
    if enabled:
        assert calls == [300, "climb", 1200, "climb", "system:inbox-janitor", 1200]
        assert any(record.exc_info and "climb failed" in str(record.exc_info[1])
                   for record in caplog.records)
        assert caplog.messages.count("Inbox janitor climbed=1 swept=1") == 1
    else:
        assert calls == []
