"""Check the acceptance launcher without starting a server or a database."""

from unittest.mock import patch

import pytest

from acceptance import conftest


def test_scratch_server_forces_offline_model_loading(monkeypatch):
    monkeypatch.setenv("HF_HUB_OFFLINE", "0")
    monkeypatch.setenv("TRANSFORMERS_OFFLINE", "0")
    with (
        patch.object(conftest, "_ensure_db"),
        patch.object(conftest.subprocess, "Popen", side_effect=OSError("stop at spawn")) as spawn,
        pytest.raises(OSError, match="stop at spawn"),
    ):
        next(conftest.accept_server.__wrapped__())

    env = spawn.call_args.kwargs["env"]
    assert env["HF_HUB_OFFLINE"] == env["TRANSFORMERS_OFFLINE"] == "1"
