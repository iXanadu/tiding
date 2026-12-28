"""Verify the shared readiness helper is present in standalone client packages."""

import os
from pathlib import Path
import platform
import shutil
import subprocess
import sys
from tempfile import TemporaryDirectory

import pytest

ROOT = Path(__file__).resolve().parents[1]
CANONICAL = ROOT / "scripts/health_usable.py"
PACKAGES = {"claude-code": "engram_mcp", "python-client": "engram_client"}


def test_packaged_health_sources_match():
    for directory, module in PACKAGES.items():
        helper = ROOT / "integrations" / directory / "src" / module / "_health.py"
        assert not helper.is_symlink()
        assert helper.read_bytes() == CANONICAL.read_bytes(), f"Regenerate {helper.name} for {module}"


@pytest.mark.skipif(
    os.environ.get("ENGRAM_TEST_PACKAGE_WHEELS") != "1",
    reason="release wheel check requires pyenv and a package index; set ENGRAM_TEST_PACKAGE_WHEELS=1",
)
def test_health_helper_in_installed_wheels(tmp_path):
    original_pyenv_root = Path(subprocess.check_output(["pyenv", "root"], text=True).strip())
    with TemporaryDirectory(dir=tmp_path) as temporary:
        scratch = Path(temporary)
        pyenv_root = scratch / "pyenv"
        version = platform.python_version()
        base_bin = pyenv_root / "versions" / version / "bin"
        base_bin.mkdir(parents=True)
        for executable in (Path(sys.base_prefix) / "bin").iterdir():
            (base_bin / executable.name).symlink_to(executable)
        if (original_pyenv_root / "plugins").is_dir():
            (pyenv_root / "plugins").symlink_to(original_pyenv_root / "plugins", target_is_directory=True)
        env = {**os.environ, "PYENV_ROOT": str(pyenv_root), "TMPDIR": str(scratch),
               "PIP_CACHE_DIR": str(scratch / "pip-cache"), "PIP_DISABLE_PIP_VERSION_CHECK": "1"}
        env.pop("PYTHONPATH", None)
        env.pop("PYENV_VERSION", None)
        venv_name = f"tiding-health-wheel-{sys.version_info.major}.{sys.version_info.minor}"
        subprocess.run(["pyenv", "virtualenv", version, venv_name],
                       cwd=scratch, env=env, check=True, capture_output=True, timeout=120)
        python = pyenv_root / "versions" / venv_name / "bin/python"
        pip = [str(python), "-I", "-m", "pip", "--quiet"]
        wheels = scratch / "wheels"
        for directory in PACKAGES:
            package = ROOT / "integrations" / directory
            isolated = scratch / directory
            shutil.copytree(package / "src", isolated / "src", symlinks=True,
                            ignore=shutil.ignore_patterns("__pycache__", "*.egg-info"))
            shutil.copyfile(package / "pyproject.toml", isolated / "pyproject.toml")
            subprocess.run([*pip, "wheel", "--no-deps", "--wheel-dir", str(wheels), "."],
                           cwd=isolated, env=env, check=True, capture_output=True, timeout=180)
        paths = sorted(wheels.glob("*.whl"))
        assert len(paths) == len(PACKAGES)
        subprocess.run([*pip, "install", *paths], cwd=scratch, env=env,
                       check=True, capture_output=True, timeout=180)
        subprocess.run(
            [str(python), "-I", "-c", """
from importlib import import_module
from pathlib import Path
import sys

source = Path(sys.argv[1]).read_bytes()
for name in sys.argv[2:]:
    helper = import_module(f"{name}._health")
    path = Path(helper.__file__)
    assert path.resolve().is_relative_to(Path(sys.prefix).resolve())
    assert not path.is_symlink() and path.read_bytes() == source
    payload = {"status": "degraded", "checks": {"postgres": True, "embeddings": True}}
    assert helper.health_usable(200, payload)
    assert not helper.health_usable(201, payload)
""", str(CANONICAL), *PACKAGES.values()],
            cwd=scratch, env=env, check=True, capture_output=True, timeout=30,
        )
