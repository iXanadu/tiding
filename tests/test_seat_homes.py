import asyncio
import logging
import re

import asyncpg
import pytest

from server.config import settings
from server.services import inbox_authz, project_alias, seat_homes
from test_inbox_authz import assert_refusal, claim, claim_data, inbox, secured_inbox, send


async def home_report(client, admin):
    response = await client.get("/admin/inbox-authz/report", headers=admin)
    assert response.status_code == 200, response.text
    return response.json()


async def release(client, headers, registration):
    response = await client.post("/session/release", headers=headers, json={
        key: registration[key] for key in ("session_key", "session_nonce", "project")
    })
    assert response.status_code == 200, response.text
    return response.json()["released"]


@pytest.mark.asyncio
async def test_provider_token_is_checked_by_mode(secured_inbox, db_pool, monkeypatch):
    client, project, actors = secured_inbox
    data = dict(claim_data(project), provider="custom-codex", preferred_seat=None)
    assert_refusal(await client.post("/session/claim", headers=actors["holder"], json=data),
                   "provider-not-single-token")
    assert not await db_pool.fetchval("SELECT 1 FROM memories WHERE project = $1", project)

    monkeypatch.setattr(settings, "inbox_authz_mode", "report")
    seat = await claim(client, actors["holder"], data)
    assert seat.startswith(f"{project}-custom-codex")
    report = await home_report(client, actors["admin"])
    assert any(record["reason"] == "provider-not-single-token" and
               record["principal"] == f"{project}-holder" for record in report["recent"])
    assert await release(client, actors["holder"], data) == seat

    monkeypatch.setattr(settings, "inbox_authz_mode", "off")
    assert await claim(client, actors["holder"], data) == seat
    assert await release(client, actors["holder"], data) == seat

    monkeypatch.setattr(settings, "inbox_authz_mode", "enforce")
    seat = await claim(client, actors["holder"], dict(data, provider="gemini"))
    assert seat == f"{project}-gemini"
    assert seat_homes.spelled_project(seat) is None
    assert {"seat": seat, "project": project} in (
        await home_report(client, actors["admin"])
    )["seat_homes"]


@pytest.mark.asyncio
async def test_role_home_first_grant_is_atomic_and_admin_can_clear(
    secured_inbox, db_pool, monkeypatch,
):
    client, project, actors = secured_inbox
    rival_project = f"{project}-peer-project"
    seat = f"{project}-operator"
    holder = dict(claim_data(project), preferred_seat=seat)
    rival = dict(claim_data(rival_project), preferred_seat=seat)
    url = f"/admin/inbox-authz/seat-homes/{seat}"
    try:
        first, second = await asyncio.gather(
            claim(client, actors["holder"], holder),
            claim(client, actors["peer"], rival),
        )
        assert (first == seat) != (second == seat)
        winner = (holder, "holder") if first == seat else (rival, "peer")
        loser = (rival, "peer") if first == seat else (holder, "holder")
        assert await release(client, actors[winner[1]], winner[0]) == seat
        assert await release(client, actors[loser[1]], loser[0]) not in (None, seat)

        monkeypatch.setattr(settings, "inbox_authz_mode", "off")
        assert (await home_report(client, actors["admin"])).get("seat_homes") is None
        assert (await client.put(url, headers=actors["admin"])).status_code == 409
        monkeypatch.setattr(settings, "inbox_authz_mode", "enforce")
        assert {"seat": seat, "project": winner[0]["project"]} in (
            await home_report(client, actors["admin"])
        )["seat_homes"]
        assert (await client.put(url, headers=actors[loser[1]])).status_code == 403
        still_claimed = await client.post("/session/claim", headers=actors[loser[1]], json=loser[0])
        assert still_claimed.json()["seat"] != seat
        assert still_claimed.json()["refusal_code"] == "seat_home_mismatch"
        await release(client, actors[loser[1]], loser[0])
        assert (await client.put(url, headers=actors["admin"])).status_code == 200
        assert await claim(client, actors[loser[1]], loser[0]) == seat
        assert (await client.put(url, headers=actors["admin"])).status_code == 200
        assert await claim(client, actors[loser[1]], loser[0]) == seat
        assert {"seat": seat, "project": loser[0]["project"]} in (
            await home_report(client, actors["admin"])
        )["seat_homes"]
        assert await db_pool.fetchval(
            "SELECT detail::jsonb->>'by' FROM audit_log WHERE action = 'seat_home_changed' "
            "AND detail::jsonb->>'seat' = $1", seat,
        ) == f"{project}-admin"
    finally:
        await db_pool.execute("DELETE FROM memories WHERE project = $1", rival_project)
        await db_pool.execute("DELETE FROM seat_claimants WHERE project = $1", rival_project)


@pytest.mark.asyncio
async def test_role_backfill_contests_multiple_families_and_ignores_death_records(
    secured_inbox, db_pool, monkeypatch,
):
    client, project, actors = secured_inbox
    foreign = f"{project}-foreign"
    seat = f"{project}-operator"
    uncontested = f"{project}-history"
    holder = dict(claim_data(project), preferred_seat=seat)
    peer = dict(claim_data(foreign), preferred_seat=seat)
    ns = settings.primary_namespace
    try:
        monkeypatch.setattr(settings, "inbox_authz_mode", "off")
        assert await claim(client, actors["holder"], holder) == seat
        assert await claim(client, actors["peer"], peer) == seat
        await db_pool.execute(
            "INSERT INTO seat_claimants (namespace, seat, project, claimant) VALUES ($1,$2,$3,$4)",
            ns, uncontested, project, f"{project}-holder",
        )
        await db_pool.execute(
            "INSERT INTO memories (namespace, key, value, scope, project, metadata) "
            "VALUES ($1, 'death/off-only', 'death', 'death', $2, jsonb_build_object('seat', $3::text))",
            ns, foreign, uncontested,
        )
        monkeypatch.setattr(settings, "inbox_authz_mode", "enforce")
        report = await home_report(client, actors["admin"])
        assert seat in report["contested_seats"]
        assert {"seat": uncontested, "project": project} in report["seat_homes"]
        response = await client.post("/session/claim", headers=actors["holder"], json=holder)
        assert response.json()["seat"] != seat
        assert response.json()["refusal_code"] == "seat_home_contested"
        assert (await inbox(client, actors["holder"], [seat]))["refused_addresses"] == [seat]

        url = f"/admin/inbox-authz/seat-homes/{seat}"
        assert (await client.put(url, headers=actors["admin"])).status_code == 409
        assert (await client.put(url, headers=actors["admin"], params={"project": project})).status_code == 200
        assert seat not in (await home_report(client, actors["admin"]))["contested_seats"]
        immutable = await client.put(f"/admin/inbox-authz/seat-homes/{project}-codex-2",
                                     headers=actors["admin"], params={"project": foreign})
        assert immutable.status_code == 409
        assert immutable.json()["detail"]["code"] == "seat_home_not_mutable"
    finally:
        await db_pool.execute("DELETE FROM memories WHERE project = $1", foreign)


@pytest.mark.asyncio
@pytest.mark.parametrize("ordinal_suffix", ["codex", "codex-2"])
async def test_project_spelling_another_family_keeps_only_exact_seat(
    secured_inbox, db_pool, ordinal_suffix,
):
    client, project, actors = secured_inbox
    foreign = f"{project}-{ordinal_suffix}"
    reg = dict(claim_data(foreign), preferred_seat=f"{foreign}-operator")
    seat = reg["preferred_seat"]
    host = reg["host"]
    lane = f"{foreign}-{reg['provider']}"
    try:
        assert await claim(client, actors["peer"], reg) == seat
        wanted = f"{project}-codex-2"
        assert await claim(client, actors["holder"], dict(claim_data(project), preferred_seat=wanted)) == wanted
        home_lane = f"{project}-codex"
        await db_pool.execute(
            "INSERT INTO memories (namespace, key, value, scope, user_id, project, metadata) "
            "VALUES ($1, $2, 'legacy', 'seat', '_registry', $3, "
            "jsonb_build_object('claimant_principal', $4::text))",
            settings.primary_namespace, f"seat/{home_lane}", foreign, f"{project}-peer",
        )
        lane_message = await send(client, actors["reader"], home_lane)
        assert [item["id"] for item in (
            await inbox(client, actors["holder"], [home_lane])
        )["messages"]] == [lane_message]
        message = await send(client, actors["reader"], seat)
        shared = [foreign, lane, f"{foreign}@{host}", f"{lane}@{host}",
                  f"machine:{host}", f"{seat}@{host}"]
        listed = await inbox(client, actors["peer"], [seat, *shared])
        assert listed["refused_addresses"] == shared
        assert [item["id"] for item in listed["messages"]] == [message]
    finally:
        await db_pool.execute("DELETE FROM memories WHERE project = $1", foreign)
        await db_pool.execute("DELETE FROM seat_claimants WHERE project = $1", foreign)


@pytest.mark.asyncio
async def test_transition_merges_oldest_record_and_every_history_mark(
    secured_inbox, db_pool, monkeypatch,
):
    client, project, actors = secured_inbox
    old, history_alias, foreign = [f"{project}-{suffix}" for suffix in ("old", "history", "foreign")]
    seat = f"{old}-codex-2"
    ns = settings.primary_namespace
    survivor = dict(claim_data(old), preferred_seat=seat)
    loser = dict(claim_data(project), preferred_seat=seat)
    projects = [old, history_alias, foreign]
    try:
        assert await claim(client, actors["holder"], survivor) == seat
        initial = await db_pool.fetchrow(
            "SELECT created_at, id FROM memories WHERE scope = 'seat' AND project = $1", old,
        )
        await db_pool.execute(
            "INSERT INTO project_aliases (old_name,new_name) VALUES ($1,$3),($2,$3)",
            old, history_alias, project,
        )
        monkeypatch.setattr(settings, "inbox_authz_mode", "off")
        assert await claim(client, actors["peer"], loser) == seat
        await db_pool.execute(
            "UPDATE memories SET last_used_at = NOW() - INTERVAL '1 day' WHERE id = $1", initial["id"],
        )
        await db_pool.executemany(
            "INSERT INTO seat_claimants (namespace,seat,project,claimant,host,mail_blocked) "
            "VALUES ($1,$2,$3,$4,$5,$6)",
            [(ns, seat, project, f"{project}-peer", loser["host"], False),
             (ns, seat, history_alias, f"{project}-peer", loser["host"], True),
             (ns, seat, foreign, f"{project}-peer", loser["host"], True)],
        )
        monkeypatch.setattr(settings, "inbox_authz_mode", "report")
        report = await home_report(client, actors["admin"])
        snapshot = next(row for row in report["seat_merge_snapshots"] if row["seat"] == seat)
        assert snapshot["removed"]["project"] == project
        assert snapshot["survivor"]["project"] == old
        assert snapshot["history"]["claimant"] == f"{project}-peer"
        assert [dict(row) for row in await db_pool.fetch(
            "SELECT id, created_at, project FROM memories WHERE scope = 'seat' AND key = $1",
            f"seat/{seat}",
        )] == [dict(initial, project=project)]
        assert [tuple(row) for row in await db_pool.fetch(
            "SELECT project, claimant, host, mail_blocked FROM seat_claimants "
            "WHERE seat = $1 ORDER BY project", seat,
        )] == [(project, f"{project}-holder", survivor["host"], True),
               (foreign, f"{project}-peer", loser["host"], True)]

        monkeypatch.setattr(settings, "inbox_authz_mode", "off")
        new = dict(claim_data(old), preferred_seat=seat, session_key=f"{old}-new")
        assert await claim(client, actors["peer"], new) == seat
        monkeypatch.setattr(settings, "inbox_authz_mode", "enforce")
        assert await claim(client, actors["holder"], dict(survivor, host=f"{project}-new-host")) == seat
        assert await db_pool.fetchval(
            "SELECT count(*) FROM seat_merge_snapshots WHERE seat = $1", seat,
        ) == 2
        assert (await inbox(client, actors["holder"], [seat]))["refused_addresses"] == [seat]
        assert await claim(client, actors["peer"], new) != seat
        death = await client.post("/session/death", headers=actors["holder"], json={
            **{key: survivor[key] for key in ("session_key", "session_nonce", "project", "provider")},
            "seat": seat, "lane": f"{old}-codex", "died_at": "2026-01-01T00:00:00Z",
        })
        assert death.status_code == 200, death.text
        assert await db_pool.fetchval(
            "SELECT project FROM memories WHERE scope = 'death' AND metadata->>'seat' = $1", seat,
        ) == project
        assert await release(client, actors["holder"], survivor) == seat
    finally:
        await db_pool.execute("DELETE FROM project_aliases WHERE old_name = ANY($1)", projects)
        await db_pool.execute("DELETE FROM seat_claimants WHERE project = ANY($1)", projects)
        await db_pool.execute("DELETE FROM memories WHERE project = ANY($1)", projects)
        await project_alias.refresh(force=True)


@pytest.mark.asyncio
async def test_active_project_relabel_keeps_the_same_seat_record(secured_inbox, db_pool):
    client, project, actors = secured_inbox
    old = f"{project}-old"
    reg = dict(claim_data(old), preferred_seat=f"{old}-codex-2")
    try:
        seat = await claim(client, actors["holder"], reg)
        before = await db_pool.fetchval(
            "SELECT id FROM memories WHERE scope = 'seat' AND key = $1", f"seat/{seat}",
        )
        await project_alias.relabel([old], project, dry_run=False)
        assert await claim(client, actors["holder"], reg) == seat
        rows = await db_pool.fetch(
            "SELECT id, project FROM memories WHERE scope = 'seat' AND key = $1", f"seat/{seat}",
        )
        assert [tuple(row) for row in rows] == [(before, project)]
    finally:
        await db_pool.execute("DELETE FROM project_aliases WHERE old_name = $1", old)
        await db_pool.execute("DELETE FROM memories WHERE project = $1", old)
        await db_pool.execute("DELETE FROM seat_claimants WHERE project = $1", old)
        await project_alias.refresh(force=True)


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["enforce", "report", "off"])
async def test_assigned_role_heartbeat_and_delivery(secured_inbox, monkeypatch, caplog, mode):
    client, project, actors = secured_inbox
    monkeypatch.setattr(settings, "inbox_authz_mode", mode)
    seat = f"{project}-review-pd1-grok-2"
    data = dict(claim_data(project), preferred_seat=seat, provider="grok", assigned_by="launcher")
    assert await claim(client, actors["holder"], data) == seat
    message = await send(client, actors["reader"], seat)
    assert await claim(client, actors["holder"], data) == seat
    listed = await inbox(client, actors["holder"], [seat])
    assert [item["id"] for item in listed["messages"]] == [message]
    assert "seat_home_mismatch" not in caplog.text
    if mode != "off":
        report = await home_report(client, actors["admin"])
        for field in ("home_refused_seats", "seat_homes"):
            assert all(row["seat"] != seat for row in report[field])


@pytest.mark.asyncio
async def test_assigned_home_uses_longest_project_prefix(secured_inbox, db_pool):
    client, project, actors = secured_inbox
    app = f"{project}-app"
    other = f"other-{project}"

    def assigned(owner, name):
        return dict(claim_data(owner), preferred_seat=name, assigned_by="launcher",
                    provider=name.split("-")[-2], session_key=name)

    try:
        for owner, suffix in [(project, "codex-3"), (app, "codex-2"), (other, "claude-2")]:
            seat = f"{owner}-{suffix}"
            data = assigned(owner, seat)
            assert await claim(client, actors["holder"], data) == seat
            assert await release(client, actors["holder"], data) == seat

        role = f"{app}-review-grok-2"
        for owner, name in [(project, f"{app}-codex-2"), (project, role),
                            (project, f"{other}-review-pd1-grok-2"), (other, f"{project}-grok-3"),
                            (project, f"{project}x-review-grok-2")]:
            response = await client.post("/session/claim", headers=actors["peer"],
                                         json=assigned(owner, name))
            assert response.status_code == 409, response.text
            assert "seat_home_mismatch" in response.text
        assert await claim(client, actors["holder"], assigned(app, role)) == role
    finally:
        await db_pool.execute("DELETE FROM memories WHERE project = ANY($1)", [app, other])
        await db_pool.execute("DELETE FROM seat_claimants WHERE project = ANY($1)", [app, other])


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["enforce", "report", "off"])
async def test_role_pin_survives_longer_project(secured_inbox, db_pool, monkeypatch, mode):
    client, project, actors = secured_inbox
    longer = f"{project}-review-pd1"
    seat = f"{longer}-grok-2"
    holder = dict(claim_data(project), preferred_seat=seat, provider="grok", assigned_by="launcher")
    rival = dict(claim_data(longer), preferred_seat=seat, provider="grok", assigned_by="launcher")
    try:
        monkeypatch.setattr(settings, "inbox_authz_mode", mode)
        assert await claim(client, actors["holder"], holder) == seat
        await claim(client, actors["peer"], dict(claim_data(longer), session_key="register"))
        monkeypatch.setattr(settings, "inbox_authz_mode", "enforce")
        assert await claim(client, actors["holder"], holder) == seat
        message = await send(client, actors["reader"], seat)
        listed = await inbox(client, actors["holder"], [seat])
        assert [item["id"] for item in listed["messages"]] == [message]
        assert await release(client, actors["holder"], holder) == seat
        denied = await client.post("/session/claim", headers=actors["peer"], json=rival)
        assert denied.status_code == 409, denied.text
        assert "seat_home_mismatch" in denied.text
        assert (await inbox(client, actors["peer"], [seat]))["messages"] == []
        assert await seat_homes.stored_homes(db_pool, [seat]) == {seat: project}
    finally:
        await db_pool.execute("DELETE FROM memories WHERE project = $1", longer)
        await db_pool.execute("DELETE FROM seat_claimants WHERE project = $1", longer)


@pytest.mark.asyncio
async def test_legacy_role_pins_on_heartbeat(secured_inbox, db_pool, monkeypatch):
    client, project, actors = secured_inbox
    seat = f"{project}-review-task-codex-2"
    data = dict(claim_data(project), preferred_seat=seat, assigned_by="launcher")
    assert await claim(client, actors["holder"], data) == seat
    await db_pool.execute("DELETE FROM seat_homes WHERE seat = $1", seat)
    await seat_homes.prepare_mode(startup=True)
    message = await send(client, actors["reader"], seat)
    listed = await inbox(client, actors["holder"], [seat])
    assert [item["id"] for item in listed["messages"]] == [message]
    assert await seat_homes.stored_homes(db_pool, [seat]) == {}
    assert await claim(client, actors["holder"], data) == seat
    assert await seat_homes.stored_homes(db_pool, [seat]) == {seat: project}
    assert await release(client, actors["holder"], data) == seat
    monkeypatch.setattr(settings, "inbox_authz_mode", "report")
    other = f"{project}-review"
    try:
        rival = dict(claim_data(other), preferred_seat=seat, assigned_by="launcher")
        assert await claim(client, actors["admin"], rival) == seat
        report = await home_report(client, actors["admin"])
        refusal = {"seat": seat, "project": other, "reason": "seat_home_mismatch"}
        assert refusal in report["home_refused_seats"]
        assert any(row["target_id"] == seat and row["reason"] == "seat_home_mismatch"
                   for row in report["recent"])
        assert await seat_homes.stored_homes(db_pool, [seat]) == {seat: project}
    finally:
        await db_pool.execute("DELETE FROM memories WHERE project = $1", other)
        await db_pool.execute("DELETE FROM seat_claimants WHERE project = $1", other)


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["report", "off"])
async def test_admin_grant_cannot_pin_foreign_role(secured_inbox, db_pool, monkeypatch, mode):
    client, project, actors = secured_inbox
    longer = f"{project}-app"
    seat = f"{longer}-review-codex-2"
    try:
        await claim(client, actors["peer"], claim_data(longer))
        monkeypatch.setattr(settings, "inbox_authz_mode", mode)
        data = dict(claim_data(project), preferred_seat=seat, assigned_by="launcher")
        assert await claim(client, actors["admin"], data) == seat
        assert await seat_homes.stored_homes(db_pool, [seat]) == {}
    finally:
        await db_pool.execute("DELETE FROM memories WHERE project = $1", longer)
        await db_pool.execute("DELETE FROM seat_claimants WHERE project = $1", longer)


@pytest.mark.asyncio
async def test_report_lists_only_stored_role_pins(secured_inbox):
    client, project, actors = secured_inbox
    role = f"{project}-review-codex-2"
    plain = f"{project}-codex-3"
    for seat in (role, plain):
        data = dict(claim_data(project), preferred_seat=seat, assigned_by="launcher")
        assert await claim(client, actors["holder"], data) == seat
        assert await release(client, actors["holder"], data) == seat
    pins = (await home_report(client, actors["admin"]))["pinned_role_homes"]
    assert {"seat": role, "project": project} in pins
    assert all(row["seat"] != plain for row in pins)


@pytest.mark.asyncio
async def test_role_pin_requires_existing_pin_and_family_prefix(secured_inbox, db_pool):
    client, project, actors = secured_inbox
    prefix = f"{project}-review"
    seat = f"{prefix}-task-codex-2"
    url = f"/admin/inbox-authz/seat-homes/{seat}"
    admin = actors["admin"]
    unpinned = await client.put(url, headers=admin, params={"project": project})
    assert unpinned.status_code == 409
    assert unpinned.json()["detail"]["code"] == "seat_home_not_mutable"
    data = dict(claim_data(project), preferred_seat=seat, assigned_by="launcher")
    assert await claim(client, actors["holder"], data) == seat
    assert (await client.put(url, headers=actors["holder"])).status_code == 403
    invalid = await client.put(url, headers=admin, params={"project": prefix[:-1]})
    assert invalid.status_code == 409
    assert invalid.json()["detail"]["code"] == "seat_home_invalid_prefix"
    renamed = f"{project}-renamed"
    try:
        await db_pool.execute("INSERT INTO project_aliases (old_name,new_name) VALUES ($1,$2)",
                              prefix, renamed)
        await project_alias.refresh(force=True)
        assert (await client.put(url, headers=admin, params={"project": renamed})).status_code == 200
        assert await seat_homes.stored_homes(db_pool, [seat]) == {seat: renamed}
    finally:
        await db_pool.execute("DELETE FROM project_aliases WHERE old_name = $1", prefix)
        await project_alias.refresh(force=True)


@pytest.mark.asyncio
async def test_admin_moves_and_clears_role_pin(secured_inbox, db_pool):
    client, project, actors = secured_inbox
    longer = f"{project}-review"
    seat = f"{longer}-codex-2"
    holder = dict(claim_data(project), preferred_seat=seat, assigned_by="launcher")
    peer = dict(claim_data(longer), preferred_seat=seat, assigned_by="launcher")
    url = f"/admin/inbox-authz/seat-homes/{seat}"
    admin = actors["admin"]
    try:
        assert await claim(client, actors["holder"], holder) == seat
        assert (await client.put(url, headers=admin, params={"project": longer})).status_code == 200
        denied = await client.post("/session/claim", headers=actors["holder"], json=holder)
        assert denied.status_code == 409
        assert "seat_home_mismatch" in denied.text
        assert await release(client, actors["holder"], holder) == seat
        assert await claim(client, actors["peer"], peer) == seat

        assert (await client.put(url, headers=admin, params={"project": project})).status_code == 200
        assert (await client.put(url, headers=admin)).status_code == 200
        assert await seat_homes.stored_homes(db_pool, [seat]) == {}
        assert await claim(client, actors["peer"], peer) == seat
        changes = await db_pool.fetch(
            "SELECT detail::jsonb->>'project' FROM audit_log WHERE action = 'seat_home_changed' "
            "AND detail::jsonb->>'seat' = $1 AND detail::jsonb->>'by' = $2 ORDER BY created_at",
            seat, f"{project}-admin",
        )
        assert [row[0] for row in changes] == [longer, project, None]
    finally:
        await db_pool.execute("DELETE FROM memories WHERE project = $1", longer)
        await db_pool.execute("DELETE FROM seat_claimants WHERE project = $1", longer)


@pytest.mark.asyncio
async def test_retry_skipped_seats_bounds_busy_warnings(
    db_pool, db_test_target, monkeypatch, caplog,
):
    seat = "retry-log-cursor-2"
    project = "retry-log"
    holder = None
    released = False
    caplog.set_level(logging.INFO, logger="server.services.seat_homes")
    try:
        await db_pool.execute(
            """
            INSERT INTO memories (namespace, key, value, scope, project)
            VALUES ($1, $2, 'v', 'seat', $3)
            """,
            settings.primary_namespace, f"seat/{seat}", project,
        )
        holder = await asyncpg.connect(**db_test_target)
        await holder.execute("BEGIN")
        await inbox_authz.lock_names(holder, "seat", [seat])
        monkeypatch.setattr(settings, "inbox_authz_mode", "enforce")
        monkeypatch.setattr(settings, "standby_mode", False)
        monkeypatch.setattr(seat_homes, "_mode", "off")
        clock = 0.0
        real_sleep = asyncio.sleep

        async def fake_sleep(delay):
            nonlocal clock, released
            clock += delay
            if clock >= 130 and not released:
                await holder.execute("ROLLBACK")
                released = True
            await real_sleep(0)

        monkeypatch.setattr(seat_homes, "_monotonic", lambda: clock)
        monkeypatch.setattr(seat_homes.asyncio, "sleep", fake_sleep)
        async with asyncio.timeout(30):
            skipped = await seat_homes.prepare_mode(startup=True)
            assert any(name == seat for name, _ in skipped)
            clock += 7  # embedding/bootstrap gap after the skip
            await seat_homes.retry_skipped_seats(skipped)
        messages = [
            r for r in caplog.records
            if r.name == "server.services.seat_homes" and seat in r.getMessage()
        ]
        skips = [r for r in messages if "startup seat-home skip" in r.getMessage()]
        busy = [r for r in messages if "retry still busy" in r.getMessage()]
        prepared = [r for r in messages if "retry prepared" in r.getMessage()]
        assert len(skips) == 1 and skips[0].levelno == logging.WARNING
        busy_secs = [
            int(re.search(r"\((\d+)s\)", r.getMessage()).group(1)) for r in busy
        ]
        assert busy_secs == [60, 120]
        assert all(r.levelno == logging.WARNING for r in busy)
        assert len(prepared) == 1 and prepared[0].levelno == logging.INFO
        total = int(re.search(r"after (\d+)s", prepared[0].getMessage()).group(1))
        assert total == 130
        assert clock == 130
    finally:
        if holder is not None:
            if not released:
                await holder.execute("ROLLBACK")
            await holder.close()
        await db_pool.execute("DELETE FROM memories WHERE key = $1", f"seat/{seat}")
        await db_pool.execute("DELETE FROM seat_homes WHERE seat = $1", seat)
        await db_pool.execute("DELETE FROM seat_claimants WHERE seat = $1", seat)
