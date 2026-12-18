import json

import httpx
import pytest
import respx

from engram_mcp import server
from engram_mcp.config import Settings


@pytest.fixture(autouse=True)
def bridge(monkeypatch):
    monkeypatch.setattr(server, "settings", Settings(memory_api_token="test"))


@pytest.mark.parametrize(("grants", "expected"), [
    ({"write_namespaces": ["shared", "team"]}, "team"),
    ({"write_namespaces": ["fleet", "team"]}, "fleet"),
    ({"write_namespaces": ["*"]}, "fleet"),
    ({}, "fleet"),
])
@respx.mock(base_url="http://localhost:8920")
async def test_first_read_and_store_share_one_lookup(respx_mock, grants, expected):
    identity = respx_mock.get("/whoami").respond(json={"name": "agent", **grants})
    read = respx_mock.post("/memory/get").respond(json={"status": "not_found"})
    store = respx_mock.post("/memory/set").respond(json={"status": "ok", "key": "sample"})
    await server.memory_get("sample")
    out = await server.memory_store("sample", "value")
    assert identity.call_count == 1
    for route in (read, store):
        assert json.loads(route.calls.last.request.content)["namespace"] == expected
    assert f"namespace: {expected}," in out


@pytest.mark.parametrize("source", ["env", "file"])
@respx.mock(base_url="http://localhost:8920")
async def test_explicit_fleet_stays_pinned(respx_mock, monkeypatch, tmp_path, source):
    path = tmp_path / "identity"
    if source == "env":
        monkeypatch.setenv("MEMORY_NAMESPACE", "fleet")
    else:
        path.write_text("memory_namespace=fleet\n")
    monkeypatch.setattr(server, "settings", Settings(_env_file=path, memory_api_token="test"))
    respx_mock.get("/whoami").respond(json={"write_namespaces": ["team"]})
    respx_mock.get("/namespaces").respond(json={"write": ["team"]})
    store = respx_mock.post("/memory/set").respond(json={"status": "ok", "key": "sample"})
    out = await server.memory_whoami()
    await server.memory_store("sample", "value")
    assert json.loads(store.calls.last.request.content)["namespace"] == "fleet"
    assert "Namespace source: configured" in out.splitlines()
    assert "fleet is not writable by this token" in out


@respx.mock(base_url="http://localhost:8920")
async def test_ambiguous_grants_explain_fallback(respx_mock):
    grants = ["first", "second"]
    respx_mock.get("/whoami").respond(json={"write_namespaces": grants})
    respx_mock.get("/namespaces").respond(json={"write": grants})
    out = await server.memory_whoami()
    assert (
        "Namespace source: default (fleet): several writable namespaces, set memory_namespace to choose"
        in out.splitlines()
    )
    assert "fleet is not writable by this token" in out


@respx.mock(base_url="http://localhost:8920")
async def test_whoami_refresh_reports_revocation_without_retargeting(respx_mock):
    identity = respx_mock.get("/whoami")
    permissions = respx_mock.get("/namespaces")
    identity.respond(json={"write_namespaces": ["team"]})
    permissions.respond(json={"write": ["team"]})
    await server.memory_whoami()
    identity.respond(json={"write_namespaces": []})
    permissions.respond(json={"write": []})
    out = await server.memory_whoami()
    assert "This bridge writes to namespace: team" in out
    assert "Namespace source: auto-selected: the token's only writable namespace" in out.splitlines()
    assert "team is not writable by this token" in out


@respx.mock(base_url="http://localhost:8920")
async def test_whoami_reports_default_when_fleet_is_writable(respx_mock):
    grants = ["fleet", "team"]
    respx_mock.get("/whoami").respond(json={"write_namespaces": grants})
    respx_mock.get("/namespaces").respond(json={"write": grants})
    out = await server.memory_whoami()
    assert "Namespace source: default (fleet)" in out.splitlines()
