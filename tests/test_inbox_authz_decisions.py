from collections import Counter, deque

import pytest
from fastapi import HTTPException

from server.services import inbox_authz


@pytest.mark.parametrize("mode", ["enforce", "report", "off"])
def test_inbox_authz_mode_decision(mode, monkeypatch):
    records = deque()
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
        assert counts == {("/test", "sample_reason"): 1}
        assert len(records) == 1
        assert records[0]["principal"] == "sample"
        assert records[0]["target_id"] == "sample-id"
    else:
        assert not records
        assert not counts
