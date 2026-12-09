from collections import Counter, defaultdict, deque
from datetime import datetime, timezone

import pytest
from fastapi import HTTPException

from server.services import inbox_authz


@pytest.mark.parametrize("mode", ["enforce", "report", "off"])
def test_inbox_authz_mode_decision(mode, monkeypatch):
    records = defaultdict(deque)
    counts = Counter()
    monkeypatch.setattr(inbox_authz, "_recent", records)
    monkeypatch.setattr(inbox_authz, "_counts", counts)
    policy = inbox_authz.Decision("/test", {"name": "sample"}, mode)
    if mode == "enforce":
        with pytest.raises(HTTPException) as refusal:
            policy.refuse("sample_reason", "sample-id")
        assert refusal.value.status_code == 403
        assert refusal.value.detail == {"code": "sample_reason"}
    else:
        assert policy.refuse("sample_reason", "sample-id") is False
        assert policy.refuse("other_reason", "sample-id") is False
    assert policy.checking is (mode != "off")
    if mode == "report":
        assert counts == {("/test", "sample_reason", "sample"): 1}
        assert len(records) == 1
        record, = records[("/test", "sample_reason", "sample")]
        assert record["principal"] == "sample"
        assert record["target_id"] == "sample-id"
    else:
        assert not records
        assert not counts


def test_report_keeps_totals_and_counts_each_principal(monkeypatch):
    monkeypatch.setattr(inbox_authz, "_recent", defaultdict(deque))
    monkeypatch.setattr(inbox_authz, "_counts", Counter())
    endpoint, reason = "/session/seats", "seat_credentials_private"
    for name in ("one", "one", "two"):
        policy = inbox_authz.Decision(endpoint, {"name": name}, "report")
        assert policy.refuse(reason, count_only=True) is False
        assert policy.refuse(reason, count_only=True) is False
    snapshot = inbox_authz.report_snapshot()
    assert snapshot["recent"] == []
    assert snapshot["counts"] == [{"endpoint": endpoint, "reason": reason, "count": 3}]
    assert snapshot["counts_by_principal"] == [
        {"endpoint": endpoint, "reason": reason, "principal": "one", "count": 2},
        {"endpoint": endpoint, "reason": reason, "principal": "two", "count": 1},
    ]


def test_report_exposes_stable_counting_since_and_logs_once(monkeypatch, caplog):
    monkeypatch.setattr(inbox_authz, "_recent", defaultdict(deque))
    monkeypatch.setattr(inbox_authz, "_counts", Counter())
    started = inbox_authz.report_snapshot()["counting_since"]
    policy = inbox_authz.Decision("/test", {"name": "sample"}, "report")
    policy.refuse("sample_reason", "sample-id")
    policy.refuse("sample_reason", "another-id")
    snapshot = inbox_authz.report_snapshot()
    record, = snapshot["recent"]
    assert snapshot["counting_since"] == started
    assert datetime.fromisoformat(started) <= datetime.fromisoformat(record["at"]) <= datetime.now(timezone.utc)
    logged = [entry.getMessage() for entry in caplog.records if entry.name == inbox_authz.__name__]
    assert len(logged) == 1
    assert all(value in logged[0] for value in ("sample", "/test", "sample_reason", "sample-id"))
