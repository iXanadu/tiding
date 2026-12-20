"""Identity-store resolution (docs/design/provider-credentials.md).

Covers _resolve_identity_file: the ENGRAM_IDENTITY selector, the loud error
on a dangling selector, the legacy-file fallback, and the bare-defaults case.
"""

import os
import subprocess
import sys
from pathlib import Path

import pytest

import engram_mcp.config as config
from engram_mcp.config import IdentitySelectorError, _resolve_identity_file


def test_admin_workspace_inbox_uses_selected_token_without_a_seat(tmp_path):
    identities = tmp_path / ".config" / "engram" / "identities"
    identities.mkdir(parents=True)
    (identities / "admin").write_text("memory_api_token=admin-test-token\n")
    project = tmp_path / "projects" / "workspace"
    project.mkdir(parents=True)
    (project / ".engram.cfg").write_text("project = admin\n")
    script = """
import asyncio
import json
from unittest.mock import patch

import respx
from engram_mcp import server

with respx.mock() as mock, patch.object(server, "_heartbeat"), \\
        patch("engram_mcp.identity.hostname", return_value="hosta"):
    route = mock.post("/memory/inbox").respond(200, json={"status": "ok"})
    asyncio.run(server.memory_inbox())
    request = route.calls.last.request
    assert request.headers["Authorization"] == "Bearer admin-test-token"
    body = json.loads(request.content)
    assert body["reader_identity"] == "admin@hosta"
    assert body["listen_set"] == ["admin", "admin@fleet", "machine:hosta", "admin@hosta"]
"""
    subprocess.run([sys.executable, "-c", script], cwd=project, check=True, timeout=15, env={
        "HOME": str(tmp_path),
        "PATH": os.defpath,
        "PYTHONPATH": str(Path(__file__).resolve().parents[1] / "src"),
        "ENGRAM_IDENTITY": "admin",
    })


@pytest.fixture
def fake_store(tmp_path, monkeypatch):
    """Point the module's path constants at a temp identity store."""
    identities = tmp_path / "identities"
    identities.mkdir()
    legacy = tmp_path / "identity"
    monkeypatch.setattr(config, "IDENTITIES_DIR", str(identities))
    monkeypatch.setattr(config, "IDENTITY_FILE", str(legacy))
    monkeypatch.delenv("ENGRAM_IDENTITY", raising=False)
    return identities, legacy


def test_selector_picks_named_identity(fake_store, monkeypatch):
    identities, _ = fake_store
    (identities / "grok").write_text("memory_api_token=engram_grok_test\n")
    monkeypatch.setenv("ENGRAM_IDENTITY", "grok")
    path, source = _resolve_identity_file()
    assert path == str(identities / "grok")
    assert "identity 'grok'" in source


def test_dangling_selector_is_a_loud_error_not_a_fallback(fake_store, monkeypatch):
    """A bad selector must never silently impersonate another identity."""
    _, legacy = fake_store
    legacy.write_text("memory_api_token=engram_claude_test\n")  # tempting fallback
    monkeypatch.setenv("ENGRAM_IDENTITY", "gpt")  # no such file
    with pytest.raises(IdentitySelectorError, match="gpt"):
        _resolve_identity_file()


def test_no_selector_falls_back_to_legacy_file(fake_store):
    _, legacy = fake_store
    legacy.write_text("memory_api_token=engram_claude_test\n")
    path, source = _resolve_identity_file()
    assert path == str(legacy)
    assert "legacy identity file" in source


def test_nothing_configured_resolves_to_defaults(fake_store):
    path, source = _resolve_identity_file()
    assert path is None
    assert "defaults" in source


def test_whitespace_selector_treated_as_unset(fake_store, monkeypatch):
    _, legacy = fake_store
    legacy.write_text("memory_api_token=engram_claude_test\n")
    monkeypatch.setenv("ENGRAM_IDENTITY", "   ")
    path, _ = _resolve_identity_file()
    assert path == str(legacy)
