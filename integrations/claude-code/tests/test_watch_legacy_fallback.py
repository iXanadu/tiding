"""Legacy fallback when the server has no watch-progress endpoints."""

import json

import httpx
import pytest
import respx

from engram_mcp import inbox_wait as iw
from engram_mcp.inbox_wait import _run


def _msg(i, **kw):
    d = {
        "id": f"inbox/{i}",
        "from": "peer@elsewhere",
        "subject": f"s{i}",
        "thread_id": None,
        "created_at": "2026-06-14T00:00:00Z",
    }
    d.update(kw)
    return d


class _Args:
    def __init__(self, **kw):
        self.project_dir = ""
        self.address = ""
        self.poll_interval = 0.0
        self.follow = True
        self.timeout = 5.0
        self.include_existing = False
        self.claim = True
        self.fifo = ""
        self.identity = ""
        self.__dict__.update(kw)


def _ids(capsys):
    return [json.loads(line)["id"] for line in capsys.readouterr().out.splitlines()
            if line.startswith("{") and "id" in json.loads(line)]


@pytest.mark.parametrize("status_reply", [
    httpx.Response(404),
    httpx.Response(405),
    httpx.Response(200, json={"seat": "proj-codex-2", "state": "uncovered"}),
])
@respx.mock(base_url="http://localhost:8920", assert_all_called=False)
async def test_missing_progress_support_restores_seat_dms(
        respx_mock, monkeypatch, tmp_path, capsys, status_reply):
    seat = "proj-codex-2"
    reader = seat + "@host"
    monkeypatch.setenv("ENGRAM_SEAT_NONCE", "same-process")
    monkeypatch.setattr(iw, "compute_identity", lambda _: (reader, [seat, reader, "proj"]))
    monkeypatch.setattr(iw, "derive_project_name", lambda _: "proj")
    monkeypatch.setattr(iw, "_FIFO_PATH", str(tmp_path / "session.fifo"))
    monkeypatch.setattr(iw, "_fifo_mode", lambda: False)
    grant = {"verdict": "granted", "seat_granted_at": "2026-06-14T00:00:00+00:00"}
    respx_mock.get("/session/watch/status").mock(return_value=status_reply)
    respx_mock.post("/session/watch/claim").respond(200, json=grant)
    respx_mock.post("/session/watch/release").respond(200, json={"verdict": "released"})
    respx_mock.post("/session/watch/beat").respond(200, json={"verdict": "holder"})
    respx_mock.post("/memory/presence").respond(200, json={"status": "ok"})
    backlog = [
        _msg(3, to=seat, created_at="2026-06-14T00:00:00.001Z"),
        _msg(4, to=reader, created_at="2026-06-14T00:00:01Z"),
    ]
    live = _msg(5, to=seat, created_at="2026-06-14T00:00:02Z")
    later = _msg(7, to=reader, created_at="2026-06-14T00:00:03Z")
    respx_mock.post("/memory/inbox").mock(side_effect=[
        httpx.Response(200, json={"status": "ok", "messages": backlog + [live]}),
        httpx.Response(200, json={"status": "ok", "messages": backlog + [live, later]}),
    ])
    headers = {"X-Watch-Status": "renewed"}
    end = httpx.Response(200, headers=headers, json={"status_code": 401, "detail": "revoked"})
    respx_mock.post("/memory/inbox/wait").mock(side_effect=[
        httpx.Response(200, headers=headers, json={
            "status": "ok", "watch_status": "renewed", "messages": backlog + [live]}),
        end, end, end,
    ])
    args = _Args()
    assert await _run(args) == iw.EXIT_AUTH_FAILED
    assert _ids(capsys) == ["inbox/3", "inbox/4", "inbox/5"]
    respx_mock.post("/session/watch/claim").respond(200, json=grant)
    assert await _run(args) == iw.EXIT_AUTH_FAILED
    assert _ids(capsys) == ["inbox/7"]
    assert not any(call.request.url.path.endswith("/watch/commit")
                   for call in respx_mock.calls)
