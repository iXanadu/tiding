"""The owner reviews the same manifest and decisions that the backfill uses."""

from argparse import Namespace
from hashlib import sha256
from importlib.util import module_from_spec, spec_from_file_location
import json
from pathlib import Path
import subprocess
import sys
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest

from scripts import role_mail_manifest
from scripts.role_mail_manifest import load_manifest

SCRIPTS = Path(__file__).resolve().parents[1] / "scripts"


def occupancy(project="example-project", **fields):
    return {
        "id": str(uuid4()), "project": project, "person": "example-person", "role": "pm",
        "seat": "example-seat", "session_key": "example-session", "nonce": uuid4().hex,
        "granted_at": "2026-01-01T00:00:00+00:00", "certificate_id": 10,
        "certificate_revision": "2026-01-02T00:00:00+00:00", "evidence_ref": "example-launch-record",
        **fields,
    }


def write_json(path, data):
    path.write_text(json.dumps(data), encoding="utf-8")
    return path


def generate(manifest, output):
    return subprocess.run(
        [sys.executable, str(SCRIPTS / "role-mail-approval-page.py"), str(manifest), str(output)],
        check=True, capture_output=True, text=True,
    )


def make_approval(path, manifest, decisions):
    return write_json(path, {
        "reference": "example-owner-decision", "digest_prefix": manifest.short_digest,
        "manifest_sha256": manifest.digest, "decisions": decisions,
    })


@pytest.fixture
def backfill(monkeypatch):
    spec = spec_from_file_location("role_mail_backfill", SCRIPTS / "role-mail-backfill.py")
    module = module_from_spec(spec)
    spec.loader.exec_module(module)
    monkeypatch.setattr(module, "backfill", AsyncMock(return_value={}))
    return module


def test_page_uses_exact_manifest_bytes(tmp_path):
    path = write_json(tmp_path / "manifest.json", [occupancy()])
    original = load_manifest(path)
    generate(path, tmp_path / "before")
    path.write_bytes(path.read_bytes() + b"\n")
    edited = load_manifest(path)
    generate(path, tmp_path / "after")
    assert original.short_digest != edited.short_digest
    for digest, directory in [(original.short_digest, "before"), (edited.short_digest, "after")]:
        assert f"Manifest SHA-256 prefix `{digest}`" in (tmp_path / directory / "project-001.md").read_text()


def test_pages_group_by_project_and_render_only_manifest_data(tmp_path):
    first = occupancy(
        harness="example-harness", model="example-model",
        messages=[{
            "row_id": 341, "direction": "to", "evidence_ref": "example-delivery",
            "with_owner": True, "subject": "example-owner-subject", "body": "example-owner-body",
        }],
    )
    second = occupancy(session_key="example-second")
    flagged = occupancy(session_key="example-flagged", certified=False)
    missing = occupancy(session_key="example-missing", certificate_id=None, certificate_revision=None)
    other = occupancy("example-second-project", session_key="example-other-project-session")
    path = write_json(tmp_path / "manifest.json", [first, second, flagged, missing, other])
    output = tmp_path / "pages"
    generate(path, output)
    assert sorted(file.name for file in output.iterdir()) == ["project-001.md", "project-002.md"]
    page = (output / "project-001.md").read_text()
    manifest = load_manifest(path)
    certified_code = sha256(f"{manifest.digest}:certified:{first['id']}".encode()).hexdigest()[:8]
    assert page.count(f"Approval code `{certified_code}`") == 1
    assert manifest.entries[0].decision_code == manifest.entries[1].decision_code == certified_code
    assert page.count("Approval code") == 3
    assert page.count("this session is over and its mail may be read by its successor") == 2
    for row in (flagged, missing):
        code = sha256(f"{manifest.digest}:flagged:{row['id']}".encode()).hexdigest()[:8]
        assert f"Approval code `{code}` — this session is over" in page
    assert "example-other-project-session" not in page
    assert "Message ` 341 `" in page
    for value in ("example-harness", "example-model", "example-owner-subject", "example-owner-body"):
        assert value in page
    assert "example-harness" not in (output / "project-002.md").read_text()
    assert manifest.digest not in page
    empty = write_json(tmp_path / "empty.json", [occupancy("unknown-project")])
    generate(empty, tmp_path / "empty-pages")
    empty_page = (tmp_path / "empty-pages" / "project-001.md").read_text()
    for label in ("Harness", "Model", "Correspondence with the owner", "Message", "Subject", "Ended"):
        assert label not in empty_page


async def test_group_yes_does_not_select_flagged_rows(tmp_path, backfill):
    path = write_json(tmp_path / "manifest.json", [occupancy(), occupancy(certified=False)])
    manifest = load_manifest(path)
    certified, flagged = (entry.decision_code for entry in manifest.entries)
    approval_path = make_approval(tmp_path / "approval.json", manifest, {certified: "yes", flagged: "no"})
    args = Namespace(manifest=path, apply=manifest.digest, approval=approval_path, operator="example-operator")
    backfill.backfill.return_value = {1: {"entry": 1, "status": "applied"}}
    assert await backfill.run(args) == 0
    assert [entry.decision_code for entry in backfill.backfill.await_args.args[0]] == [certified]

    make_approval(approval_path, manifest, {certified: "no", flagged: "yes"})
    backfill.backfill.return_value = {2: {"entry": 2, "status": "applied"}}
    assert await backfill.run(args) == 0
    assert [entry.decision_code for entry in backfill.backfill.await_args.args[0]] == [flagged]


@pytest.mark.parametrize("duplicate_field", ["session", "occupancy_uuid"])
def test_an_occupancy_cannot_be_listed_as_both_certified_and_flagged(tmp_path, duplicate_field):
    first = occupancy()
    if duplicate_field == "session":
        duplicate = {**first, "id": str(uuid4()), "certified": False}
    else:
        duplicate = occupancy(id=first["id"], session_key="example-other-session", certified=False)
    path = write_json(tmp_path / "manifest.json", [first, duplicate])
    with pytest.raises(ValueError, match="row 2 repeats an occupancy"):
        load_manifest(path)


async def test_individual_yes_does_not_supply_a_certificate(tmp_path, backfill, capsys):
    path = write_json(tmp_path / "manifest.json", [occupancy(certificate_id=None, certificate_revision=None)])
    manifest = load_manifest(path)
    approval = make_approval(tmp_path / "approval.json", manifest, {manifest.entries[0].decision_code: "yes"})
    args = Namespace(manifest=path, apply=manifest.digest, approval=approval, operator="example-operator")
    assert await backfill.run(args) == 1
    assert json.loads(capsys.readouterr().out)["results"] == [{"entry": 1, "status": "certificate_required"}]
    backfill.backfill.assert_not_awaited()


@pytest.mark.parametrize("changed", ["digest_prefix", "manifest_sha256", "manifest"])
async def test_mismatched_approval_refused_before_database_work(tmp_path, backfill, changed):
    path = write_json(tmp_path / "manifest.json", [occupancy()])
    manifest = load_manifest(path)
    approval = make_approval(tmp_path / "approval.json", manifest, {manifest.entries[0].decision_code: "yes"})
    if changed == "manifest":
        path.write_bytes(path.read_bytes() + b"\n")
    else:
        record = json.loads(approval.read_text())
        record[changed] = "0" * len(record[changed])
        write_json(approval, record)
    args = Namespace(manifest=path, apply=load_manifest(path).digest, approval=approval, operator="example-operator")
    with pytest.raises(SystemExit, match="approval record must name this manifest"):
        await backfill.run(args)
    backfill.backfill.assert_not_awaited()


@pytest.mark.parametrize("error", ["changed-certified", "changed-flagged", "foreign", "missing", "duplicate"])
async def test_bad_check_codes_refuse_the_whole_approval(tmp_path, backfill, error):
    path = write_json(tmp_path / "manifest.json", [occupancy(), occupancy(certified=False)])
    manifest = load_manifest(path)
    certified, flagged = (entry.decision_code for entry in manifest.entries)
    decisions = {certified: "yes", flagged: "no"}
    if error.startswith("changed-"):
        code = certified if error == "changed-certified" else flagged
        changed = ("1" if code[0] == "0" else "0") + code[1:]
        decisions[changed] = decisions.pop(code)
    elif error == "foreign":
        other_path = tmp_path / "other-manifest.json"
        other_path.write_bytes(path.read_bytes() + b"\n")
        foreign = load_manifest(other_path).entries[0].decision_code
        assert foreign not in decisions
        decisions[foreign] = decisions.pop(certified)
    elif error == "missing":
        decisions.pop(flagged)
    approval = make_approval(tmp_path / "approval.json", manifest, decisions)
    if error == "duplicate":
        original = f'"{flagged}": "no"'
        approval.write_text(approval.read_text().replace(original, f'{original}, "{flagged}": "yes"'))
    args = Namespace(manifest=path, apply=manifest.digest, approval=approval, operator="example-operator")
    match = "unique object keys" if error == "duplicate" else "every check code"
    with pytest.raises(SystemExit, match=match):
        await backfill.run(args)
    backfill.backfill.assert_not_awaited()


def test_colliding_decision_codes_refuse_manifest(tmp_path, monkeypatch):
    path = write_json(tmp_path / "manifest.json", [occupancy(), occupancy(certified=False)])
    monkeypatch.setattr(role_mail_manifest, "_decision_code", lambda *_: "12345678")
    with pytest.raises(ValueError, match="same check code"):
        load_manifest(path)
