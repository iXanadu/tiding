from collections import Counter, OrderedDict, defaultdict, deque
from datetime import datetime, timezone

import pytest
from fastapi import HTTPException

from server.services import inbox_authz


@pytest.mark.parametrize("mode", ["enforce", "report", "off"])
def test_inbox_authz_mode_decision(mode, monkeypatch, caplog):
    records = defaultdict(deque)
    counts = Counter()
    monkeypatch.setattr(inbox_authz, "_recent", records)
    monkeypatch.setattr(inbox_authz, "_counts", counts)
    policy = inbox_authz.Decision("/test", {"name": "sample"}, mode)
    if mode == "enforce":
        before = inbox_authz.report_snapshot()
        with pytest.raises(HTTPException) as refusal:
            policy.refuse("sample_reason", "sample-id")
        assert refusal.value.status_code == 403
        assert refusal.value.detail == {"code": "sample_reason"}
        assert inbox_authz.report_snapshot() == before
        assert not any(entry.name == inbox_authz.__name__ for entry in caplog.records)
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


def test_enforce_partial_throttles_warnings_but_counts_every_refusal(monkeypatch, caplog):
    for name in ("_counts", "_site_counts"):
        monkeypatch.setattr(inbox_authz, name, Counter())
    monkeypatch.setattr(inbox_authz, "_recent", defaultdict(deque))
    now = 1000
    monkeypatch.setattr(inbox_authz, "monotonic", lambda: now, raising=False)
    monkeypatch.setattr(inbox_authz, "_partial_warning_deadlines", OrderedDict(), raising=False)

    reader = inbox_authz.Decision("/read", {"name": "sample"}, "enforce")
    waiter = inbox_authz.Decision("/wait", {"name": "sample"}, "enforce")
    peer = inbox_authz.Decision("/read", {"name": "peer"}, "enforce")

    def warned():
        return [entry.args[0] for entry in caplog.records if entry.name == inbox_authz.__name__]

    assert reader.refuse("unheld", "address", site="read", partial=True)
    assert reader.refuse("unheld", "address", site="read", partial=True)
    assert waiter.refuse("unheld", "address", site="wait", partial=True)
    assert reader.refuse("unheld", "other-address", site="read", partial=True)
    assert reader.refuse("other-reason", "address", site="read", partial=True)
    assert peer.refuse("unheld", "address", site="read", partial=True)
    assert [(r.principal, r.target_id, r.reason) for r in warned()] == [
        ("sample", "address", "unheld"),
        ("sample", "other-address", "unheld"),
        ("sample", "address", "other-reason"),
        ("peer", "address", "unheld"),
    ]

    now += 599
    assert reader.refuse("unheld", "address", site="read", partial=True)
    assert len(warned()) == 4
    now += 1
    assert waiter.refuse("unheld", "address", site="wait", partial=True)
    assert len(warned()) == 5
    assert warned()[-1].endpoint == "/wait"

    snapshot = inbox_authz.report_snapshot()
    assert snapshot["counts"] == [
        {"endpoint": "/read", "reason": "other-reason", "count": 1},
        {"endpoint": "/read", "reason": "unheld", "count": 5},
        {"endpoint": "/wait", "reason": "unheld", "count": 2},
    ]
    assert snapshot["counts_by_site"] == [
        dict(count, site=count["endpoint"][1:], partial=True) for count in snapshot["counts"]
    ]


def test_enforce_count_only_refusal_counts_without_a_warning(monkeypatch, caplog):
    for name in ("_counts", "_site_counts"):
        monkeypatch.setattr(inbox_authz, name, Counter())
    monkeypatch.setattr(inbox_authz, "_recent", defaultdict(deque))
    monkeypatch.setattr(inbox_authz, "_partial_warning_deadlines", OrderedDict(), raising=False)

    decision = inbox_authz.Decision("/session/addresses", {"name": "sample"}, "enforce")
    assert decision.refuse("seat_credentials_private", "other-seat",
                           site="register.credentials", partial=True, count_only=True)

    assert not [entry for entry in caplog.records if entry.name == inbox_authz.__name__]
    assert inbox_authz.report_snapshot()["counts"] == [
        {"endpoint": "/session/addresses", "reason": "seat_credentials_private", "count": 1},
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "aliases, extra",
    [
        ([], []),
        (["former"], ["current@example-host"]),
    ],
)
async def test_inbox_read_scope_uses_loaded_aliases(monkeypatch, aliases, extra):
    from server import db

    async def reject_lookup():
        pytest.fail("Alias expansion acquired a database connection")

    monkeypatch.setattr(db, "get_pool", reject_lookup)
    principal = {"name": "current", "rename_aliases": aliases, "listen_aliases": aliases}
    policy = inbox_authz.Decision("/memory/inbox", principal, "off")
    addresses = ["former@example-host", "unrelated"]
    async with inbox_authz.inbox_read_scope(policy, addresses) as (allowed, refused, conn):
        assert allowed == addresses + extra
        assert refused == []
        assert conn is None
