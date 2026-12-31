import asyncio
import logging
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from server import main
from server.services import cleanup_task, session_registry as registry


@pytest.mark.parametrize("seat, watch, recent, released", [
    ("sweep-test", "sweep-test", None, 1),
    ("sweep-test", "sweep-test", "seat", 0),
    ("sweep-test", "sweep-test", "presence", 0),
    ("sweep-test", "sweep-test", "watch", 0),
    ("admin", "admin", "watch", 0),
    ("admin", "admin@host", "watch", 0),
    ("sweep-test", "admin@host", "watch", 1),
    ("sweep-test", "sweep-test@host", "watch", 1),
])
async def test_seat_sweep(db_pool, monkeypatch, seat, watch, recent, released):
    monkeypatch.setattr(registry, "SEAT_NAMESPACE", "sweep-test")
    keys = [f"seat/{seat}", f"presence/{seat}", f"watch/{watch}"]
    try:
        await db_pool.execute(
            """
            INSERT INTO memories (namespace, key, value, scope, user_id, project,
                                  metadata, last_used_at)
            SELECT $1, key, '', scope, uid, project, md::jsonb,
                   NOW() - CASE WHEN scope = $2 THEN interval '6 days'
                                ELSE interval '8 days' END
            FROM (VALUES
                ($3, 'seat', 'global', 'sweep', '{"session_key":"sweep-key","session_nonce":"one"}'),
                ($4, 'presence', 'sweep', 'sweep', '{"session_nonce":"one"}'),
                ($5, 'watch', 'global', '', '{}')
            ) AS rows(key, scope, uid, project, md)
            """,
            registry.SEAT_NAMESPACE, recent, *keys,
        )
        assert await registry.sweep_idle_seats() == released
        assert bool(await registry.seat_list(session_key="sweep-key")) == (released == 0)
        assert await db_pool.fetchval(
            "SELECT NOT (metadata ? 'released_at') FROM memories WHERE namespace = $1 AND key = $2",
            registry.SEAT_NAMESPACE, keys[1],
        )
    finally:
        await db_pool.execute(
            "DELETE FROM memories WHERE namespace = $1 AND key = ANY($2)",
            registry.SEAT_NAMESPACE, keys,
        )


async def test_seat_sweep_runs_hourly_and_recovers(monkeypatch, caplog):
    for name in ("init_pool", "init_client", "_bootstrap_admin", "close_client", "close_pool"):
        monkeypatch.setattr(main, name, AsyncMock())
    monkeypatch.setattr(main, "install_signal_hook", lambda: None)
    monkeypatch.setattr(main.seat_homes, "prepare_mode", AsyncMock())
    monkeypatch.setattr(main.project_alias, "refresh", AsyncMock())
    monkeypatch.setattr(main.address_roles, "refresh", AsyncMock())
    for flag in (
        "cleanup_enabled", "inbox_autoresolve_enabled", "inbox_janitor_enabled",
        "request_log_enabled",
    ):
        monkeypatch.setattr(main.settings, flag, False)
    sweep = AsyncMock(side_effect=[RuntimeError("sweep failed"), 0])
    monkeypatch.setattr(registry, "sweep_idle_seats", sweep, raising=False)
    delays = []
    finished = asyncio.Event()

    async def sleep(seconds):
        delays.append(seconds)
        if len(delays) == 2:
            finished.set()
            await asyncio.Event().wait()

    monkeypatch.setattr(main, "smoke_expiry_sweep_loop", AsyncMock())
    monkeypatch.setattr(cleanup_task, "asyncio", SimpleNamespace(sleep=sleep))
    with caplog.at_level(logging.INFO, logger=cleanup_task.__name__):
        async with main.lifespan(main.app):
            await asyncio.wait_for(finished.wait(), timeout=2)
    assert delays == [3600, 3600]
    assert "sweep failed" in caplog.text
    assert "Seat sweep released 0" in caplog.text
