import os
from pathlib import Path
import subprocess

import pytest


@pytest.mark.parametrize("kind", ["claude", "grok", "cursor"])
def test_registration_declares_harness(tmp_path, kind):
    curl = tmp_path / "curl"
    curl.write_text("""#!/bin/sh
echo '{"name":"example"}'
""")
    curl.chmod(0o700)
    script = Path(__file__).resolve().parents[1] / "scripts" / "wire-provider.sh"
    snippet = subprocess.check_output(
        ["bash", script, "example", "--kind", kind, "--token", "dummy"],
        env={**os.environ, "HOME": str(tmp_path), "PATH": f"{tmp_path}:{os.environ['PATH']}"},
        text=True,
    )
    if kind == "claude":
        expected = '"ENGRAM_PROVIDER": "claude"'
    elif kind == "grok":
        expected = 'ENGRAM_PROVIDER = "grok"'
    else:
        expected = '"ENGRAM_PROVIDER": "cursor"'
    assert expected in snippet
    assert "cc-memory-3.12/bin/engram-mcp" in snippet
    assert "-m" not in snippet or "engram_mcp.server" not in snippet
