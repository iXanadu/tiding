import os
from pathlib import Path
import subprocess

import pytest


@pytest.mark.parametrize("kind", ["claude", "grok"])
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
    expected = '"ENGRAM_PROVIDER": "claude"' if kind == "claude" else 'ENGRAM_PROVIDER = "grok"'
    assert expected in snippet
