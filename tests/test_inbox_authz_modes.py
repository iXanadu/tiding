"""End-to-end off/report mode tests for inbox authorization.

Criterion 19b: a caller that is neither sender nor holder still has the
legacy request carried out. Report mode adds exactly one admin-visible
record unless the decision is counted only; off mode adds none. Enforce is
covered elsewhere.
"""

from collections import Counter, defaultdict
from datetime import datetime, timezone

import pytest
import pytest_asyncio

from server.config import settings
from server.services import inbox_authz
from server.services.memory_service import inbox_autoresolve_stale
from tests.test_inbox_authz import claim, claim_data, inbox, secured_inbox, send

FINDINGS = ("F1", "F2", "F3", "F4", "F5", "F6", "F8", "F9", "F9b", "F11", "F12", "F14")
ENDPOINTS = {
    "F1": "/memory/inbox",
    "F2": "/memory/inbox/resolve",
    "F3": "/memory/inbox/archive",
    "F4": "/memory/inbox/resolve-thread",
    "F5": "/memory/send",
    "F6": "/memory/inbox/ack",
    "F8": "/session/claim",
    "F9": "/session/death",
    "F9b": "/session/death",
    "F11": "/session/death",
    "F12": "/memory/wake/poll",
    "F14": "/session/seats",
}


@pytest_asyncio.fixture
async def mode_env(secured_inbox, monkeypatch, request):
    mode = request.param
    monkeypatch.setattr(settings, "inbox_authz_mode", mode)
    monkeypatch.setattr(inbox_authz, "_recent", defaultdict(inbox_authz._recent.default_factory))
    monkeypatch.setattr(inbox_authz, "_counts", Counter())
    monkeypatch.setattr(inbox_authz, "_site_counts", Counter())
    client, project, actors = secured_inbox
    yield client, project, actors, mode


def _secret_in(record: dict) -> bool:
    blob = str(record).lower()
    return "private-note" in blob or "false-page" in blob


async def _report(client, admin):
    response = await client.get("/admin/inbox-authz/report", headers=admin)
    assert response.status_code == 200, response.text
    return response.json()


def _assert_report(snapshot, mode, endpoint):
    if mode == "off":
        assert snapshot["recent"] == []
        assert snapshot["counts"] == []
        assert snapshot["counts_by_site"] == []
        return
    if endpoint == "/session/seats":
        assert snapshot["recent"] == []
        assert snapshot["counts_by_site"] == [{
            "endpoint": endpoint, "reason": "seat_credentials_private", "count": 1,
            "site": "seats.credentials", "partial": True,
        }]
        assert snapshot["counts"] == [{
            "endpoint": endpoint, "reason": "seat_credentials_private", "count": 1,
        }]
        return
    assert len(snapshot["recent"]) == 1, snapshot
    record = snapshot["recent"][0]
    assert record["endpoint"] == endpoint
    assert record["reason"]
    assert not _secret_in(record)
    matching = [row for row in snapshot["counts"]
                if row["endpoint"] == endpoint and row["reason"] == record["reason"]]
    assert matching == [{"endpoint": endpoint, "reason": record["reason"], "count": 1}]


async def _mail(client, actors, project, **fields):
    target = f"{project}-holder"
    return await send(client, actors["reader"], target, body="private-note", **fields), target


async def _noop():
    return None


async def _run(finding, client, project, actors, db_pool):
    peer, holder, reader = actors["peer"], actors["holder"], actors["reader"]
    followup = _noop
    if finding == "F1":
        message, target = await _mail(client, actors, project)
        response = await client.post("/memory/inbox", headers=peer, json={
            "listen_set": [target], "unread_only": True,
        })
        assert response.status_code == 200, response.text
        listed = response.json()["messages"]
        assert message in [m["id"] for m in listed]
        assert "private-note" in [m["body"] for m in listed if m["id"] == message][0]
        return response, followup
    if finding == "F2":
        message, target = await _mail(client, actors, project)
        response = await client.post(f"/memory/inbox/{message}/resolve", headers=peer,
                                     json={"reader_identity": target})
        assert response.status_code == 200, response.text
        status = await db_pool.fetchval("SELECT metadata->>'status' FROM memories WHERE key = $1",
                                        message)
        assert status == "resolved"
        return response, followup
    if finding == "F3":
        message, target = await _mail(client, actors, project)
        response = await client.post(f"/memory/inbox/{message}/archive", headers=peer,
                                     json={"reader_identity": target})
        assert response.status_code == 200, response.text
        listed = await inbox(client, holder, [target], include_resolved=True, unread_only=False)
        assert message not in [m["id"] for m in listed["messages"]]
        return response, followup
    if finding == "F4":
        thread = f"sample/{project}"
        message, target = await _mail(client, actors, project, thread_id=thread)
        response = await client.post("/memory/inbox/resolve-thread", headers=peer, json={
            "thread_id": thread, "listen_set": [target], "reader_identity": target,
        })
        assert response.status_code == 200, response.text
        assert response.json()["resolved"] >= 1
        status = await db_pool.fetchval("SELECT metadata->>'status' FROM memories WHERE key = $1",
                                        message)
        assert status == "resolved"
        return response, followup
    if finding == "F5":
        original, target = await _mail(client, actors, project)
        response = await client.post("/memory/send", headers=peer, json={
            "to": f"{project}-peer", "body": "private-note", "supersedes": original,
        })
        assert response.status_code == 200, response.text
        status = await db_pool.fetchval("SELECT metadata->>'status' FROM memories WHERE key = $1",
                                        original)
        assert status == "superseded"
        return response, followup
    if finding == "F6":
        message, target = await _mail(client, actors, project)
        response = await client.post(f"/memory/inbox/{message}/ack", headers=peer,
                                     json={"reader_identity": target})
        assert response.status_code == 200, response.text
        await db_pool.execute(
            "UPDATE memories SET created_at = NOW() - INTERVAL '4 days' WHERE key = $1", message)
        assert await inbox_autoresolve_stale() >= 1
        status = await db_pool.fetchval("SELECT metadata->>'status' FROM memories WHERE key = $1",
                                        message)
        assert status == "resolved"
        return response, followup
    if finding == "F8":
        seat = f"{project}-parked"
        message = await send(client, reader, seat, body="private-note")
        response = await client.post("/session/claim", headers=peer, json={
            **claim_data(project), "session_key": f"{project}-stranger",
            "preferred_seat": seat,
        })
        assert response.status_code == 200, response.text
        assert response.json()["seat"] == seat
        assert "inherited_parked_mail" in (response.json().get("warning") or "")

        async def read_inherited():
            listed = await inbox(client, peer, [seat], unread_only=True)
            assert message in [m["id"] for m in listed["messages"]]

        return response, read_inherited
    if finding in ("F9", "F9b"):
        data = dict(claim_data(project), preferred_seat=f"{project}-live")
        seat = await claim(client, holder, data)
        if finding == "F9":
            await send(client, reader, seat, body="private-note")
        response = await client.post("/session/death", headers=peer, json={
            "session_key": data["session_key"], "seat": seat, "project": project,
            "provider": data["provider"], "host": data["host"],
            "died_at": datetime.now(timezone.utc).isoformat(), "cause": "forged",
        })
        assert response.status_code == 200, response.text

        async def steal_seat():
            steal = await client.post("/session/claim", headers=peer, json={
                **data, "session_key": f"{project}-thief",
                "session_nonce": f"{project}-thief-nonce", "preferred_seat": seat,
            })
            assert steal.status_code == 200, steal.text
            assert steal.json()["seat"] == seat

        return response, steal_seat
    if finding == "F11":
        data = claim_data(project)
        seat = await claim(client, holder, data)
        response = await client.post("/session/death", headers=reader, json={
            "session_key": data["session_key"], "seat": seat, "project": project,
            "provider": data["provider"], "host": data["host"],
            "died_at": datetime.now(timezone.utc).isoformat(), "cause": "forged",
        })
        assert response.status_code == 200, response.text
        return response, followup
    if finding == "F12":
        target = f"{project}-holder"
        sent = await client.post("/memory/wake", headers=peer, json={
            "to": target, "ref": f"sample/{project}", "note": "false-page",
        })
        assert sent.status_code == 200, sent.text
        # Isolate the poll: wake send is a different endpoint.
        inbox_authz._recent.clear()
        inbox_authz._counts.clear()
        inbox_authz._site_counts.clear()
        response = await client.post("/memory/wake/poll", headers=peer, json={
            "listen_set": [target], "timeout_seconds": 0,
        })
        assert response.status_code == 200, response.text
        notes = [w.get("note") or w.get("value") for w in response.json()["wakes"]]
        assert any(n and "false-page" in n for n in notes)
        return response, followup
    data = claim_data(project)
    seat = await claim(client, holder, data)
    response = await client.post("/session/seats", headers=peer, json={"project": project})
    assert response.status_code == 200, response.text
    keys = [row.get("session_key") for row in response.json()["seats"]]
    assert data["session_key"] in keys

    async def release_seat():
        released = await client.post("/session/release", headers=peer, json={
            "session_key": data["session_key"], "project": project, "evidence": "performed",
        })
        assert released.status_code == 200, released.text
        assert released.json()["released"] == seat

    return response, release_seat


@pytest.mark.asyncio
@pytest.mark.parametrize("mode_env", ["off", "report"], indirect=True)
@pytest.mark.parametrize("finding", FINDINGS)
async def test_legacy_request_survives_mode(mode_env, finding, db_pool):
    client, project, actors, mode = mode_env
    assert (await client.get("/health")).json()["inbox_authz_mode"] == mode
    before = await _report(client, actors["admin"])
    assert before["recent"] == []
    response, followup = await _run(finding, client, project, actors, db_pool)
    assert response.status_code == 200, response.text
    _assert_report(await _report(client, actors["admin"]), mode, ENDPOINTS[finding])
    await followup()


@pytest.mark.asyncio
@pytest.mark.parametrize("mode_env", ["report"], indirect=True)
async def test_claim_report_distinguishes_leftover_from_continuity(mode_env, caplog):
    client, project, actors, _ = mode_env
    data = claim_data(project)
    await claim(client, actors["holder"], data)
    assigned = dict(data, preferred_seat=f"{project}-codex-2", assigned_by="launcher")
    await claim(client, actors["peer"], assigned)
    await claim(client, actors["holder"], assigned)

    report = await _report(client, actors["admin"])
    expected = {"claim.finish_grant": True, "claim.continuity": False}
    assert len(report["recent"]) == 2
    assert {r["site"]: r["partial"] for r in report["recent"]} == expected
    total = {"endpoint": "/session/claim", "reason": "seat_claimant_required", "count": 2}
    assert report["counts"] == [total]
    assert report["counts_by_site"] == [
        dict(total, site=site, partial=partial, count=1)
        for site, partial in sorted(expected.items())
    ]
    for site, partial in expected.items():
        assert f"site='{site}', partial={partial}" in caplog.text
