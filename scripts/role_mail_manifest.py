"""Shared manifest and approval parsing for role-mail backfill tools."""

from dataclasses import dataclass
from hashlib import sha256
import json
from pathlib import Path
from uuid import UUID

from server.token_format import contains_raw_token


@dataclass(frozen=True)
class Entry:
    number: int
    data: dict
    certified: bool
    decision: str


@dataclass(frozen=True)
class Manifest:
    digest: str
    entries: tuple[Entry, ...]

    @property
    def short_digest(self) -> str:
        return self.digest[:8]


@dataclass(frozen=True)
class Approval:
    reference: str
    yes: frozenset[str]


def _unique_keys(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("JSON object keys must be unique.")
        result[key] = value
    return result


def _read_json(path: Path, kind: str):
    try:
        raw = path.read_bytes()
        data = json.loads(raw.decode("utf-8"), object_pairs_hook=_unique_keys)
    except (OSError, ValueError):
        raise ValueError(f"Use readable UTF-8 JSON with unique object keys for the {kind}.") from None
    if contains_raw_token(json.dumps(data, ensure_ascii=False)):
        raise ValueError("Use evidence references without credential material.")
    return raw, data


def _nonempty(value):
    return isinstance(value, str) and bool(value.strip())


def _valid_message(message):
    return (
        isinstance(message, dict)
        and type(message.get("row_id")) is int
        and message["row_id"] > 0
        and message.get("direction") in ("to", "from")
        and _nonempty(message.get("evidence_ref"))
        and ("with_owner" not in message or type(message["with_owner"]) is bool)
    )


def load_manifest(path: Path) -> Manifest:
    raw, records = _read_json(path, "manifest")
    if not isinstance(records, list):
        raise ValueError("The manifest must be a JSON list of occupancy objects.")
    required = ("id", "project", "person", "role", "seat", "session_key", "nonce", "granted_at", "evidence_ref")
    groups = {}
    entries = []
    occupancies = set()
    incarnations = set()
    for number, row in enumerate(records, 1):
        if not isinstance(row, dict) or not all(_nonempty(row.get(field)) for field in required):
            raise ValueError(f"Manifest row {number} is missing an occupancy field.")
        try:
            occupancy = UUID(row["id"])
        except ValueError:
            raise ValueError(f"Manifest row {number} requires an occupancy UUID.") from None
        incarnation = (row["project"].strip().lower(), row["session_key"], row["nonce"], row["seat"])
        if occupancy in occupancies or incarnation in incarnations:
            raise ValueError(f"Manifest row {number} repeats an occupancy.")
        occupancies.add(occupancy)
        incarnations.add(incarnation)

        certificate_id = row.get("certificate_id")
        revision = row.get("certificate_revision")
        has_certificate = type(certificate_id) is int and certificate_id > 0 and _nonempty(revision)
        certified = row.get("certified", has_certificate)
        if (
            type(certified) is not bool
            or (not has_certificate and (certified or certificate_id is not None or revision is not None))
        ):
            raise ValueError(f"Manifest row {number} needs both certificate fields or neither for an uncertified row.")
        messages = row.get("messages", [])
        if not isinstance(messages, list) or not all(_valid_message(message) for message in messages):
            raise ValueError(f"Manifest row {number} contains invalid envelope evidence.")

        if certified:
            key = (row["project"], row["person"], row["role"])
            decision = groups.setdefault(key, f"certified-{number}")
        else:
            decision = f"flagged-{number}"
        entries.append(Entry(number, row, certified, decision))
    return Manifest(sha256(raw).hexdigest(), tuple(entries))


def load_approval(path: Path, manifest: Manifest) -> Approval:
    _, data = _read_json(path, "approval record")
    if (
        not isinstance(data, dict)
        or data.get("digest_prefix") != manifest.short_digest
        or data.get("manifest_sha256") != manifest.digest
    ):
        raise ValueError("The approval record must name this manifest's eight-character and full digests.")
    if not _nonempty(data.get("reference")):
        raise ValueError("The approval record requires an owner approval reference.")
    decisions = data.get("decisions")
    known = {entry.decision for entry in manifest.entries}
    if not isinstance(decisions, dict) or any(
        key not in known or answer not in ("yes", "no") for key, answer in decisions.items()
    ):
        raise ValueError("Record yes or no against the decision IDs on this manifest's approval pages.")
    return Approval(data["reference"], frozenset(key for key, answer in decisions.items() if answer == "yes"))
