import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest
from mcp import Client

from engram_mcp import client as client_module
from engram_mcp import server
from engram_mcp.client import MemoryClient, PrimaryUnreachable
from engram_mcp.config import Settings
from health_cases import DEGRADED, READY

PRIMARY = "http://primary.example.org"
STANDBY = "https://standby.example.org"
STAMP = "2026-01-01T12:00:00Z"
STANDBY_LINE = f"Read from standby (data_as_of: {STAMP})"
GET_RESULT = {"status": "ok", "memory": {"key": "sample", "value": "saved value"}}
WHOAMI = {
    "name": "reader",
    "type": "agent",
    "is_admin": False,
    "read_namespaces": ["fleet"],
    "write_namespaces": ["fleet"],
}


def snapshot(**fields):
    return {"standby": True, "data_as_of": STAMP, **fields}


async def call_tool(tool_name, **arguments):
    async with Client(server.mcp) as client:
        return await client.call_tool(tool_name, arguments)


@pytest.fixture
async def bridge(monkeypatch, respx_mock):
    monkeypatch.setenv("ENGRAM_PROVIDER", "claude")
    monkeypatch.setattr(client_module, "asyncio", SimpleNamespace(sleep=AsyncMock()))
    monkeypatch.setattr(server.settings, "memory_api_token", "test-token")
    monkeypatch.setattr(server, "_last_heartbeat", 0.0)
    monkeypatch.setattr(server, "_last_activity_beat", 0.0)
    client = MemoryClient(PRIMARY, "test-token", standby_url=STANDBY)
    monkeypatch.setattr(server, "_client", client)
    yield client
    await client.close()


@pytest.mark.parametrize(
    ("tool", "arguments", "method", "path", "body", "expected"),
    [
        ("memory_get", {"key": "sample"}, "POST", "/memory/get", GET_RESULT, "saved value"),
        ("memory_get", {"key": "missing"}, "POST", "/memory/get",
         {"status": "not_found"}, "No memory found"),
        ("memory_search", {"query": "sample"}, "POST", "/memory/search",
         {"status": "ok", "results": [{"key": "sample", "value": "saved value"}]}, "saved value"),
        ("memory_search", {"query": "missing"}, "POST", "/memory/search",
         {"status": "ok", "results": []}, "No memories found"),
        ("memory_keys", {}, "POST", "/memory/keys",
         {"status": "ok", "total": 1, "keys": [{"key": "sample"}]}, "sample"),
        ("memory_keys", {}, "POST", "/memory/keys", {"status": "ok", "keys": []}, "No keys"),
        ("memory_whoami", {}, "GET", "/whoami", WHOAMI, "Principal: reader"),
    ],
)
async def test_fallback_read_result_marks_snapshot(
    bridge, respx_mock, method, path, tool, arguments, body, expected,
):
    primary = respx_mock.request(method, PRIMARY + path).mock(
        side_effect=httpx.ConnectError("connection refused"),
    )
    standby = respx_mock.request(method, STANDBY + path).respond(json=snapshot(**body))
    result = await call_tool(tool, **arguments)
    assert not result.is_error
    assert result.content[0].text.splitlines()[0] == STANDBY_LINE
    assert expected in result.content[0].text
    assert primary.call_count == 2
    assert standby.call_count == 1
    assert standby.calls.last.request.headers["Authorization"] == "Bearer test-token"
    if method == "POST":
        assert primary.calls.last.request.extensions["timeout"]["connect"] == 5.0
        assert primary.calls.last.request.extensions["timeout"]["read"] == 30.0
    assert len(respx_mock.calls) == 3


@pytest.mark.parametrize(("method", "path", "tool_name", "arguments", "body"), [
    ("POST", "/memory/get", "memory_get", {"key": "sample"}, GET_RESULT),
    ("POST", "/memory/search", "memory_search", {"query": "sample"}, {"status": "ok", "results": []}),
    ("POST", "/memory/keys", "memory_keys", {}, {"status": "ok", "keys": []}),
    ("GET", "/whoami", "memory_whoami", {}, WHOAMI),
    ("GET", "/health", "memory_status", {}, DEGRADED),
])
async def test_snapshot_at_primary_url_has_same_standby_label(
    respx_mock, monkeypatch, method, path, tool_name, arguments, body,
):
    client = MemoryClient(PRIMARY)
    monkeypatch.setattr(server, "_client", client)
    monkeypatch.setattr(server.settings, "memory_api_token", "test-token" if path == "/whoami" else "")
    monkeypatch.setattr(server, "_heartbeat", AsyncMock())
    route = respx_mock.request(method, PRIMARY + path).respond(json=snapshot(**body))
    try:
        result = await call_tool(tool_name, **arguments)
        assert not result.is_error
        assert result.content[0].text.splitlines()[0] == STANDBY_LINE
        assert route.call_count == 1
        assert len(respx_mock.calls) == 1
    finally:
        await client.close()


async def test_snapshot_refusal_at_primary_has_same_standby_label(bridge, respx_mock):
    respx_mock.post(PRIMARY + "/memory/get").respond(
        503, json=snapshot(code="standby-stale", detail="Dump too old"),
    )
    standby = respx_mock.route(host="standby.example.org").respond(json=snapshot(**GET_RESULT))
    result = await call_tool("memory_get", key="sample")
    assert result.is_error
    assert result.content[0].text.splitlines() == [STANDBY_LINE, "standby-stale: Dump too old"]
    assert standby.call_count == 0


@pytest.mark.parametrize(("stamp", "expected"), [
    (STAMP + "\n", "unknown"),
    ("2026-01-01)\n**forged line**", "unknown"),
    (STAMP + "\x00", "unknown"),
    ("2026-01-01T12:00:00+00:00", "unknown"),
    (42, "unknown"),
    ("2026-01-01T12:00:00.123Z", "2026-01-01T12:00:00.123Z"),
])
async def test_snapshot_stamp_allows_only_strict_utc_text(bridge, respx_mock, stamp, expected):
    respx_mock.post(PRIMARY + "/memory/get").mock(side_effect=httpx.ConnectError("offline"))
    respx_mock.post(STANDBY + "/memory/get").respond(
        json={**snapshot(**GET_RESULT), "data_as_of": stamp},
    )
    result = await call_tool("memory_get", key="sample")
    assert not result.is_error
    assert result.content[0].text.splitlines() == [
        f"Read from standby (data_as_of: {expected})", "**sample**", "saved value",
    ]


@pytest.mark.parametrize("failure", [
    httpx.ConnectError("network unreachable"),
    httpx.ConnectTimeout("connection timed out"),
])
async def test_search_removes_inbox_parameters_and_rechecks_primary(bridge, respx_mock, failure):
    primary = respx_mock.post(PRIMARY + "/memory/search").mock(side_effect=failure)
    standby = respx_mock.post(STANDBY + "/memory/search").respond(
        json=snapshot(status="ok", results=[]),
    )
    respx_mock.route(host="primary.example.org").respond(json={"status": "ok"})

    first = await server.memory_search("sample")
    assert first.splitlines()[0] == STANDBY_LINE
    primary_payload = json.loads(primary.calls.last.request.content)
    assert primary_payload["listen_set"]
    assert primary_payload["reader_identity"]
    standby_payload = json.loads(standby.calls.last.request.content)
    assert standby_payload == {
        key: value for key, value in primary_payload.items()
        if key not in {"listen_set", "reader_identity"}
    }

    primary.respond(json={"status": "ok", "results": [
        {"key": "sample", "value": "live value"},
    ]})
    second = await server.memory_search("sample")
    assert "live value" in second
    assert "data_as_of" not in second
    assert primary.call_count == 3
    assert json.loads(primary.calls.last.request.content)["listen_set"]
    assert standby.call_count == 1


@pytest.mark.parametrize("transport_error", [
    httpx.ReadTimeout, httpx.ReadError, httpx.WriteTimeout, httpx.PoolTimeout,
])
async def test_non_connect_transport_errors_do_not_fall_back(bridge, respx_mock, transport_error):
    primary = respx_mock.post(PRIMARY + "/memory/get").mock(
        side_effect=transport_error("test transport error"),
    )
    standby = respx_mock.route(host="standby.example.org").respond(json=snapshot(**GET_RESULT))
    with pytest.raises(transport_error):
        await server.memory_get("sample")
    assert primary.called
    assert standby.call_count == 0


async def test_read_timeout_then_connect_failure_does_not_fall_back(bridge, respx_mock):
    primary = respx_mock.post(PRIMARY + "/memory/get").mock(side_effect=[
        httpx.ReadTimeout("slow primary"), httpx.ConnectError("primary disappeared"),
    ])
    standby = respx_mock.route(host="standby.example.org").respond(json=snapshot(**GET_RESULT))
    with pytest.raises(httpx.ConnectError, match="primary disappeared"):
        await server.memory_get("sample")
    assert primary.call_count == 2
    assert standby.call_count == 0


@pytest.mark.parametrize("status", [401, 403, 500, 503])
async def test_primary_http_error_does_not_fall_back(bridge, respx_mock, status):
    primary = respx_mock.post(PRIMARY + "/memory/get").respond(
        status, json={"detail": "primary response"},
    )
    standby = respx_mock.route(host="standby.example.org").respond(json=snapshot(**GET_RESULT))
    with pytest.raises(httpx.HTTPStatusError, match=f"{status}: primary response"):
        await server.memory_get("sample")
    assert primary.call_count == 1
    assert standby.call_count == 0


async def test_fallback_status_only_uses_health_and_whoami(bridge, respx_mock, monkeypatch):
    monkeypatch.setattr(server, "_watcher_attach_command", lambda: "watch command")
    monkeypatch.setattr(server, "resolve_project_name", lambda _: "test-project")
    respx_mock.route(host="primary.example.org").mock(side_effect=httpx.ConnectError("offline"))
    respx_mock.get(STANDBY + "/health").respond(json=snapshot(
        **DEGRADED, extensions={"vector": "0.8.7"},
    ))
    respx_mock.get(STANDBY + "/whoami").respond(json=snapshot(**WHOAMI))
    respx_mock.route(host="standby.example.org").respond(403, json=snapshot(code="standby-read-only"))
    result = await call_tool("memory_status")
    assert not result.is_error
    output = result.content[0].text
    assert output.splitlines()[0] == STANDBY_LINE
    assert output.splitlines()[1:3] == ["Memory service: usable", "Server health: degraded"]
    assert "Principal: reader" in output
    assert "vector: 0.8.7" in output
    assert [(call.request.url.host, call.request.url.path) for call in respx_mock.calls] == [
        ("primary.example.org", "/health"),
        ("primary.example.org", "/health"),
        ("standby.example.org", "/health"),
        ("primary.example.org", "/whoami"),
        ("primary.example.org", "/whoami"),
        ("standby.example.org", "/whoami"),
    ]


@pytest.mark.parametrize("identity_status", [200, 401])
async def test_status_rechecks_primary_health_when_primary_answers_whoami(
    bridge, respx_mock, monkeypatch, identity_status,
):
    monkeypatch.setattr(server, "_watcher_attach_command", lambda: None)
    monkeypatch.setattr(server, "_project_rename_line", AsyncMock(return_value=None))
    respx_mock.get(PRIMARY + "/health").mock(side_effect=[
        httpx.ConnectError("offline"),
        httpx.ConnectError("offline"),
        httpx.Response(200, json={**READY, "version": "primary-version"}),
    ])
    respx_mock.get(STANDBY + "/health").respond(json=snapshot(**DEGRADED))
    respx_mock.get(PRIMARY + "/whoami").respond(identity_status, json=WHOAMI)
    result = await call_tool("memory_status")
    assert not result.is_error
    assert result.content[0].text.splitlines()[0] == "Memory service: usable"
    assert "primary-version" in result.content[0].text
    assert "data_as_of" not in result.content[0].text
    assert [(call.request.url.host, call.request.url.path) for call in respx_mock.calls] == [
        ("primary.example.org", "/health"),
        ("primary.example.org", "/health"),
        ("standby.example.org", "/health"),
        ("primary.example.org", "/whoami"),
        ("primary.example.org", "/health"),
    ]


async def test_status_does_not_return_to_standby_if_primary_health_retry_fails(
    bridge, respx_mock,
):
    primary = respx_mock.get(PRIMARY + "/health").mock(side_effect=httpx.ConnectError("offline"))
    standby = respx_mock.get(STANDBY + "/health").respond(json=snapshot(status="degraded"))
    respx_mock.get(PRIMARY + "/whoami").respond(json=WHOAMI)
    result = await call_tool("memory_status")
    assert "primary unreachable" in result.content[0].text
    assert "data_as_of" not in result.content[0].text
    assert primary.call_count == 4
    assert standby.call_count == 1


@pytest.mark.parametrize(("tool", "path", "method", "arguments"), [
    ("memory_get", "/memory/get", "POST", {"key": "sample"}),
    ("memory_search", "/memory/search", "POST", {"query": "sample"}),
    ("memory_keys", "/memory/keys", "POST", {}),
    ("memory_status", "/health", "GET", {}),
    ("memory_whoami", "/whoami", "GET", {}),
])
async def test_standby_refusal_marks_snapshot_and_surfaces_code(
    bridge, respx_mock, tool, path, method, arguments,
):
    respx_mock.request(method, PRIMARY + path).mock(side_effect=httpx.ConnectError("offline"))
    respx_mock.request(method, STANDBY + path).respond(
        503, json=snapshot(code="standby-stale", detail="Dump too old"),
    )
    result = await call_tool(tool, **arguments)
    assert result.is_error
    lines = result.content[0].text.splitlines()
    assert lines[:2] == [STANDBY_LINE, "standby-stale: Dump too old"]
    if tool == "memory_status":
        assert any("watcher probe:" in line for line in lines)
    else:
        assert lines == [STANDBY_LINE, "standby-stale: Dump too old"]


async def test_unmarked_fallback_response_is_rejected(bridge, respx_mock):
    respx_mock.post(PRIMARY + "/memory/get").mock(side_effect=httpx.ConnectError("offline"))
    respx_mock.post(STANDBY + "/memory/get").respond(json=GET_RESULT)
    result = await call_tool("memory_get", key="sample")
    assert result.is_error
    assert result.content[0].text == "Invalid standby response (data_as_of: unknown)"


def assert_primary_read_paths(primary, tool_name):
    paths = [call.request.url.path for call in primary.calls]
    if tool_name == "memory_get":
        assert paths == ["/whoami"] * 2 + ["/memory/get"] * 2
    else:
        assert paths == ["/memory/keys"] * 2


@pytest.mark.parametrize(("tool_name", "field"), [("memory_get", "key"), ("memory_keys", "prefix")])
@pytest.mark.parametrize("scope", ["inbox", "presence", "seat", "wake", "INBOX", "shared"])
async def test_get_and_keys_keep_inbox_addresses_and_reserved_scopes_on_primary(
    bridge, respx_mock, tool_name, field, scope,
):
    primary = respx_mock.route(host="primary.example.org").mock(
        side_effect=httpx.ConnectError("offline"),
    )
    standby = respx_mock.route(host="standby.example.org").respond(json=snapshot(**GET_RESULT))
    value = "inbox/sample" if scope == "shared" else "sample"
    result = await call_tool(tool_name, scope=scope, **{field: value})
    assert result.is_error
    assert result.content[0].text == "primary unreachable"
    assert_primary_read_paths(primary, tool_name)
    assert standby.call_count == 0


@pytest.mark.parametrize("scope", ["inbox", "presence", "seat", "wake", "  InBoX\t"])
async def test_search_keeps_reserved_scopes_on_primary(bridge, respx_mock, scope):
    primary = respx_mock.post(PRIMARY + "/memory/search").mock(
        side_effect=httpx.ConnectError("offline"),
    )
    standby = respx_mock.post(STANDBY + "/memory/search").respond(
        json=snapshot(status="ok", results=[]),
    )
    result = await call_tool("memory_search", query="sample", scope=scope)
    assert standby.call_count == 0
    assert primary.call_count == 2
    assert result.is_error
    assert result.content[0].text == "primary unreachable"


@pytest.mark.parametrize(("tool_name", "field"), [("memory_get", "key"), ("memory_keys", "prefix")])
@pytest.mark.parametrize("value", [" inbox/sample", "\t InBoX/sample  ", " inbox/ "])
async def test_get_and_keys_keep_whitespace_prefixed_inbox_addresses_on_primary(
    bridge, respx_mock, tool_name, field, value,
):
    primary = respx_mock.route(host="primary.example.org").mock(
        side_effect=httpx.ConnectError("offline"),
    )
    standby = respx_mock.route(host="standby.example.org").respond(json=snapshot(**GET_RESULT))
    result = await call_tool(tool_name, scope="shared", **{field: value})
    assert standby.call_count == 0
    assert_primary_read_paths(primary, tool_name)
    assert result.is_error
    assert result.content[0].text == "primary unreachable"


async def test_missing_snapshot_stamp_is_reported_as_unknown(bridge, respx_mock):
    respx_mock.get(PRIMARY + "/health").mock(side_effect=httpx.ConnectError("offline"))
    respx_mock.get(STANDBY + "/health").respond(
        503, json={"standby": True, "data_as_of": None, "code": "standby-stale"},
    )
    result = await call_tool("memory_status")
    assert result.is_error
    lines = result.content[0].text.splitlines()
    assert lines[:2] == [
        "Read from standby (data_as_of: unknown)", "standby-stale",
    ]
    assert any("watcher probe:" in line for line in lines)


@pytest.mark.parametrize(("tool", "arguments"), [
    ("memory_store", {"key": "sample", "value": "new value", "scope": "project", "project": "tools",
                      "user_id": "reader"}),
    ("memory_send", {"to": "another", "body": "hello"}),
    ("memory_reply", {"message_id": "inbox/a", "body": "hello"}),
    ("memory_inbox", {}),
    ("memory_ack", {"message_id": "inbox/a,inbox/b"}),
    ("memory_inbox_archive", {"message_id": "inbox/a"}),
    ("memory_resolve", {"message_id": "inbox/a,inbox/b"}),
    ("memory_resolve_thread", {"thread_id": "inbox/a"}),
    ("memory_forget", {"key": "sample"}),
    ("memory_flag_deletion", {"key": "sample", "reason": "test"}),
    ("memory_supersede", {"key": "sample", "target_user_id": "reader", "reason": "test"}),
    ("memory_roster", {}),
    ("memory_take_seat", {"name": "test-seat"}),
])
async def test_primary_only_tools_report_one_error_and_never_reach_standby(
    bridge, respx_mock, monkeypatch, tool, arguments,
):
    monkeypatch.setattr(server, "resolve_session_key", lambda: "test-session")
    monkeypatch.setattr(server, "_SEAT_CLAIMED", False)
    monkeypatch.setattr(server, "_SEAT_CLAIM_FAILURES", 0)
    monkeypatch.setattr(server, "_SEAT_LAST_CLAIM_ERROR", None)
    primary = respx_mock.route(host="primary.example.org").mock(
        side_effect=httpx.ConnectError("offline"),
    )
    standby = respx_mock.route(host="standby.example.org").respond(json=snapshot())
    old_seat = server.current_seat()
    result = await call_tool(tool, **arguments)
    assert result.is_error
    assert [part.text for part in result.content] == ["primary unreachable"]
    assert primary.called
    assert standby.call_count == 0
    if tool == "memory_store":
        paths = {call.request.url.path for call in primary.calls}
        assert {"/whoami", "/memory/set"} <= paths
    if tool == "memory_take_seat":
        assert server.current_seat() == old_seat


async def test_launcher_seat_registration_reports_primary_unreachable(bridge, respx_mock, monkeypatch):
    monkeypatch.setattr(server, "resolve_session_key", lambda: "test-session")
    monkeypatch.setattr(server, "_LAUNCHER_SEAT", server._LauncherSeat(
        session_key="test-session", assigned_name="tools-codex-2",
        provider="codex", project="tools",
    ))
    primary = respx_mock.post(PRIMARY + "/session/claim").mock(
        side_effect=httpx.ConnectError("offline"),
    )
    standby = respx_mock.route(host="standby.example.org").respond(json=snapshot())
    result = await call_tool("memory_take_seat", name="tools-codex-2")
    assert result.is_error
    assert result.content[0].text == "primary unreachable"
    assert primary.call_count == 2
    assert standby.call_count == 0


@pytest.mark.parametrize(("method", "arguments"), [
    ("project_info", ["test-project"]),
    ("namespaces", []),
    ("wake_poll", [["test-seat"]]),
    ("presence_update", ["test-seat", "test-project"]),
    ("presence_farewell", ["test-seat", "test-project"]),
    ("session_claim", ["session", "test-project"]),
    ("session_release", ["session", "test-project"]),
    ("session_addresses", []),
    ("watch_claim", ["test-seat", "nonce", "test", "/test", ["test-seat"]]),
    ("watch_beat", ["test-seat", "nonce"]),
    ("watch_release", ["test-seat", "nonce"]),
    ("watch_status", ["test-seat"]),
])
async def test_primary_only_client_methods_never_reach_standby(bridge, respx_mock, method, arguments):
    primary = respx_mock.route(host="primary.example.org").mock(
        side_effect=httpx.ConnectError("offline"),
    )
    standby = respx_mock.route(host="standby.example.org").respond(json=snapshot())
    with pytest.raises(PrimaryUnreachable, match="^primary unreachable$"):
        await getattr(bridge, method)(*arguments)
    assert primary.call_count == 2
    assert standby.call_count == 0


async def test_unconfigured_client_preserves_primary_retry_and_error(respx_mock, monkeypatch):
    monkeypatch.setattr(client_module, "asyncio", SimpleNamespace(sleep=AsyncMock()))
    primary = respx_mock.route(host="primary.example.org").mock(
        side_effect=httpx.ConnectError("connection refused"),
    )
    standby = respx_mock.route(host="standby.example.org").respond(json=snapshot(**GET_RESULT))
    client = MemoryClient(PRIMARY)
    try:
        assert not client.standby_configured
        with pytest.raises(httpx.ConnectError, match="connection refused"):
            await client.get("sample", "fleet", "shared", "global")
        assert primary.call_count == 2
        assert primary.calls.last.request.extensions["timeout"]["connect"] == 30.0
        assert standby.call_count == 0
    finally:
        await client.close()


@pytest.mark.parametrize("url", [
    "http://localhost:8920", "http://127.0.0.1:8920", "http://[::1]:8920",
    "http://backup.example.ts.net", "http://100.64.0.0:8920", STANDBY,
])
async def test_standby_url_accepts_https_and_allowed_http_hosts(url, respx_mock, monkeypatch):
    monkeypatch.setattr(client_module, "asyncio", SimpleNamespace(sleep=AsyncMock()))
    respx_mock.post(PRIMARY + "/memory/get").mock(side_effect=httpx.ConnectError("offline"))
    route = respx_mock.post(url + "/memory/get").respond(json=snapshot(**GET_RESULT))
    client = MemoryClient(PRIMARY, "test-token", standby_url=url)
    try:
        assert await client.get("sample", "fleet", "shared", "global") == snapshot(**GET_RESULT)
        assert route.call_count == 1
        assert client.standby_warning is None
    finally:
        await client.close()


@pytest.mark.parametrize("url", [
    "http://standby.example.org", "http://100.128.0.1",
    "http://backup.example.ts.net.example.org", "http://localhost@standby.example.org",
    "ftp://standby.example.org", "https:/standby.example.org",
])
async def test_invalid_standby_url_disables_fallback_and_warns_once(
    url, respx_mock, monkeypatch, caplog,
):
    monkeypatch.setattr(client_module, "asyncio", SimpleNamespace(sleep=AsyncMock()))
    primary = respx_mock.get(PRIMARY + "/health").mock(side_effect=httpx.ConnectError("offline"))
    client = MemoryClient(PRIMARY, "test-token", standby_url=url)
    monkeypatch.setattr(server, "_client", client)
    monkeypatch.setattr(server, "_watcher_attach_command", lambda: None)
    monkeypatch.setattr(server, "_project_rename_line", AsyncMock(return_value=None))
    try:
        assert not client.standby_configured
        assert "Standby fallback disabled" in await server.memory_status()
        assert all(call.request.url.host == "primary.example.org" for call in respx_mock.calls)
        primary.respond(json={"status": "ok"})
        assert "Standby fallback disabled" in await server.memory_status()
        warnings = [record.getMessage() for record in caplog.records
                    if "Standby fallback disabled" in record.getMessage()]
        assert len(warnings) == 1
        assert url not in warnings[0]
    finally:
        await client.close()


def test_standby_url_defaults_off_and_accepts_bridge_env_and_identity_file(monkeypatch, tmp_path):
    monkeypatch.delenv("ENGRAM_STANDBY_API_URL", raising=False)
    identity_file = tmp_path / "identity"
    assert Settings(_env_file=None).engram_standby_api_url == ""
    identity_file.write_text(f"ENGRAM_STANDBY_API_URL={STANDBY}\n")
    assert Settings(_env_file=identity_file).engram_standby_api_url == STANDBY
    monkeypatch.setenv("ENGRAM_STANDBY_API_URL", "http://override.example.org")
    assert Settings(_env_file=identity_file).engram_standby_api_url == "http://override.example.org"
