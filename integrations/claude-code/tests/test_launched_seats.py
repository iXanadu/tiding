"""Launcher seat policy at the MCP tool and the registry boundary."""

import asyncio
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from engram_mcp import identity, inbox_wait, server as srv


@pytest.fixture
def launch(monkeypatch, tmp_path):
    monkeypatch.setattr(identity, "_STARTUP_CWD", str(tmp_path))
    monkeypatch.setattr(identity, "_SESSION_SEAT", None)
    monkeypatch.setattr(identity, "_IDENTITY_OVERRIDE_NOTICE", None)
    monkeypatch.setattr(srv, "_EXIT_NOTICE", {})
    monkeypatch.setattr(srv, "_SEAT_CLAIM_LOCK", asyncio.Lock())
    monkeypatch.setattr(srv, "_SEAT_CLAIMED", False)
    monkeypatch.setattr(srv, "_SEAT_CLAIM_REPROBE_AT", None)
    monkeypatch.setattr(srv, "_SEAT_CLAIM_WRITE_DENIED", False)
    monkeypatch.setattr(srv, "_WATCH_STATE", {"state": None, "checked": 0.0})
    monkeypatch.setattr(srv, "_SEAT_CLAIM_FAILURES", 0)
    monkeypatch.setattr(srv, "_SEAT_LAST_CLAIM_ERROR", None)
    monkeypatch.setattr(srv, "_SEAT_REVERT_NOTICE", None)
    monkeypatch.setattr(srv, "_SEAT_RENAME_NOTICE", None)
    monkeypatch.setattr(srv, "_SEAT_RENAME_ANNOUNCED", False)
    monkeypatch.setattr(srv, "_SHOWN_ONCE", set())
    monkeypatch.setenv("ENGRAM_SEATS_DIR", str(tmp_path / "seats"))

    def start(*, key="test-launch", assigned="proj-claude-2", provider="claude",
              project="proj", registered=None):
        (tmp_path / ".engram.cfg").write_text(f"project = {project}\n")
        for var, value in (
            ("ENGRAM_SESSION_KEY", key), ("ENGRAM_INBOX_IDENTITY", assigned),
            ("ENGRAM_PROVIDER", provider),
        ):
            if value is None:
                monkeypatch.delenv(var, raising=False)
            else:
                monkeypatch.setenv(var, value)
        monkeypatch.setattr(identity, "ASSIGNMENT", identity.launch_assignment())
        monkeypatch.setattr(identity, "ASSIGNMENT_REFUSAL", None)
        monkeypatch.setattr(srv, "_LAUNCHER_SEAT", srv._read_launcher_seat())
        if registered:
            identity.take_seat(registered)
            srv._EXIT_NOTICE["seat"] = registered
        return tmp_path

    return start


def assert_seat(seat):
    assert srv._EXIT_NOTICE.get("seat") == seat
    assert identity.current_seat() == seat
    assert identity.read_seat_file() == seat


@pytest.fixture
def registry(monkeypatch):
    claim = AsyncMock()
    monkeypatch.setattr(srv._client, "session_claim", claim)
    return claim


@pytest.mark.parametrize("assigned", ["proj-claude-2", None, " \t "])
async def test_launched_refusal_keeps_registered_seat(launch, registry, assigned):
    launch(assigned=assigned, registered="proj-claude-3")

    result = await srv.memory_take_seat("proj-audit")

    assert "seat_fixed_by_launcher" in result
    assert "launcher fixed this seat" in result
    assert "Keep your registered seat 'proj-claude-3'" in result
    assert "Tell your manager" in result
    registry.assert_not_awaited()
    assert_seat("proj-claude-3")


async def test_assigned_seat_committed_only_after_grant(launch, registry, monkeypatch):
    launch(assigned=" Proj-Claude-2 ", registered="proj-claude-3")

    async def grant(**claim):
        assert claim["preferred_seat"] == "proj-claude-2"
        assert claim["runtime_seat"] is True
        assert_seat("proj-claude-3")
        return {"seat": "proj-claude-2"}

    registry.side_effect = grant
    result = await srv.memory_take_seat(" PROJ-Claude-2 ")

    assert "Registered server-side" in result
    registry.assert_awaited_once()
    assert_seat("proj-claude-2")
    # A watcher starts with its own empty in-process seat and reads the shared file.
    monkeypatch.setattr(identity, "_SESSION_SEAT", None)
    assert identity.compute_identity(None)[0].split("@", 1)[0] == "proj-claude-2"


@pytest.mark.parametrize(("assigned", "warning"), [
    ("proj-claude-2", "runtime seat is unavailable (held by another session)"),
    ("proj-claude", "lane_reserved: is a lane (immortal mailbox)"),
    ("proj", "root_reserved: is a project root (channel)"),
])
async def test_assigned_seat_refusal_never_stages_the_request(
    launch, registry, monkeypatch, assigned, warning,
):
    launch(assigned=assigned, registered="proj-claude-3")
    write = Mock()
    monkeypatch.setattr(srv, "take_seat", write)

    async def refuse(**claim):
        assert claim["preferred_seat"] == assigned
        assert claim["runtime_seat"] is True
        assert_seat("proj-claude-3")
        return {"seat": "proj-claude-3", "warning": warning + ". Pick a different name."}

    registry.side_effect = refuse
    result = await srv.memory_take_seat(assigned)

    assert f"Assigned name '{assigned}' was not available" in result
    assert "Keep your registered seat 'proj-claude-3'" in result
    assert "Tell your manager" in result
    assert "Pick a different name" not in result
    assert "Pick a different name" not in srv._seat_revert_banner()
    assert_seat("proj-claude-3")
    write.assert_not_called()


async def test_launched_claim_transport_failure_leaves_local_seat_intact(launch, registry):
    launch(registered="proj-claude-3")
    registry.side_effect = RuntimeError("Try again: pick a different name or relaunch")

    result = await srv.memory_take_seat("proj-claude-2")

    assert "Could not confirm registration" in result
    assert "Keep your registered seat 'proj-claude-3'" in result
    assert "relaunch" not in result
    assert_seat("proj-claude-3")


async def test_explicit_claim_bypasses_route_backoff(launch, monkeypatch, mock_api):
    launch(registered="proj-claude-3")
    monkeypatch.setattr(srv, "_SEAT_CLAIM_REPROBE_AT", None)
    claim = mock_api.post("/session/claim").respond(404)
    await srv._claim_seat(None)

    result = await srv.memory_take_seat("proj-claude-2")

    assert claim.call_count == 2
    assert "Could not confirm registration" in result
    assert_seat("proj-claude-3")


def test_launched_collision_keeps_registered_seat_in_both_forms(launch, monkeypatch):
    launch(registered="proj-claude-3")
    monkeypatch.setattr(srv, "_SEAT_COLLISION", {"live_sessions": 2, "providers": ["claude"]})
    long = srv._seat_collision_banner()
    short = srv._seat_collision_banner()
    assert len(short) < len(long)
    for banner in (long, short):
        assert "Keep your registered seat 'proj-claude-3'" in banner
        assert "after 8 minutes" in banner
        assert "tell your manager in one message" in banner
        for action in ("memory_take_seat", "rename", "relaunch"):
            assert action not in banner.lower()


async def test_launched_server_guidance_cannot_override_seat_policy(launch, monkeypatch):
    launch(registered="proj-claude-3")
    monkeypatch.setattr(srv, "_heartbeat", AsyncMock())
    warning = "Pick a different name, or keep this one."
    advisory = "Rename your inbox seat."
    guidance = "Call memory_take_seat with another name, or relaunch."
    response = {"key": "example-key", "warning": warning,
                "seat_warnings": [advisory, "Ordinary advisory."], "guidance": guidance}
    monkeypatch.setattr(srv._client, "store", AsyncMock(return_value=response))

    stored = await srv.memory_store("example-key", "value")
    appended = srv._append_guidance("Result", response)

    for rendered in (stored, appended):
        assert "Ordinary advisory." in rendered
        assert "Keep your registered seat 'proj-claude-3'" in rendered
        assert warning not in rendered
        assert advisory not in rendered
        assert guidance not in rendered
    assert response["warning"] == warning


async def test_tool_description_applies_to_both_launch_modes():
    tool = next(t for t in await srv.mcp.list_tools() if t.name == "memory_take_seat")
    description = " ".join(tool.description.split())
    assert (
        "A launched session may take only its assigned name, except a Codex session "
        "whose registered seat is not yet a numbered codex seat may take "
        "<its project>-codex-<n>. Sessions started by hand use the tool as before."
    ) in description


@pytest.mark.parametrize("assigned", [" Proj-Claude-2 ", None])
async def test_status_shows_snapshot_even_when_health_is_unreachable(launch, monkeypatch, assigned):
    launch(key="test-launch", assigned=assigned)
    monkeypatch.setenv("ENGRAM_SESSION_KEY", "changed-key")
    monkeypatch.setenv("ENGRAM_INBOX_IDENTITY", "changed-name")
    monkeypatch.setattr(srv, "_project_rename_line", AsyncMock(return_value=""))
    expected_name = "proj-claude-2" if assigned else "none"
    expected = f"  seat fixed by a launcher (session key: 'test-launch', assigned name: {expected_name})"
    health = AsyncMock(side_effect=[{"status": "ok"}, RuntimeError("offline")])
    monkeypatch.setattr(srv._client, "health", health)

    for _ in range(2):
        result = await srv.memory_status()
        assert [line for line in result.splitlines() if "seat fixed" in line] == [expected]


@pytest.mark.parametrize(("assigned", "preferred", "granted"), [
    ("proj-claude", None, "proj-claude-2"),
    ("proj-claude-2", "proj-claude-2", "proj-claude-3"),
    (None, "proj", "proj-claude-2"),
])
async def test_first_launched_grant_reaches_watcher(launch, registry, monkeypatch, assigned, preferred, granted):
    if assigned == "proj-claude":
        monkeypatch.setenv("ENGRAM_SEAT_ASSIGNED_BY", "launcher")
    launch(assigned=assigned)
    registry.return_value = {"seat": granted, "is_new": True}

    await srv._claim_seat(None)

    assert registry.await_args.kwargs.get("assigned_by") is None
    assert registry.await_args.kwargs["preferred_seat"] == preferred
    assert registry.await_args.kwargs["runtime_seat"] is False
    assert_seat(granted)
    assert "SEATED UNDER A DIFFERENT NAME" in srv._seat_rename_banner()
    assert srv._seat_rename_banner() == ""
    monkeypatch.setattr(identity, "_SESSION_SEAT", None)
    assert identity.compute_identity(None)[0].split("@", 1)[0] == granted


@pytest.mark.parametrize("key", [None, " \t "])
async def test_hand_started_runtime_seat_still_stages_before_claim(launch, registry, monkeypatch, key):
    launch(key=key)
    monkeypatch.setattr(identity, "derive_session_key", lambda: "auto-test")
    identity._write_seat_file("proj-previous")
    assert identity.resolve_session_identity(None) == "proj-previous"

    async def grant(**claim):
        assert claim["session_key"] == "auto-test"
        assert claim["runtime_seat"] is True
        assert identity.current_seat() == identity.read_seat_file() == "proj-audit"
        return {"seat": "proj-audit"}

    registry.side_effect = grant
    result = await srv.memory_take_seat("proj-audit")

    assert "Registered server-side" in result
    assert "This OVERRODE a launcher-set seat" in result
    assert_seat("proj-audit")


async def test_launcher_assignment_cannot_change_after_start(launch, registry, monkeypatch):
    launch(registered="proj-claude-3")
    monkeypatch.delenv("ENGRAM_SESSION_KEY")
    monkeypatch.setenv("ENGRAM_INBOX_IDENTITY", "proj-replacement")
    monkeypatch.setenv("ENGRAM_PROVIDER", "codex")

    for name in ("proj-replacement", "proj-codex-2"):
        assert "seat_fixed_by_launcher" in await srv.memory_take_seat(name)
    registry.assert_not_awaited()
    monkeypatch.setenv("ENGRAM_SESSION_KEY", "test-launch")
    assert_seat("proj-claude-3")


@pytest.mark.parametrize("registered", ["proj-codex", "proj-review"])
async def test_codex_repair_from_unnumbered_seat(launch, registry, registered):
    launch(provider="codex", assigned=None, registered=registered)
    registry.return_value = {"seat": "proj-codex-2"}

    assert "Registered server-side" in await srv.memory_take_seat("proj-codex-2")
    assert registry.await_args.kwargs["runtime_seat"] is True
    assert registry.await_args.kwargs["preferred_seat"] == "proj-codex-2"
    assert_seat("proj-codex-2")
    assert "seat_fixed_by_launcher" in await srv.memory_take_seat("proj-codex-7")
    registry.assert_awaited_once()


@pytest.mark.parametrize("registered", ["proj-codex-3", "other-codex-2", "proj-p0-codex-2", "proj-codex-1"])
async def test_codex_repair_closed_from_any_numbered_codex_seat(launch, registry, registered):
    launch(provider="codex", registered=registered)

    assert "seat_fixed_by_launcher" in await srv.memory_take_seat("proj-codex-7")
    registry.assert_not_awaited()
    assert_seat(registered)


async def test_codex_repair_waits_for_confirmed_registration(launch, registry):
    launch(provider="codex", assigned="proj-codex")
    # A restart may already have a numbered registration even before the
    # bridge gets its first continuity response.
    assert "seat_fixed_by_launcher" in await srv.memory_take_seat("proj-codex-7")
    registry.assert_not_awaited()

    registry.return_value = {"seat": "proj-codex-3"}
    await srv._claim_seat(None)
    assert "seat_fixed_by_launcher" in await srv.memory_take_seat("proj-codex-7")
    registry.assert_awaited_once()
    assert_seat("proj-codex-3")


@pytest.mark.parametrize("provider", ["claude", "grok", "cursor", None])
@pytest.mark.parametrize("registered", ["proj-codex", "proj-review", "proj-codex-3", "other-codex-2", "proj-p0-codex-2"])
async def test_codex_repair_requires_injected_codex_provider(launch, registry, provider, registered):
    launch(provider=provider, registered=registered)

    assert "seat_fixed_by_launcher" in await srv.memory_take_seat("proj-codex-7")
    registry.assert_not_awaited()
    assert_seat(registered)


@pytest.mark.parametrize("name", [
    "other-codex-2", "proj-codex-0", "proj-codex-1", "proj-codex-02", "proj-codex",
    "proj-codex-2.0", "proj-codex-2e1", "proj-codex-2x", "proj-codex-٢",
])
async def test_codex_repair_rejects_names_outside_literal_format(launch, registry, name):
    launch(provider="codex", registered="proj-codex")

    assert "seat_fixed_by_launcher" in await srv.memory_take_seat(name)
    registry.assert_not_awaited()
    assert_seat("proj-codex")


async def test_codex_repair_normalises_name_and_provider(launch, registry):
    """TAKE-SEAT-NORM-1: case and padding do not change the seat or provider."""
    launch(provider=" Codex ", registered="proj-codex")
    registry.return_value = {"seat": "proj-codex-2"}

    assert "Registered server-side" in await srv.memory_take_seat(" Proj-Codex-2 ")
    assert registry.await_args.kwargs["preferred_seat"] == "proj-codex-2"
    assert_seat("proj-codex-2")


async def test_codex_repair_uses_startup_anchor_despite_cross_project_call(launch, registry):
    root = launch(provider="codex", registered="proj-codex")
    other = root / "other"
    other.mkdir()
    (other / ".engram.cfg").write_text("project = other\n")
    identity.remember_project_dir(str(other))

    assert "seat_fixed_by_launcher" in await srv.memory_take_seat("other-codex-2", str(other))
    registry.assert_not_awaited()
    registry.return_value = {"seat": "proj-codex-2"}
    assert "Registered server-side" in await srv.memory_take_seat("proj-codex-2", str(other))
    assert registry.await_args.kwargs["project"] == "proj"


async def test_codex_repair_treats_project_dot_literally(launch, registry):
    launch(provider="codex", project="proj.app", registered="proj-review")

    assert "seat_fixed_by_launcher" in await srv.memory_take_seat("projxapp-codex-2")
    registry.assert_not_awaited()
    registry.return_value = {"seat": "proj.app-codex-12"}
    assert "Registered server-side" in await srv.memory_take_seat("proj.app-codex-12")
    assert_seat("proj.app-codex-12")


@pytest.mark.parametrize("prefix", ["-", ".", "_"])
async def test_codex_repair_does_not_strip_configured_project_prefix(launch, registry, prefix):
    launch(provider="codex", project=f"{prefix}proj", registered="proj-review")

    assert "seat_fixed_by_launcher" in await srv.memory_take_seat("proj-codex-2")
    registry.assert_not_awaited()
    registry.return_value = {"seat": f"{prefix}proj-codex-2"}
    assert "Registered server-side" in await srv.memory_take_seat(f"{prefix}proj-codex-2")


async def test_codex_repair_held_by_live_session_leaves_seat_intact(launch, registry):
    launch(provider="codex", registered="proj-codex")

    async def refuse(**claim):
        assert claim["preferred_seat"] == "proj-codex-2"
        assert claim["runtime_seat"] is True
        assert_seat("proj-codex")
        return {"seat": "proj-codex", "warning": "Held by a live session. Pick a different name."}

    registry.side_effect = refuse
    result = await srv.memory_take_seat("proj-codex-2")

    assert "requested codex repair seat 'proj-codex-2' was not available" in result.lower()
    assert "Keep your registered seat 'proj-codex'" in result
    assert "Tell your manager" in result
    assert "Pick a different name" not in result
    assert_seat("proj-codex")


async def test_concurrent_codex_repairs_cannot_both_claim(launch, registry):
    launch(provider="codex", registered="proj-codex")
    submitted = asyncio.Event()
    release = asyncio.Event()

    async def grant(**claim):
        submitted.set()
        await release.wait()
        return {"seat": claim["preferred_seat"]}

    registry.side_effect = grant
    first = asyncio.create_task(srv.memory_take_seat("proj-codex-2"))
    await submitted.wait()
    second = asyncio.create_task(srv.memory_take_seat("proj-codex-3"))
    await asyncio.sleep(0)
    release.set()

    assert "Registered server-side" in await first
    assert "seat_fixed_by_launcher" in await second
    registry.assert_awaited_once()
    assert_seat("proj-codex-2")


async def test_fixed_assignment_ignores_leftover_until_own_write(launch, registry, monkeypatch):
    monkeypatch.setenv("ENGRAM_SEAT_ASSIGNED_BY", "launcher")
    launch(assigned=" Proj-Claude-2 ")
    identity._write_seat_file("proj-claude-7")
    assert identity.resolve_session_identity(None) == "proj-claude-2"
    assert identity.read_seat_file() == "proj-claude-7"
    registry.return_value = {"seat": "proj-claude-2"}
    await srv._claim_seat(None)
    assert registry.call_args.kwargs["assigned_by"] == "launcher"
    assert registry.call_args.kwargs["preferred_seat"] == "proj-claude-2"
    identity.take_seat("proj-claude-2")
    identity._write_seat_file("proj-claude-4")
    assert identity.resolve_session_identity(None) == "proj-claude-4"


async def test_mismatched_assignment_releases_grant(launch, monkeypatch, mock_api):
    monkeypatch.setenv("ENGRAM_SEAT_ASSIGNED_BY", "launcher")
    launch()
    mock_api.post("/session/claim").respond(200, json={"seat": "proj-claude-7"})
    release = mock_api.post("/session/release").respond(200, json={"released": "proj-claude-7"})
    await srv._claim_seat(None)
    assert release.call_count == 1
    assert json.loads(release.calls[0].request.content) == {
        "project": "proj", "session_key": "test-launch",
        "session_nonce": srv._SESSION_NONCE, "evidence": "performed",
    }
    assert identity.ASSIGNMENT_REFUSAL and not srv._SEAT_CLAIMED
    assert identity.current_seat() is None


async def test_held_assignment_stays_unseated(launch, monkeypatch, capsys, mock_api):
    monkeypatch.setenv("ENGRAM_BRIDGE_WATCHER", "on")
    monkeypatch.setenv("ENGRAM_SEAT_ASSIGNED_BY", "launcher")
    root = launch()
    (root / ".engram.cfg").write_text("project = proj\ngroups = team\n")
    identity._write_seat_file("proj-claude-7")
    detail = {"reason": "assigned_seat_held", "seat": "proj-claude-2",
              "session_key_short": "holder-k", "last_beat": "2026-01-01T00:00:00Z"}
    claim = mock_api.post("/session/claim").respond(409, json={"detail": detail})
    mock_api.get("/health").respond(200, json={"status": "ok"})
    monkeypatch.setattr(srv, "_project_rename_line", AsyncMock(return_value=""))
    monkeypatch.setattr(srv, "_last_heartbeat", float("-inf"))
    monkeypatch.setattr(srv, "_refresh_watch_state", AsyncMock())
    monkeypatch.setattr(srv._client, "presence_update", AsyncMock(return_value={}))
    watcher_addresses = []
    monkeypatch.setattr(srv, "_ensure_watcher_supervisor",
                        lambda _: watcher_addresses.append(identity.compute_identity(None)))
    await srv._heartbeat(None, activity=False)
    await srv._claim_seat(None)
    assert watcher_addresses == [identity.compute_identity(None)]
    assert srv._client.presence_update.await_args.kwargs["identity"] == "proj"
    reader, listening = identity.compute_identity(None)
    assert reader == f"proj@{identity.hostname()}"
    assert {addr.split("@")[0] for addr in listening} == {"proj", "proj-claude", "team"}
    assert not srv._EXIT_NOTICE and not srv._SEAT_CLAIMED
    assert identity.read_seat_file() == "proj-claude-7"
    assert claim.call_count == 1
    assert json.loads(claim.calls[0].request.content)["assigned_by"] == "launcher"
    log = capsys.readouterr().err
    assert log.count("assigned_seat_held") == 1 and detail["last_beat"] in log
    monkeypatch.setattr(srv, "_heartbeat", AsyncMock())
    mock_api.post("/memory/roster").respond(200, json={"status": "ok", "entries": [
        {"identity": "proj-claude-2", "project": "proj", "assigned_by": "launcher", "collision": True},
    ]})
    for name, args in [("memory_status", {}), ("memory_take_seat", {"name": "proj-claude-2"}),
                       ("memory_roster", {})]:
        result = await srv.mcp.call_tool(name, args)
        body = result.structured_content["result"]
        assert result.content[0].text == body
        if name == "memory_roster":
            assert "assigned_by=launcher" in body
            assert "Relaunch one per identity" not in body
        assert body.count("assigned seat proj-claude-2 is held by") == 1
        assert "holder-k" in body and "tell your manager" in body
        assert "UNSEATED" in body and "rename" not in body
    assert claim.call_count == 1


def test_unseated_notice_includes_allowlisted_code_and_site(launch, capsys):
    launch()
    srv._refuse_assignment("proj-codex-3", {
        "code": "session_key_reseat_forbidden",
        "site": "session_registry.py:1306",
        "detail": "do-not-print-this",
        "reason": "session_key_reseat_forbidden",
    })
    banner = identity.ASSIGNMENT_REFUSAL
    assert banner == (
        "⛔ UNSEATED — assigned seat proj-codex-3 was refused "
        "(session_key_reseat_forbidden at session_registry.py:1306); tell your manager"
    )
    err = capsys.readouterr().err
    assert "do-not-print-this" not in banner and "do-not-print-this" not in err
    assert "session_key_reseat_forbidden at session_registry.py:1306" in err


def test_unseated_notice_without_code_keeps_old_text(launch, capsys):
    launch()
    srv._refuse_assignment("proj-codex-3", {"reason": "other", "detail": "raw-body"})
    banner = identity.ASSIGNMENT_REFUSAL
    assert banner == (
        "⛔ UNSEATED — assigned seat proj-codex-3 was refused; tell your manager"
    )
    err = capsys.readouterr().err
    assert "raw-body" not in banner and "raw-body" not in err
    assert banner in err


@pytest.mark.parametrize("source", ["assigned", "env", "file"])
async def test_foreign_launch_stays_unseated(launch, registry, monkeypatch, capsys, mock_api, source):
    monkeypatch.setenv("ENGRAM_BRIDGE_WATCHER", "on")
    if source == "assigned":
        monkeypatch.setenv("ENGRAM_SEAT_ASSIGNED_BY", "launcher")
    root = launch(assigned="proj-claude-2" if source == "file" else "project-claude-2")
    (root / ".engram.cfg").write_text("project = proj\ngroups = team\n")
    if source == "file":
        identity._write_seat_file("project-claude-2")
    registry.return_value = {"seat": "project-claude-2"}
    monkeypatch.setattr(srv, "_last_heartbeat", float("-inf"))
    monkeypatch.setattr(srv, "_refresh_watch_state", AsyncMock())
    monkeypatch.setattr(srv._client, "presence_update", AsyncMock(return_value={}))
    watchers = []
    monkeypatch.setattr(srv, "_ensure_watcher_supervisor",
                        lambda _: watchers.append(identity.compute_identity(None)))
    await srv._heartbeat(None, activity=False)
    await srv._claim_seat(None)
    registry.assert_not_awaited()
    reader, listening = identity.compute_identity(None)
    assert watchers == [(reader, listening)]
    assert reader == f"proj@{identity.hostname()}"
    assert {addr.split("@")[0] for addr in listening} == {"proj", "proj-claude", "team"}
    assert srv._client.presence_update.await_args.kwargs["identity"] == "proj"
    assert not srv._EXIT_NOTICE and not srv._SEAT_CLAIMED

    mock_api.get("/health").respond(200, json={"status": "ok"})
    mock_api.post("/memory/roster").respond(200, json={"status": "ok", "entries": []})
    monkeypatch.setattr(srv, "_project_rename_line", AsyncMock(return_value=""))
    banner = identity.ASSIGNMENT_REFUSAL
    assert "UNSEATED" in banner and "project-claude-2" in banner and "'proj'" in banner
    for name in ("memory_status", "memory_roster"):
        result = await srv.mcp.call_tool(name, {})
        body = result.structured_content["result"]
        assert result.content[0].text == body
        assert body.count(banner) == 1
    assert capsys.readouterr().err.count(banner) == 1
    registry.assert_not_awaited()


async def test_folder_declared_cross_project_identity(launch, registry):
    root = launch(assigned=None)
    (root / ".engram.cfg").write_text("project = proj\ninbox_identity = reviewer\n")
    registry.return_value = {"seat": "reviewer"}
    await srv._claim_seat(str(root))
    assert registry.await_args.kwargs["preferred_seat"] == "reviewer"


async def test_hand_started_explicit_seat_supersedes_foreign_env(launch, registry, monkeypatch):
    root = launch(key=None, assigned="other-claude-2")
    (root / ".engram.cfg").write_text("project = proj\ninbox_identity = reviewer\n")
    monkeypatch.setattr(identity, "derive_session_key", lambda: "auto-test")
    await srv._claim_seat(str(root))
    registry.assert_not_awaited()
    assert identity.ASSIGNMENT_REFUSAL
    assert not identity.identity_override_notice()

    registry.return_value = {"seat": "auditor"}
    result = await srv.memory_take_seat("auditor", project_dir=str(root))
    assert "Registered server-side" in result
    registry.assert_awaited_once()
    assert not identity.ASSIGNMENT_REFUSAL
    assert_seat("auditor")


@pytest.mark.parametrize("raw,expected", [
    (None, "unknown"), ("  ", "unknown"), (" ClAuDe ", "claude"),
    (" GROK ", "grok"), ("Codex ", "codex"), (" Cursor", "cursor"),
])
async def test_provider_on_heartbeat_and_status(launch, registry, monkeypatch, raw, expected):
    monkeypatch.setenv("ENGRAM_BRIDGE_WATCHER", "on")
    monkeypatch.setattr(srv, "_ensure_watcher_supervisor", Mock())
    lane = "proj-" + ("claude" if expected == "unknown" else expected)
    directory = launch(provider=raw, assigned=lane)
    registry.return_value = {"seat": lane + "-2"}
    presence = AsyncMock(return_value={})
    monkeypatch.setattr(srv._client, "presence_update", presence)
    monkeypatch.setattr(srv, "_last_heartbeat", 0)
    monkeypatch.setattr(srv, "_project_rename_line", AsyncMock(return_value=""))
    monkeypatch.setattr(srv._client, "health", AsyncMock(return_value={"status": "ok"}))

    await srv._heartbeat(str(directory))
    assert registry.await_args.kwargs["provider"] == expected
    assert registry.await_args.kwargs["preferred_seat"] is None
    assert presence.await_args.kwargs["provider"] == expected
    assert srv._EXIT_NOTICE["lane"] == lane
    status = await srv.memory_status()
    hints = [line for line in status.splitlines() if "ENGRAM_PROVIDER" in line]
    if expected == "unknown":
        assert len(hints) == 1 and "unset" in hints[0] and "ENGRAM_PROVIDER=" in hints[0]
    else:
        assert not hints


@pytest.fixture
def wake_supervisor(monkeypatch):
    monkeypatch.setenv("ENGRAM_SEAT_ASSIGNED_BY", "launcher")
    monkeypatch.setenv("ENGRAM_BRIDGE_WATCHER", "on")
    monkeypatch.setattr(srv, "_last_heartbeat", float("-inf"))
    monkeypatch.setattr(srv, "_project_rename_line", AsyncMock(return_value=""))
    monkeypatch.setattr(srv._client, "presence_update", AsyncMock(return_value={}))
    monkeypatch.setattr(srv, "_WATCHER_SUP", {"started": False, "proc": None})
    thread = Mock()
    monkeypatch.setattr(srv, "threading", SimpleNamespace(Thread=thread))
    return thread


@pytest.mark.parametrize("provider", ["claude", "codex", "cursor", "grok"])
async def test_refused_seat_has_no_wake(launch, wake_supervisor, provider, monkeypatch, mock_api):
    seat = f"proj-{provider}-2"
    root = launch(assigned=seat, provider=provider, registered=seat)
    monkeypatch.setenv("ENGRAM_WAKE_BY_LAUNCHER", "1")
    monkeypatch.setattr(srv, "_wake_state_dir", lambda: str(root))
    monkeypatch.setattr(inbox_wait, "start_wake_file_sweep", Mock())
    monkeypatch.setattr(srv, "subprocess", SimpleNamespace(Popen=Mock(), DEVNULL=-1))
    mock_api.post("/session/claim").respond(
        409, json={"detail": {"code": "session_key_reseat_forbidden"}},
    )
    mock_api.get("/health").respond(200, json={"status": "ok"})
    watch_status = AsyncMock(return_value={"state": "covered"})
    monkeypatch.setattr(srv._client, "watch_status", watch_status)

    # Model an existing watcher receiving SIGTERM. Run its real release
    # handler on a separate loop, just as the watcher does on exit.
    held = inbox_wait._WatchClaimState(seat)
    held.held = True
    child = Mock()
    child.poll.return_value = None
    release = AsyncMock(return_value={"verdict": "released"})
    watcher_client = SimpleNamespace(watch_release=release, close=AsyncMock())
    monkeypatch.setattr(inbox_wait, "_ACTIVE_CLAIM", held)
    monkeypatch.setattr(inbox_wait, "_watcher_client", lambda: watcher_client)
    srv._WATCHER_SUP.update(proc=child, fifo=str(root / "existing.fifo"))

    await srv._heartbeat(None, activity=False)
    child.terminate.assert_called_once()
    await asyncio.to_thread(inbox_wait._release_after_signal)
    release.assert_awaited_once_with(seat, held.nonce)
    assert not held.held
    wake_supervisor.assert_not_called()

    # An already-running supervisor must also wait before any respawn.
    def check_gate(predicate):
        assert not predicate()
        raise KeyboardInterrupt

    monkeypatch.setattr(srv._WATCHER_GATE, "wait_for", check_gate)
    with pytest.raises(KeyboardInterrupt):
        srv._watcher_supervisor_thread(str(root))
    srv.subprocess.Popen.assert_not_called()
    assert all(call.request.url.path != "/session/watch/claim" for call in mock_api.calls)
    watch_status.assert_not_awaited()
    srv._WATCH_STATE.update(state="unheld", seat="proj")
    assert srv._wake_stream_banner() == ""
    status = await srv.memory_status()
    assert "wake stream: unavailable because this process is unseated" in status
    assert "session_key_reseat_forbidden" in status
    assert "COVERED" not in status and "attach" not in status
    watch_status.assert_not_awaited()


async def test_successful_reprobe_starts_watcher(launch, wake_supervisor, monkeypatch, mock_api):
    launch()
    claim = mock_api.post("/session/claim").respond(
        409, json={"detail": {"code": "session_key_reseat_forbidden"}},
    )
    await srv._heartbeat(None, activity=False)
    wake_supervisor.assert_not_called()

    claim.respond(200, json={"seat": "proj-claude-2"})
    monkeypatch.setattr(srv, "_SEAT_CLAIM_REPROBE_AT", 0.0)
    monkeypatch.setattr(srv, "_last_heartbeat", float("-inf"))
    await srv._heartbeat(None, activity=False)
    assert claim.call_count == 2
    assert srv._SEAT_CLAIMED and not identity.ASSIGNMENT_REFUSAL
    wake_supervisor.assert_called_once()
    wake_supervisor.return_value.start.assert_called_once()


async def test_seated_watcher_starts_and_reports_covered(launch, wake_supervisor, monkeypatch, mock_api):
    root = launch()
    mock_api.post("/session/claim").respond(200, json={"seat": "proj-claude-2"})
    mock_api.get("/health").respond(200, json={"status": "ok"})
    mock_api.get("/session/watch/status").respond(200, json={"state": "covered"})
    monkeypatch.setattr(srv, "_wake_state_dir", lambda: str(root))
    monkeypatch.setattr(inbox_wait, "start_wake_file_sweep", Mock())
    monkeypatch.setattr(inbox_wait, "count_fifo_readers", lambda _: 1)
    child = Mock()
    child.poll.return_value = None
    spawn = Mock(return_value=child)
    monkeypatch.setattr(srv, "subprocess", SimpleNamespace(Popen=spawn, DEVNULL=-1))

    await srv._heartbeat(None, activity=False)
    wake_supervisor.return_value.start.assert_called_once()

    def stop_supervisor(_):
        raise KeyboardInterrupt

    with monkeypatch.context() as patch:
        patch.setattr(srv.time, "sleep", stop_supervisor)
        with pytest.raises(KeyboardInterrupt):
            wake_supervisor.call_args.kwargs["target"](str(root))
    spawn.assert_called_once()
    assert "--claim" in spawn.call_args.args[0]
    assert "wake stream: COVERED (seat proj-claude-2, reader attached" in await srv.memory_status()


@pytest.mark.parametrize("code", [
    "session_key_binding_mismatch", "claim_retry_later", "namespace_write_denied", None,
])
async def test_heartbeat_reprobes_claim_403_after_interval(
    launch, wake_supervisor, monkeypatch, mock_api, code,
):
    launch(assigned=None)
    claim = mock_api.post("/session/claim").respond(
        403, json={"detail": {"code": code}} if code else {},
    )
    presence = mock_api.post("/memory/presence").respond(200, json={})
    monkeypatch.delattr(srv._client, "presence_update")
    now = 100.0
    monkeypatch.setattr(srv, "time", SimpleNamespace(monotonic=lambda: now))

    for _ in range(4):
        await srv._heartbeat(None, activity=False)
        now += srv._HEARTBEAT_EVERY_SECONDS

    assert claim.call_count == 1
    assert presence.call_count == 4
    mock_api.get("/health").respond(200, json={"status": "ok"})
    status = await srv.memory_status()
    reason = f"HTTP 403: {code}" if code else "HTTP 403"
    if code == "namespace_write_denied":
        assert f"UNSEATED — seat claim refused ({reason})" in status
    else:
        assert f"seat claim: refused ({reason})" in status

    now = 100.0 + srv._SEAT_CLAIM_REPROBE_SECONDS
    claim.respond(200, json={"seat": "proj-claude-2"})
    await srv._heartbeat(None, activity=False)
    assert claim.call_count == 2
    assert presence.call_count == 5
    assert "seat claim: ok (registered)" in await srv.memory_status()


@pytest.mark.parametrize("assigned", [None, "proj-claude-2"])
async def test_heartbeat_keeps_presence_without_watcher(
    launch, wake_supervisor, registry, monkeypatch, assigned,
):
    monkeypatch.setenv("ENGRAM_BRIDGE_WATCHER", "off")
    launch(assigned=assigned)
    registry.return_value = {"seat": assigned or "proj-claude-2"}
    expected_identity, expected_listen_set = srv.compute_identity(None)

    for _ in range(3):
        monkeypatch.setattr(srv, "_last_heartbeat", float("-inf"))
        await srv._heartbeat(None, activity=False)

    registry.assert_not_awaited()
    assert srv._client.presence_update.await_count == 3
    assert all(
        call.kwargs["identity"] == expected_identity.split("@", 1)[0]
        for call in srv._client.presence_update.await_args_list
    )
    assert srv.compute_identity(None) == (expected_identity, expected_listen_set)
    wake_supervisor.assert_not_called()


async def test_hand_started_explicit_seat_retries_latched_403(
    launch, wake_supervisor, monkeypatch, mock_api,
):
    monkeypatch.delenv("ENGRAM_SEAT_ASSIGNED_BY", raising=False)
    launch(key=None, assigned=None)
    monkeypatch.setattr(identity, "derive_session_key", lambda: "auto-test")
    claim = mock_api.post("/session/claim").respond(403, json={})
    now = 100.0
    monkeypatch.setattr(srv, "time", SimpleNamespace(monotonic=lambda: now))

    await srv._heartbeat(None, activity=False)
    now += srv._HEARTBEAT_EVERY_SECONDS
    await srv._heartbeat(None, activity=False)
    assert claim.call_count == 1

    seat = "proj-audit"
    claim.respond(200, json={"seat": seat})
    result = await srv.memory_take_seat(seat)

    assert claim.call_count == 2
    request = json.loads(claim.calls.last.request.content)
    assert request["preferred_seat"] == seat
    assert request["runtime_seat"] is True
    assert "Registered server-side" in result
    assert_seat(seat)
