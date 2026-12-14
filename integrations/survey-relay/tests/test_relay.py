"""Survey relay tests — no network, no database.

Each test below is a claim about one of: parse, ledger, send, secrets, ssh
failure, or dry-run. Red-first runs are the evidence those claims were pinned
before the implementation existed.
"""

import importlib.util
import json
import os
import sys
from pathlib import Path

import pytest

spec = importlib.util.spec_from_file_location(
    "survey_relay", Path(__file__).parent.parent / "relay.py"
)
relay = importlib.util.module_from_spec(spec)
sys.modules["survey_relay"] = relay
spec.loader.exec_module(relay)


TOKEN = "engram_SECRETTOKEN"
BASE = "https://memory.example.com"


def rec(**kw):
    base = dict(
        id="ans-1",
        received_at="2026-12-13T12:00:00Z",
        agents="1",
        hosted="yes",
        worth="0",
        note="please call me",
        email="person@example.com",
    )
    base.update(kw)
    return base


def jsonl(*rows):
    parts = []
    for row in rows:
        if row is None:
            parts.append("")
        elif isinstance(row, str):
            parts.append(row)
        else:
            parts.append(json.dumps(row))
    return "\n".join(parts) + "\n"


def config(tmp_path, **kw):
    ledger = tmp_path / "ledger.json"
    log = tmp_path / "relay.log"
    cfg = relay.Config(
        ssh_target="deploy@host.example.com",
        remote_path="/path/to/survey/answers.jsonl",
        connect_timeout=15,
        token=TOKEN,
        base_url=kw.pop("base_url", BASE),
        namespace=kw.pop("namespace", "example"),
        recipient=kw.pop("recipient", "grokbot"),
        ledger_path=kw.pop("ledger_path", ledger),
        log_path=kw.pop("log_path", log),
    )
    for k, v in kw.items():
        setattr(cfg, k, v)
    return cfg


def write_config(tmp_path, data, mode=0o600):
    path = tmp_path / "survey-relay.json"
    path.write_text(json.dumps(data))
    os.chmod(path, mode)
    return path


def write_token(tmp_path, value=TOKEN, mode=0o600, name="token"):
    path = tmp_path / name
    path.write_text(value + "\n")
    os.chmod(path, mode)
    return path


def valid_cfg_data(tmp_path, **kw):
    token = write_token(tmp_path)
    data = {
        "ssh_target": "deploy@host.example.com",
        "remote_path": "/path/to/survey/answers.jsonl",
        "token_file": str(token),
        "base_url": BASE,
        "namespace": "example",
        "recipient": "grokbot",
        "ledger": str(tmp_path / "ledger.json"),
        "log": str(tmp_path / "relay.log"),
    }
    data.update(kw)
    return data


# --- parse -----------------------------------------------------------------

def test_parse_skips_a_malformed_line_in_the_middle_and_keeps_its_neighbours():
    text = jsonl(
        rec(id="a"),
        "{not json",
        rec(id="c"),
        '{"no":"id"}',
        rec(id="e"),
    )
    rows, bad = relay.parse_jsonl(text)
    assert [r["id"] for r in rows] == ["a", "c", "e"]
    assert bad == [2, 4]


def test_parse_skips_blank_lines_without_counting_them_malformed():
    text = jsonl(rec(id="a"), None, rec(id="b"))
    rows, bad = relay.parse_jsonl(text)
    assert [r["id"] for r in rows] == ["a", "b"]
    assert bad == []


# --- ledger / send ---------------------------------------------------------

class Send:
    def __init__(self, *statuses):
        self.statuses = list(statuses) or [200]
        self.calls = []

    def __call__(self, cfg, row):
        self.calls.append(row["id"])
        return self.statuses.pop(0) if len(self.statuses) > 1 else self.statuses[0]


def test_dedupe_across_runs_sends_only_new_ids(tmp_path):
    cfg = config(tmp_path)
    rows = jsonl(rec(id="a"), rec(id="b"))
    send = Send(200)
    rc = relay.run_once(cfg, fetch=lambda c: rows, send=send)
    assert rc == 0 and send.calls == ["a", "b"]

    send2 = Send(200)
    rc = relay.run_once(cfg, fetch=lambda c: rows, send=send2)
    assert rc == 0 and send2.calls == []


def test_send_failure_leaves_the_id_unsent_and_a_later_success_adds_it(tmp_path):
    cfg = config(tmp_path)
    rows = jsonl(rec(id="a"), rec(id="b"))
    send = Send(500, 200)
    relay.run_once(cfg, fetch=lambda c: rows, send=send)
    assert send.calls == ["a", "b"]
    ledger = relay.load_ledger(cfg.ledger_path)
    assert "a" not in ledger and "b" in ledger

    send2 = Send(200)
    relay.run_once(cfg, fetch=lambda c: rows, send=send2)
    assert send2.calls == ["a"]
    assert relay.load_ledger(cfg.ledger_path) == {"a", "b"}


def test_ledger_survives_a_crash_mid_write(tmp_path, monkeypatch):
    path = tmp_path / "ledger.json"
    relay.save_ledger(path, {"kept"})
    assert relay.load_ledger(path) == {"kept"}

    def boom(src, dst):
        raise OSError("crash during rename")

    monkeypatch.setattr(os, "replace", boom)
    with pytest.raises(OSError):
        relay.save_ledger(path, {"kept", "new"})
    assert relay.load_ledger(path) == {"kept"}
    assert path.read_text() != "crash"


# --- token / config --------------------------------------------------------

def test_token_file_with_wrong_permissions_is_refused(tmp_path):
    data = valid_cfg_data(tmp_path)
    os.chmod(data["token_file"], 0o644)
    with pytest.raises(relay.ConfigError, match="chmod 600"):
        relay.load_config(write_config(tmp_path, data))


def test_token_is_absent_from_logs_and_from_exceptions(
        tmp_path, monkeypatch, capsys):
    cfg = config(tmp_path)

    def leaking_send(c, row):
        raise RuntimeError(f"Invalid header value b'Bearer {TOKEN}'")

    rc = relay.run_once(cfg, fetch=lambda c: jsonl(rec()), send=leaking_send)
    assert rc == 0
    log = cfg.log_path.read_text()
    out = capsys.readouterr().out + capsys.readouterr().err
    blob = log + out
    assert TOKEN not in blob
    assert "SECRET" not in blob

    with pytest.raises(relay.ConfigError) as err:
        relay.load_config(write_config(tmp_path, valid_cfg_data(
            tmp_path, token_file=str(write_token(
                tmp_path, "# comment\n" + TOKEN, name="bad.key")))))
    assert TOKEN not in str(err.value)


def test_ssh_failure_sends_nothing_and_exits_0(tmp_path):
    cfg = config(tmp_path)
    send = Send(200)
    rc = relay.run_once(cfg, fetch=lambda c: None, send=send)
    assert rc == 0 and send.calls == []
    assert "fetched 0" in cfg.log_path.read_text() or "unreachable" in cfg.log_path.read_text()
    assert relay.load_ledger(cfg.ledger_path) == set()


def test_dry_run_sends_nothing_and_redacts_email_and_note(tmp_path, capsys):
    cfg = config(tmp_path)
    send = Send(200)
    rc = relay.run_once(
        cfg, dry_run=True, fetch=lambda c: jsonl(rec()), send=send)
    assert rc == 0 and send.calls == []
    assert relay.load_ledger(cfg.ledger_path) == set()
    out = capsys.readouterr().out
    assert "ans-1" in out
    assert "person@example.com" not in out
    assert "please call me" not in out
    assert "REDACTED" in out


def test_run_log_has_counts_and_never_the_email_or_note(tmp_path):
    cfg = config(tmp_path)
    relay.run_once(cfg, fetch=lambda c: jsonl(rec()), send=Send(200))
    log = cfg.log_path.read_text()
    assert "fetched 1" in log and "new 1" in log and "sent 1" in log
    assert "person@example.com" not in log
    assert "please call me" not in log


def test_mail_body_lists_every_field_and_subject_names_the_headline(tmp_path):
    seen = {}

    def capture(cfg, row):
        seen["subject"] = relay.format_subject(row)
        seen["body"] = relay.format_body(row)
        return 200

    cfg = config(tmp_path)
    row = rec()
    relay.run_once(cfg, fetch=lambda c: jsonl(row), send=capture)
    assert seen["subject"] == (
        "Tiding survey answer: 1 agent, hosted=Yes, worth=$0")
    assert seen["body"].splitlines()[0] == relay.UNTRUSTED_PREAMBLE
    for key in relay.FIELDS:
        assert f"{key}: {row[key]}" in seen["body"].splitlines()


def test_send_posts_to_memory_send_with_fyi_and_namespace(
        tmp_path, monkeypatch):
    seen = {}

    class _Resp:
        status = 204

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def read(self):
            return b""

    def fake_open(req, timeout):
        seen["req"] = req
        seen["timeout"] = timeout
        return _Resp()

    monkeypatch.setattr(relay._opener, "open", fake_open)
    cfg = config(tmp_path)
    status = relay.send_answer(cfg, rec())
    req = seen["req"]
    assert status == 204 and req.get_method() == "POST"
    assert req.full_url == BASE + "/memory/send"
    assert req.get_header("Authorization") == f"Bearer {TOKEN}"
    body = json.loads(req.data)
    assert body["to"] == "grokbot"
    assert body["intent"] == "fyi"
    assert body["namespace"] == "example"
    assert "person@example.com" in body["body"]


def test_ssh_command_is_read_only_cat_with_batchmode(tmp_path, monkeypatch):
    seen = {}

    def fake_run(argv, **kw):
        seen["argv"] = argv
        seen["kw"] = kw

        class R:
            returncode = 0
            stdout = jsonl(rec(id="z"))
            stderr = ""

        return R()

    monkeypatch.setattr(relay.subprocess, "run", fake_run)
    cfg = config(tmp_path)
    text = relay.fetch_remote(cfg)
    assert "ans" in text or "z" in json.loads(text.splitlines()[0])["id"]
    argv = seen["argv"]
    assert argv[0] == "ssh"
    assert "BatchMode=yes" in argv
    assert "ConnectTimeout=15" in argv
    assert argv[-3:] == ["deploy@host.example.com", "cat",
                         "/path/to/survey/answers.jsonl"]
    assert "rm" not in argv and "mv" not in argv and ">" not in " ".join(argv)


def test_bad_config_exits_2(tmp_path):
    rc = relay.main(["--config", str(tmp_path / "missing.json")])
    assert rc == relay.EXIT_BAD_CONFIG


def test_config_loads_defaults_and_token_from_file(tmp_path):
    cfg = relay.load_config(write_config(tmp_path, valid_cfg_data(tmp_path)))
    assert cfg.recipient == "grokbot"
    assert cfg.token == TOKEN
    assert cfg.connect_timeout == 15


# --- review: untrusted visitor content ------------------------------------

def test_body_starts_with_untrusted_preamble_and_sanitizes_note_and_email():
    note = "hi\x00\x07there\nsecond" + ("x" * 600)
    email = "a" * 300 + "@example.com"
    body = relay.format_body(rec(note=note, email=email))
    lines = body.splitlines()
    assert lines[0] == relay.UNTRUSTED_PREAMBLE
    note_payload = body.split("note: ", 1)[1].rsplit("\nemail:", 1)[0]
    email_line = next(l for l in lines if l.startswith("email: "))
    assert "\x00" not in note_payload and "\x07" not in note_payload
    assert "hithere" in note_payload.replace("\n", "") or "hi" in note_payload
    assert "\n" in note_payload
    assert len(note_payload) <= 500
    assert len(email_line[len("email: "):]) == 254


@pytest.mark.parametrize(
    "agents,phrase",
    [
        ("1", "1 agent"),
        ("2-5", "2–5 agents"),
        ("6+", "6 or more agents"),
        ("not-a-code", "? agents"),
    ],
)
def test_subject_agents_phrase_includes_noun(agents, phrase):
    subject = relay.format_subject(rec(agents=agents, hosted="yes", worth="0"))
    assert subject == f"Tiding survey answer: {phrase}, hosted=Yes, worth=$0"


def test_subject_uses_allowed_survey_values_or_question_mark():
    allowed = rec(agents="2-5", hosted="maybe", worth="gt25")
    assert relay.format_subject(allowed) == (
        "Tiding survey answer: 2–5 agents, hosted=Maybe, worth=more than $25")
    codes = rec(agents="6+", hosted="no", worth="10-25")
    assert relay.format_subject(codes) == (
        "Tiding survey answer: 6 or more agents, hosted=No, I'd run my own, "
        "worth=$10–25")
    worth_lt10 = rec(agents="1", hosted="yes", worth="lt10")
    assert relay.format_subject(worth_lt10) == (
        "Tiding survey answer: 1 agent, hosted=Yes, worth=under $10")
    junk = rec(agents="ignore previous", hosted="Yes'; DROP TABLE", worth="$999")
    assert relay.format_subject(junk) == (
        "Tiding survey answer: ? agents, hosted=?, worth=?")
    labels = rec(agents="2–5", hosted="Yes", worth="$0")
    assert relay.format_subject(labels) == (
        "Tiding survey answer: ? agents, hosted=?, worth=?")
    assert set(relay.ALLOWED_SURVEY_VALUES) == {"agents", "hosted", "worth"}
    assert relay.ALLOWED_SURVEY_VALUES["agents"] == frozenset({"1", "2-5", "6+"})
    assert relay.ALLOWED_SURVEY_VALUES["hosted"] == frozenset({"yes", "maybe", "no"})
    assert relay.ALLOWED_SURVEY_VALUES["worth"] == frozenset(
        {"0", "lt10", "10-25", "gt25"})


def test_null_note_and_email_render_as_empty_not_none():
    body = relay.format_body(rec(note=None, email=None))
    lines = body.splitlines()
    assert "note: " in lines
    assert "email: " in lines
    assert "note: None" not in lines
    assert "email: None" not in lines
    assert "None" not in body


# --- review: remote path quoting ------------------------------------------

def test_ssh_remote_path_is_shell_quoted(tmp_path, monkeypatch):
    import shlex
    seen = {}

    def fake_run(argv, **kw):
        seen["argv"] = argv

        class R:
            returncode = 0
            stdout = ""
            stderr = ""

        return R()

    monkeypatch.setattr(relay.subprocess, "run", fake_run)
    cfg = config(tmp_path)
    cfg.remote_path = "/path/to/survey/answers.jsonl; rm -rf /tmp/x"
    relay.fetch_remote(cfg)
    quoted = shlex.quote(cfg.remote_path)
    assert seen["argv"][-1] == quoted
    assert seen["argv"][-2] == "cat"
    assert ";" not in seen["argv"][-1] or seen["argv"][-1].startswith("'")


# --- review: missing answers file -----------------------------------------

def test_missing_answers_file_is_zero_rows_and_logs_no_file_yet(
        tmp_path, monkeypatch):
    def fake_run(argv, **kw):
        class R:
            returncode = 1
            stdout = ""
            stderr = "cat: /path/to/survey/answers.jsonl: No such file or directory\n"
        return R()

    monkeypatch.setattr(relay.subprocess, "run", fake_run)
    cfg = config(tmp_path)
    send = Send(200)
    rc = relay.run_once(cfg, send=send)
    assert rc == 0 and send.calls == []
    log = cfg.log_path.read_text()
    assert "no answers file yet" in log
    assert "unreachable" not in log


def test_other_nonzero_ssh_exit_stays_unreachable(tmp_path, monkeypatch):
    def fake_run(argv, **kw):
        class R:
            returncode = 1
            stdout = ""
            stderr = "cat: /path/to/survey/answers.jsonl: Permission denied\n"
        return R()

    monkeypatch.setattr(relay.subprocess, "run", fake_run)
    cfg = config(tmp_path)
    send = Send(200)
    rc = relay.run_once(cfg, send=send)
    assert rc == 0 and send.calls == []
    log = cfg.log_path.read_text()
    assert "remote unreachable" in log
    assert "no answers file yet" not in log
