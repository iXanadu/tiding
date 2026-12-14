import asyncio
import logging
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from server import main
from server.services import cleanup_task, session_registry as registry


@pytest.mark.parametrize("recent", [None, "seat", "presence", "watch"])
async def test_seat_sweep(db_pool, monkeypatch, recent):
    monkeypatch.setattr(registry, "SEAT_NAMESPACE", "sweep-test")
    keys = ["seat/sweep-test", "presence/sweep-test", "watch/sweep-test"]
    try:
        await db_pool.execute(
            """
            INSERT INTO memories (namespace, key, value, scope, user_id, project,
                                  metadata, last_used_at)
            SELECT $1, scope || '/sweep-test', '', scope, uid, project, md::jsonb,
                   NOW() - CASE WHEN scope = $2 THEN interval '6 days'
                                ELSE interval '8 days' END
            FROM (VALUES
                ('seat', 'global', 'sweep', '{"session_key":"sweep-key","session_nonce":"one"}'),
                ('presence', 'sweep', 'sweep', '{"session_nonce":"one"}'),
                ('watch', 'global', '', '{}')
            ) AS rows(scope, uid, project, md)
            """,
            registry.SEAT_NAMESPACE, recent,
        )
        released = await registry.sweep_idle_seats()
        assert released == (1 if recent is None else 0)
        assert bool(await registry.seat_list(session_key="sweep-key")) == bool(recent)
        assert await db_pool.fetchval(
            "SELECT NOT (metadata ? 'released_at') FROM memories WHERE key = $1", keys[1],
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
    for flag in ("cleanup_enabled", "inbox_autoresolve_enabled", "request_log_enabled"):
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

    monkeypatch.setattr(cleanup_task, "asyncio", SimpleNamespace(sleep=sleep))
    with caplog.at_level(logging.INFO, logger=cleanup_task.__name__):
        async with main.lifespan(main.app):
            await asyncio.wait_for(finished.wait(), timeout=2)
    assert delays == [3600, 3600]
    assert "sweep failed" in caplog.text
    assert "Seat sweep released 0" in caplog.text
