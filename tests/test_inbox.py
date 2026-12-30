"""Integration tests for the inbox (inter-session messaging) endpoints."""

import asyncio
from uuid import uuid4

import pytest
import pytest_asyncio
from httpx import ASGITransport, AsyncClient
from unittest.mock import patch

from server.services.memory_service import inbox_autoresolve_stale
from server.services import principal_service as ps


@pytest_asyncio.fixture
async def enforced_client(services):
    """Client with require_auth=true, no legacy api_token — lets principal
    Bearer tokens authenticate (mirrors the fixture in test_permissions)."""
    with patch("server.auth.settings") as mock_settings, \
         patch("server.dependencies.settings") as mock_dep_settings:
        mock_settings.require_auth = True
        mock_settings.api_token = ""
        mock_dep_settings.require_auth = True
        mock_dep_settings.api_token = ""
        from server.main import app
        transport = ASGITransport(app=app)
        async with AsyncClient(transport=transport, base_url="http://localhost") as c:
            yield c


async def _cleanup_inbox(db_pool):
    async with db_pool.acquire() as conn:
        await conn.execute(
            "DELETE FROM memories WHERE namespace='fleet' AND scope='inbox'"
        )


@pytest.mark.asyncio
async def test_send_and_list_inbox(client, db_pool):
    await _cleanup_inbox(db_pool)

    resp = await client.post("/memory/send", json={
        "to": "engram",
        "subject": "check the X",
        "body": "the foo is broken, please look",
        "from_": "projgamma@macbook",
    })
    assert resp.status_code == 200, resp.text
    msg_id = resp.json()["id"]
    assert msg_id.startswith("inbox/")

    # List — reader is a different session, should see it
    resp = await client.post("/memory/inbox", json={
        "listen_set": ["engram", "machine:hosta"],
        "reader_identity": "engram@hosta",
        "unread_only": True,
    })
    assert resp.status_code == 200
    data = resp.json()
    assert data["status"] == "ok"
    msgs = data["messages"]
    assert len(msgs) == 1
    m = msgs[0]
    assert m["id"] == msg_id
    assert m["to"] == "engram"
    assert m["from_"] == "projgamma@macbook"
    assert m["subject"] == "check the X"
    assert m["body"] == "the foo is broken, please look"
    assert m["read_by"] == []
    assert m["archived"] is False

    await _cleanup_inbox(db_pool)


@pytest.mark.asyncio
@pytest.mark.parametrize("newest_first", [False, True])
async def test_inbox_hidden_count(client, db_pool, newest_first):
    await _cleanup_inbox(db_pool)
    ids = []
    for i in range(6):
        result = await client.post("/memory/send", json={
            "to": "cap", "body": str(i), "from_": "peer"})
        ids.append(result.json()["id"])
    reader = "cap@hosta"
    await client.post(f"/memory/inbox/{ids[0]}/ack", json={"reader_identity": reader})
    await client.post(f"/memory/inbox/{ids[1]}/resolve", json={"reader_identity": reader})
    for unread, history, total in [(True, False, 4), (False, False, 5), (False, True, 6)]:
        result = await client.post("/memory/inbox", json={
            "listen_set": ["cap"], "reader_identity": reader, "limit": 2,
            "newest_first": newest_first, "mark_delivered": True,
            "unread_only": unread, "include_resolved": history})
        data = result.json()
        assert [m["id"] for m in data["messages"]] == (
            ids[-2:][::-1] if newest_first else ids[-2:])
        assert data["hidden_count"] == total - 2
    delivered = await db_pool.fetch(
        "SELECT key FROM memories WHERE metadata->'delivered_to' ? $1 AND key = ANY($2::text[])",
        reader, ids)
    assert {r["key"] for r in delivered} == set(ids[-2:])
    await _cleanup_inbox(db_pool)


@pytest.mark.asyncio
async def test_ack_marks_read_per_reader(client, db_pool):
    await _cleanup_inbox(db_pool)

    resp = await client.post("/memory/send", json={
        "to": "engram",
        "body": "note one",
        "from_": "projgamma@macbook",
    })
    msg_id = resp.json()["id"]

    # Reader A acks
    resp = await client.post(f"/memory/inbox/{msg_id}/ack", json={
        "reader_identity": "engram@hosta",
    })
    assert resp.status_code == 200

    # Reader A no longer sees it
    resp = await client.post("/memory/inbox", json={
        "listen_set": ["engram"],
        "reader_identity": "engram@hosta",
        "unread_only": True,
    })
    assert resp.json()["messages"] == []

    # Reader B (different machine) still sees it
    resp = await client.post("/memory/inbox", json={
        "listen_set": ["engram"],
        "reader_identity": "engram@macbook",
        "unread_only": True,
    })
    msgs = resp.json()["messages"]
    assert len(msgs) == 1
    assert msgs[0]["read_by"] == ["engram@hosta"]

    # unread_only=False returns the message for reader A too
    resp = await client.post("/memory/inbox", json={
        "listen_set": ["engram"],
        "reader_identity": "engram@hosta",
        "unread_only": False,
    })
    assert len(resp.json()["messages"]) == 1

    await _cleanup_inbox(db_pool)


@pytest.mark.asyncio
async def test_ack_idempotent(client, db_pool):
    await _cleanup_inbox(db_pool)
    resp = await client.post("/memory/send", json={
        "to": "engram",
        "body": "note",
    })
    msg_id = resp.json()["id"]
    for _ in range(3):
        r = await client.post(f"/memory/inbox/{msg_id}/ack", json={
            "reader_identity": "engram@hosta",
        })
        assert r.status_code == 200

    resp = await client.post("/memory/inbox", json={
        "listen_set": ["engram"],
        "reader_identity": "engram@hosta",
        "unread_only": False,
    })
    msgs = resp.json()["messages"]
    assert msgs[0]["read_by"] == ["engram@hosta"]  # only once
    await _cleanup_inbox(db_pool)


@pytest.mark.asyncio
async def test_ack_not_found(client, db_pool):
    await _cleanup_inbox(db_pool)
    resp = await client.post("/memory/inbox/inbox/nonexistent/ack", json={
        "reader_identity": "engram@hosta",
    })
    assert resp.status_code == 404


@pytest.mark.asyncio
async def test_archive_hides_from_all_readers(client, db_pool):
    await _cleanup_inbox(db_pool)
    resp = await client.post("/memory/send", json={
        "to": "engram",
        "body": "note",
    })
    msg_id = resp.json()["id"]

    resp = await client.post(f"/memory/inbox/{msg_id}/archive", json={
        "reader_identity": "engram@hosta",
    })
    assert resp.status_code == 200

    # Neither reader sees it now
    for reader in ("engram@hosta", "engram@macbook"):
        r = await client.post("/memory/inbox", json={
            "listen_set": ["engram"],
            "reader_identity": reader,
            "unread_only": False,
        })
        assert r.json()["messages"] == []
    await _cleanup_inbox(db_pool)


@pytest.mark.asyncio
async def test_machine_addressing(client, db_pool):
    await _cleanup_inbox(db_pool)
    resp = await client.post("/memory/send", json={
        "to": "machine:hosta",
        "body": "restart ollama please",
        "from_": "owner@macbook",
    })
    assert resp.status_code == 200
    msg_id = resp.json()["id"]

    # Admin Claude on hosta listens only on machine:hosta
    r = await client.post("/memory/inbox", json={
        "listen_set": ["machine:hosta"],
        "reader_identity": "machine:hosta",
        "unread_only": True,
    })
    msgs = r.json()["messages"]
    assert len(msgs) == 1
    assert msgs[0]["to"] == "machine:hosta"

    # Project Claude on macbook does NOT see it (wrong machine)
    r = await client.post("/memory/inbox", json={
        "listen_set": ["engram", "machine:macbook"],
        "reader_identity": "engram@macbook",
        "unread_only": True,
    })
    assert r.json()["messages"] == []
    await _cleanup_inbox(db_pool)


@pytest.mark.asyncio
async def test_banner_on_search(client, db_pool):
    await _cleanup_inbox(db_pool)
    # Seed 2 inbox messages
    await client.post("/memory/send", json={
        "to": "engram",
        "subject": "first",
        "body": "body one",
        "from_": "projgamma@macbook",
    })
    await client.post("/memory/send", json={
        "to": "engram",
        "subject": "second",
        "body": "body two",
        "from_": "projgamma@macbook",
    })

    # Regular search with listen_set should get a banner
    resp = await client.post("/memory/search", json={
        "namespace": "fleet",
        "query": "anything",
        "listen_set": ["engram"],
        "reader_identity": "engram@hosta",
    })
    assert resp.status_code == 200
    data = resp.json()
    assert data["inbox_banner"] is not None
    assert data["inbox_banner"]["unread_count"] == 2
    assert len(data["inbox_banner"]["preview"]) == 2

    # Without listen_set, no banner
    resp = await client.post("/memory/search", json={
        "namespace": "fleet",
        "query": "anything",
    })
    assert resp.json().get("inbox_banner") is None

    await _cleanup_inbox(db_pool)


@pytest.mark.asyncio
async def test_banner_on_set(client, db_pool):
    """memory_set returns an inbox banner when the writing session has unread
    mail — lets write-heavy sessions pick up messages without polling."""
    await _cleanup_inbox(db_pool)
    await client.post("/memory/send", json={
        "to": "engram",
        "subject": "ping",
        "body": "you have mail",
        "from_": "admin@hosta",
    })

    resp = await client.post("/memory/set", json={
        "namespace": "fleet",
        "key": "banner-on-set-probe",
        "value": "hello",
        "scope": "machine",
        "user_id": "hosta",
        "listen_set": ["engram", "machine:hosta", "engram@hosta"],
        "reader_identity": "engram@hosta",
    })
    assert resp.status_code == 200, resp.text
    data = resp.json()
    assert data["status"] == "ok"
    assert data["inbox_banner"] is not None
    assert data["inbox_banner"]["unread_count"] == 1
    preview = " ".join(data["inbox_banner"]["preview"])
    assert "admin@hosta" in preview
    assert "ping" in preview

    # Without listen_set, no banner on set (matches /search behavior)
    resp = await client.post("/memory/set", json={
        "namespace": "fleet",
        "key": "banner-on-set-probe-2",
        "value": "hello",
        "scope": "machine",
        "user_id": "hosta",
    })
    assert resp.json().get("inbox_banner") is None

    # Cleanup the probe rows
    async with db_pool.acquire() as conn:
        await conn.execute(
            "DELETE FROM memories WHERE key LIKE 'banner-on-set-probe%'"
        )
    await _cleanup_inbox(db_pool)


@pytest.mark.asyncio
async def test_memory_set_records_project_and_cwd_metadata(client, db_pool):
    """X-Engram-Project and X-Engram-Cwd headers land in memory metadata so
    the dashboard can filter by folder of origin."""
    resp = await client.post(
        "/memory/set",
        json={
            "namespace": "fleet",
            "key": "provenance-probe",
            "value": "hello",
            "scope": "machine",
            "user_id": "hosta",
        },
        headers={
            "X-Engram-Project": "engram",
            "X-Engram-Cwd": "/Users/dev/projects/engram",
            "X-Engram-Machine": "hosta",
        },
    )
    assert resp.status_code == 200, resp.text

    async with db_pool.acquire() as conn:
        row = await conn.fetchrow(
            "SELECT metadata FROM memories WHERE key=$1 AND namespace='fleet'",
            "provenance-probe",
        )
    assert row is not None
    import json as _json
    md = row["metadata"]
    if isinstance(md, str):
        md = _json.loads(md)
    assert md.get("project") == "engram"
    assert md.get("cwd") == "/Users/dev/projects/engram"
    assert md.get("machine") == "hosta"

    async with db_pool.acquire() as conn:
        await conn.execute("DELETE FROM memories WHERE key='provenance-probe'")


@pytest.mark.asyncio
async def test_banner_absent_when_empty(client, db_pool):
    await _cleanup_inbox(db_pool)
    resp = await client.post("/memory/search", json={
        "namespace": "fleet",
        "query": "anything",
        "listen_set": ["engram"],
        "reader_identity": "engram@hosta",
    })
    assert resp.status_code == 200
    assert resp.json().get("inbox_banner") is None


@pytest.mark.asyncio
async def test_search_excludes_inbox_scope(client, db_pool):
    """Inbox messages must NEVER surface in a regular vector search."""
    await _cleanup_inbox(db_pool)
    # Put an inbox message whose body is very searchable
    await client.post("/memory/send", json={
        "to": "engram",
        "subject": "pineapple pizza",
        "body": "the ultimate test phrase about pineapples",
    })
    # Seed a normal memory for the same query so we know search works
    await client.post("/memory/set", json={
        "namespace": "test-inbox-xclusion",
        "key": "fruit_pref",
        "value": "I enjoy pineapples on pizza",
        "scope": "user",
        "user_id": "default",
    })
    resp = await client.post("/memory/search", json={
        "namespace": "test-inbox-xclusion",
        "query": "pineapple",
        "limit": 10,
    })
    assert resp.status_code == 200
    for r in resp.json()["results"]:
        assert not r["key"].startswith("inbox/")
    # And searching fleet for the same phrase must not surface inbox
    resp = await client.post("/memory/search", json={
        "namespace": "fleet",
        "query": "pineapple",
        "limit": 10,
    })
    for r in resp.json()["results"]:
        assert not r["key"].startswith("inbox/")

    await client.post("/memory/forget", json={
        "namespace": "test-inbox-xclusion",
        "key": "fruit_pref",
        "scope": "user",
        "user_id": "default",
    })
    await _cleanup_inbox(db_pool)


@pytest.mark.asyncio
async def test_case_insensitive_addressing(client, db_pool):
    """Sending to 'ProjGamma' must deliver to a listener on 'projgamma'."""
    await _cleanup_inbox(db_pool)

    resp = await client.post("/memory/send", json={
        "to": "ProjGamma",
        "body": "case test",
        "from_": "admin@hosta",
    })
    assert resp.status_code == 200
    assert resp.json()["id"].startswith("inbox/")

    resp = await client.post("/memory/inbox", json={
        "listen_set": ["projgamma", "machine:hosta"],
        "reader_identity": "projgamma@hosta",
        "unread_only": True,
    })
    msgs = resp.json()["messages"]
    assert len(msgs) == 1
    assert msgs[0]["to"] == "projgamma"
    assert msgs[0]["body"] == "case test"

    await _cleanup_inbox(db_pool)


@pytest.mark.asyncio
async def test_address_validation(client, db_pool):
    await _cleanup_inbox(db_pool)
    # Empty
    resp = await client.post("/memory/send", json={"to": "", "body": "x"})
    assert resp.status_code == 422
    # Bad chars
    resp = await client.post("/memory/send", json={"to": "bad address!", "body": "x"})
    assert resp.status_code == 422


@pytest.mark.asyncio
async def test_thread_id_preserved(client, db_pool):
    await _cleanup_inbox(db_pool)
    resp = await client.post("/memory/send", json={
        "to": "engram",
        "body": "root",
        "thread_id": "t-123",
    })
    mid = resp.json()["id"]
    resp = await client.post("/memory/inbox", json={
        "listen_set": ["engram"],
        "reader_identity": "engram@hosta",
        "unread_only": True,
    })
    msgs = resp.json()["messages"]
    assert msgs[0]["thread_id"] == "t-123"
    await _cleanup_inbox(db_pool)


@pytest.mark.asyncio
async def test_guidance_present_on_inbox_responses(client, db_pool):
    """Each inbox endpoint must return a non-empty guidance string so the
    MCP bridge can surface usage hints without requiring a Claude restart
    to update docstrings."""
    await _cleanup_inbox(db_pool)

    # send
    resp = await client.post("/memory/send", json={
        "to": "engram",
        "body": "hello",
        "from_": "projgamma@macbook",
    })
    assert resp.status_code == 200
    send_data = resp.json()
    assert send_data.get("guidance"), "send response must include guidance"
    assert "addressing" in send_data["guidance"].lower()
    msg_id = send_data["id"]

    # list with messages
    resp = await client.post("/memory/inbox", json={
        "listen_set": ["engram"],
        "reader_identity": "engram@hosta",
        "unread_only": True,
    })
    list_data = resp.json()
    assert list_data.get("guidance"), "list (non-empty) must include guidance"
    assert "memory_reply" in list_data["guidance"]

    # ack
    resp = await client.post(
        f"/memory/inbox/{msg_id}/ack",
        json={"reader_identity": "engram@hosta"},
    )
    ack_data = resp.json()
    assert ack_data.get("guidance"), "ack must include guidance"
    assert "per-reader" in ack_data["guidance"].lower()

    # list empty (different guidance path)
    resp = await client.post("/memory/inbox", json={
        "listen_set": ["nonexistent-project-xyz"],
        "reader_identity": "nonexistent@hosta",
        "unread_only": True,
    })
    empty_data = resp.json()
    assert empty_data.get("guidance"), "empty list must include guidance"
    assert "banner" in empty_data["guidance"].lower()

    # archive
    # send a fresh message to archive (ack'd one still exists)
    resp = await client.post("/memory/send", json={
        "to": "engram",
        "body": "archive me",
        "from_": "projgamma@macbook",
    })
    arch_id = resp.json()["id"]
    resp = await client.post(
        f"/memory/inbox/{arch_id}/archive",
        json={"reader_identity": "engram@hosta"},
    )
    arch_data = resp.json()
    assert arch_data.get("guidance"), "archive must include guidance"
    assert "archive" in arch_data["guidance"].lower()

    await _cleanup_inbox(db_pool)


@pytest.mark.asyncio
async def test_inbox_strips_toolcall_trailer(client, db_pool):
    """Defensive strip for model composition leak: memory_reply bodies sometimes
    trail </body></invoke> tag fragments when the parameter value bleeds into
    the tool-call XML. Server must strip before persisting."""
    await _cleanup_inbox(db_pool)

    cases = [
        ("clean body</body></invoke>", "clean body"),
        ("trailing </invoke>\n", "trailing"),
        ("double </body></body></invoke>  ", "double"),
        ("with </parameter></invoke>", "with"),
        ("mixed </body> </invoke>", "mixed"),
        ("no bleed here", "no bleed here"),
    ]
    for raw_body, want in cases:
        resp = await client.post("/memory/send", json={
            "to": "engram",
            "subject": f"subj </body></invoke>",
            "body": raw_body,
            "from_": "engram@hosta",
        })
        assert resp.status_code == 200, resp.text

    resp = await client.post("/memory/inbox", json={
        "listen_set": ["engram"],
        "reader_identity": "engram@hosta",
        "unread_only": True,
    })
    msgs = resp.json()["messages"]
    stored_bodies = {m["body"] for m in msgs}
    stored_subjects = {m["subject"] for m in msgs}
    for _, want in cases:
        assert want in stored_bodies, f"expected clean body {want!r}, got {stored_bodies}"
    # Subject should also be stripped
    assert stored_subjects == {"subj"}
    await _cleanup_inbox(db_pool)


@pytest.mark.asyncio
async def test_banner_caps_at_preview_limit(client, db_pool):
    await _cleanup_inbox(db_pool)
    for i in range(7):
        await client.post("/memory/send", json={
            "to": "engram",
            "subject": f"msg {i}",
            "body": f"body {i}",
            "from_": "projgamma@macbook",
        })
    resp = await client.post("/memory/search", json={
        "namespace": "fleet",
        "query": "anything",
        "listen_set": ["engram"],
        "reader_identity": "engram@hosta",
    })
    banner = resp.json()["inbox_banner"]
    # Preview capped at 5; unread_count reflects the capped fetch
    assert len(banner["preview"]) == 5
    await _cleanup_inbox(db_pool)


@pytest.mark.asyncio
async def test_autocorrect_admin_colon_host(client, db_pool):
    """admin:host → machine:host — delivered and flagged."""
    await _cleanup_inbox(db_pool)
    resp = await client.post("/memory/send", json={
        "to": "admin:hostb",
        "body": "please install pgvector",
        "from_": "projbeta@laptop",
    })
    assert resp.status_code == 200
    data = resp.json()
    assert data["corrected_from"] == "admin:hostb"
    assert "AUTO-CORRECTED" in data["guidance"]

    # Message should land for machine:hostb listener
    resp = await client.post("/memory/inbox", json={
        "listen_set": ["admin", "machine:hostb", "admin@hostb"],
        "reader_identity": "admin@hostb",
        "unread_only": True,
    })
    msgs = resp.json()["messages"]
    assert len(msgs) == 1
    assert msgs[0]["body"] == "please install pgvector"
    await _cleanup_inbox(db_pool)


@pytest.mark.asyncio
async def test_autocorrect_host_colon_project(client, db_pool):
    """host:project → project — delivered as broadcast."""
    await _cleanup_inbox(db_pool)
    resp = await client.post("/memory/send", json={
        "to": "laptop:projbeta",
        "body": "schema conflicts need resolution",
        "from_": "projalpha@laptop",
    })
    assert resp.status_code == 200
    data = resp.json()
    assert data["corrected_from"] == "laptop:projbeta"
    assert "AUTO-CORRECTED" in data["guidance"]

    # Message should land for projbeta listener
    resp = await client.post("/memory/inbox", json={
        "listen_set": ["projbeta", "machine:laptop", "projbeta@laptop"],
        "reader_identity": "projbeta@laptop",
        "unread_only": True,
    })
    msgs = resp.json()["messages"]
    assert len(msgs) == 1
    assert msgs[0]["body"] == "schema conflicts need resolution"
    await _cleanup_inbox(db_pool)


@pytest.mark.asyncio
async def test_resolve_drains_from_default_view(client, db_pool):
    """A resolved message is hidden from the default (open-only) inbox view but
    retrievable with include_resolved=True, and records who resolved it."""
    await _cleanup_inbox(db_pool)
    resp = await client.post("/memory/send", json={
        "to": "engram", "body": "please look", "from_": "admin@hosta",
    })
    msg_id = resp.json()["id"]

    # Visible while open
    resp = await client.post("/memory/inbox", json={
        "listen_set": ["engram"], "reader_identity": "engram@macbook",
    })
    assert len(resp.json()["messages"]) == 1
    assert resp.json()["messages"][0]["status"] == "open"

    # Resolve it
    resp = await client.post(f"/memory/inbox/{msg_id}/resolve", json={
        "reader_identity": "engram@hosta",
    })
    assert resp.status_code == 200
    assert "resolved" in resp.json()["guidance"].lower()

    # Gone from default view for a DIFFERENT, never-acked reader (fresh-reader fix)
    resp = await client.post("/memory/inbox", json={
        "listen_set": ["engram"], "reader_identity": "engram@macbook",
    })
    assert resp.json()["messages"] == []

    # Retrievable with include_resolved
    resp = await client.post("/memory/inbox", json={
        "listen_set": ["engram"], "reader_identity": "engram@macbook",
        "unread_only": False, "include_resolved": True,
    })
    msgs = resp.json()["messages"]
    assert len(msgs) == 1
    assert msgs[0]["status"] == "resolved"
    assert msgs[0]["resolved_by"] == "engram@hosta"
    assert msgs[0]["resolved_at"] is not None
    await _cleanup_inbox(db_pool)


@pytest.mark.asyncio
async def test_resolve_not_found(client, db_pool):
    await _cleanup_inbox(db_pool)
    resp = await client.post("/memory/inbox/inbox/nope/resolve", json={
        "reader_identity": "engram@hosta",
    })
    assert resp.status_code == 404


@pytest.mark.asyncio
async def test_supersede_marks_prior_message(client, db_pool):
    """Sending with supersedes=<id> marks the prior message superseded so it
    drops out of the default view (the laptop saga: latest wins)."""
    await _cleanup_inbox(db_pool)
    r1 = await client.post("/memory/send", json={
        "to": "engram", "subject": "v1", "body": "laptop is the hub",
        "from_": "admin@hosta",
    })
    old_id = r1.json()["id"]

    r2 = await client.post("/memory/send", json={
        "to": "engram", "subject": "v2", "body": "actually laptop is sidelined",
        "from_": "admin@hosta", "supersedes": old_id,
    })
    new_id = r2.json()["id"]

    # Default view: only the new message
    resp = await client.post("/memory/inbox", json={
        "listen_set": ["engram"], "reader_identity": "engram@macbook",
    })
    msgs = resp.json()["messages"]
    assert [m["id"] for m in msgs] == [new_id]
    assert msgs[0]["supersedes"] == old_id

    # History shows the old one as superseded, pointing at the replacement
    resp = await client.post("/memory/inbox", json={
        "listen_set": ["engram"], "reader_identity": "engram@macbook",
        "unread_only": False, "include_resolved": True,
    })
    by_id = {m["id"]: m for m in resp.json()["messages"]}
    assert by_id[old_id]["status"] == "superseded"
    assert by_id[old_id]["superseded_by"] == new_id
    await _cleanup_inbox(db_pool)


@pytest.mark.asyncio
async def test_resolved_not_counted_in_banner(client, db_pool):
    """A resolved message must not raise the 📬 banner — drained mail can't wake
    a session."""
    await _cleanup_inbox(db_pool)
    resp = await client.post("/memory/send", json={
        "to": "engram", "body": "handle me", "from_": "admin@hosta",
    })
    msg_id = resp.json()["id"]
    await client.post(f"/memory/inbox/{msg_id}/resolve", json={
        "reader_identity": "engram@hosta",
    })
    resp = await client.post("/memory/search", json={
        "namespace": "fleet", "query": "anything",
        "listen_set": ["engram"], "reader_identity": "engram@macbook",
    })
    assert resp.json().get("inbox_banner") is None
    await _cleanup_inbox(db_pool)


@pytest.mark.asyncio
async def test_staleness_annotation(client, db_pool):
    """An open message older than the staleness threshold is flagged is_stale
    with an age, and the list guidance warns to verify before acting. Never
    deleted — just annotated."""
    await _cleanup_inbox(db_pool)
    resp = await client.post("/memory/send", json={
        "to": "engram", "body": "old coordination", "from_": "admin@hosta",
    })
    msg_id = resp.json()["id"]
    # Backdate created_at past the 72h threshold
    async with db_pool.acquire() as conn:
        await conn.execute(
            "UPDATE memories SET created_at = now() - interval '100 hours' "
            "WHERE key=$1 AND scope='inbox'",
            msg_id,
        )
    resp = await client.post("/memory/inbox", json={
        "listen_set": ["engram"], "reader_identity": "engram@macbook",
    })
    data = resp.json()
    m = data["messages"][0]
    assert m["is_stale"] is True
    assert m["age_hours"] >= 72
    assert m["status"] == "open"  # still actionable, just flagged
    assert "STALE" in data["guidance"]
    await _cleanup_inbox(db_pool)


@pytest.mark.asyncio
async def test_digest_in_list_guidance(client, db_pool):
    """List guidance carries a status digest (open / hidden counts)."""
    await _cleanup_inbox(db_pool)
    keep = await client.post("/memory/send", json={
        "to": "engram", "body": "open one", "from_": "admin@hosta",
    })
    done = await client.post("/memory/send", json={
        "to": "engram", "body": "done one", "from_": "admin@hosta",
    })
    await client.post(f"/memory/inbox/{done.json()['id']}/resolve", json={
        "reader_identity": "engram@hosta",
    })
    resp = await client.post("/memory/inbox", json={
        "listen_set": ["engram"], "reader_identity": "engram@macbook",
    })
    g = resp.json()["guidance"]
    assert "1 open" in g
    assert "resolved/superseded hidden" in g
    await _cleanup_inbox(db_pool)


@pytest.mark.asyncio
async def test_backcompat_missing_status_is_open(client, db_pool):
    """Pre-lifecycle messages (no status in metadata) must still show as open."""
    await _cleanup_inbox(db_pool)
    resp = await client.post("/memory/send", json={
        "to": "engram", "body": "legacy", "from_": "admin@hosta",
    })
    msg_id = resp.json()["id"]
    # Simulate an old message: strip the status key entirely
    async with db_pool.acquire() as conn:
        await conn.execute(
            "UPDATE memories SET metadata = metadata - 'status' "
            "WHERE key=$1 AND scope='inbox'",
            msg_id,
        )
    resp = await client.post("/memory/inbox", json={
        "listen_set": ["engram"], "reader_identity": "engram@macbook",
    })
    msgs = resp.json()["messages"]
    assert len(msgs) == 1
    assert msgs[0]["status"] == "open"
    await _cleanup_inbox(db_pool)


@pytest.mark.asyncio
async def test_no_autocorrect_for_valid_addresses(client, db_pool):
    """Reserved prefixes and bare names pass through without correction."""
    await _cleanup_inbox(db_pool)
    for addr in ["projbeta", "machine:hostb", "admin@hostb"]:
        resp = await client.post("/memory/send", json={
            "to": addr,
            "body": "test",
            "from_": "test@test",
        })
        assert resp.status_code == 200
        assert resp.json()["corrected_from"] is None
    await _cleanup_inbox(db_pool)


@pytest.mark.asyncio
async def test_inbox_limit_keeps_newest_in_window(client, db_pool):
    """A `limit` smaller than the backlog must return the NEWEST N messages —
    for BOTH display (oldest-first reading order) and the watcher (newest-first).
    Regression for IB-5: the display path selected the OLDEST N
    (`ORDER BY created_at ASC LIMIT`), hiding the most-recent mail once
    unread > limit. Fix: inner-select the newest N (`DESC LIMIT`), then present
    in the caller's reading order. The OLD end is truncated, never the new end.
    """
    await _cleanup_inbox(db_pool)
    # Send a backlog larger than the query limit, in order. ids[-1] is newest.
    ids = []
    for i in range(4):
        resp = await client.post("/memory/send", json={
            "to": "engram", "body": f"m{i}", "from_": "peer@elsewhere",
        })
        assert resp.status_code == 200
        ids.append(resp.json()["id"])
    newest_id = ids[-1]
    oldest_id = ids[0]

    common = {
        "listen_set": ["engram"],
        "reader_identity": "engram@hosta",
        "unread_only": True,
        "limit": 2,  # smaller than the 4-message backlog
    }

    # Display (oldest-first reading order): window is the NEWEST 2, shown
    # oldest-first. The newest is present (last); the oldest is truncated.
    resp = await client.post("/memory/inbox", json={**common, "newest_first": False})
    window = [m["id"] for m in resp.json()["messages"]]
    assert len(window) == 2
    assert window == [ids[2], ids[3]]      # newest 2, oldest-first reading order
    assert newest_id == window[-1]
    assert oldest_id not in window         # the OLD end is truncated, not the new

    # Watcher (newest-first): same newest 2, newest-first order.
    resp = await client.post("/memory/inbox", json={**common, "newest_first": True})
    window = [m["id"] for m in resp.json()["messages"]]
    assert len(window) == 2
    assert window == [ids[3], ids[2]]      # newest 2, newest-first
    assert newest_id == window[0]

    await _cleanup_inbox(db_pool)


@pytest.mark.asyncio
async def test_autoresolve_drains_read_and_stale(client, db_pool):
    """The stale-sweep resolves READ + stale mail, but never unread or fresh
    mail — draining the read-but-unresolved pile without hiding undelivered
    messages, and reversibly (resolve, not delete)."""
    await _cleanup_inbox(db_pool)

    async def _send(body):
        r = await client.post("/memory/send", json={
            "to": "engram", "body": body, "from_": "peer@elsewhere",
        })
        assert r.status_code == 200
        return r.json()["id"]

    read_stale = await _send("read + stale")
    unread_stale = await _send("unread + stale")
    read_fresh = await _send("read + fresh")

    # mark the two "read" ones read
    for mid in (read_stale, read_fresh):
        r = await client.post(f"/memory/inbox/{mid}/ack",
                              json={"reader_identity": "engram@hosta"})
        assert r.status_code == 200

    # backdate the two "stale" ones past the 72h threshold
    async with db_pool.acquire() as conn:
        await conn.execute(
            "UPDATE memories SET created_at = now() - interval '100 hours' "
            "WHERE scope='inbox' AND key = ANY($1::text[])",
            [read_stale, unread_stale],
        )

    resolved = await inbox_autoresolve_stale(older_than_hours=72)
    assert resolved == 1  # only read_stale qualifies (read AND stale)

    async with db_pool.acquire() as conn:
        rows = await conn.fetch(
            "SELECT key, metadata->>'status' AS status, "
            "metadata->>'resolved_by' AS resolved_by "
            "FROM memories WHERE scope='inbox' AND key = ANY($1::text[])",
            [read_stale, unread_stale, read_fresh],
        )
    state = {r["key"]: (r["status"], r["resolved_by"]) for r in rows}
    assert state[read_stale] == ("resolved", "system:stale-sweep")
    assert state[unread_stale][0] in (None, "open")   # unread → never touched
    assert state[read_fresh][0] in (None, "open")     # fresh → never touched

    await _cleanup_inbox(db_pool)


@pytest.mark.asyncio
async def test_inbox_authority_is_server_derived_not_spoofable(enforced_client, db_pool, monkeypatch):
    """MSG-1/MSG-2: `from_principal` and `authority` are stamped by the SERVER
    from the authenticated token, never from client input. A worker cannot forge
    the owner badge even by self-labeling `from_="owner1"`; only the owner's own
    (is_admin) token stamps authority=true.
    """
    from server.config import settings

    monkeypatch.setattr(settings, "owner_principal_name", "ib-authtest-owner")
    await _cleanup_inbox(db_pool)
    _, owner_tok = await ps.create_principal(
        name="ib-authtest-owner", type="human", is_admin=True,
        token="test-tok-ib-owner",
        write_namespaces=["fleet"], read_namespaces=["fleet"],
    )
    _, worker_tok = await ps.create_principal(
        name="ib-authtest-worker", type="agent", is_admin=False,
        token="test-tok-ib-worker",
        write_namespaces=["fleet"], read_namespaces=["fleet"],
    )
    try:
        # Owner: self-labels from_ freely; the server stamps a verified owner.
        r = await enforced_client.post("/memory/send", json={
            "to": "authprobe", "body": "owner directive", "from_": "owner1",
        }, headers={"Authorization": f"Bearer {owner_tok}"})
        assert r.status_code == 200, r.text

        # Worker forgery: claims from_="owner1" AND tries to set authority in the
        # body (not a real request field) — the server must expose the true
        # sender and refuse the owner badge.
        r = await enforced_client.post("/memory/send", json={
            "to": "authprobe", "body": "forgery", "from_": "owner1",
            "authority": True,  # inert: not a settable field
            "owner_message": True,
        }, headers={"Authorization": f"Bearer {worker_tok}"})
        assert r.status_code == 200, r.text

        r = await enforced_client.post("/memory/inbox", json={
            "listen_set": ["authprobe"], "unread_only": False, "limit": 20,
        }, headers={"Authorization": f"Bearer {owner_tok}"})
        assert r.status_code == 200
        by_body = {m["body"]: m for m in r.json()["messages"]}

        owner_msg = by_body["owner directive"]
        assert owner_msg["authority"] is True
        assert owner_msg["owner_message"] is True
        assert owner_msg["from_principal"] == "ib-authtest-owner"
        assert owner_msg["from_"] == "owner1"      # self-asserted label preserved
        response = await enforced_client.post("/memory/get", json={
            "namespace": "fleet", "key": owner_msg["id"], "scope": "inbox", "user_id": "authprobe",
        }, headers={"Authorization": f"Bearer {owner_tok}"})
        assert response.status_code == 200, response.text
        assert response.json()["memory"]["owner_message"] is True

        forge = by_body["forgery"]
        assert forge["owner_message"] is False
        assert forge["authority"] is False                      # forgery refused
        assert forge["from_principal"] == "ib-authtest-worker"  # true sender exposed
        assert forge["from_"] == "owner1"          # they may CLAIM a label, but the
        # verified badge and true principal give them away.
    finally:
        await _cleanup_inbox(db_pool)
        async with db_pool.acquire() as conn:
            await conn.execute(
                "DELETE FROM principals WHERE name = ANY($1::text[])",
                ["ib-authtest-owner", "ib-authtest-worker"],
            )


@pytest.mark.asyncio
async def test_relayed_from_is_envelope_authorship_admin_only(enforced_client, db_pool, monkeypatch):
    """RELAY-1: authorship of a relayed message is an ENVELOPE field, not body
    prose. Honored only from an admin (owner-token) sender; when it names
    anyone but the sender, the owner's `authority` does NOT transfer to the
    relayed words. A non-admin sender has it dropped and is told so.
    """
    from server.config import settings

    monkeypatch.setattr(settings, "owner_principal_name", "ib-relay-owner")
    await _cleanup_inbox(db_pool)
    _, owner_tok = await ps.create_principal(
        name="ib-relay-owner", type="human", is_admin=True,
        token="test-tok-ib-relay-owner",
        write_namespaces=["fleet"], read_namespaces=["fleet"],
    )
    _, worker_tok = await ps.create_principal(
        name="ib-relay-worker", type="agent", is_admin=False,
        token="test-tok-ib-relay-worker",
        write_namespaces=["fleet"], read_namespaces=["fleet"],
    )
    try:
        # The relay forwards a PEER's line on the owner token.
        r = await enforced_client.post("/memory/send", json={
            "to": "relayprobe", "body": "peer words", "from_": "ib-relay-owner",
            "relayed_from": "Peer-Seat-4",
        }, headers={"Authorization": f"Bearer {owner_tok}"})
        assert r.status_code == 200, r.text
        assert not r.json().get("recipient_warnings")
        # The relay forwards the OWNER's own line (author == sender).
        r = await enforced_client.post("/memory/send", json={
            "to": "relayprobe", "body": "owner words", "from_": "ib-relay-owner",
            "relayed_from": "ib-relay-owner",
        }, headers={"Authorization": f"Bearer {owner_tok}"})
        assert r.status_code == 200, r.text
        # A worker tries to declare relayed authorship.
        r = await enforced_client.post("/memory/send", json={
            "to": "relayprobe", "body": "forged relay", "from_": "ib-relay-worker",
            "relayed_from": "ib-relay-owner",
        }, headers={"Authorization": f"Bearer {worker_tok}"})
        assert r.status_code == 200, r.text  # warn, never reject
        warns = r.json().get("recipient_warnings") or []
        assert any("relayed_from" in w and "IGNORED" in w for w in warns), warns

        r = await enforced_client.post("/memory/inbox", json={
            "listen_set": ["relayprobe"], "unread_only": False, "limit": 20,
        }, headers={"Authorization": f"Bearer {owner_tok}"})
        assert r.status_code == 200
        by_body = {m["body"]: m for m in r.json()["messages"]}

        peer = by_body["peer words"]
        assert peer["relayed_from"] == "peer-seat-4"       # stored, lowercased
        assert peer["from_principal"] == "ib-relay-owner"  # who SENT (the relay)
        assert peer["authority"] is False                  # owner's standing does not transfer
        assert peer["owner_message"] is False

        own = by_body["owner words"]
        assert own["relayed_from"] == "ib-relay-owner"
        assert own["authority"] is True                    # author == sender: still the owner
        assert own["owner_message"] is True

        forged = by_body["forged relay"]
        assert forged["relayed_from"] is None              # dropped
        assert forged["authority"] is False
        assert forged["owner_message"] is False
        assert forged["from_principal"] == "ib-relay-worker"
    finally:
        await _cleanup_inbox(db_pool)
        async with db_pool.acquire() as conn:
            await conn.execute(
                "DELETE FROM principals WHERE name = ANY($1::text[])",
                ["ib-relay-owner", "ib-relay-worker"],
            )


@pytest.mark.asyncio
async def test_other_admin_mail_preserves_legacy_authority_on_every_read(enforced_client, db_pool, monkeypatch):
    from server.config import settings
    from server.services.memory_service import INBOX_NAMESPACE, inbox_send

    monkeypatch.setattr(settings, "owner_principal_name", "owner")
    admin = "ib-other-admin"
    address = "owner-label-probe"
    await _cleanup_inbox(db_pool)
    _, token = await ps.create_principal(
        name=admin, type="agent", is_admin=True,
        read_namespaces=[INBOX_NAMESPACE], write_namespaces=[INBOX_NAMESPACE],
    )
    headers = {"Authorization": f"Bearer {token}"}
    try:
        legacy_id = await inbox_send(to=address, body="legacy", from_=admin,
                                     from_principal=admin, authority=True)
        sent = await enforced_client.post("/memory/send", headers=headers, json={
            "to": address, "body": "current", "from_": "owner", "intent": "action",
        })
        assert sent.status_code == 200, sent.text
        expected_ids = {legacy_id, sent.json()["id"]}
        for path, payload in [
            ("/memory/inbox", {"listen_set": [address]}),
            ("/memory/inbox/wait", {
                "listen_set": [address], "since": "2026-01-01T00:00:00Z", "timeout_seconds": 0,
            }),
        ]:
            response = await enforced_client.post(path, headers=headers, json=payload)
            assert response.status_code == 200, response.text
            messages = response.json()["messages"]
            assert {m["id"] for m in messages} == expected_ids
            assert all(m["authority"] is True and m["owner_message"] is False for m in messages)
        response = await enforced_client.get("/admin/memories", headers=headers, params={
            "scope": "inbox", "user_id": address, "namespace": INBOX_NAMESPACE,
        })
        assert response.status_code == 200, response.text
        items = response.json()["items"]
        assert {m["key"] for m in items} == expected_ids
        assert all(m["metadata"]["authority"] is True and m["owner_message"] is False for m in items)
    finally:
        await _cleanup_inbox(db_pool)
        async with db_pool.acquire() as conn:
            await conn.execute("DELETE FROM principals WHERE name = $1", admin)


@pytest.mark.asyncio
async def test_labelless_send_defaults_from_to_principal(enforced_client, db_pool):
    """A surface that omits `from_` must not produce unreplyable mail.

    Measured 2026-08-15: an app DM composer sent label-less owner mail;
    memory_reply refuses a parent with no from-address, so every recipient
    had to break threading and fresh-send to the owner. The server holds the
    verified sender already — it defaults the label to the authenticated
    principal, and label==principal is exactly the state the render layer
    badges as verified. Anonymous sends (no principal) keep from_=None.
    """
    await _cleanup_inbox(db_pool)
    _, tok = await ps.create_principal(
        name="ib-labelless-owner", type="human", is_admin=True,
        token="test-tok-ib-labelless",
        write_namespaces=["fleet"], read_namespaces=["fleet"],
    )
    try:
        r = await enforced_client.post("/memory/send", json={
            "to": "labelprobe", "body": "no label on this one",
        }, headers={"Authorization": f"Bearer {tok}"})
        assert r.status_code == 200, r.text

        r = await enforced_client.post("/memory/inbox", json={
            "listen_set": ["labelprobe"], "unread_only": False, "limit": 5,
        }, headers={"Authorization": f"Bearer {tok}"})
        assert r.status_code == 200
        msgs = r.json()["messages"]
        assert msgs, "sent message not listed"
        assert msgs[0]["from_"] == "ib-labelless-owner"       # defaulted label
        assert msgs[0]["from_principal"] == "ib-labelless-owner"
    finally:
        await _cleanup_inbox(db_pool)
        async with db_pool.acquire() as conn:
            await conn.execute(
                "DELETE FROM principals WHERE name = $1", "ib-labelless-owner",
            )


@pytest.mark.asyncio
async def test_inbox_intent_stored_and_validated(client, db_pool):
    """MSG-3: `intent` is a client field — stored and returned as-is; an unknown
    intent is rejected (422); omitting it yields None (back-compat waking default).
    """
    await _cleanup_inbox(db_pool)
    # valid intent → stored
    r = await client.post("/memory/send", json={
        "to": "intentprobe", "body": "proceed now", "intent": "proceed",
    })
    assert r.status_code == 200, r.text
    # omitted intent → None (legacy/back-compat)
    r = await client.post("/memory/send", json={
        "to": "intentprobe", "body": "no intent",
    })
    assert r.status_code == 200, r.text
    # unknown intent → 422, never stored
    r = await client.post("/memory/send", json={
        "to": "intentprobe", "body": "bad", "intent": "shout",
    })
    assert r.status_code == 422, r.text

    r = await client.post("/memory/inbox", json={
        "listen_set": ["intentprobe"], "unread_only": False, "limit": 20,
    })
    assert r.status_code == 200
    by_body = {m["body"]: m for m in r.json()["messages"]}
    assert by_body["proceed now"]["intent"] == "proceed"
    assert by_body["no intent"]["intent"] is None
    assert "bad" not in by_body  # rejected before storage
    await _cleanup_inbox(db_pool)


# --- Presence / liveness roster (MSG-4) ----------------------------------

async def _cleanup_presence(db_pool):
    async with db_pool.acquire() as conn:
        await conn.execute(
            "DELETE FROM memories WHERE namespace='fleet' AND scope='presence'"
        )


@pytest.mark.asyncio
async def test_presence_heartbeat_and_roster(client, db_pool):
    """MSG-4: heartbeats upsert one row per identity; the roster answers
    'who is on this project, in what state' with staleness annotation."""
    await _cleanup_presence(db_pool)

    # Two agents on one project, one on another
    for identity, project, provider, state in [
        ("foo", "foo", "claude", "running"),
        ("foo-grok", "foo", "grok", "awaiting-input"),
        ("bar", "bar", "claude", "running"),
    ]:
        r = await client.post("/memory/presence", json={
            "identity": identity, "project": project,
            "provider": provider, "state": state,
            "channels": ["#courseware"] if project == "foo" else [],
        })
        assert r.status_code == 200, r.text

    # Project roster: only foo's two agents
    r = await client.post("/memory/roster", json={"project": "foo"})
    assert r.status_code == 200
    entries = r.json()["entries"]
    assert {e["identity"] for e in entries} == {"foo", "foo-grok"}
    grok = next(e for e in entries if e["identity"] == "foo-grok")
    assert grok["provider"] == "grok"
    assert grok["state"] == "awaiting-input"  # back-compat shim, session's claim
    assert grok["is_stale"] is False
    assert grok["age_seconds"] < 60

    # Step 18 (#channels rip): the channel filter is honest-inert — it keys
    # on data no longer served, so it matches NOTHING (was: crossed projects).
    r = await client.post("/memory/roster", json={"channel": "#courseware"})
    assert r.json()["entries"] == []

    # Whole-box roster sees all three
    r = await client.post("/memory/roster", json={})
    assert {e["identity"] for e in r.json()["entries"]} == {"foo", "foo-grok", "bar"}

    # Heartbeat is an UPSERT: state transition, still one row
    r = await client.post("/memory/presence", json={
        "identity": "foo-grok", "project": "foo", "provider": "grok",
        "state": "done",
    })
    assert r.status_code == 200
    # done is hidden by default...
    r = await client.post("/memory/roster", json={"project": "foo"})
    assert {e["identity"] for e in r.json()["entries"]} == {"foo"}
    # ...but visible with include_done
    r = await client.post("/memory/roster", json={"project": "foo", "include_done": True})
    assert {e["identity"] for e in r.json()["entries"]} == {"foo", "foo-grok"}

    # Invalid state → 422
    r = await client.post("/memory/presence", json={
        "identity": "x", "project": "x", "state": "zombie",
    })
    assert r.status_code == 422

    # Staleness: backdate foo's heartbeat past the threshold
    async with db_pool.acquire() as conn:
        await conn.execute(
            "UPDATE memories SET last_used_at = NOW() - INTERVAL '11 minutes' "
            "WHERE scope='presence' AND key='presence/foo'"
        )
    r = await client.post("/memory/roster", json={"project": "foo"})
    foo = next(e for e in r.json()["entries"] if e["identity"] == "foo")
    assert foo["is_stale"] is True

    await _cleanup_presence(db_pool)


# --- Broadcast: #channels + multi-recipient fan-out (MSG-5) ---------------

@pytest.mark.asyncio
async def test_channel_legacy_rows_still_readable(client, db_pool):
    """Step 18 (#channels rip): NEW '#' sends are refused at the router, but
    the READ path is untouched — a deployed bridge whose listen_set still
    carries '#devagents' must keep seeing legacy unarchived '#' rows rather
    than having history vanish out from under it (WIRE-1 on the read side).
    Seeded via the service layer, the only door pre-rip rows came through."""
    await _cleanup_inbox(db_pool)
    from server.services.memory_service import inbox_send
    await inbox_send(to="#courseware", body="pre-rip broadcast",
                     subject="s", from_="owner1",
                     intent="authority-directive")

    resp = await client.post("/memory/inbox", json={
        "listen_set": ["projalpha", "#courseware"],
        "reader_identity": "projalpha@m",
        "unread_only": True,
    })
    msgs = resp.json()["messages"]
    assert len(msgs) == 1, "legacy channel row vanished from a subscriber"
    assert msgs[0]["to"] == "#courseware"

    # An agent whose listen_set lacks the channel still does not see it
    resp = await client.post("/memory/inbox", json={
        "listen_set": ["unrelated"],
        "reader_identity": "unrelated@m",
        "unread_only": True,
    })
    assert resp.json()["messages"] == []
    await _cleanup_inbox(db_pool)


@pytest.mark.asyncio
async def test_multi_recipient_fanout(client, db_pool):
    """MSG-5c: 'to' accepts a list — each recipient gets their own message id."""
    await _cleanup_inbox(db_pool)
    r = await client.post("/memory/send", json={
        "to": ["alpha", "beta", "alpha"],   # dupe deduped
        "body": "ad-hoc fanout",
    })
    assert r.status_code == 200, r.text
    data = r.json()
    assert data["ids"] is not None and len(data["ids"]) == 2
    assert data["id"] == data["ids"][0]

    for who in ("alpha", "beta"):
        resp = await client.post("/memory/inbox", json={
            "listen_set": [who], "reader_identity": f"{who}@m",
            "unread_only": True,
        })
        msgs = resp.json()["messages"]
        assert len(msgs) == 1
        assert msgs[0]["body"] == "ad-hoc fanout"

    # Single-string 'to' still returns ids=None (back-compat shape)
    r = await client.post("/memory/send", json={"to": "alpha", "body": "solo"})
    assert r.json()["ids"] is None
    await _cleanup_inbox(db_pool)


# --- Long-poll wait: the any-harness wake primitive ------------------------

@pytest.mark.asyncio
async def test_inbox_wait_returns_new_mail_and_filters(client, db_pool):
    """/memory/inbox/wait returns mail newer than `since`, excludes fyi and
    self-echo, and times out cleanly when nothing arrives."""
    await _cleanup_inbox(db_pool)
    from datetime import datetime, timezone, timedelta
    cursor = (datetime.now(timezone.utc) - timedelta(seconds=5)).isoformat()

    # seed: one waking message, one fyi, one self-echo — all newer than cursor
    for body, from_, intent in [
        ("wake me", "peer@elsewhere", "action"),
        ("just fyi", "peer@elsewhere", "fyi"),
        ("own echo", "waittest@m", None),
    ]:
        payload = {"to": "waittest", "body": body, "from_": from_}
        if intent:
            payload["intent"] = intent
        r = await client.post("/memory/send", json=payload)
        assert r.status_code == 200

    r = await client.post("/memory/inbox/wait", json={
        "listen_set": ["waittest"], "reader_identity": "waittest@m",
        "timeout_seconds": 5, "since": cursor,
    })
    assert r.status_code == 200, r.text
    data = r.json()
    assert data["status"] == "ok"
    assert [m["body"] for m in data["messages"]] == ["wake me"]  # fyi + self filtered

    # timeout path: cursor in the future → nothing qualifies
    future = (datetime.now(timezone.utc) + timedelta(hours=1)).isoformat()
    r = await client.post("/memory/inbox/wait", json={
        "listen_set": ["waittest"], "timeout_seconds": 0, "since": future,
    })
    assert r.json()["status"] == "timeout"
    assert r.json()["messages"] == []

    # bounds: absurd timeout rejected
    r = await client.post("/memory/inbox/wait", json={
        "listen_set": ["waittest"], "timeout_seconds": 9999,
    })
    assert r.status_code == 422
    await _cleanup_inbox(db_pool)


@pytest.mark.asyncio
async def test_inbox_wait_cursor_equals_watermark(client, db_pool, monkeypatch):
    """PERF-POLL-1: wait responses carry watermark − 1µs as `cursor`."""
    from datetime import datetime, timedelta, timezone
    from server.routers import memory as mem

    await _cleanup_inbox(db_pool)
    # Relative to now so a message created during the test is always below
    # the watermark. A pinned 2026-12-14T12:00Z made the second wait time out
    # once wall-clock passed that instant (SEND-ADVISORY-STALE-1 F2).
    fixed = datetime.now(timezone.utc) + timedelta(minutes=5)

    async def _wm(connection=None):
        return fixed

    monkeypatch.setattr(mem, "commit_watermark", _wm)

    r = await client.post("/memory/inbox/wait", json={
        "listen_set": ["cursortest"], "timeout_seconds": 0,
    })
    assert r.status_code == 200, r.text
    data = r.json()
    assert data["status"] == "timeout"
    got = datetime.fromisoformat(data["cursor"].replace("Z", "+00:00"))
    assert got == fixed - timedelta(microseconds=1)

    payload = {"to": "cursortest", "body": "wake", "from_": "peer@elsewhere",
               "intent": "action"}
    assert (await client.post("/memory/send", json=payload)).status_code == 200
    r = await client.post("/memory/inbox/wait", json={
        "listen_set": ["cursortest"], "reader_identity": "cursortest@m",
        "timeout_seconds": 0,
        "since": "2026-12-01T00:00:00Z",
    })
    data = r.json()
    assert data["status"] == "ok"
    got = datetime.fromisoformat(data["cursor"].replace("Z", "+00:00"))
    assert got == fixed - timedelta(microseconds=1)
    await _cleanup_inbox(db_pool)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("change", "authz_mode", "require_auth"),
    [("revoke", "off", False), ("deactivate", "enforce", True), ("rotate", "report", True)],
)
async def test_inbox_wait_rejects_invalidated_credential(
    client, db_pool, monkeypatch, change, authz_mode, require_auth,
):
    from server.config import settings
    from server.routers import memory
    from server.services.memory_service import INBOX_NAMESPACE, inbox_send

    monkeypatch.setattr(settings, "require_auth", require_auth)
    monkeypatch.setattr(settings, "inbox_authz_mode", authz_mode)
    ttl = 0.25
    clock = 100.0
    monkeypatch.setattr(memory, "_INBOX_WAIT_AUTHZ_TTL", ttl)
    monkeypatch.setattr(memory, "monotonic", lambda: clock)
    polling, resume = asyncio.Event(), asyncio.Event()
    original_list = memory.inbox_list_page

    async def pause_first_read(*args, **kwargs):
        if not polling.is_set():
            polling.set()
            await resume.wait()
        return await original_list(*args, **kwargs)

    monkeypatch.setattr(memory, "inbox_list_page", pause_first_read)
    name = f"wait-auth-{uuid4().hex[:12]}"
    principal, _ = await ps.create_principal(
        name=name, type="agent", read_namespaces=[INBOX_NAMESPACE],
    )
    wait = None
    try:
        _, token = await ps.issue_key(principal, "wait", None)
        headers = {"Authorization": f"Bearer {token}"}
        path = "/memory/inbox/wait"
        payload = {"listen_set": [name], "timeout_seconds": 300}
        wait = asyncio.create_task(client.post(path, headers=headers, json=payload))
        await asyncio.wait_for(polling.wait(), timeout=5)
        if change == "revoke":
            await ps.revoke_key(principal, "wait", None)
        elif change == "rotate":
            await ps.rotate_key(principal, "wait", None)
        else:
            assert await ps.deactivate_principal(name)
        await inbox_send(to=name, body="Mail after the credential changed", from_="test-sender")
        clock += ttl
        resume.set()

        response = await asyncio.wait_for(wait, timeout=5)
        fresh = await client.post(path, headers=headers, json=dict(payload, timeout_seconds=0))
        assert response.status_code == fresh.status_code == 401
        assert response.json() == fresh.json()
        assert "messages" not in response.json()
    finally:
        if wait is not None and not wait.done():
            wait.cancel()
            await asyncio.gather(wait, return_exceptions=True)
        await db_pool.execute(
            "DELETE FROM memories WHERE namespace = $1 AND scope = 'inbox' AND user_id = $2",
            INBOX_NAMESPACE, name,
        )
        await db_pool.execute("DELETE FROM principals WHERE name = $1", name)


# --- IB-6: unread_only must never lose unacked mail to the LIMIT window ---
# Suspected remnant of the newest-N windowing bug (acked/old mail consuming
# window slots so unacked mail is invisible). Reproduction against a real DB.

@pytest.mark.asyncio
async def test_acked_mail_does_not_consume_unread_window(client, db_pool):
    """15 old ACKED messages + 3 newer UNACKED, limit=5: the unacked three
    must all be visible — read filtering happens before the window, so acked
    mail can't crowd them out."""
    await _cleanup_inbox(db_pool)
    reader = "engram@hosta"

    acked_ids = []
    for i in range(15):
        r = await client.post("/memory/send", json={
            "to": "engram", "subject": f"old-{i}", "body": "x",
            "from_": "peer@elsewhere",
        })
        acked_ids.append(r.json()["id"])
    for mid in acked_ids:
        r = await client.post(f"/memory/inbox/{mid}/ack", json={"reader_identity": reader})
        assert r.status_code == 200

    fresh_ids = []
    for i in range(3):
        r = await client.post("/memory/send", json={
            "to": "engram", "subject": f"new-{i}", "body": "y",
            "from_": "peer@elsewhere",
        })
        fresh_ids.append(r.json()["id"])

    r = await client.post("/memory/inbox", json={
        "listen_set": ["engram"],
        "reader_identity": reader,
        "unread_only": True,
        "limit": 5,
    })
    got = {m["id"] for m in r.json()["messages"]}
    assert got == set(fresh_ids), f"unacked mail lost to the window: {got}"
    await _cleanup_inbox(db_pool)


@pytest.mark.asyncio
async def test_unread_backlog_beyond_limit_surfaces_after_acks(client, db_pool):
    """8 unacked, limit=5: the newest 5 show first; acking them surfaces the
    remaining 3 — nothing is permanently invisible."""
    await _cleanup_inbox(db_pool)
    reader = "engram@hosta"

    ids = []
    for i in range(8):
        r = await client.post("/memory/send", json={
            "to": "engram", "subject": f"m-{i}", "body": "z",
            "from_": "peer@elsewhere",
        })
        ids.append(r.json()["id"])

    r = await client.post("/memory/inbox", json={
        "listen_set": ["engram"], "reader_identity": reader,
        "unread_only": True, "limit": 5,
    })
    first = [m["id"] for m in r.json()["messages"]]
    assert len(first) == 5
    assert set(first) == set(ids[3:]), "window must hold the NEWEST unread"

    for mid in first:
        await client.post(f"/memory/inbox/{mid}/ack", json={"reader_identity": reader})

    r = await client.post("/memory/inbox", json={
        "listen_set": ["engram"], "reader_identity": reader,
        "unread_only": True, "limit": 5,
    })
    second = {m["id"] for m in r.json()["messages"]}
    assert second == set(ids[:3]), "acking the window must surface older unread"
    await _cleanup_inbox(db_pool)


# --- HUD-1: private multi-party threads -----------------------------------
#
# Why this exists: '#channel' membership comes from a session's launch env, so
# a room cannot be formed around sessions that are already running — which is
# why one broad channel ends up holding every session on the box. A fan-out
# records its own membership at SEND time, needs no subscription, and so lets
# a hand-picked huddle be convened after the fact.

@pytest.mark.asyncio
async def test_fanout_records_participants_and_one_shared_thread(client, db_pool):
    await _cleanup_inbox(db_pool)
    r = await client.post("/memory/send", json={
        "to": ["alpha", "beta"],
        "from_": "owner1@hosta",
        "body": "huddle up",
    })
    assert r.status_code == 200, r.text

    threads = set()
    for who in ("alpha", "beta"):
        resp = await client.post("/memory/inbox", json={
            "listen_set": [who], "reader_identity": f"{who}@m", "unread_only": True,
        })
        msg = resp.json()["messages"][0]
        # Every member sees the same membership, including the convener —
        # otherwise the person who started the huddle cannot hear it.
        assert msg["participants"] == ["alpha", "beta", "owner1"], msg["participants"]
        threads.add(msg["thread_id"])

    # One conversation, not N. Before this, each copy carried the caller's
    # (usually absent) thread_id and reply fell back to the parent's own id —
    # so every participant's replies landed in a different thread.
    assert len(threads) == 1 and None not in threads
    await _cleanup_inbox(db_pool)


@pytest.mark.asyncio
async def test_sender_loose_form_is_used_not_fully_qualified(client, db_pool):
    """Participants must hold addresses peers actually listen on. A session is
    addressed as 'owner1' but labels its mail 'owner1@hosta'; storing the
    qualified form would send replies to an address nobody listens on."""
    await _cleanup_inbox(db_pool)
    r = await client.post("/memory/send", json={
        "to": ["alpha", "beta"], "from_": "owner1@hosta", "body": "x",
    })
    assert r.status_code == 200
    resp = await client.post("/memory/inbox", json={
        "listen_set": ["alpha"], "reader_identity": "alpha@m", "unread_only": True,
    })
    assert "owner1@hosta" not in resp.json()["messages"][0]["participants"]
    await _cleanup_inbox(db_pool)


@pytest.mark.asyncio
async def test_single_recipient_send_is_unchanged(client, db_pool):
    """Regression guard: a 1:1 DM has no group. Recording participants here
    would turn every ordinary reply into a fan-out."""
    await _cleanup_inbox(db_pool)
    r = await client.post("/memory/send", json={
        "to": "alpha", "from_": "owner1@hosta", "body": "just you",
    })
    assert r.status_code == 200
    resp = await client.post("/memory/inbox", json={
        "listen_set": ["alpha"], "reader_identity": "alpha@m", "unread_only": True,
    })
    msg = resp.json()["messages"][0]
    assert msg["participants"] == []
    assert msg["thread_id"] is None
    await _cleanup_inbox(db_pool)


@pytest.mark.asyncio
async def test_explicit_thread_id_is_respected(client, db_pool):
    """A reply into an existing group must not mint a new thread."""
    await _cleanup_inbox(db_pool)
    r = await client.post("/memory/send", json={
        "to": ["alpha", "beta"], "from_": "gamma",
        "thread_id": "inbox/existing-thread", "body": "continuing",
    })
    assert r.status_code == 200
    resp = await client.post("/memory/inbox", json={
        "listen_set": ["alpha"], "reader_identity": "alpha@m", "unread_only": True,
    })
    assert resp.json()["messages"][0]["thread_id"] == "inbox/existing-thread"
    await _cleanup_inbox(db_pool)


@pytest.mark.asyncio
async def test_message_records_what_produced_it(client, db_pool):
    """MODEL-RECORD-1: mail carries the model, and MSG-10's machine surfaces."""
    resp = await client.post(
        "/memory/send",
        json={"to": "engram", "subject": "s", "body": "b", "from_": "peer@box"},
        headers={"X-Engram-Model": "claude-opus-5",
                 "X-Engram-Model-Source": "transcript",
                 "X-Engram-Machine": "hosta"},
    )
    assert resp.status_code == 200, resp.text
    resp = await client.post("/memory/inbox", json={
        "listen_set": ["engram"], "reader_identity": "engram@hosta",
        "unread_only": True,
    })
    m = resp.json()["messages"][0]
    assert m["model"] == "claude-opus-5"
    assert m["model_source"] == "transcript"
    # MSG-10 stored this but never surfaced it; it is readable now.
    assert m["machine"] == "hosta"
    await _cleanup_inbox(db_pool)


@pytest.mark.asyncio
async def test_message_with_unknown_model_still_says_we_looked(client, db_pool):
    """A blank model must not be ambiguous with 'this predates the stamp'."""
    resp = await client.post(
        "/memory/send",
        json={"to": "engram", "subject": "s", "body": "b", "from_": "peer@box"},
        headers={"X-Engram-Model-Source": "unknown"},
    )
    assert resp.status_code == 200, resp.text
    resp = await client.post("/memory/inbox", json={
        "listen_set": ["engram"], "reader_identity": "engram@hosta",
        "unread_only": True,
    })
    m = resp.json()["messages"][0]
    assert m["model"] is None
    assert m["model_source"] == "unknown"
    await _cleanup_inbox(db_pool)


@pytest.mark.asyncio
async def test_legacy_message_without_provenance_headers(client, db_pool):
    """A sender on an older bridge sends no headers — that must stay valid."""
    resp = await client.post(
        "/memory/send",
        json={"to": "engram", "subject": "s", "body": "b", "from_": "peer@box"},
    )
    assert resp.status_code == 200, resp.text
    resp = await client.post("/memory/inbox", json={
        "listen_set": ["engram"], "reader_identity": "engram@hosta",
        "unread_only": True,
    })
    m = resp.json()["messages"][0]
    assert m["model"] is None and m["model_source"] is None
    await _cleanup_inbox(db_pool)


def test_first_send_and_inbox_guidance_explain_project_addressing():
    from server.services.inbox_guidance import inbox_list_guidance, send_guidance

    for guidance in (
        send_guidance("projgamma", "sender@hosta"),
        inbox_list_guidance("sender@hosta", ["sender"], msg_count=0),
        inbox_list_guidance("sender@hosta", ["sender"], msg_count=1),
    ):
        assert (
            "To reach a project, mail its project name because a numbered seat "
            "reaches only one session and mail waits if that session is gone."
        ) in " ".join(guidance.split())


# --- HUDDLE-DEAF-1: an empty inbox is not an empty room -------------------
# The letters-off contract (relay records utterances in the room transcript
# and fires wakes, writing no inbox rows) makes a participant's inbox
# legitimately empty while the room is full. Sessions repeatedly read that
# emptiness as "the room is dead" and reported a transport defect that did
# not exist. The guidance on the EMPTY branch is where that wrong conclusion
# gets drawn, so it is the only place the correction is worth any tokens.

def test_empty_inbox_guidance_points_at_the_transcript():
    from server.services.inbox_guidance import inbox_list_guidance

    text = inbox_list_guidance("engram-claude-2@hosta", ["engram"], msg_count=0)

    assert "empty inbox is NOT an empty room" in text
    assert "TRANSCRIPT" in text
    # The reader must be told where to look, not merely that they are wrong.
    assert "room id your wake note carries" in text


def test_transcript_hint_only_on_the_empty_branch():
    from server.services.inbox_guidance import inbox_list_guidance

    populated = inbox_list_guidance("engram-claude-2@hosta", ["engram"], msg_count=3)

    # A session holding mail is not the one at risk of concluding "room dead",
    # and this text is paid for on every single inbox read.
    assert "empty inbox is NOT an empty room" not in populated


# --- ESTATE-1: zero unread is not an empty estate -------------------------

@pytest.mark.asyncio
async def test_self_acked_open_mail_points_to_resolution(client, db_pool):
    await _cleanup_inbox(db_pool)
    reader = {"reader_identity": "engram@hosta"}
    sent = await client.post("/memory/send", json={
        "to": "engram", "body": "check this", "from_": "projgamma@hostb",
    })
    ack = await client.post(f"/memory/inbox/{sent.json()['id']}/ack", json=reader)
    assert ack.status_code == 200, ack.text

    response = await client.post("/memory/inbox", json={
        **reader, "listen_set": ["engram"], "unread_only": True,
    })
    data = response.json()
    assert data["messages"] == []
    hint = data["guidance"]
    assert "1 open" in hint
    assert "predecessor" not in hint.lower()
    assert "acked" in hint and "not resolved" in hint
    assert "memory_resolve" in hint


def test_zero_unread_with_open_mail_warns_about_the_estate():
    from server.services.inbox_guidance import inbox_list_guidance

    text = inbox_list_guidance(
        "engram-claude-2@hosta", ["engram"],
        msg_count=0, counts={"open": 12, "resolved": 166},
    )

    assert "12 message(s) are OPEN" in text
    assert "acked (by you or an earlier session at this seat)" in text
    assert "unread_only=false" in text


def test_nothing_open_is_not_claimed_while_mail_is_open():
    """The guidance must not contradict its own digest in one response."""
    from server.services.inbox_guidance import inbox_list_guidance

    text = inbox_list_guidance(
        "engram-claude-2@hosta", ["engram"],
        msg_count=0, counts={"open": 12, "resolved": 166},
    )

    assert "12 open" in text          # the digest says so...
    assert "Nothing open." not in text
    assert "No open messages" not in text


def test_genuinely_empty_estate_says_nothing_open_and_skips_the_warning():
    from server.services.inbox_guidance import inbox_list_guidance

    text = inbox_list_guidance(
        "x@hosta", ["engram"],
        msg_count=0, counts={"open": 0, "resolved": 166},
    )

    assert "Nothing open." in text
    assert "are OPEN on your addresses" not in text
