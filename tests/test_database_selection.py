import runpy
from pathlib import Path

import pytest

from server.config import settings


def load_test_db_name(monkeypatch, name=None, configured="engram"):
    monkeypatch.setattr(settings, "db_name", configured)
    if name is None:
        monkeypatch.delenv("ENGRAM_TEST_DB_NAME", raising=False)
    else:
        monkeypatch.setenv("ENGRAM_TEST_DB_NAME", name)
    return runpy.run_path(str(Path(__file__).with_name("conftest.py")))["TEST_DB_NAME"]


def test_database_name_default_and_override(monkeypatch):
    assert load_test_db_name(monkeypatch) == "engram_test"
    name = "engram_test_" + "9" * 51
    assert load_test_db_name(monkeypatch, name) == name


@pytest.mark.parametrize("name", [
    "", "other_test", "engram", "engram_test-b", 'engram_test"', "engram_test_A",
    "engram_test_" + "a" * 52,
])
def test_invalid_test_db_name(monkeypatch, name):
    with pytest.raises(pytest.UsageError, match="ENGRAM_TEST_DB_NAME.*engram_test.*63"):
        load_test_db_name(monkeypatch, name)


def test_configured_database_is_refused(monkeypatch):
    name = "engram_test_live"
    with pytest.raises(pytest.UsageError, match="configured database"):
        load_test_db_name(monkeypatch, name, configured=name)
