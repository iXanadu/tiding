import json

import httpx
import pytest


async def test_store(mock_api, client):
    mock_api.post("/memory/set").mock(
        return_value=httpx.Response(200, json={"status": "ok", "key": "test-key"})
    )
    result = await client.store(
        key="test-key",
        value="test value",
        namespace="claude-code",
        scope="machine",
        user_id="testhost",
    )
    assert result == {"status": "ok", "key": "test-key"}


async def test_store_surfaces_raw_token_refusal(mock_api, client):
    guidance = "Store a reference to where the token lives instead of the raw token."
    mock_api.post("/memory/set").mock(
        return_value=httpx.Response(
            422, json={"detail": {"code": "raw_token_refused", "message": guidance}},
        ),
    )
    with pytest.raises(httpx.HTTPStatusError) as error:
        await client.store(
            key="example", value="example text", namespace="claude-code",
            scope="machine", user_id="testhost",
        )
    assert str(error.value) == f"422: raw_token_refused: {guidance}"


async def test_get_found(mock_api, client):
    mock_api.post("/memory/get").mock(
        return_value=httpx.Response(
            200,
            json={
                "status": "ok",
                "memory": {
                    "namespace": "claude-code",
                    "key": "test-key",
                    "value": "test value",
                    "scope": "machine",
                    "user_id": "testhost",
                    "tags": "test",
                    "tags_search": "",
                },
            },
        )
    )
    result = await client.get(
        key="test-key",
        namespace="claude-code",
        scope="machine",
        user_id="testhost",
    )
    assert result["status"] == "ok"
    assert result["memory"]["value"] == "test value"
    assert result["memory"]["namespace"] == "claude-code"


async def test_get_not_found(mock_api, client):
    mock_api.post("/memory/get").mock(
        return_value=httpx.Response(200, json={"status": "not_found", "memory": None})
    )
    result = await client.get(
        key="missing",
        namespace="claude-code",
        scope="machine",
        user_id="testhost",
    )
    assert result["status"] == "not_found"


async def test_search(mock_api, client):
    mock_api.post("/memory/search").mock(
        return_value=httpx.Response(
            200,
            json={
                "status": "ok",
                "results": [
                    {
                        "namespace": "claude-code",
                        "key": "color",
                        "value": "blue",
                        "scope": "machine",
                        "tags": "pref",
                        "tags_search": "",
                        "score": 0.85,
                    }
                ],
            },
        )
    )
    result = await client.search(
        query="favorite color",
        namespace="claude-code",
        scope="machine",
        user_id="testhost",
    )
    assert result["status"] == "ok"
    assert len(result["results"]) == 1
    assert result["results"][0]["score"] == 0.85


async def test_forget(mock_api, client):
    mock_api.post("/memory/forget").mock(
        return_value=httpx.Response(200, json={"status": "ok", "key": "test-key"})
    )
    result = await client.forget(
        key="test-key",
        namespace="claude-code",
        scope="machine",
        user_id="testhost",
    )
    assert result["status"] == "ok"


async def test_health(mock_api, client):
    mock_api.get("/health").mock(
        return_value=httpx.Response(
            200,
            json={"status": "ok", "checks": {"postgres": True, "embeddings": True}},
        )
    )
    result = await client.health()
    assert result["status"] == "ok"
    assert result["checks"]["postgres"] is True


async def test_whoami(mock_api, client):
    mock_api.get("/whoami").mock(
        return_value=httpx.Response(
            200,
            json={
                "id": "00000000-0000-0000-0000-000000000000",
                "name": "owner",
                "type": "human",
                "is_admin": True,
                "has_token": True,
                "has_password": False,
                "read_namespaces": ["*"],
                "write_namespaces": ["*"],
                "active": True,
                "created_at": "2026-01-01T00:00:00+00:00",
            },
        )
    )
    result = await client.whoami()
    assert result["name"] == "owner"
    assert result["is_admin"] is True


async def test_store_with_project(mock_api, client):
    captured: dict = {}

    def _capture(request):
        import json as _json
        captured.update(_json.loads(request.content))
        return httpx.Response(200, json={"status": "ok", "key": "k"})

    mock_api.post("/memory/set").mock(side_effect=_capture)
    await client.store(
        key="k",
        value="v",
        namespace="claude-code",
        scope="project",
        user_id="owner",
        project="engram",
    )
    assert captured["project"] == "engram"
    assert captured["user_id"] == "owner"


def test_provenance_uses_anchor_when_project_dir_omitted(monkeypatch):
    # D-1: an omitted project_dir must report the session's real project (via
    # the startup-cwd anchor), not collapse to admin/empty.
    import engram_mcp.client as client_mod
    import engram_mcp.identity as identity
    from engram_mcp.client import MemoryClient

    monkeypatch.setattr(identity, "_STARTUP_CWD", "/Users/dev/projects/ProjBeta")
    monkeypatch.setattr(
        client_mod,
        "derive_project_name",
        lambda d: "projbeta" if d == "/Users/dev/projects/ProjBeta" else "admin",
    )
    c = MemoryClient("http://localhost:8920")
    headers = c._provenance_headers(None)
    assert headers["X-Engram-Project"] == "projbeta"
    assert headers["X-Engram-Cwd"] == "/Users/dev/projects/ProjBeta"


def test_provenance_explicit_project_dir_still_wins(monkeypatch):
    import engram_mcp.client as client_mod
    import engram_mcp.identity as identity
    from engram_mcp.client import MemoryClient

    monkeypatch.setattr(identity, "_STARTUP_CWD", "/Users/dev/projects/ProjBeta")
    monkeypatch.setattr(
        client_mod,
        "derive_project_name",
        lambda d: (d or "").rsplit("/", 1)[-1].lower() or "admin",
    )
    c = MemoryClient("http://localhost:8920")
    headers = c._provenance_headers("/Users/dev/projects/engram")
    assert headers["X-Engram-Project"] == "engram"
    assert headers["X-Engram-Cwd"] == "/Users/dev/projects/engram"


async def test_seat_header_follows_session_on_tools_and_watcher(mock_api, client, monkeypatch):
    from engram_mcp import identity

    monkeypatch.setattr(identity, "_SESSION_SEAT", None)
    monkeypatch.delenv(identity.INBOX_IDENTITY_ENV, raising=False)
    monkeypatch.setattr(identity, "resolve_inbox_identity", lambda _: None)
    mock_api.route().respond(200, json={})

    await client.namespaces()
    monkeypatch.setenv(identity.INBOX_IDENTITY_ENV, "worker-1@host")
    await client.namespaces()
    monkeypatch.setenv(identity.INBOX_IDENTITY_ENV, "worker-2")
    await client.watch_beat("worker-2", "nonce")
    identity.take_seat("worker-3")
    await client.inbox_wait(["worker-3@host"], watch_nonce="nonce", watch_renewed=lambda: None)

    assert [call.request.headers.get("X-Engram-Seat") for call in mock_api.calls] == [
        None, "worker-1", "worker-2", "worker-3",
    ]


async def test_omitted_provider_on_client_requests(mock_api, client):
    claim = mock_api.post("/session/claim").respond(json={"seat": "example-claude"})
    beat = mock_api.post("/memory/presence").respond(json={"status": "ok"})
    await client.session_claim(session_key="session", project="example")
    await client.presence_update(identity="example-claude", project="example")
    assert [json.loads(route.calls.last.request.content)["provider"] for route in (claim, beat)] == [
        "unknown", "unknown",
    ]


async def test_role_grant_requires_echo_from_old_server(mock_api, client):
    mock_api.post("/session/claim").mock(
        return_value=httpx.Response(200, json={"status": "ok", "seat": "example-seat"})
    )
    with pytest.raises(ValueError, match="role grant"):
        await client.session_claim(
            "slot", "example", session_nonce="process-nonce",
            assigned_role="pm", holder_key_name="pending-child",
        )


async def test_role_history_forwards_cursor_and_filters(mock_api, client):
    route = mock_api.post("/memory/role-history").mock(
        return_value=httpx.Response(200, json={"items": [], "next_cursor": None})
    )
    assert await client.role_history(query="example", cursor="next", limit=3) == {
        "items": [], "next_cursor": None,
    }
    assert json.loads(route.calls.last.request.content) == {
        "query": "example", "cursor": "next", "limit": 3,
    }


class _FlagStream(httpx.AsyncByteStream):
    def __init__(self, chunks=(), error=None):
        self.chunks = chunks
        self.error = error
        self.iterated = False

    async def __aiter__(self):
        self.iterated = True
        for chunk in self.chunks:
            yield chunk
        if self.error is not None:
            raise self.error


@pytest.mark.parametrize("claimed", [False, True])
@pytest.mark.parametrize("code,cut", [
    (403, False), (500, False), (502, True), (503, True), (504, True), (524, True),
    (404, True), (405, True), (401, False), (422, False),
])
async def test_inbox_wait_stream_classifies_status_before_body(
        mock_api, client, claimed, code, cut):
    from engram_mcp.client import is_transient_held_wait_failure

    body = _FlagStream(chunks=(b'{"detail":"truncated"',),
                       error=httpx.RemoteProtocolError("incomplete"))
    mock_api.post("/memory/inbox/wait").mock(
        return_value=httpx.Response(code, stream=body))
    kwargs = {"watch_nonce": "n", "watch_renewed": lambda: None} if claimed else {}
    with pytest.raises(httpx.HTTPStatusError) as err:
        await client.inbox_wait(["engram"], **kwargs)
    assert err.value.response.status_code == code
    assert body.iterated is False
    assert is_transient_held_wait_failure(err.value) is cut
    if claimed:
        assert mock_api.calls.last.request.headers.get("X-Watch-Ack") == "early"
    else:
        assert "X-Watch-Ack" not in mock_api.calls.last.request.headers


@pytest.mark.parametrize("claimed", [False, True])
@pytest.mark.parametrize("code,cut", [(403, False), (500, False), (502, True)])
async def test_inbox_wait_complete_error_status_matches_truncated(
        mock_api, client, claimed, code, cut):
    from engram_mcp.client import is_transient_held_wait_failure

    mock_api.post("/memory/inbox/wait").mock(
        return_value=httpx.Response(code, json={"detail": "complete"}))
    kwargs = {"watch_nonce": "n", "watch_renewed": lambda: None} if claimed else {}
    with pytest.raises(httpx.HTTPStatusError) as err:
        await client.inbox_wait(["engram"], **kwargs)
    assert is_transient_held_wait_failure(err.value) is cut


@pytest.mark.parametrize("claimed", [False, True])
async def test_inbox_wait_connect_proxy_timeout_and_decode_failures(
        mock_api, client, claimed):
    from engram_mcp.client import is_transient_held_wait_failure

    kwargs = {"watch_nonce": "n", "watch_renewed": lambda: None} if claimed else {}
    mock_api.post("/memory/inbox/wait").mock(
        side_effect=httpx.ProxyError("CONNECT failed"))
    with pytest.raises(httpx.ProxyError) as err:
        await client.inbox_wait(["engram"], **kwargs)
    assert is_transient_held_wait_failure(err.value)

    mock_api.post("/memory/inbox/wait").mock(
        side_effect=httpx.ReadTimeout("timed out"))
    with pytest.raises(httpx.TimeoutException) as err:
        await client.inbox_wait(["engram"], **kwargs)
    assert is_transient_held_wait_failure(err.value)

    mock_api.post("/memory/inbox/wait").mock(return_value=httpx.Response(
        200, content=b'{"status":"timeout","messages":[]'))
    with pytest.raises(json.JSONDecodeError) as err:
        await client.inbox_wait(["engram"], **kwargs)
    assert is_transient_held_wait_failure(err.value)

    mock_api.post("/memory/inbox/wait").mock(return_value=httpx.Response(
        200, content=b'{"status":"timeout","x":"\xc3'))
    with pytest.raises(UnicodeDecodeError) as err:
        await client.inbox_wait(["engram"], **kwargs)
    assert is_transient_held_wait_failure(err.value)

    incomplete = _FlagStream(
        chunks=(b'{"status":"timeout","messages":[]',),
        error=httpx.RemoteProtocolError("incomplete chunked read"))
    headers = {"X-Watch-Status": "renewed"} if claimed else {}
    mock_api.post("/memory/inbox/wait").mock(
        return_value=httpx.Response(200, headers=headers, stream=incomplete))
    with pytest.raises(httpx.RemoteProtocolError) as err:
        await client.inbox_wait(["engram"], **kwargs)
    assert is_transient_held_wait_failure(err.value)


async def test_inbox_wait_late_in_band_auth_is_not_a_cut(mock_api, client):
    from engram_mcp.client import is_transient_held_wait_failure

    mock_api.post("/memory/inbox/wait").mock(return_value=httpx.Response(
        200, headers={"X-Watch-Status": "renewed"},
        json={"status_code": 401, "detail": "revoked"}))
    with pytest.raises(httpx.HTTPStatusError) as err:
        await client.inbox_wait(
            ["engram"], watch_nonce="n", watch_renewed=lambda: None)
    assert err.value.response.status_code == 401
    assert not is_transient_held_wait_failure(err.value)
