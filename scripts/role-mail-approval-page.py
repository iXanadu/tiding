#!/usr/bin/env python3
"""Render one private Markdown approval page per project in a new directory."""

import argparse
import json
from pathlib import Path
import re
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from scripts.role_mail_manifest import Manifest, load_manifest


def _fence(text, minimum=1):
    return "`" * max(minimum, 1 + max(map(len, re.findall(r"`+", text)), default=0))


def _literal(value):
    text = json.dumps(value, ensure_ascii=False)
    if isinstance(value, str):
        text = text[1:-1]
    fence = _fence(text)
    return f"{fence} {text} {fence}"


def _fields(lines, data, fields):
    for field, label in fields:
        if data.get(field) is not None:
            lines.append(f"- {label} — {_literal(data[field])}")


def _session(lines, entry):
    row = entry.data
    lines.extend(("", f"### Session {_literal(row['session_key'])}"))
    lines.append(f"- Certification at review — {'certified' if entry.certified else 'uncertified'}")
    _fields(lines, row, (
        ("seat", "Seat"), ("person", "Person"), ("role", "Role"), ("host", "Host"),
        ("harness", "Harness"), ("model", "Model"), ("granted_at", "Granted"),
        ("ended_at", "Ended"), ("certificate_revision", "Certificate date"),
        ("certificate_id", "Certificate ID"), ("id", "Occupancy ID"),
        ("nonce", "Occupancy nonce"), ("evidence_ref", "Session evidence"),
    ))
    for message in row.get("messages", []):
        lines.extend(("", f"#### Message {_literal(message['row_id'])}"))
        _fields(lines, message, (
            ("direction", "Direction relative to the session"), ("sent_at", "Sent"),
            ("sender", "Sender"), ("recipients", "Recipients"), ("subject", "Subject"),
            ("with_owner", "Correspondence with the owner"), ("evidence_ref", "Envelope evidence"),
        ))
        if isinstance(body := message.get("body"), str) and body:
            fence = _fence(body, minimum=3)
            lines.extend(("", fence, body, fence))


def write_pages(manifest: Manifest, output: Path) -> int:
    projects = {}
    for entry in manifest.entries:
        groups = projects.setdefault(entry.data["project"], {})
        groups.setdefault(entry.decision_code, []).append(entry)

    output.mkdir(mode=0o700)
    for page, (project, groups) in enumerate(sorted(projects.items()), 1):
        lines = [
            f"# Role-mail approval for {_literal(project)}",
            "",
            f"Manifest SHA-256 prefix `{manifest.short_digest}`",
            "",
            "Record the prefix and a yes or no for every check code on the approval pages.",
        ]
        for code, entries in groups.items():
            first = entries[0]
            if first.certified:
                person, role = first.data["person"], first.data["role"]
                lines.extend((
                    "", f"## Certified sessions for {_literal(person)} in role {_literal(role)}",
                    f"- Approval code `{code}` — **yes / no**",
                ))
            else:
                lines.extend((
                    "", "## Flagged session",
                    f"- Approval code `{code}` — this session is over and its mail may be read by its successor — **yes / no**",
                ))
            for entry in entries:
                _session(lines, entry)
        (output / f"project-{page:03d}.md").write_text("\n".join(lines) + "\n", encoding="utf-8")
    return len(projects)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("manifest", type=Path)
    parser.add_argument("output_directory", type=Path, help="New directory for the project pages")
    args = parser.parse_args()
    try:
        count = write_pages(load_manifest(args.manifest), args.output_directory)
    except ValueError as exc:
        parser.exit(1, f"{exc}\n")
    except OSError:
        parser.exit(1, "Could not write approval pages. Use a new output directory.\n")
    print(f"Wrote {count} project approval page(s).")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
