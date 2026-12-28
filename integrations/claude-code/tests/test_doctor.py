"""Client doctor — reach + operate memory, and the Host-400 diagnostic."""
import json

import httpx
import pytest
import respx
from unittest.mock import patch

from engram_mcp import doctor
from engram_mcp.config import settings as cfg
from health_cases import HEALTH_CASES, READY


@pytest.mark.parametrize("code,payload,usable", HEALTH_CASES)
@respx.mock(base_url="http://localhost:8920")
async def test_health_readiness_gates_roundtrip(respx_mock, capsys, code, payload, usable):
    respx_mock.get("/health").respond(code, json=payload)
    if not usable:
        with patch.object(cfg, "memory_api_token", "engram_test"):
            assert await doctor.run() == 1
        assert len(respx_mock.calls) == 1
        out = capsys.readouterr().out
        assert ("without ready Postgres and embeddings" if code == 200 else f"HTTP {code}") in out
        return

    respx_mock.get("/whoami").mock(return_value=httpx.Response(200, json={
        "name": "hostc", "read_namespaces": ["team"], "write_namespaces": ["team"]}))
    respx_mock.post("/memory/set").mock(return_value=httpx.Response(200, json={"status": "ok", "key": "k"}))
    respx_mock.post("/memory/search").mock(return_value=httpx.Response(200, json={
        "status": "ok", "results": [{"key": "k"}]}))
    respx_mock.post("/memory/forget").mock(return_value=httpx.Response(200, json={"status": "ok"}))
    with patch.object(cfg, "memory_api_token", "engram_test"):
        rc = await doctor.run()
    assert rc == 0
    out = capsys.readouterr().out
    assert "Namespace source: auto-selected: the token's only writable namespace" in out
    assert ("Server reports degraded health" in out) == (payload["status"] == "degraded")
    for call in respx_mock.calls:
        if call.request.method == "POST":
            assert json.loads(call.request.content)["namespace"] == "team"


@respx.mock(base_url="http://localhost:8920")
async def test_host_rejected_400_gives_trusted_hosts_fix(respx_mock, capsys):
    """The marquee diagnostic: server 400 on /health => tell them to add this
    box to the server's ENGRAM_TRUSTED_HOSTS."""
    respx_mock.get("/health").mock(return_value=httpx.Response(400, text="Invalid host header"))
    with patch.object(cfg, "memory_api_token", "engram_test"):
        rc = await doctor.run()
    out = capsys.readouterr().out
    assert rc == 1
    assert "REJECTED this box's Host header" in out
    assert "ENGRAM_TRUSTED_HOSTS" in out


@respx.mock(base_url="http://localhost:8920")
async def test_unreachable_server_fails_clearly(respx_mock, capsys):
    respx_mock.get("/health").mock(side_effect=httpx.ConnectError("no route"))
    with patch.object(cfg, "memory_api_token", "engram_test"):
        rc = await doctor.run()
    out = capsys.readouterr().out
    assert rc == 1
    assert "Cannot reach the server" in out


@respx.mock(base_url="http://localhost:8920")
async def test_bad_token_401(respx_mock, capsys):
    respx_mock.get("/health").respond(json=READY)
    respx_mock.get("/whoami").mock(return_value=httpx.Response(401, json={"detail": "invalid"}))
    with patch.object(cfg, "memory_api_token", "engram_bad"):
        rc = await doctor.run()
    out = capsys.readouterr().out
    assert rc == 1
    assert "Token rejected (401)" in out


@respx.mock(base_url="http://localhost:8920")
async def test_malformed_health_does_not_probe_memory(respx_mock, capsys):
    respx_mock.get("/health").respond(text="ok")
    with patch.object(cfg, "memory_api_token", "engram_test"):
        assert await doctor.run() == 1
    assert "without ready Postgres and embeddings" in capsys.readouterr().out
    assert len(respx_mock.calls) == 1
