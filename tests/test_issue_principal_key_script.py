import io
import json
import runpy
import stat
import sys
from pathlib import Path
from urllib.error import HTTPError

import pytest


SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "issue-principal-key.py"


@pytest.mark.parametrize("error", [False, True])
def test_install_named_key_keeps_credentials_private(monkeypatch, capsys, tmp_path, error):
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    admin_token = "fixture-admin-secret"
    raw_token = "engram_" + "A" * 43
    token_file = tmp_path / "admin"
    token_file.write_text(admin_token + "\n")
    monkeypatch.delenv("ENGRAM_ADMIN_TOKEN", raising=False)
    for name, value in {
        "ENGRAM_IDENTITY": "machine-identity",
        "ENGRAM_KEY_NAME": "laptop",
        "ENGRAM_PRINCIPAL": "fixture-agent",
        "ENGRAM_ADMIN_TOKEN_FILE": str(token_file),
        "ENGRAM_API_URL": "https://primary.example.org",
    }.items():
        monkeypatch.setenv(name, value)
    monkeypatch.setattr(sys, "argv", [str(SCRIPT)])
    calls = []

    class Opener:
        def open(self, request, timeout):
            calls.append(request)
            assert request.get_method() == "POST"
            assert request.get_header("Authorization") == "Bearer " + admin_token
            assert request.full_url == "https://primary.example.org/admin/principals/fixture-agent/keys"
            assert json.loads(request.data) == {"name": "laptop"}
            body = io.BytesIO(json.dumps({"raw_token": raw_token}).encode())
            if error:
                raise HTTPError(request.full_url, 409, admin_token, {}, body)
            return body

    monkeypatch.setattr("urllib.request.build_opener", lambda *_args: Opener())
    script = runpy.run_path(str(SCRIPT))
    assert script["main"]() == int(error)
    output = capsys.readouterr()
    assert "engram_" not in output.out + output.err
    assert admin_token not in output.out + output.err
    identity = tmp_path / ".config" / "engram" / "identities" / "machine-identity"
    if error:
        assert not identity.exists()
    else:
        assert stat.S_IMODE(identity.stat().st_mode) == 0o600
        assert "memory_api_token=" + raw_token in identity.read_text()
        assert script["main"]() == 1
        assert len(calls) == 1
        monkeypatch.setenv("ENGRAM_IDENTITY", "../other")
        assert script["main"]() == 1
        assert len(calls) == 1
