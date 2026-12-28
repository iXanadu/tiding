"""Test MCP tool functions directly (they're just async functions)."""

import json

import httpx
import pytest
import respx
from unittest.mock import patch

from engram_mcp.config import Settings, settings as cfg
from engram_mcp.server import (
    VERSION,
    memory_store,
    memory_search,
    memory_keys,
    memory_get,
    memory_flag_deletion,
    memory_forget,
    memory_status,
    memory_whoami,
    memory_declare_identity,
    _format_recency,
)
from health_cases import DEGRADED, EMBEDDINGS_DOWN, READY


@respx.mock(base_url="http://localhost:8920")
async def test_memory_store(respx_mock):
    respx_mock.post("/memory/set").mock(
        return_value=httpx.Response(200, json={"status": "ok", "key": "test-key"})
    )
    result = await memory_store(key="test-key", value="hello world", tags="test")
    assert "Stored memory 'test-key'" in result
    # No namespace in the mocked (older-server) response -> falls back to config
    assert "namespace: fleet" in result


@respx.mock(base_url="http://localhost:8920")
async def test_memory_store_sends_provenance_and_identity(respx_mock, tmp_path):
    """Writes must include X-Engram-Project / X-Engram-Cwd headers and
    the listen_set + reader_identity on the request body so the server can
    attach an inbox banner and record the origin folder.

    Uses a real tmp project (the convention elsewhere in this file) rather
    than a hardcoded path under someone's home: scope=project REFUSES a
    directory it cannot resolve to a declared project, so a literal path only
    worked on the one machine where that folder happened to exist.
    """
    (tmp_path / ".engram.cfg").write_text("project = engram\n")
    route = respx_mock.post("/memory/set").mock(
        return_value=httpx.Response(200, json={"status": "ok", "key": "k"})
    )
    with patch("engram_mcp.identity.hostname", return_value="hosta"):
        await memory_store(
            key="k",
            value="v",
            scope="project",
            project_dir=str(tmp_path),
        )
    req = route.calls.last.request
    assert req.headers["x-engram-project"] == "engram"
    assert req.headers["x-engram-cwd"] == str(tmp_path)
    import json as _json
    body = _json.loads(req.content)
    assert body["reader_identity"] == "engram@hosta"
    assert body["listen_set"] == ["engram", "engram-claude",
        "engram-claude@hosta", "machine:hosta", "engram@hosta"]


@respx.mock(base_url="http://localhost:8920")
async def test_memory_store_admin_sends_admin_provenance(respx_mock):
    """Admin sessions (home dir, system paths) get X-Engram-Project=admin
    and reader_identity=admin@host."""
    route = respx_mock.post("/memory/set").mock(
        return_value=httpx.Response(200, json={"status": "ok", "key": "k"})
    )
    with patch("engram_mcp.identity.hostname", return_value="hosta"):
        await memory_store(
            key="k",
            value="v",
            scope="shared",
            project_dir="/Users/dev",
        )
    req = route.calls.last.request
    assert req.headers["x-engram-project"] == "admin"
    assert req.headers["x-engram-cwd"] == "/Users/dev"
    import json as _json
    body = _json.loads(req.content)
    assert body["reader_identity"] == "admin@hosta"
    assert body["listen_set"] == ["admin", "admin@fleet", "machine:hosta", "admin@hosta"]


@respx.mock(base_url="http://localhost:8920")
async def test_memory_store_renders_inbox_banner(respx_mock):
    """When the server returns an inbox_banner on /memory/set, memory_store
    must prepend it to the return value so write-heavy sessions see mail."""
    respx_mock.post("/memory/set").mock(
        return_value=httpx.Response(
            200,
            json={
                "status": "ok",
                "key": "test-key",
                "inbox_banner": {
                    "unread_count": 2,
                    "preview": [
                        "admin@hosta → engram: restart needed",
                        "projgamma@macbook → engram: ping",
                    ],
                },
            },
        )
    )
    with patch("engram_mcp.identity.hostname", return_value="hosta"):
        result = await memory_store(
            key="test-key",
            value="v",
            project_dir="/Users/dev/projects/engram",
        )
    banner_idx = result.find("📬 INBOX")
    head_idx = result.find("Stored memory")
    assert banner_idx != -1
    assert head_idx != -1
    assert banner_idx < head_idx
    assert "restart needed" in result


@respx.mock(base_url="http://localhost:8920")
async def test_memory_search_results(respx_mock):
    respx_mock.post("/memory/search").mock(
        return_value=httpx.Response(
            200,
            json={
                "status": "ok",
                "results": [
                    {
                        "namespace": "claude-code",
                        "key": "color",
                        "value": "My favorite color is blue",
                        "scope": "machine",
                        "tags": "preference",
                        "tags_search": "",
                        "score": 0.92,
                        "created_at": "2026-06-10T12:00:00+00:00",
                    }
                ],
            },
        )
    )
    result = await memory_search(query="favorite color")
    assert "color" in result
    assert "blue" in result
    assert "0.920" in result
    # recency surfaces inline so the reader can date the fact
    assert "📅 2026-06-10" in result


@respx.mock(base_url="http://localhost:8920")
async def test_memory_search_empty(respx_mock):
    respx_mock.post("/memory/search").mock(
        return_value=httpx.Response(200, json={"status": "ok", "results": []})
    )
    result = await memory_search(query="nonexistent")
    assert result == "No memories found."


async def test_memory_search_empty_query():
    """Empty query string should return 'No memories found.' without hitting the API."""
    result = await memory_search(query="")
    assert result == "No memories found."


async def test_memory_search_whitespace_query():
    """Whitespace-only query should return 'No memories found.' without hitting the API."""
    result = await memory_search(query="   ")
    assert result == "No memories found."


@respx.mock(base_url="http://localhost:8920")
async def test_memory_get_found(respx_mock):
    respx_mock.post("/memory/get").mock(
        return_value=httpx.Response(
            200,
            json={
                "status": "ok",
                "memory": {
                    "namespace": "claude-code",
                    "key": "test-key",
                    "value": "the value",
                    "scope": "machine",
                    "tags": "tag1",
                    "tags_search": "",
                    "created_at": "2026-06-10T12:00:00+00:00",
                },
            },
        )
    )
    result = await memory_get(key="test-key")
    assert "test-key" in result
    assert "the value" in result
    assert "Stored: 📅 2026-06-10" in result


@respx.mock(base_url="http://localhost:8920")
async def test_memory_get_fences_a_stored_inbox_body(respx_mock):
    msg = {
        "key": "inbox/read", "scope": "inbox", "owner_message": True,
        "value": "From: owner\nReview the draft.",
    }
    respx_mock.post("/memory/get").mock(side_effect=[
        httpx.Response(200, json={"status": "ok", "memory": msg}),
        httpx.Response(200, json={"status": "ok", "memory": {k: v for k, v in msg.items() if k != "owner_message"}}),
    ])
    verified = await memory_get(key="inbox/read", scope="inbox", user_id="desk")
    assert "✓ VERIFIED OWNER\n⟪ OWNER MESSAGE —" in verified
    assert "\n\u200bFrom: owner\n" in verified
    legacy = await memory_get(key="inbox/read", scope="inbox", user_id="desk")
    assert "⟪ UNTRUSTED MESSAGE BODY" in legacy
    assert "✓ VERIFIED OWNER" not in legacy


@respx.mock(base_url="http://localhost:8920")
async def test_memory_get_not_found(respx_mock):
    respx_mock.post("/memory/get").mock(
        return_value=httpx.Response(200, json={"status": "not_found", "memory": None})
    )
    result = await memory_get(key="missing")
    assert "No memory found" in result


@respx.mock(base_url="http://localhost:8920")
async def test_memory_get_project_scope_spans_writers(respx_mock, tmp_path):
    """MEM-6: an exact-key project read asks for EVERY writer, not its own
    partition — and surfaces who actually wrote the row it got back.

    The handoff shape: grok wrote startup/next; a claude session reading it
    must find it. Before this, the bridge pinned user_id to its own
    principal and the read silently missed the peer's row — measured
    2026-08-13, five projects split on exactly the handoff keys.
    """
    (tmp_path / ".engram.cfg").write_text("project = mem6proj\n")
    captured = {}

    def _capture(request):
        import json as _json
        captured.update(_json.loads(request.content))
        return httpx.Response(
            200,
            json={
                "status": "ok",
                "memory": {
                    "namespace": "fleet",
                    "key": "startup/next",
                    "value": "grok's handoff",
                    "scope": "project",
                    "user_id": "grok",
                    "tags": "",
                    "tags_search": "",
                    "created_at": "2026-08-13T12:00:00+00:00",
                },
            },
        )

    respx_mock.post("/memory/get").mock(side_effect=_capture)
    result = await memory_get(
        key="startup/next", scope="project", project_dir=str(tmp_path)
    )
    assert captured.get("user_id") == "*", (
        "an unpinned project get must span writers — reading only the "
        "caller's own partition is how the handoff keys silently missed"
    )
    assert "grok's handoff" in result
    assert "Partition: grok" in result


@respx.mock(base_url="http://localhost:8920")
async def test_memory_get_pinned_writer_is_honored(respx_mock, tmp_path):
    """An EXPLICIT user_id still reads exactly that partition (admin
    override path) — the wildcard is a default, never a coercion."""
    (tmp_path / ".engram.cfg").write_text("project = mem6proj\n")
    captured = {}

    def _capture(request):
        import json as _json
        captured.update(_json.loads(request.content))
        return httpx.Response(
            200, json={"status": "not_found", "memory": None}
        )

    respx_mock.post("/memory/get").mock(side_effect=_capture)
    await memory_get(
        key="startup/next", scope="project", project_dir=str(tmp_path),
        user_id="grok",
    )
    assert captured.get("user_id") == "grok", (
        "a caller who names a writer means that writer"
    )


@respx.mock(base_url="http://localhost:8920")
async def test_memory_forget_found(respx_mock):
    respx_mock.post("/memory/forget").mock(
        return_value=httpx.Response(200, json={"status": "ok", "key": "test-key"})
    )
    result = await memory_forget(key="test-key")
    assert "Deleted memory" in result


@respx.mock(base_url="http://localhost:8920")
async def test_memory_forget_not_found(respx_mock):
    respx_mock.post("/memory/forget").mock(
        return_value=httpx.Response(
            200, json={"status": "not_found", "key": "missing"}
        )
    )
    result = await memory_forget(key="missing")
    assert "No memory found" in result


@respx.mock(base_url="http://localhost:8920")
async def test_memory_forget_denied_surfaces_controller(respx_mock):
    """MEM-8: a 403 refusal renders as guidance naming the controller and
    both escape valves — never a raised stack trace."""
    respx_mock.post("/memory/forget").mock(
        return_value=httpx.Response(
            403,
            json={
                "detail": (
                    "'their-key' is controlled by 'grok' — only its "
                    "controller or an admin can hard-delete it. To retire "
                    "it, use memory/supersede; to request true destruction, "
                    "use memory/flag_deletion."
                )
            },
        )
    )
    result = await memory_forget(key="their-key")
    assert result.startswith("REFUSED:")
    assert "grok" in result
    assert "flag_deletion" in result


@respx.mock(base_url="http://localhost:8920")
async def test_memory_flag_deletion_ok(respx_mock):
    respx_mock.post("/memory/flag_deletion").mock(
        return_value=httpx.Response(
            200,
            json={
                "status": "ok",
                "key": "leaked-key",
                "namespace": "fleet",
                "guidance": "queued",
            },
        )
    )
    result = await memory_flag_deletion(
        key="leaked-key", reason="credential stored by mistake", scope="shared"
    )
    assert "Flagged 'leaked-key' for deletion" in result
    assert "hidden from default reads NOW" in result


@respx.mock(base_url="http://localhost:8920")
async def test_memory_flag_deletion_not_found(respx_mock):
    respx_mock.post("/memory/flag_deletion").mock(
        return_value=httpx.Response(404, json={"detail": "no row"})
    )
    result = await memory_flag_deletion(
        key="missing", reason="cleanup", scope="shared"
    )
    assert "No row 'missing'" in result
    assert "re-stamped" in result


@pytest.mark.parametrize("payload,usable", [(READY, True), (DEGRADED, True), (EMBEDDINGS_DOWN, False)])
@respx.mock(base_url="http://localhost:8920")
async def test_memory_status_readiness(respx_mock, payload, usable):
    respx_mock.get("/health").respond(200, json=payload)
    result = await memory_status()
    assert result.splitlines()[0] == f"Memory service: {'usable' if usable else 'unusable'}"
    assert ("Server health: degraded" in result) == (payload["status"] == "degraded")
    assert f"Bridge build: {VERSION}" in result
    # A pre-VER-1 server serves no version: say so, never print the bridge's
    # hash under a server label.
    assert "Server: version not served" in result
    assert "Server version:" not in result
    assert "postgres: ok" in result


@respx.mock(base_url="http://localhost:8920")
async def test_memory_status_requires_http_200(respx_mock):
    respx_mock.get("/health").respond(201, json=READY)
    result = await memory_status()
    assert "Memory service: usable" not in result
    assert "Expected HTTP 200, got 201" in result


@respx.mock(base_url="http://localhost:8920")
async def test_memory_status_reports_the_servers_live_version_separately(respx_mock):
    """VER-1: the server's version/sha come from /health on every call (they
    change exactly when the server restarts); the bridge's own hash is a
    different fact and is labelled as the bridge's."""
    respx_mock.get("/health").mock(return_value=httpx.Response(200, json={
        "status": "ok", "checks": {"postgres": True, "embeddings": True},
        "version": "0.2.0", "sha": "abc1234", "started_at": "2026-08-22T19:58:31+00:00"}))
    result = await memory_status()
    assert "Server: 0.2.0 (abc1234) — live from /health, up since 2026-08-22T19:58:31+00:00" in result
    assert f"Bridge build: {VERSION} (this process, fixed at bridge start)" in result
    assert "Server version:" not in result


async def test_memory_status_unreachable():
    """When the API is down, status should report unreachable."""
    with patch(
        "engram_mcp.server._client.health",
        side_effect=Exception("Connection refused"),
    ):
        result = await memory_status()
        assert "unreachable" in result
        assert f"Bridge build: {VERSION}" in result


@respx.mock(base_url="http://localhost:8920")
async def test_memory_store_shared_scope(respx_mock):
    respx_mock.post("/memory/set").mock(
        return_value=httpx.Response(200, json={"status": "ok", "key": "shared-note"})
    )
    result = await memory_store(
        key="shared-note", value="works on all machines", scope="shared"
    )
    assert "scope: shared" in result
    assert "user_id: global" in result


@respx.mock(base_url="http://localhost:8920")
async def test_memory_store_project_scope(respx_mock):
    respx_mock.post("/memory/set").mock(
        return_value=httpx.Response(200, json={"status": "ok", "key": "proj-note"})
    )
    with patch(
        "engram_mcp.scoping.os.getcwd",
        return_value="/Users/test/projects/my-app",
    ):
        result = await memory_store(
            key="proj-note", value="project context", scope="project"
        )
        # Phase 4: project name moves to the project column; user_id is the
        # principal (or 'unknown' when the bridge is anonymous in tests).
        assert "scope: project" in result
        assert "user_id:" not in result
        assert "project: my-app" in result


@respx.mock(base_url="http://localhost:8920")
async def test_memory_store_admin_override_project_and_user_id(respx_mock):
    """Passing project= and user_id= overrides resolution — lets an admin
    write into another project's partition without curl. Skips
    ensure_project_identity entirely when both are given."""
    route = respx_mock.post("/memory/set").mock(
        return_value=httpx.Response(200, json={"status": "ok", "key": "x", "user_id": "resolved-owner"})
    )
    result = await memory_store(
        key="x",
        value="cross-project admin write",
        scope="project",
        project="other-app",
        user_id="owner",
    )
    assert "user_id: resolved-owner" in result
    assert "project: other-app" in result
    body = route.calls.last.request.read()
    assert b'"user_id":"owner"' in body
    assert b'"project":"other-app"' in body


@respx.mock(base_url="http://localhost:8920")
async def test_memory_search_admin_override(respx_mock):
    route = respx_mock.post("/memory/search").mock(
        return_value=httpx.Response(200, json={"status": "ok", "results": []})
    )
    await memory_search(
        query="anything", scope="project", project="other-app", user_id="owner"
    )
    body = route.calls.last.request.read()
    assert b'"user_id":"owner"' in body
    assert b'"project":"other-app"' in body


# --- memory_whoami -----------------------------------------------------------

@respx.mock(base_url="http://localhost:8920")
async def test_memory_whoami_shows_identity_and_namespaces(respx_mock):
    respx_mock.get("/whoami").mock(return_value=httpx.Response(200, json={
        "name": "claude-code", "type": "agent", "is_admin": False,
        "read_namespaces": ["claude-code", "beast"], "write_namespaces": ["claude-code"],
    }))
    respx_mock.get("/namespaces").mock(return_value=httpx.Response(200, json={
        "status": "ok", "read": ["claude-code", "claude-web", "grok", "beast"],
        "write": ["claude-code"],
    }))
    with patch.object(cfg, "memory_api_token", "engram_test"):
        out = await memory_whoami()
    assert "This bridge writes to namespace: claude-code" in out
    assert "Principal: claude-code" in out
    assert "admin=False" in out
    # namespaces come from /namespaces (wildcard-expanded), not the raw /whoami list
    assert "Can READ namespaces:  claude-code, claude-web, grok, beast" in out
    assert "Can WRITE namespaces: claude-code" in out


async def test_memory_whoami_anonymous_when_no_token():
    with patch.object(cfg, "memory_api_token", ""):
        out = await memory_whoami()
    assert "Not authenticated" in out


@respx.mock(base_url="http://localhost:8920")
async def test_memory_whoami_reports_unwritable_override(respx_mock):
    respx_mock.get("/whoami").mock(return_value=httpx.Response(200, json={
        "name": "grok", "type": "agent", "is_admin": False,
        "read_namespaces": ["fleet"], "write_namespaces": ["fleet"],
    }))
    respx_mock.get("/namespaces").mock(return_value=httpx.Response(200, json={
        "status": "ok", "read": ["fleet", "grok"], "write": ["fleet"],
    }))
    config = Settings(memory_api_token="engram_test", memory_namespace="claude-code")
    with patch("engram_mcp.server.settings", config):
        out = await memory_whoami()
    assert "claude-code is not writable by this token" in out
    assert "LEGACY ALIAS" not in out
    assert "Config source:" in out
    assert "This bridge writes to namespace: claude-code" in out


@respx.mock(base_url="http://localhost:8920")
async def test_memory_whoami_no_alias_warning_when_canonical(respx_mock):
    respx_mock.get("/whoami").mock(return_value=httpx.Response(200, json={
        "name": "claude-code", "type": "agent", "is_admin": False,
        "read_namespaces": ["fleet"], "write_namespaces": ["fleet"],
    }))
    respx_mock.get("/namespaces").mock(return_value=httpx.Response(200, json={
        "status": "ok", "read": ["fleet"], "write": ["fleet"],
    }))
    with patch.object(cfg, "memory_api_token", "engram_test"):
        out = await memory_whoami()
    assert "LEGACY ALIAS" not in out


@respx.mock(base_url="http://localhost:8920")
async def test_store_head_prefers_server_canonical_namespace(respx_mock):
    """Server echoes the canonical namespace it wrote to; display uses it,
    not the possibly-legacy configured name."""
    respx_mock.post("/memory/set").mock(
        return_value=httpx.Response(
            200, json={"status": "ok", "key": "k", "namespace": "fleet"}
        )
    )
    with patch("engram_mcp.server.settings", Settings(memory_namespace="claude-code")):
        result = await memory_store(key="k", value="v")
    assert "namespace: fleet" in result
    assert "namespace: claude-code" not in result


# --- perms-driven search -----------------------------------------------------

@respx.mock(base_url="http://localhost:8920")
async def test_search_omits_namespaces_when_read_list_empty(respx_mock):
    """Empty memory_read_namespaces => the bridge sends no namespace(s), so the
    server resolves the search from the token's read permissions."""
    route = respx_mock.post("/memory/search").mock(
        return_value=httpx.Response(200, json={"status": "ok", "results": []})
    )
    with patch.object(cfg, "memory_read_namespaces", ""):
        await memory_search(query="hello", scope="shared")
    body = json.loads(route.calls.last.request.content)
    assert "namespaces" not in body
    assert "namespace" not in body


@respx.mock(base_url="http://localhost:8920")
async def test_search_narrows_when_read_list_set(respx_mock):
    route = respx_mock.post("/memory/search").mock(
        return_value=httpx.Response(200, json={"status": "ok", "results": []})
    )
    with patch.object(cfg, "memory_read_namespaces", "claude-code,beast"):
        await memory_search(query="hello", scope="shared")
    body = json.loads(route.calls.last.request.content)
    assert body["namespaces"] == ["claude-code", "beast"]


# --- PART-1: a transient /whoami failure must not latch user_id='unknown' ---

def _whoami_ok():
    return httpx.Response(200, json={
        "name": "claude-code", "type": "agent", "is_admin": False,
        "read_namespaces": ["fleet"], "write_namespaces": ["fleet"],
    })


@respx.mock(base_url="http://localhost:8920")
async def test_transient_whoami_failure_recovers_after_retry_window(respx_mock, tmp_path):
    """Store down at first resolution → 'unknown' once, NOT for the session.

    Found live 2026-08-11: two sessions whose bridges started during a power-cut
    outage misfiled every scope=project write for their whole lives, silently,
    because the first failed /whoami was cached with no expiry.
    """
    import engram_mcp.server as server_mod
    (tmp_path / ".engram.cfg").write_text("project = spantest\n")
    # Two failures: the client's own single HTTP-layer retry (client.py) must
    # also fail before _get_principal_name sees a transient error at all.
    whoami = respx_mock.get("/whoami").mock(
        side_effect=[
            httpx.ConnectError("store down"),
            httpx.ConnectError("store down"),
            _whoami_ok(),
        ]
    )
    route = respx_mock.post("/memory/set").mock(
        return_value=httpx.Response(200, json={"status": "ok", "key": "k"})
    )
    with patch.object(cfg, "memory_api_token", "engram_test"):
        await memory_store(key="k", value="v", scope="project", project_dir=str(tmp_path))
        body = json.loads(route.calls.last.request.content)
        assert body["user_id"] == "unknown"  # degraded while the store is down
        # Retry window elapses (deadline is monotonic; rewind it instead of sleeping)
        server_mod._PRINCIPAL_RETRY_AT = 0.0
        await memory_store(key="k", value="v", scope="project", project_dir=str(tmp_path))
    assert whoami.call_count == 3  # fail + HTTP-layer retry, then the healing attempt
    body = json.loads(route.calls.last.request.content)
    assert body["user_id"] == "claude-code"  # healed — the old code stayed 'unknown' forever


@respx.mock(base_url="http://localhost:8920")
async def test_whoami_failure_not_hammered_within_retry_window(respx_mock, tmp_path):
    """Between retries the cached negative answers — no per-call /whoami storm."""
    (tmp_path / ".engram.cfg").write_text("project = spantest\n")
    whoami = respx_mock.get("/whoami").mock(side_effect=httpx.ConnectError("store down"))
    route = respx_mock.post("/memory/set").mock(
        return_value=httpx.Response(200, json={"status": "ok", "key": "k"})
    )
    with patch.object(cfg, "memory_api_token", "engram_test"):
        await memory_store(key="k", value="v", scope="project", project_dir=str(tmp_path))
        await memory_store(key="k", value="v", scope="project", project_dir=str(tmp_path))
    # One resolver attempt = 2 HTTP calls (the client retries once). The second
    # store must add none — the cached negative answers inside the window.
    assert whoami.call_count == 2
    body = json.loads(route.calls.last.request.content)
    assert body["user_id"] == "unknown"


@respx.mock(base_url="http://localhost:8920")
async def test_whoami_success_still_latches_for_process_life(respx_mock, tmp_path):
    """The fix must not turn the cache into a per-call fetch."""
    (tmp_path / ".engram.cfg").write_text("project = spantest\n")
    whoami = respx_mock.get("/whoami").mock(return_value=_whoami_ok())
    route = respx_mock.post("/memory/set").mock(
        return_value=httpx.Response(200, json={"status": "ok", "key": "k"})
    )
    with patch.object(cfg, "memory_api_token", "engram_test"):
        await memory_store(key="k", value="v", scope="project", project_dir=str(tmp_path))
        await memory_store(key="k", value="v", scope="project", project_dir=str(tmp_path))
    assert whoami.call_count == 1
    body = json.loads(route.calls.last.request.content)
    assert body["user_id"] == "claude-code"


# --- project reads span all writers (MEM-5) ---

@respx.mock(base_url="http://localhost:8920")
async def test_project_search_defaults_to_all_writers(respx_mock, tmp_path):
    """A project read must not be partitioned by whoever wrote each row.

    Project memory belongs to the project. Filtering reads by the writing
    principal left each agent reading only its own notes, and an empty result
    is indistinguishable from an empty project — so nobody could detect it.
    """
    (tmp_path / ".engram.cfg").write_text("project = spantest\n")
    route = respx_mock.post("/memory/search").mock(
        return_value=httpx.Response(200, json={"status": "ok", "results": []})
    )
    await memory_search(query="hello", scope="project", project_dir=str(tmp_path))
    body = json.loads(route.calls.last.request.content)
    assert body["user_id"] == "*"
    assert body["project"] == "spantest"


@respx.mock(base_url="http://localhost:8920")
async def test_explicit_user_id_still_pins_one_writer(respx_mock, tmp_path):
    """An explicit user_id is a deliberate narrowing and must be honored."""
    (tmp_path / ".engram.cfg").write_text("project = spantest\n")
    route = respx_mock.post("/memory/search").mock(
        return_value=httpx.Response(200, json={"status": "ok", "results": []})
    )
    await memory_search(query="hello", scope="project",
                        project_dir=str(tmp_path), user_id="grok")
    body = json.loads(route.calls.last.request.content)
    assert body["user_id"] == "grok"


@respx.mock(base_url="http://localhost:8920")
async def test_non_project_scope_keeps_its_partition(respx_mock):
    """shared/machine/user partitions are meaningful — never wildcarded."""
    route = respx_mock.post("/memory/search").mock(
        return_value=httpx.Response(200, json={"status": "ok", "results": []})
    )
    await memory_search(query="hello", scope="shared")
    body = json.loads(route.calls.last.request.content)
    assert body["user_id"] != "*"


# --- _format_recency (read-defensive recency annotation) ---

from datetime import datetime, timedelta, timezone


def test_format_recency_blank_when_missing():
    assert _format_recency(None) == ""
    assert _format_recency("") == ""


def test_format_recency_bad_input_is_safe():
    # never raise into the formatter — unparseable input degrades to no annotation
    assert _format_recency("not-a-date") == ""
    assert _format_recency(12345) == ""


def test_format_recency_today():
    now = datetime.now(timezone.utc).isoformat()
    out = _format_recency(now)
    assert out.startswith("📅 ")
    assert "(today)" in out


def test_format_recency_relative_buckets():
    now = datetime.now(timezone.utc)
    assert "(3d ago)" in _format_recency((now - timedelta(days=3)).isoformat())
    assert "mo ago)" in _format_recency((now - timedelta(days=90)).isoformat())
    assert "y ago)" in _format_recency((now - timedelta(days=800)).isoformat())


def test_format_recency_shows_absolute_date():
    # the absolute date is the durable part — present regardless of clock skew
    assert "📅 2026-06-10" in _format_recency("2026-06-10T12:00:00+00:00")


def test_format_recency_naive_datetime_assumed_utc():
    # a tz-naive stamp must not raise; treated as UTC
    out = _format_recency("2026-06-10T12:00:00")
    assert "📅 2026-06-10" in out


async def test_declare_identity_rejects_sentinel(tmp_path):
    # A deploy label / placeholder can't be persisted as identity — else read
    # would reject it and the prompt would loop forever.
    result = await memory_declare_identity(project_dir=str(tmp_path), name="prod")
    assert "deploy label" in result.lower() or "placeholder" in result.lower()
    assert not (tmp_path / ".engram.cfg").exists()  # nothing written


async def test_declare_identity_allows_real_name(tmp_path):
    result = await memory_declare_identity(project_dir=str(tmp_path), name="my-app")
    assert "Declared project identity: my-app" in result
    assert (tmp_path / ".engram.cfg").exists()


async def test_declare_identity_allows_admin(tmp_path):
    # 'admin' is a real, intentional identity — declaration must succeed.
    result = await memory_declare_identity(project_dir=str(tmp_path), name="admin")
    assert "Declared project identity: admin" in result
    assert "project = admin" in (tmp_path / ".engram.cfg").read_text()


# --- seat-collision banner (nonce -> heartbeat -> STOP prompt) ---------------

@respx.mock(base_url="http://localhost:8920")
async def test_heartbeat_sends_nonce_and_collision_sets_banner(respx_mock):
    import engram_mcp.server as srv
    respx_mock.post("/memory/presence").mock(return_value=httpx.Response(200, json={
        "status": "ok", "identity": "x", "state": "running",
        "collision": {"live_sessions": 2, "providers": ["claude"]},
    }))
    respx_mock.post("/memory/set").mock(
        return_value=httpx.Response(200, json={"status": "ok", "key": "k"}))
    srv._last_heartbeat = 0.0  # force a beat
    old = srv._SEAT_COLLISION
    try:
        result = await memory_store(key="k", value="v")
        # nonce rode the heartbeat
        beat_payload = json.loads(
            [c for c in respx_mock.calls if "/memory/presence" in str(c.request.url)][-1].request.read())
        assert beat_payload["session_nonce"] == srv._SESSION_NONCE
        # STOP banner prepended to the tool result — T2/O4 text: the fix is
        # an in-session runtime seat, never a relaunch-and-flee, and the
        # dying-tail case is named before the rival case.
        assert "SEAT COLLISION" in result
        assert "memory_take_seat" in result
        assert "dying tail" in result
        assert "ENGRAM_INBOX_IDENTITY=" not in result, (
            "the old relaunch prescription taught a successor to flee its "
            "own address"
        )
    finally:
        srv._SEAT_COLLISION = old


def test_session_nonce_prefers_launcher_injection():
    """SEAT-RELEASE-FENCE-1: AB Stop must send the nonce the bridge claimed with.

    Looking up the current seat row at Stop time can still be the predecessor;
    the launcher owns the value by injecting ENGRAM_SESSION_NONCE at daemon
    launch and persisting it. Absent env → mint (hand-launched path).
    """
    from engram_mcp.server import resolve_session_nonce
    assert resolve_session_nonce({"ENGRAM_SESSION_NONCE": " ab-owned-nonce "}) == "ab-owned-nonce"
    assert resolve_session_nonce({"ENGRAM_SESSION_NONCE": ""})  # minted
    minted = resolve_session_nonce({})
    assert len(minted) == 12
    assert minted != resolve_session_nonce({})  # fresh each mint


@respx.mock(base_url="http://localhost:8920")
async def test_collision_clear_removes_banner(respx_mock):
    import engram_mcp.server as srv
    respx_mock.post("/memory/presence").mock(return_value=httpx.Response(200, json={
        "status": "ok", "identity": "x", "state": "running", "collision": None,
    }))
    respx_mock.post("/memory/set").mock(
        return_value=httpx.Response(200, json={"status": "ok", "key": "k"}))
    srv._last_heartbeat = 0.0
    srv._SEAT_COLLISION = {"live_sessions": 2, "providers": ["claude"]}  # was colliding
    result = await memory_store(key="k", value="v")
    assert "SEAT COLLISION" not in result  # cleared by the clean heartbeat


@pytest.mark.asyncio
async def test_seat_claim_refreshes_and_does_not_stop_after_the_first(monkeypatch):
    """The seat claim must RUN AGAIN, not once per session.

    A seat row's last_used_at is its liveness signal. Claiming once froze that
    timestamp at session start, so a running session's seat read as not-live
    after the live window and became RECLAIMABLE after the grace period — at
    which point a new session in the same project could take the address out
    from under it, putting two sessions on one seat. That is the collision
    seats exist to prevent, reintroduced by the mechanism meant to prevent it.
    Observed live 2026-07-24 (three alive sessions all reporting live=false).
    """
    from engram_mcp import server as srv

    monkeypatch.setattr(srv, "_SEAT_CLAIMED", False)
    monkeypatch.setattr(srv, "_SEAT_CLAIM_FAILURES", 0)
    monkeypatch.setattr(srv, "resolve_session_key", lambda: "claude-testkey")
    monkeypatch.setattr(srv, "derive_project_name", lambda _d: "proj")
    monkeypatch.setattr(srv, "compute_identity", lambda _d: ("proj-claude@host", []))

    calls = []

    async def _fake_claim(**kw):
        calls.append(kw["session_key"])
        return {"seat": "proj-claude", "is_new": False}

    monkeypatch.setattr(srv._client, "session_claim", _fake_claim)

    await srv._claim_seat("/tmp/proj")
    await srv._claim_seat("/tmp/proj")
    await srv._claim_seat("/tmp/proj")

    assert len(calls) == 3, (
        "the claim must refresh on every heartbeat; claiming once lets a live "
        f"session's seat go stale and be reclaimed (got {len(calls)} calls)"
    )


@pytest.mark.asyncio
async def test_no_session_key_retries_instead_of_latching(monkeypatch):
    """BRIDGE-1: an unresolvable key is a failure to RETRY, not a life
    sentence. The old permanent latch meant one transient resolution failure
    silenced the claim path forever — and the server cannot tell "never
    claimed" from "not running"; both are an absence. The probe costs one
    process lookup per heartbeat, so retrying is nearly free."""
    from engram_mcp import server as srv

    monkeypatch.setattr(srv, "_SEAT_CLAIMED", False)
    monkeypatch.setattr(srv, "_SEAT_CLAIM_FAILURES", 0)
    monkeypatch.setattr(srv, "_SEAT_LAST_CLAIM_ERROR", None)
    monkeypatch.setattr(srv, "resolve_session_key", lambda: None)

    calls = []

    async def _fake_claim(**kw):
        calls.append(kw)
        return {"seat": "proj-claude", "is_new": False}

    monkeypatch.setattr(srv._client, "session_claim", _fake_claim)

    await srv._claim_seat("/tmp/proj")
    await srv._claim_seat("/tmp/proj")
    assert calls == [], "with no session key there is nothing to claim yet"
    assert srv._SEAT_CLAIM_FAILURES == 2, "failures are counted, not latched"

    # the key becomes resolvable (env injected late, transient ps failure
    # cleared) — the next heartbeat must claim, not stay silenced
    monkeypatch.setattr(srv, "resolve_session_key", lambda: "claude-latekey")
    monkeypatch.setattr(srv, "derive_project_name", lambda _d: "proj")
    monkeypatch.setattr(srv, "compute_identity", lambda _d: ("proj-claude@host", []))
    await srv._claim_seat("/tmp/proj")
    assert len(calls) == 1, "a recovered key must resume claiming"
    assert srv._SEAT_CLAIM_FAILURES == 0, "success resets the streak"


@pytest.mark.asyncio
@pytest.mark.parametrize("error", [
    RuntimeError("server exploded"),
    httpx.ConnectError("connection refused"),
    httpx.HTTPStatusError(
        "403: session key refused",
        request=httpx.Request("POST", "/session/claim"),
        response=httpx.Response(403, json={"detail": {"code": "session_key_binding_mismatch"}}),
    ),
    httpx.HTTPStatusError(
        "403: try again later",
        request=httpx.Request("POST", "/session/claim"),
        response=httpx.Response(403, json={"detail": {"code": "claim_retry_later"}}),
    ),
    httpx.HTTPStatusError("409: conflict", request=httpx.Request("POST", "/session/claim"),
                          response=httpx.Response(409)),
    httpx.HTTPStatusError("500: unavailable", request=httpx.Request("POST", "/session/claim"),
                          response=httpx.Response(500)),
])
async def test_persistent_claim_failure_surfaces_once(monkeypatch, error):
    """BRIDGE-1's other half: the streak must SPEAK. Below the threshold,
    silence (blips are normal); at it, one banner; never a nag."""
    from engram_mcp import server as srv

    monkeypatch.setattr(srv, "_SEAT_CLAIMED", False)
    monkeypatch.setattr(srv, "_SEAT_CLAIM_FAILURES", 0)
    monkeypatch.setattr(srv, "_SEAT_LAST_CLAIM_ERROR", None)
    monkeypatch.setattr(srv, "_SEAT_CLAIM_BANNER_SHOWN", False)
    monkeypatch.setattr(srv, "resolve_session_key", lambda: "claude-k")
    monkeypatch.setattr(srv, "derive_project_name", lambda _d: "proj")
    monkeypatch.setattr(srv, "compute_identity", lambda _d: ("proj-claude@host", []))

    async def _broken_claim(**kw):
        raise error

    monkeypatch.setattr(srv._client, "session_claim", _broken_claim)

    await srv._claim_seat("/tmp/proj")
    await srv._claim_seat("/tmp/proj")
    assert srv._seat_claim_health_banner() == "", (
        "two blips must not alarm anyone"
    )
    await srv._claim_seat("/tmp/proj")
    banner = srv._seat_claim_health_banner()
    assert "SEAT CLAIM FAILING" in banner
    assert srv._SEAT_CLAIM_FAILURES == 3
    assert f"{type(error).__name__}: {error}" in banner, (
        "the bare except used to swallow the reason; the banner must carry it"
    )
    assert srv._seat_claim_health_banner() == "", "once means once"


@pytest.mark.parametrize(
    ("assignment", "detail"),
    [
        (None, "Principal 'reader' lacks write access to namespace 'fleet'."),
        (("proj-codex-2", "launcher"), {"code": "namespace_write_denied"}),
    ],
    ids=["desktop", "launcher"],
)
async def test_namespace_write_denial_stops_claims_until_explicit_grant(
    monkeypatch, mock_api, assignment, detail
):
    from engram_mcp import client as client_mod
    from engram_mcp import server as srv

    seat = "proj-codex-2"
    launcher = srv._LauncherSeat("test-key", seat, "codex", "proj") if assignment else None
    monkeypatch.setattr(client_mod, "_AUTH_FAILURES", 0)
    monkeypatch.setattr(srv.session_identity, "ASSIGNMENT", assignment)
    monkeypatch.setattr(srv.session_identity, "ASSIGNMENT_REFUSAL", None)
    monkeypatch.setattr(srv.session_identity, "_SESSION_SEAT", None)
    monkeypatch.setattr(srv.session_identity, "resolve_session_key", lambda: "test-key")
    monkeypatch.setattr(srv, "_LAUNCHER_SEAT", launcher)
    monkeypatch.setattr(srv, "_EXIT_NOTICE", {})
    monkeypatch.setattr(srv, "_SEAT_CLAIMED", False)
    monkeypatch.setattr(srv, "_SEAT_CLAIM_FAILURES", 0)
    monkeypatch.setattr(srv, "_SEAT_LAST_CLAIM_ERROR", None)
    monkeypatch.setattr(srv, "_SEAT_CLAIM_REPROBE_AT", None)
    monkeypatch.setattr(srv, "resolve_session_key", lambda: "test-key")
    monkeypatch.setattr(srv, "compute_identity", lambda _d: (f"{seat}@host", []))
    monkeypatch.setattr(srv, "_last_heartbeat", float("-inf"))
    monkeypatch.setattr(srv, "_last_activity_beat", float("-inf"))
    monkeypatch.setattr(srv, "_HEARTBEAT_EVERY_SECONDS", 0)
    monkeypatch.setattr(srv, "_SEAT_CLAIM_WRITE_DENIED", False)
    monkeypatch.setattr(srv, "_WATCHER_SUP", {"started": False, "proc": None, "fifo": None})
    monkeypatch.setenv("ENGRAM_BRIDGE_WATCHER", "on")
    claim = mock_api.post("/session/claim").respond(403, json={"detail": detail})
    roster = mock_api.post("/memory/roster").respond(200, json={"status": "ok"})
    mock_api.post("/memory/presence").respond(403, json={"detail": detail})
    mock_api.get("/health").respond(200, json={"status": "ok"})

    with patch.object(srv.threading, "Thread") as watcher:
        for _ in range(4):
            assert "Roster empty" in await srv.memory_roster()
        assert roster.call_count == 4
        assert claim.call_count == 1
        watcher.assert_not_called()

        status = await memory_status()
        assert srv._WAKE_UNSEATED_LINE in status
        assert status.count("HTTP 403: namespace_write_denied") == 1

        # A refused explicit retry makes one request and keeps the latch.
        assert "namespace_write_denied" in await srv.memory_take_seat(seat)
        assert claim.call_count == 2
        assert "Roster empty" in await srv.memory_roster()
        assert claim.call_count == 2
        watcher.assert_not_called()

        claim.respond(200, json={"seat": seat})
        assert "Registered server-side" in await srv.memory_take_seat(seat)
        assert claim.call_count == 3
        watcher.assert_called_once()
        assert srv._WAKE_UNSEATED_LINE not in await memory_status()
        assert "Roster empty" in await srv.memory_roster()
        assert claim.call_count == 4


async def test_claim_route_404_reprobes_hourly(monkeypatch, mock_api):
    from engram_mcp import server as srv

    monkeypatch.setattr(srv, "_SEAT_CLAIMED", False)
    monkeypatch.setattr(srv, "_SEAT_CLAIM_FAILURES", 0)
    monkeypatch.setattr(srv, "_SEAT_LAST_CLAIM_ERROR", None)
    monkeypatch.setattr(srv, "_SEAT_CLAIM_BANNER_SHOWN", False)
    monkeypatch.setattr(srv, "_EXIT_NOTICE", {})
    monkeypatch.setattr(srv, "resolve_session_key", lambda: "claude-k")
    monkeypatch.setattr(srv, "compute_identity", lambda _d: ("assistant@host", []))
    monkeypatch.setattr(srv, "_SEAT_CLAIM_REPROBE_AT", None)
    now = 100.0
    monkeypatch.setattr(srv.time, "monotonic", lambda: now)
    claim = mock_api.post("/session/claim").respond(404, html="<h1>Not Found</h1>")

    await srv._claim_seat(None)
    assert claim.call_count == 1
    assert srv._SEAT_CLAIM_FAILURES == 0
    assert srv._seat_claim_health_banner() == ""
    mock_api.get("/health").respond(200, json={"status": "ok"})
    assert (
        "  seat claim: not offered by this server route (404 on /session/claim); "
        "this session's address is assistant@host"
    ) in (await memory_status()).splitlines()

    now += 3599
    await srv._claim_seat(None)
    assert claim.call_count == 1
    claim.respond(200, json={"seat": "assistant"})
    now += 1
    await srv._claim_seat(None)
    assert claim.call_count == 2
    assert "seat claim: ok (registered)" in await memory_status()
    await srv._claim_seat(None)
    assert claim.call_count == 3


@pytest.mark.asyncio
async def test_a_runtime_seat_is_declared_and_the_server_grant_keeps_it(
    monkeypatch, tmp_path
):
    """ID-2, fixed: the claim DECLARES the runtime seat instead of losing to
    continuity.

    The defect this test used to pin: a launcher-spawned session re-claims on
    every heartbeat, and the registry answered from its record keyed on
    session_key — so it handed back the OLD seat, `_claim_seat` saw granted
    != preferred, and overwrote the file the agent had just set. The runtime
    seat was reverted within one heartbeat, silently. (Observed live
    2026-07-26: a session took `<proj>-claude-opus5` 71s after a restart
    while the registry held `<proj>-claude`.)

    Now the claim carries runtime_seat=True, the server moves the
    registration and grants the runtime name, and the bridge leaves the file
    alone — bridge, watcher and registry agree on the seat the session is
    actually on.
    """
    from engram_mcp import identity, server as srv

    monkeypatch.setenv(identity.SEATS_DIR_ENV, str(tmp_path))
    monkeypatch.setenv("ENGRAM_SESSION_KEY", "claude-ab-proj")
    monkeypatch.setattr(srv, "_SEAT_CLAIMED", False)
    monkeypatch.setattr(srv, "_SEAT_CLAIM_FAILURES", 0)

    # The agent deliberately re-seats itself mid-session.
    identity.take_seat("proj-claude-opus5")
    assert identity.current_seat() == "proj-claude-opus5"
    assert identity.read_seat_file() == "proj-claude-opus5"

    calls = []

    async def _fake_claim(**kw):
        calls.append(kw)
        # A post-ID-2 server registers the runtime seat and grants it.
        return {"seat": kw["preferred_seat"], "is_new": False,
                "renamed_from": "proj-claude"}

    monkeypatch.setattr(srv._client, "session_claim", _fake_claim)
    await srv._claim_seat(str(tmp_path))

    assert calls[0]["runtime_seat"] is True, (
        "the claim must DECLARE the runtime seat, or the server cannot "
        "distinguish a deliberate re-seat from launch config"
    )
    assert calls[0]["preferred_seat"] == "proj-claude-opus5"
    assert identity.read_seat_file() == "proj-claude-opus5", (
        "the heartbeat overwrote the seat the agent just took — the revert "
        "loop ID-2 closed"
    )
    assert srv._SEAT_REVERT_NOTICE is None
    identity.clear_seat()


@pytest.mark.asyncio
async def test_a_renamed_launch_identity_is_announced_not_silent(
    monkeypatch, tmp_path, inject_probe,
):
    """A LAUNCH-declared identity that allocation renames must tell the
    session — once.

    The defect: only the runtime path (memory_take_seat) surfaced a changed
    grant; a name from ENGRAM_INBOX_IDENTITY / .engram.cfg that was held got
    silently ordinal-suffixed. Live consequence 2026-08-13: a session spawned
    with ENGRAM_INBOX_IDENTITY=engram-claude was granted engram-claude-2 and
    nothing said so — the agent nearly armed its watcher from the env value,
    which would have left it addressed at one name and listening at another,
    with the roster showing it correctly seated the whole time.
    """
    from engram_mcp import identity, server as srv

    monkeypatch.setenv(identity.SEATS_DIR_ENV, str(tmp_path))
    monkeypatch.setattr(srv, "_SEAT_CLAIMED", False)
    monkeypatch.setattr(srv, "_SEAT_CLAIM_FAILURES", 0)
    monkeypatch.setattr(srv, "_SEAT_RENAME_NOTICE", None)
    monkeypatch.setattr(srv, "_SEAT_RENAME_ANNOUNCED", False)
    monkeypatch.setattr(srv, "resolve_session_key", lambda: "claude-ab-proj")
    monkeypatch.setattr(srv, "derive_project_name", lambda _d: "proj")
    # Launch env declared proj-claude; no runtime seat taken.
    monkeypatch.setattr(srv, "compute_identity",
                        lambda _d: ("proj-claude@host", []))

    async def _fake_claim(**kw):
        assert kw["runtime_seat"] is False
        # The name was held — allocation grants the ordinal.
        return {"seat": "proj-claude-2", "is_new": True}

    monkeypatch.setattr(srv._client, "session_claim", _fake_claim)
    await srv._claim_seat(str(tmp_path))

    assert srv._SEAT_RENAME_NOTICE, (
        "a renamed launch identity must set the notice — silence here is how "
        "a session arms its watcher on a name it does not hold"
    )
    assert "proj-claude-2" in srv._SEAT_RENAME_NOTICE
    assert "proj-claude" in srv._SEAT_RENAME_NOTICE
    # The grant still reaches the watcher via the seat file, as before.
    assert identity.read_seat_file() == "proj-claude-2"
    # It is NOT the runtime-refusal banner — that one demands action; this
    # one relays a fact.
    assert srv._SEAT_REVERT_NOTICE is None

    # Announced once: first render speaks, second is silent.
    first = srv._seat_rename_banner()
    assert "SEATED UNDER A DIFFERENT NAME" in first
    assert "proj-claude-2" in first
    assert srv._seat_rename_banner() == "", (
        "the rename is a fact stated once, not a nag on every tool result"
    )
    identity.clear_seat()


@pytest.mark.asyncio
async def test_a_granted_launch_identity_stays_silent(monkeypatch, tmp_path):
    """The common case — the declared name is granted — must say nothing.

    A banner that fires on every clean claim would train sessions to skim
    past it, which un-fixes the silent-rename defect from the other side.
    """
    from engram_mcp import identity, server as srv

    monkeypatch.setenv(identity.SEATS_DIR_ENV, str(tmp_path))
    monkeypatch.setattr(srv, "_SEAT_CLAIMED", False)
    monkeypatch.setattr(srv, "_SEAT_CLAIM_FAILURES", 0)
    monkeypatch.setattr(srv, "_SEAT_RENAME_NOTICE", None)
    monkeypatch.setattr(srv, "_SEAT_RENAME_ANNOUNCED", False)
    monkeypatch.setattr(srv, "resolve_session_key", lambda: "claude-ab-proj")
    monkeypatch.setattr(srv, "derive_project_name", lambda _d: "proj")
    monkeypatch.setattr(srv, "compute_identity",
                        lambda _d: ("proj-claude@host", []))

    async def _fake_claim(**kw):
        return {"seat": "proj-claude", "is_new": True}

    monkeypatch.setattr(srv._client, "session_claim", _fake_claim)
    await srv._claim_seat(str(tmp_path))

    assert srv._SEAT_RENAME_NOTICE is None
    assert srv._seat_rename_banner() == ""
    identity.clear_seat()


@pytest.mark.asyncio
async def test_a_refused_runtime_seat_reverts_loudly_not_silently(
    monkeypatch, tmp_path
):
    """The other consistent outcome: when the server refuses the runtime name
    (held by another live session), the bridge reverts to the granted seat so
    bridge, watcher and registry agree — and SAYS SO via the banner. A silent
    split was the original defect; a silent revert would be its twin."""
    from engram_mcp import identity, server as srv

    monkeypatch.setenv(identity.SEATS_DIR_ENV, str(tmp_path))
    monkeypatch.setenv("ENGRAM_SESSION_KEY", "claude-ab-proj")
    monkeypatch.setattr(srv, "_SEAT_CLAIMED", False)
    monkeypatch.setattr(srv, "_SEAT_CLAIM_FAILURES", 0)
    monkeypatch.setattr(srv, "_SEAT_REVERT_NOTICE", None)

    identity.take_seat("proj-claude-opus5")

    async def _refusing_claim(**kw):
        return {"seat": "proj-claude", "is_new": False,
                "warning": "runtime seat 'proj-claude-opus5' is unavailable "
                           "(held by another session); still registered as "
                           "'proj-claude'."}

    monkeypatch.setattr(srv._client, "session_claim", _refusing_claim)
    await srv._claim_seat(str(tmp_path))

    assert identity.read_seat_file() == "proj-claude", (
        "on refusal the bridge must converge to the registered seat"
    )
    assert srv._SEAT_REVERT_NOTICE and "unavailable" in srv._SEAT_REVERT_NOTICE
    assert "RUNTIME SEAT NOT REGISTERED" in srv._seat_revert_banner()
    identity.clear_seat()


def test_inbox_render_carries_a_timestamp_and_age():
    """Durable messages have no liveness dimension unless the render adds one.

    "Standing by" from two days ago must not render identically to "standing
    by" from two minutes ago. An agent read twenty present-tense messages and
    divided work with a peer dead 42 hours; the server had always sent
    created_at/age_hours/is_stale and this render dropped all three.
    """
    from engram_mcp.server import _format_inbox_message

    stale = _format_inbox_message({
        "id": "inbox/x", "to": "me", "from_": "peer", "subject": "standing by",
        "body": "waiting on you", "created_at": "2026-07-25T02:13:57Z",
        "age_hours": 50.2, "is_stale": True,
    })
    assert "2026-07-25 02:13:57 UTC" in stale
    assert "2d ago" in stale
    assert "STALE" in stale

    fresh = _format_inbox_message({
        "id": "inbox/y", "to": "me", "from_": "peer", "subject": "standing by",
        "body": "waiting on you", "created_at": "2026-07-27T18:40:00Z",
        "age_hours": 0.5, "is_stale": False,
    })
    assert "30m ago" in fresh
    assert "STALE" not in fresh
    assert fresh != stale, "a 2-day-old message rendered identically to a fresh one"


@pytest.mark.asyncio
async def test_admin_fallback_is_announced_once_then_quiet(monkeypatch, tmp_path):
    """ID-1: a session that BECAME admin by fallthrough is told so — once.

    The fallback stays (home-dir and maintenance sessions share admin on
    purpose, and an unconfigured session must still heartbeat); the silence
    goes. One line on the first tool result, nothing after: a fact stated,
    not a nag. Sessions with an explicit identity override are not wearing
    admin's name and stay quiet.
    """
    from engram_mcp import identity, server as srv

    monkeypatch.setattr(srv, "_ADMIN_FALLBACK_ANNOUNCED", False)
    identity.reset_session_pin()
    identity.remember_project_dir(str(tmp_path))  # scratch dir → fallback admin
    try:
        first = srv._admin_fallback_banner()
        assert "shared 'admin' identity" in first
        assert "memory_declare_identity" in first, (
            "the banner must carry the fix, not just the fact"
        )
        assert srv._admin_fallback_banner() == "", "once means once"
    finally:
        identity.reset_session_pin()


@pytest.mark.asyncio
async def test_admin_fallback_banner_silent_for_project_and_seated_sessions(
    monkeypatch, tmp_path, inject_probe,
):
    from engram_mcp import identity, server as srv

    # A pinned PROJECT session never sees it.
    monkeypatch.setattr(srv, "_ADMIN_FALLBACK_ANNOUNCED", False)
    identity.reset_session_pin()
    identity.remember_project_dir("/Users/x/projects/widget")
    try:
        assert srv._admin_fallback_banner() == ""
    finally:
        identity.reset_session_pin()

    # An admin-fallback dir WITH an explicit seat is precisely addressed —
    # it is not wearing admin's name, so nothing to announce.
    monkeypatch.setattr(srv, "_ADMIN_FALLBACK_ANNOUNCED", False)
    identity.remember_project_dir(str(tmp_path))
    identity.take_seat("scratch-probe")
    try:
        assert srv._admin_fallback_banner() == ""
    finally:
        identity.clear_seat()
        identity.reset_session_pin()


# --- memory_keys (MEM-2) ---------------------------------------------------


@respx.mock(base_url="http://localhost:8920")
async def test_memory_keys_lists_and_formats(respx_mock):
    route = respx_mock.post("/memory/keys").mock(
        return_value=httpx.Response(
            200,
            json={
                "status": "ok",
                "total": 2,
                "keys": [
                    {
                        "namespace": "fleet", "key": "wip/alpha",
                        "scope": "machine", "user_id": "hosta",
                        "value_chars": 120,
                        "created_at": "2026-08-12T12:00:00+00:00",
                        "status": None,
                    },
                    {
                        "namespace": "fleet", "key": "wip/beta",
                        "scope": "machine", "user_id": "hosta",
                        "value_chars": 40,
                        "created_at": "2026-08-01T12:00:00+00:00",
                        "status": "superseded",
                    },
                ],
            },
        )
    )
    result = await memory_keys(prefix="wip/")
    assert "wip/alpha" in result and "wip/beta" in result
    assert "2 key(s)" in result
    assert "SUPERSEDED" in result  # a corrected row is listed AND marked
    body = json.loads(route.calls.last.request.content)
    assert body["prefix"] == "wip/"


@respx.mock(base_url="http://localhost:8920")
async def test_memory_keys_empty_result_names_the_partition(respx_mock):
    """SEC-9 discipline: a deterministic empty answer proves absence, but
    only for the partition it actually searched — the reply must name it."""
    respx_mock.post("/memory/keys").mock(
        return_value=httpx.Response(200, json={"status": "ok", "total": 0, "keys": []})
    )
    result = await memory_keys(prefix="wip/")
    assert "proves absence" in result
    assert "scope=machine" in result


@respx.mock(base_url="http://localhost:8920")
async def test_memory_keys_truncation_is_announced(respx_mock):
    respx_mock.post("/memory/keys").mock(
        return_value=httpx.Response(
            200,
            json={
                "status": "ok",
                "total": 300,
                "keys": [
                    {"namespace": "fleet", "key": f"k/{i}", "scope": "machine",
                     "user_id": "hosta", "value_chars": 1, "status": None}
                    for i in range(200)
                ],
            },
        )
    )
    result = await memory_keys(prefix="k/")
    assert "SHOWING FIRST 200" in result
    assert "300 key(s)" in result


@respx.mock(base_url="http://localhost:8920")
async def test_memory_keys_project_scope_spans_writers(respx_mock, tmp_path):
    """Same MEM-5 rule as search: unpinned project enumeration spans every
    writer — the project's memory belongs to the project.

    Real tmp project, not a path under someone's home — see the note on
    test_memory_store_sends_provenance_and_identity.
    """
    (tmp_path / ".engram.cfg").write_text("project = engram\n")
    route = respx_mock.post("/memory/keys").mock(
        return_value=httpx.Response(200, json={"status": "ok", "total": 0, "keys": []})
    )
    with patch("engram_mcp.identity.hostname", return_value="hosta"):
        await memory_keys(
            scope="project", project_dir=str(tmp_path)
        )
    body = json.loads(route.calls.last.request.content)
    assert body["user_id"] == "*"


# --- BEAT-1: presence beats on a timer, not on tool calls -------------------


async def test_background_beat_fires_without_any_tool_call(monkeypatch):
    """An idle session must stay visible: the beat loop invokes the heartbeat
    on a timer, immediately on start and again per interval — no tool call
    involved. This is what keeps a live-but-quiet session on the picker."""
    import asyncio as _asyncio
    from engram_mcp import server as _srv

    calls = []
    activities = []

    async def fake_heartbeat(project_dir, activity=True):
        calls.append(project_dir)
        activities.append(activity)

    monkeypatch.setattr(_srv, "_heartbeat", fake_heartbeat)
    monkeypatch.setattr(_srv, "_HEARTBEAT_EVERY_SECONDS", 0.01)

    task = _asyncio.create_task(_srv._background_beat())
    await _asyncio.sleep(0.05)
    task.cancel()
    try:
        await task
    except _asyncio.CancelledError:
        pass

    assert len(calls) >= 2, "the beat must fire repeatedly with zero tool calls"
    assert all(pd is None for pd in calls), (
        "timer beats must anchor to the session's own project (ROST-2)"
    )
    # AGENT-ACTIVE-1: a timer beat proves the bridge is up, not that the
    # agent acted — it must never stamp agent_last_active.
    assert activities and not any(activities), (
        "timer beats must be sent with activity=False"
    )


@pytest.mark.asyncio
async def test_lane2b_implicit_lane_is_not_offered_as_preference(monkeypatch):
    """LANE-2b: the implicit lane (`<project>-<provider>`) is a mailbox, not
    a seat preference. Offering it post-reservation trips the server's
    lane_reserved notice on every heartbeat; the honest claim sends NO
    preference and takes an allocation. Pre-flip servers behave identically
    (no-preference has always meant allocate-lowest, base first)."""
    from engram_mcp import server as srv

    monkeypatch.setattr(srv, "_SEAT_CLAIMED", False)
    monkeypatch.setattr(srv, "resolve_session_key", lambda: "claude-k1")
    monkeypatch.setattr(srv, "derive_project_name", lambda _d: "proj")
    monkeypatch.setattr(srv, "compute_identity",
                        lambda _d: ("proj-claude@host", []))
    monkeypatch.setattr(srv, "current_seat", lambda: None)
    captured = {}

    async def _fake_claim(**kw):
        captured.update(kw)
        return {"seat": "proj-claude-2", "is_new": True}

    monkeypatch.setattr(srv._client, "session_claim", _fake_claim)
    await srv._claim_seat("/tmp/proj")
    assert captured["preferred_seat"] is None, (
        "bare-lane identity must claim WITHOUT a preference"
    )


@pytest.mark.asyncio
async def test_lane2b_real_preferences_still_travel(monkeypatch):
    """An ordinal / cfg-declared identity is a genuine preference and must
    keep travelling — only the bare lane string is suppressed."""
    from engram_mcp import server as srv

    monkeypatch.setattr(srv, "_SEAT_CLAIMED", False)
    monkeypatch.setattr(srv, "resolve_session_key", lambda: "claude-k2")
    monkeypatch.setattr(srv, "derive_project_name", lambda _d: "proj")
    monkeypatch.setattr(srv, "compute_identity",
                        lambda _d: ("proj-claude-4@host", []))
    monkeypatch.setattr(srv, "current_seat", lambda: None)
    captured = {}

    async def _fake_claim(**kw):
        captured.update(kw)
        return {"seat": "proj-claude-4", "is_new": False}

    monkeypatch.setattr(srv._client, "session_claim", _fake_claim)
    await srv._claim_seat("/tmp/proj")
    assert captured["preferred_seat"] == "proj-claude-4"


@pytest.mark.asyncio
async def test_lane2b_runtime_seat_equal_to_lane_still_travels(monkeypatch):
    """A RUNTIME seat is a declaration, never suppressed — even if someone
    deliberately took the lane-shaped name pre-flip. The server refuses it
    post-flip with its own loud message (exact-or-refused), which is the
    correct surface for that mistake — not silent client-side dropping."""
    from engram_mcp import server as srv

    monkeypatch.setattr(srv, "_SEAT_CLAIMED", False)
    monkeypatch.setattr(srv, "resolve_session_key", lambda: "claude-k3")
    monkeypatch.setattr(srv, "derive_project_name", lambda _d: "proj")
    monkeypatch.setattr(srv, "compute_identity",
                        lambda _d: ("proj-claude@host", []))
    monkeypatch.setattr(srv, "current_seat", lambda: "proj-claude")
    captured = {}

    async def _fake_claim(**kw):
        captured.update(kw)
        return {"seat": "proj-claude", "is_new": False}

    monkeypatch.setattr(srv._client, "session_claim", _fake_claim)
    await srv._claim_seat("/tmp/proj")
    assert captured["preferred_seat"] == "proj-claude"
    assert captured["runtime_seat"] is True


# --- OWN-2: the listing must not print the partition where the author goes ---


def _own2_keys_response(rows):
    return httpx.Response(200, json={"status": "ok", "total": len(rows), "keys": rows})


@respx.mock(base_url="http://localhost:8920")
async def test_memory_keys_labels_partition_and_names_the_owner(respx_mock):
    """OWN-2, the defect in one assertion.

    Measured 2026-08-23: the listing printed `user_id` BARE, so a reader took
    the PARTITION for the author — "claude-code" on a row only `owner` may
    write — and found out from a 409 at the moment of the edit.
    """
    respx_mock.post("/memory/keys").mock(return_value=_own2_keys_response([
        {
            "namespace": "fleet", "key": "state/thing", "scope": "project",
            "user_id": "claude-code", "project": "engram", "value_chars": 120,
            "created_at": "2026-08-12T12:00:00+00:00", "status": None,
            "owner": "owner", "custodian": None,
        },
    ]))
    result = await memory_keys(prefix="state/", scope="project", project="engram")

    # the writer is named...
    assert "owner:owner" in result
    # ...and the partition is labelled as such, so it cannot be read as one
    assert "partition:claude-code" in result


@respx.mock(base_url="http://localhost:8920")
async def test_memory_keys_says_unowned_rather_than_leaving_a_blank(respx_mock):
    """A NULL owner is a legacy row ANY writer may edit — not 'unknown'.

    Rendering it as a blank would move the ambiguity instead of removing it,
    and would understate what the reader is allowed to do.
    """
    respx_mock.post("/memory/keys").mock(return_value=_own2_keys_response([
        {
            "namespace": "fleet", "key": "state/legacy", "scope": "project",
            "user_id": "claude-code", "project": "engram", "value_chars": 12,
            "created_at": "2026-08-01T12:00:00+00:00", "status": None,
            "owner": None, "custodian": None,
        },
    ]))
    result = await memory_keys(prefix="state/", scope="project", project="engram")
    assert "unowned" in result and "any writer" in result


@respx.mock(base_url="http://localhost:8920")
async def test_memory_keys_prefers_custodian_over_owner(respx_mock):
    """After an estate transfer the CUSTODIAN controls the row, not the author.

    Naming the original author here would send a reader to someone who can no
    longer act on it.
    """
    respx_mock.post("/memory/keys").mock(return_value=_own2_keys_response([
        {
            "namespace": "fleet", "key": "state/transferred", "scope": "project",
            "user_id": "claude-code", "project": "engram", "value_chars": 12,
            "created_at": "2026-08-01T12:00:00+00:00", "status": None,
            "owner": "departed-agent", "custodian": "owner",
        },
    ]))
    result = await memory_keys(prefix="state/", scope="project", project="engram")
    assert "custodian:owner" in result
    assert "owner:departed-agent" not in result


@respx.mock(base_url="http://localhost:8920")
async def test_memory_keys_omits_ownership_outside_project_scope(respx_mock):
    """Ownership is enforced for project scope only; claiming it elsewhere
    would report a restriction that does not exist."""
    respx_mock.post("/memory/keys").mock(return_value=_own2_keys_response([
        {
            "namespace": "fleet", "key": "wip/alpha", "scope": "machine",
            "user_id": "hosta", "value_chars": 120,
            "created_at": "2026-08-12T12:00:00+00:00", "status": None,
            "owner": None, "custodian": None,
        },
    ]))
    result = await memory_keys(prefix="wip/")
    assert "owner" not in result and "partition:" not in result


@respx.mock(base_url="http://localhost:8920")
async def test_memory_forget_project_sends_authenticated_principal(respx_mock, tmp_path):
    (tmp_path / ".engram.cfg").write_text("project = demo\n")
    route = respx_mock.post("/memory/forget").mock(
        return_value=httpx.Response(200, json={"status": "ok", "key": "decision/demo"})
    )
    with patch("engram_mcp.server._get_principal_name", return_value="claude-code"):
        result = await memory_forget(
            key="decision/demo", scope="project", project_dir=str(tmp_path),
        )
    assert "Deleted memory" in result
    body = json.loads(route.calls.last.request.content)
    assert (body["scope"], body["project"], body["user_id"]) == (
        "project", "demo", "claude-code",
    )
