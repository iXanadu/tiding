import asyncio
from contextlib import asynccontextmanager, nullcontext
from datetime import datetime, timedelta
import json
import socket
from uuid import uuid4

import httpx
import pytest
import pytest_asyncio
import uvicorn

from scripts import release_smoke
from server.config import settings
from server.services.principal_service import create_principal


@pytest_asyncio.fixture
async def smoke_tokens(db_pool, monkeypatch):
    monkeypatch.setattr(settings, "require_auth", True)
    monkeypatch.setattr(settings, "inbox_authz_mode", "enforce")
    names = [f"release-smoke-{uuid4().hex}" for _ in range(2)]
    tokens = []
    for index, name in enumerate(names):
        _, token = await create_principal(
            name, "agent", read_namespaces=[settings.primary_namespace],
            write_namespaces=[settings.primary_namespace] if index == 0 else [],
        )
        tokens.append(token)
    try:
        yield tokens
    finally:
        await db_pool.execute("DELETE FROM principals WHERE name = ANY($1)", names)


def set_tokens(writer, sender, tokens):
    for client, token in zip((writer, sender), tokens, strict=True):
        client.headers["Authorization"] = f"Bearer {token}"


@pytest.mark.asyncio
async def test_refuses_presence_collision(client, db_pool, smoke_tokens):
    async with httpx.AsyncClient(transport=client._transport, base_url=client.base_url) as sender:
        set_tokens(client, sender, smoke_tokens)
        smoke = release_smoke.Smoke(client, sender, settings.primary_namespace)
        await smoke.prepare()
        await smoke.claim()
        try:
            response = await client.post("/memory/presence", json={
                "identity": f"{smoke.project}-foreign", "project": smoke.project,
                "state": "running",
            })
            assert response.status_code == 200, response.text
            with pytest.raises(release_smoke.SmokeFailure, match="presence_collision"):
                await smoke.send_wake("P1")
            assert await db_pool.fetchval(
                "SELECT count(*) FROM memories WHERE scope='inbox' AND user_id=$1", smoke.seat,
            ) == 0
        finally:
            await smoke.cleanup()
            await db_pool.execute("DELETE FROM memories WHERE scope='presence' AND user_id=$1",
                                  smoke.project)


@pytest.mark.asyncio
async def test_cleanup_when_search_fails(client, db_pool, smoke_tokens, monkeypatch, capsys):
    async with httpx.AsyncClient(transport=client._transport, base_url=client.base_url) as sender:
        set_tokens(client, sender, smoke_tokens)
        smoke = release_smoke.Smoke(client, sender, settings.primary_namespace)
        original_call = release_smoke.call

        async def fail_search(client, path, payload=None, **kwargs):
            if path == "/memory/search":
                assert await db_pool.fetchval("SELECT count(*) FROM memories WHERE key=$1",
                                              smoke.project) == 1
                raise TimeoutError
            return await original_call(client, path, payload, **kwargs)

        async def fail_send(path):
            raise release_smoke.SmokeFailure("test_hold_unavailable")

        monkeypatch.setattr(release_smoke, "call", fail_search)
        monkeypatch.setattr(smoke, "send_wake", fail_send)
        assert await smoke.run(False) == 1
        rows = {row["path"]: row for row in map(json.loads, capsys.readouterr().out.splitlines())}
        assert rows["P3"]["reason"] == "TimeoutError"
        assert rows["P4"]["status"] == "PASS", rows
        assert rows["cleanup"]["stored_memory"] == "ok"
        assert rows["cleanup"]["seat_released"] == smoke.seat
        assert rows["cleanup"]["project_root"] == "ok"
        assert await db_pool.fetchval(
            "SELECT count(*) FROM memories WHERE key=$1 OR project=$1", smoke.project,
        ) == 0


@asynccontextmanager
async def serve(app, listener, monkeypatch):
    server = uvicorn.Server(uvicorn.Config(app, lifespan="off", log_config=None, access_log=False))
    monkeypatch.setattr(server, "capture_signals", nullcontext)
    running = asyncio.create_task(server.serve(sockets=[listener.dup()]))
    try:
        async with asyncio.timeout(5):
            while not server.started:
                await asyncio.sleep(0.01)
        yield
    finally:
        server.should_exit = True
        await asyncio.wait_for(running, 10)


@pytest.mark.asyncio
async def test_live_smoke_output(db_pool, smoke_tokens, monkeypatch, capsys, tmp_path):
    from server.services.inbox_notify import bump
    from server.main import app
    from server.routers import health
    from server.shutdown import shutting_down

    monkeypatch.setattr(settings, "session_keys", "on")
    monkeypatch.setattr(settings, "session_keys_scope", "")
    other_project = f"unrelated-{uuid4().hex}"
    await db_pool.execute(
        "INSERT INTO memories (namespace, key, value, scope, user_id, project, metadata) "
        "VALUES ($1, $2, $3, 'seat', 'global', $3, $4::jsonb)",
        settings.primary_namespace, f"seat/{other_project}-agent", other_project,
        json.dumps({"session_key": uuid4().hex}),
    )

    token_file = tmp_path / "credentials"
    token_file.touch(mode=0o600)
    token_file.write_text(json.dumps(dict(zip(("writer_token", "sender_token"),
                                               smoke_tokens, strict=True))))
    restart_requested = asyncio.Event()
    loop = asyncio.get_running_loop()

    def observe_prompt(*args, **kwargs):
        print(*args, **kwargs)
        if kwargs.get("file") is not None:
            loop.call_soon_threadsafe(restart_requested.set)

    monkeypatch.setattr(release_smoke, "print", observe_prompt, raising=False)
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        monkeypatch.setattr("sys.argv", [
            "release_smoke.py", f"http://127.0.0.1:{listener.getsockname()[1]}",
            "--credentials", str(token_file), "--namespace", settings.primary_namespace,
            "--across-restart",
        ])
        try:
            async with serve(app, listener, monkeypatch):
                run = asyncio.create_task(asyncio.to_thread(release_smoke.main))
                prompt = asyncio.create_task(restart_requested.wait())
                try:
                    done, _ = await asyncio.wait({run, prompt}, timeout=30,
                                                 return_when=asyncio.FIRST_COMPLETED)
                    assert prompt in done, capsys.readouterr().out
                finally:
                    prompt.cancel()
                shutting_down.set()
                bump()
        finally:
            shutting_down.clear()

        next_start = datetime.fromisoformat(health.SERVER_STARTED_AT) + timedelta(seconds=1)
        monkeypatch.setattr(health, "SERVER_STARTED_AT", next_start.isoformat())
        async with serve(app, listener, monkeypatch):
            code = await asyncio.wait_for(run, 35)

    await db_pool.execute("DELETE FROM memories WHERE project=$1", other_project)
    captured = capsys.readouterr()
    assert all(token not in captured.out + captured.err for token in smoke_tokens)
    rows = list(map(json.loads, captured.out.splitlines()))
    assert code == 0, rows
    assert [row["path"] for row in rows[:-1]] == ["P3", "P4", "P1", "P8", "cleanup"]
    assert rows[-1] == {"exit_code": 0}
    for row in rows[:-1]:
        assert row["status"] == "PASS"
        assert row["sha"] == rows[0]["sha"]
        assert datetime.fromisoformat(row["timestamp_utc"]).utcoffset() == timedelta(0)
        assert row["latency_ms"] >= 0
    assert rows[2]["wake_latency_ms"] >= 0
    assert rows[3]["wake_latency_ms"] >= 0
    assert rows[3]["started_before_utc"] != rows[3]["started_after_utc"]
    assert rows[4]["p1_inbox_retired"] == rows[4]["p8_inbox_retired"] == 1
    seat = rows[1]["seat"]
    assert await db_pool.fetchval(
        "SELECT count(*) FROM memories WHERE scope='inbox' AND user_id=$1 "
        "AND metadata->>'status' = 'resolved'", seat,
    ) == 2
    assert await db_pool.fetchval("SELECT count(*) FROM memories WHERE scope='wake' AND user_id=$1",
                                  seat) == 0
