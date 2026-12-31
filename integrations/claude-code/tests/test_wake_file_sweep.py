import os
import subprocess
import sys
import threading
import time

import pytest

from engram_mcp import inbox_wait as iw


def aged(path):
    old = time.time() - 8 * 86400
    os.utime(path, (old, old))
    return path


def pair(root, key):
    fifo = root / f"{key}.fifo"
    os.mkfifo(fifo)
    log = root / f"{key}.log"
    log.touch()
    return aged(fifo), aged(log)


@pytest.fixture
def sweep(tmp_path, monkeypatch):
    run = subprocess.run
    commands = []

    def inspect(cmd, **kwargs):
        try:
            return run(cmd, **kwargs)
        except PermissionError:
            if cmd[0] != "ps":
                raise
            # Some test sandboxes forbid ps. Preserve the actual child's argv.
            return subprocess.CompletedProcess(cmd, 0, "\n".join(["pytest", *commands]), "")

    monkeypatch.setattr(subprocess, "run", inspect)
    return lambda: iw.sweep_wake_files(str(tmp_path / "own.fifo")), commands


def test_pair_requires_both_old_idle_and_not_own(tmp_path, sweep):
    clean, _ = sweep
    stale = pair(tmp_path, "stale")
    own = pair(tmp_path, "own")
    recent = pair(tmp_path, "recent")
    recent[1].touch()
    held = pair(tmp_path, "held")
    logging = pair(tmp_path, "logging")
    fd = os.open(held[0], os.O_NONBLOCK | os.O_RDONLY)
    try:
        with logging[1].open():
            clean()
    finally:
        os.close(fd)
    assert not any(p.exists() for p in stale)
    for paths in (own, recent, held, logging):
        assert all(p.exists() for p in paths)


def test_quiet_reader_blocked_in_open(tmp_path, sweep):
    clean, commands = sweep
    fifo, log = pair(tmp_path, "quiet")
    stale = pair(tmp_path, "stale")
    cmd = [sys.executable, "-c", "import sys; print('ready', flush=True); open(sys.argv[1])", str(fifo)]
    with subprocess.Popen(cmd, stdout=subprocess.PIPE) as child:
        try:
            commands.append(" ".join(child.args))
            assert child.stdout.readline() == b"ready\n"
            with pytest.raises(subprocess.TimeoutExpired):
                child.wait(timeout=0.1)
            clean()
            assert child.poll() is None
            assert fifo.exists() and log.exists()
            assert not any(p.exists() for p in stale)
        finally:
            child.kill()


def test_orphan_log_only(tmp_path, sweep):
    marker = tmp_path / "old.fifo.estate-survey-day"
    marker.touch()
    aged(marker)
    old_positions = tmp_path / "old.fifo.seat-wakes"
    old_positions.write_text("old contents\n")
    aged(old_positions)
    _, log = pair(tmp_path, "old")
    (tmp_path / "old.fifo").unlink()
    sweep[0]()
    assert marker.exists() and not log.exists()
    assert old_positions.read_text() == "old contents\n"


def test_daily_sweep_off_startup_path(tmp_path, monkeypatch):
    started, release = threading.Event(), threading.Event()
    calls = []

    def inspect():
        calls.append(1)
        started.set()
        release.wait(3)
        return "", set()

    monkeypatch.setattr(iw, "_wake_process_snapshot", inspect)
    pair(tmp_path, "old")
    own = str(tmp_path / "own.fifo")
    try:
        before = time.monotonic()
        worker = iw.start_wake_file_sweep(own)
        assert time.monotonic() - before < 1
        assert started.wait(2)
        iw.sweep_wake_files(own)
    finally:
        release.set()
    worker.join(2)
    pair(tmp_path, "another")
    iw.sweep_wake_files(own)
    assert calls == [1]
    aged(tmp_path / ".wake-file-sweep")
    iw.sweep_wake_files(own)
    assert calls == [1, 1]


@pytest.mark.parametrize("error", [FileNotFoundError("lsof"), PermissionError("ps")])
def test_inspection_failure_keeps_pair(tmp_path, monkeypatch, capsys, error):
    paths = pair(tmp_path, "old")

    def fail(*args, **kwargs):
        raise error

    monkeypatch.setattr(subprocess, "run", fail)
    iw.sweep_wake_files(str(tmp_path / "own.fifo"))
    assert all(p.exists() for p in paths)
    assert len(capsys.readouterr().err.splitlines()) == 1


def test_vanishing_log_spares_fifo(tmp_path, monkeypatch, capsys):
    fifo, log = pair(tmp_path, "old")

    def inspect():
        log.unlink()
        return "", set()

    monkeypatch.setattr(iw, "_wake_process_snapshot", inspect)
    iw.sweep_wake_files(str(tmp_path / "own.fifo"))
    assert fifo.exists()
    assert len(capsys.readouterr().err.splitlines()) == 1


def test_no_symlinks_or_wrong_types(tmp_path, sweep):
    outside = tmp_path / "other"
    outside.mkdir()
    target = pair(outside, "target")
    alias = tmp_path / "alias"
    alias.symlink_to(outside)
    iw.sweep_wake_files(str(alias / "own.fifo"))
    (tmp_path / "link.log").symlink_to(target[1])
    fifo, log = pair(tmp_path, "linked")
    fifo.unlink()
    fifo.symlink_to(target[0])
    regular = tmp_path / "regular.fifo"
    regular.touch()
    aged(regular)
    sweep[0]()
    assert fifo.is_symlink() and (tmp_path / "link.log").is_symlink()
    assert all(p.exists() for p in (*target, log, regular))
