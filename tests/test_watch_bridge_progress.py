"""Process and FIFO gates for the server-held watcher, on the disposable DB."""

import asyncio
import json
import os
import signal
import socket
import time
from collections import Counter
from pathlib import Path

import pytest
import pytest_asyncio
import uvicorn

from server.main import app
from server.services import inbox_notify
from tests.test_watch_cut_delivery import _insert_mail, _insert_wake
from tests.test_watch_progress import (
    BEAT, CLAIM, COMMIT, LIST, STATUS, WAIT, WAKE,
    _assert_unread, _now, _post, _uid, watcher,
)

_BRIDGE_SRC = Path(__file__).resolve().parents[1] / "integrations/claude-code/src"
_WATCHER = """
import json, os, signal, sys
from engram_mcp import inbox_wait as iw
from engram_mcp.client import MemoryClient

url, project, seat, reader, *args = sys.argv[1:]
token = os.environ["MEMORY_API_TOKEN"]
iw._watcher_client = lambda: MemoryClient(url, token)
iw.compute_identity = lambda *a: (reader, [seat, project])
iw.derive_project_name = lambda *a: project
iw.discover_session_process = lambda: None
iw._maybe_sweep_fifo_orphans = lambda *a, **kw: None
iw.count_fifo_readers = lambda path: int(iw._fifo_has_reader(path))
if os.environ.get("WCD_RETRY_WINDOW"):
    iw.SAVE_RETRY_WINDOW = float(os.environ["WCD_RETRY_WINDOW"])
    iw.SAVE_RETRY_SECONDS = 0.15
cut = int(os.environ.get("WCD_STOP_AFTER_LINE", "0"))
if cut:
    write_line = iw._write_line
    written = 0
    def write_then_stop(line):
        global written
        write_line(line)
        if json.loads(line).get("id"):
            written += 1
            if written == cut:
                os.kill(os.getpid(), signal.SIGSTOP)
    iw._write_line = write_then_stop
sys.argv = ["engram-inbox-wait", *args]
iw.main()
"""

_STATUS = """
import asyncio, sys
from engram_mcp import server
server._WATCHER_SUP["fifo"] = sys.argv[1]
print(asyncio.run(server.memory_status()))
"""


async def _until(check, timeout=8):
    async with asyncio.timeout(timeout):
        while not (value := check()):
            await asyncio.sleep(0.01)
        return value


class Wire:
    def __init__(self):
        self.calls = []
        self.replies = []
        self.fault = None

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            await app(scope, receive, send)
            return
        request = await receive()
        assert not request.get("more_body")
        body = json.loads(request["body"]) if request.get("body") else {}
        path = scope["path"]
        self.calls.append((path, body, scope["query_string"]))
        intercept = await self.fault(path, body) if self.fault else None
        if isinstance(intercept, int):
            payload = b'{"detail":"test fault"}'
            await send({"type": "http.response.start", "status": intercept, "headers": [
                (b"content-type", b"application/json"),
                (b"content-length", str(len(payload)).encode()),
            ]})
            await send({"type": "http.response.body", "body": payload})
            return

        async def replay():
            nonlocal request
            if request is not None:
                event, request = request, None
                return event
            return await receive()

        async def record(frame):
            if frame["type"] == "http.response.body" and frame.get("body"):
                reply = json.loads(frame["body"])
                self.replies.append((path, body, reply))
                if intercept:
                    replacement = await intercept(reply)
                    if replacement is False:
                        raise ConnectionError("test cut before response body")
            await send(frame)

        await app(scope, replay, record)

    def replied(self, path, predicate):
        return [reply for route, body, reply in self.replies
                if route == path and predicate(body, reply)]

    async def bootstrapped(self):
        return (await _until(lambda: self.replied(
            COMMIT, lambda body, reply: "bootstrap" in body["accepted"]
            and reply.get("bootstrap_phase") == "done",
        )))[-1]

    async def saved(self, since_revision, streams):
        return (await _until(lambda: self.replied(
            COMMIT, lambda body, reply: reply.get("revision", 0) > since_revision
            and set(body["accepted"]) >= set(streams),
        )))[-1]


class Fifo:
    def __init__(self, path):
        self.path = path
        os.mkfifo(path)
        self.fd = None
        self.buffer = b""
        self.records = []
        self.attach()

    def attach(self):
        self.fd = os.open(self.path, os.O_RDONLY | os.O_NONBLOCK)

    def detach(self):
        if self.fd is not None:
            os.close(self.fd)
            self.fd = None

    def drain(self):
        while True:
            try:
                data = os.read(self.fd, 65536)
            except BlockingIOError:
                break
            if not data:
                break
            parts = (self.buffer + data).split(b"\n")
            self.buffer = parts.pop()
            self.records.extend(json.loads(line) for line in parts)
        return self.records

    def ids(self):
        return [line["id"] for line in self.drain() if "id" in line]

    async def read_ids(self, count):
        await _until(lambda: len(self.ids()) >= count)
        return self.ids()


class Fleet:
    def __init__(self, python, url, wire, tmp, token, parent, claim):
        self.python = python
        self.url = url
        self.wire = wire
        self.tmp = tmp
        self.token = token
        self.parent = parent
        self.claim = claim
        self.fifos = []
        self.processes = []

    def fifo(self):
        fifo = Fifo(self.tmp / f"watch-{len(self.fifos)}.fifo")
        self.fifos.append(fifo)
        return fifo

    def env(self, **extra):
        return {
            "PATH": os.environ["PATH"], "HOME": str(self.tmp), "PYTHONPATH": str(_BRIDGE_SRC),
            "MEMORY_API_URL": self.url, "MEMORY_API_TOKEN": self.token,
            "ENGRAM_SEAT_NONCE": self.parent["session_nonce"],
            "ENGRAM_SESSION_KEY": self.parent["session_key"],
            "ENGRAM_BRIDGE_WATCHER": "off", **extra,
        }

    async def start(self, fifo, *, follow=True, history=False, timeout=0, **extra):
        proc = await asyncio.create_subprocess_exec(
            self.python, "-c", _WATCHER, self.url, self.claim["project"], self.claim["seat"],
            self.claim["reader_identity"], "--claim", "--fifo", str(fifo.path),
            "--poll-interval", "0.2", "--timeout", str(timeout),
            *(["--follow"] if follow else []), *(["--include-existing"] if history else []),
            env=self.env(**extra), stderr=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.DEVNULL,
        )
        self.processes.append(proc)
        return proc

    async def memory_status(self, fifo):
        proc = await asyncio.create_subprocess_exec(
            self.python, "-c", _STATUS, str(fifo.path), env=self.env(),
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
        )
        out, err = await asyncio.wait_for(proc.communicate(), 8)
        assert proc.returncode == 0, err.decode()
        return out.decode()

    async def rotate_parent(self, client):
        self.parent["session_nonce"] = _uid()
        assert (await _post(client, "/session/claim", self.parent))["seat"] == self.claim["seat"]


@pytest_asyncio.fixture
async def fleet(watcher, tmp_path):
    python = os.getenv("ENGRAM_TEST_BRIDGE_PYTHON")
    if not python:
        pytest.skip("set ENGRAM_TEST_BRIDGE_PYTHON to the bridge test interpreter")
    client, parent, claim = watcher
    wire = Wire()
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        server = uvicorn.Server(uvicorn.Config(
            wire, lifespan="off", access_log=False, log_level="critical", timeout_graceful_shutdown=1,
        ))
        serve = asyncio.create_task(server.serve(sockets=[sock]))
        peers = Fleet(python, f"http://127.0.0.1:{sock.getsockname()[1]}", wire,
                      tmp_path, client.headers["Authorization"].split()[1], parent, claim)
        try:
            await _until(lambda: server.started)
            yield peers
        finally:
            for fifo in peers.fifos:
                fifo.detach()
            for proc in peers.processes:
                if proc.returncode is None:
                    proc.kill()
                _, stderr = await proc.communicate()
                if stderr:
                    print(stderr.decode())
            server.should_exit = True
            await serve


async def _arrive(db_pool, claim, mail_count, wake_count):
    async with db_pool.acquire() as conn, conn.transaction():
        mail = [await _insert_mail(conn, claim["project"], f"mail {i}", _now())
                for i in range(mail_count)]
        wakes = [await _insert_wake(conn, claim["project"], f"test/event/{i}", _now())
                 for i in range(wake_count)]
    inbox_notify.bump()
    return mail, wakes


async def _assert_coverage(fleet, db_pool, state, mail, wakes):
    await _assert_unread(db_pool, mail)
    assert await db_pool.fetchval(
        "SELECT count(*) FROM memories WHERE key=ANY($1)", wakes,
    ) == len(wakes)
    row = await db_pool.fetchrow(
        "SELECT revision, mail_next, wake_next, mail_more, wake_more, offers FROM watch_progress "
        "WHERE subscription=$1", state["subscription"],
    )
    assert all(row[key] == state[key] for key in ("revision", "mail_next", "wake_next",
                                                  "mail_more", "wake_more"))
    assert not row["mail_more"] and not row["wake_more"]
    assert all("page" not in offer for offer in json.loads(row["offers"]).values())
    assert not [path for path, _, _ in fleet.wire.calls if path == "/memory/send"]


async def _stop(proc, sig=signal.SIGTERM):
    proc.send_signal(sig)
    await asyncio.wait_for(proc.wait(), 10)


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ("last-newline", "commit-blocked", "cut-only", "planned"))
async def test_sigkill_after_100th_fifo_write_before_commit(fleet, watcher, db_pool, mode):
    client, _, claim = watcher
    fifo = fleet.fifo()
    wire = fleet.wire
    blocked = asyncio.Event()
    unblock = asyncio.Event()
    cut = asyncio.Event()

    async def fault(path, body):
        if mode == "commit-blocked" and path == COMMIT and "bootstrap" not in body["accepted"]:
            blocked.set()
            await unblock.wait()
            return 503
        if mode == "cut-only" and path == WAIT and body.get("timeout_seconds", 0) > 0 and not cut.is_set():
            async def cut_reply(reply):
                if reply.get("offered"):
                    cut.set()
                    return False
            return cut_reply

    wire.fault = fault
    first = await fleet.start(fifo, WCD_STOP_AFTER_LINE="100" if mode == "last-newline" else "0")
    live = await wire.bootstrapped()
    await _until(lambda: any(path == WAIT and body.get("timeout_seconds", 0) > 0
                             for path, body, _ in wire.calls))
    mail, wakes = await _arrive(db_pool, claim, 50, 50)
    expected = Counter(mail + wakes)
    assert Counter(await fifo.read_ids(100)) == expected
    crash = mode in {"commit-blocked", "last-newline"}
    if mode == "commit-blocked":
        await asyncio.wait_for(blocked.wait(), 5)
    if mode == "cut-only":
        assert cut.is_set()
        assert any(path == LIST and "fetch_seq" in body and not body.get("bootstrap")
                   for path, body, _ in wire.calls)
        assert any(path == WAKE and "fetch_seq" in body for path, body, _ in wire.calls)
    if crash:
        assert await db_pool.fetchval(
            "SELECT revision FROM watch_progress WHERE subscription=$1", live["subscription"],
        ) == live["revision"]
        await _stop(first, signal.SIGKILL)
    else:
        saved = await wire.saved(live["revision"], ("mail", "wake"))
        await _assert_coverage(fleet, db_pool, saved, mail, wakes)
        await _stop(first)
        assert first.returncode == 0
    wire.fault = None
    unblock.set()
    await fleet.rotate_parent(client)
    second_fifo = fleet.fifo()
    second = await fleet.start(second_fifo)
    await _until(lambda: wire.replied(
        CLAIM, lambda body, reply: reply.get("epoch") not in (None, live["epoch"]),
    ))
    if crash:
        assert Counter(await second_fifo.read_ids(100)) == expected
        saved = await wire.saved(live["revision"], ("mail", "wake"))
    else:
        await _until(lambda: wire.replied(
            WAIT, lambda body, reply: body.get("epoch") == saved["epoch"]
            and body.get("expected_revision") == saved["revision"] and not reply.get("offered"),
        ) or any(path == WAIT and body.get("epoch") != saved["epoch"]
                 and body.get("expected_revision") == saved["revision"]
                 and body.get("timeout_seconds", 0) > 0 for path, body, _ in wire.calls))
    await _stop(second)
    assert Counter(second_fifo.ids()) == (expected if crash else Counter())
    assert second.returncode == 0 and saved["revision"] == live["revision"] + 1
    await _assert_coverage(fleet, db_pool, saved, mail, wakes)


@pytest.mark.asyncio
async def test_save_failure_pauses_then_delivers_loudly(fleet, watcher, db_pool):
    _, _, claim = watcher
    wire, fifo = fleet.wire, fleet.fifo()
    failures = []
    recovering = False

    async def fail_save(path, body):
        if path == COMMIT and "bootstrap" not in body["accepted"] and not recovering:
            failures.append((time.monotonic(), body))
            return 503

    wire.fault = fail_save
    proc = await fleet.start(fifo, WCD_RETRY_WINDOW="2.5")
    live = await wire.bootstrapped()
    first, wakes = await _arrive(db_pool, claim, 1, 1)
    assert Counter(await fifo.read_ids(2)) == Counter(first + wakes)
    await _until(lambda: failures)
    baseline = len(wire.calls)
    tail, tail_wakes = await _arrive(db_pool, claim, 2, 1)
    await asyncio.sleep(1)
    assert all(path not in {LIST, WAIT, WAKE} for path, _, _ in wire.calls[baseline:])
    assert len(failures) > 1
    assert all(body == failures[0][1] for _, body in failures)
    assert Counter(await fifo.read_ids(5)) == Counter(first + wakes + tail + tail_wakes)
    advanced = [body for path, body, _ in wire.calls if path == WAIT and body.get("advance_after")]
    assert advanced and advanced[-1]["advance_after"] == failures[0][1]["accepted"]
    assert any(line.get("event") == "watch-progress-warning" for line in fifo.drain())
    probe = fifo.path.with_suffix(".fifo.probe")
    await _until(lambda: probe.exists() and "position_unsaved" in probe.read_text())
    assert "watch position isn't being saved" in await fleet.memory_status(fifo)
    assert await db_pool.fetchval(
        "SELECT revision FROM watch_progress WHERE subscription=$1", live["subscription"],
    ) == live["revision"]
    recovering = True
    saved = await wire.saved(live["revision"], ("mail", "wake"))
    await _until(lambda: any(line.get("event") == "watch-progress-recovered"
                             for line in fifo.drain()))
    await _until(lambda: "position_unsaved" not in probe.read_text())
    assert "watch position isn't being saved" not in await fleet.memory_status(fifo)
    await _stop(proc)
    assert Counter(fifo.ids()) == Counter(first + wakes + tail + tail_wakes)
    await _assert_coverage(fleet, db_pool, saved, first + tail, wakes + tail_wakes)


@pytest.mark.asyncio
@pytest.mark.parametrize("when", ("before", "mid", "after"))
async def test_kill_before_mid_after_commit(fleet, watcher, db_pool, when):
    client, _, claim = watcher
    wire, fifo = fleet.wire, fleet.fifo()
    in_reply = asyncio.Event()
    resume = asyncio.Event()

    async def fault(path, body):
        if when == "mid" and path == COMMIT and "bootstrap" not in body["accepted"]:
            async def block_reply(reply):
                in_reply.set()
                await resume.wait()
            return block_reply

    wire.fault = fault
    first = await fleet.start(fifo, WCD_STOP_AFTER_LINE="1" if when == "before" else "0")
    live = await wire.bootstrapped()
    mail, wakes = await _arrive(db_pool, claim, 2, 2)
    await fifo.read_ids(1 if when == "before" else 4)
    if when == "mid":
        await asyncio.wait_for(in_reply.wait(), 5)
    if when != "before":
        saved = await wire.saved(live["revision"], ("mail", "wake"))
    await _stop(first, signal.SIGKILL)
    wire.fault = None
    resume.set()
    await fleet.rotate_parent(client)
    next_fifo = fleet.fifo()
    second = await fleet.start(next_fifo)
    new = (await _until(lambda: wire.replied(
        CLAIM, lambda body, reply: reply.get("epoch") not in (None, live["epoch"]),
    )))[-1]
    if when == "before":
        assert Counter(await next_fifo.read_ids(4)) == Counter(mail + wakes)
        saved = await wire.saved(live["revision"], ("mail", "wake"))
    else:
        assert new["revision"] == saved["revision"]
        await _until(lambda: any(
            path == WAIT and body.get("epoch") == new["epoch"] and body["timeout_seconds"] > 0
            for path, body, _ in wire.calls
        ))
    await _stop(second)
    assert Counter(next_fifo.ids()) == (Counter(mail + wakes) if when == "before" else Counter())
    await _assert_coverage(fleet, db_pool, saved, mail, wakes)


@pytest.mark.asyncio
async def test_epipe_reattach_displaced(fleet, watcher, db_pool):
    client, _, claim = watcher
    fifo, wire = fleet.fifo(), fleet.wire
    detach = asyncio.Event()

    async def observe_detach(path, body):
        if path == BEAT and body.get("reader_attached") is False:
            detach.set()

    wire.fault = observe_detach
    first = await fleet.start(fifo, WCD_STOP_AFTER_LINE="1")
    live = await wire.bootstrapped()
    mail, wakes = await _arrive(db_pool, claim, 2, 2)
    first_id, = await fifo.read_ids(1)
    fifo.detach()
    first.send_signal(signal.SIGCONT)
    await asyncio.wait_for(detach.wait(), 5)
    await fleet.rotate_parent(client)
    next_fifo = fleet.fifo()
    second = await fleet.start(next_fifo)
    assert Counter(await next_fifo.read_ids(4)) == Counter(mail + wakes)
    saved = await wire.saved(live["revision"], ("mail", "wake"))
    fifo.attach()
    assert await asyncio.wait_for(first.wait(), 8) == 4
    assert fifo.ids() == [first_id]
    await _stop(second)
    await _assert_coverage(fleet, db_pool, saved, mail, wakes)


@pytest.mark.asyncio
async def test_claim_timeout_no_output(fleet, watcher, db_pool):
    _, _, claim = watcher
    fifo, wire = fleet.fifo(), fleet.wire
    await _arrive(db_pool, claim, 1, 0)

    async def fail_claim(path, body):
        if path == CLAIM:
            return 503

    wire.fault = fail_claim
    proc = await fleet.start(fifo, follow=False, history=True, timeout=3)
    assert await asyncio.wait_for(proc.wait(), 6) == 4
    assert fifo.drain() == []
    assert any(p == CLAIM for p, _, _ in wire.calls)
    assert not any(p in {LIST, WAIT, WAKE, COMMIT} for p, _, _ in wire.calls)


@pytest.mark.asyncio
@pytest.mark.parametrize("code", (404, 405))
async def test_midstream_404_respawn(fleet, watcher, db_pool, code):
    _, _, claim = watcher
    fifo, wire = fleet.fifo(), fleet.wire
    first = await fleet.start(fifo)
    live = await wire.bootstrapped()

    async def missing(path, body):
        if path == WAIT and "fetch_seq" in body:
            return code

    wire.fault = missing
    mail, wakes = await _arrive(db_pool, claim, 1, 1)
    assert await asyncio.wait_for(first.wait(), 8) != 0
    assert not any(p in {LIST, WAKE} and "fetch_seq" not in b for p, b, _ in wire.calls)
    assert sum(p == STATUS for p, _, _ in wire.calls) == 1
    wire.fault = None
    next_fifo = fleet.fifo()
    second = await fleet.start(next_fifo)
    await _until(lambda: wire.replied(
        CLAIM, lambda body, reply: reply.get("epoch") not in (None, live["epoch"]),
    ))
    saved = await wire.saved(live["revision"], ("mail", "wake"))
    await _stop(second)
    assert Counter(fifo.ids() + next_fifo.ids()) == Counter(mail + wakes)
    assert sum(p == STATUS for p, _, _ in wire.calls) == 2
    await _assert_coverage(fleet, db_pool, saved, mail, wakes)


@pytest.mark.asyncio
async def test_legacy_wire(fleet, watcher, db_pool):
    _, _, claim = watcher
    fifo, wire = fleet.fifo(), fleet.wire
    # Route-level compatibility for a status endpoint without capabilities.
    async def old_status(path, body):
        if path == STATUS:
            return 404

    wire.fault = old_status
    sidecar = fifo.path.with_suffix(".fifo.seat-wakes")
    sidecar.write_text("old contents\n")
    mail, _ = await _arrive(db_pool, claim, 1, 0)
    proc = await fleet.start(fifo, follow=False, history=True, timeout=3)
    assert Counter(await fifo.read_ids(1)) == Counter(mail)
    assert await asyncio.wait_for(proc.wait(), 6) == 0
    assert [(path, query) for path, _, query in wire.calls if path == STATUS] == [
        (STATUS, f"seat={claim['seat']}&capabilities=true".encode()),
    ]
    assert not any({"progress_version", "fetch_seq", "delivery_version"} & body.keys()
                   for _, body, _ in wire.calls)
    assert not any(path == COMMIT for path, _, _ in wire.calls)
    assert sidecar.read_text() == "old contents\n"
    await _assert_unread(db_pool, mail)


@pytest.mark.asyncio
async def test_one_shot_history_isolation(fleet, watcher, db_pool):
    client, _, claim = watcher
    wire, fifo = fleet.wire, fleet.fifo()
    mail, _ = await _arrive(db_pool, claim, 2, 0)
    blocked = asyncio.Event()
    resume = asyncio.Event()

    async def fault(path, body):
        if path == COMMIT:
            blocked.set()
            await resume.wait()

    wire.fault = fault
    first = await fleet.start(fifo, follow=False, history=True, timeout=3)
    assert Counter(await fifo.read_ids(2)) == Counter(mail)
    await asyncio.wait_for(blocked.wait(), 5)
    assert first.returncode is None
    resume.set()
    live = await wire.bootstrapped()
    assert await asyncio.wait_for(first.wait(), 6) == 0
    wire.fault = None
    wire.calls.clear()
    next_fifo = fleet.fifo()
    second = await fleet.start(next_fifo, follow=False, history=True, timeout=3)
    assert Counter(await next_fifo.read_ids(2)) == Counter(mail)
    assert await asyncio.wait_for(second.wait(), 6) == 0
    assert not any(path == COMMIT for path, _, _ in wire.calls)
    assert any(path == LIST and "fetch_seq" not in body for path, body, _ in wire.calls)
    assert await db_pool.fetchval(
        "SELECT revision FROM watch_progress WHERE subscription=$1", live["subscription"],
    ) == live["revision"]
    await _assert_unread(db_pool, mail)
