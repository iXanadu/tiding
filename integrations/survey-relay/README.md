# Survey relay — pull public-site answers and mail them to Hand

A single-file sidecar (Python standard library only) that reads survey
answers the public site appends to a JSONL file and delivers each **new**
answer as Tiding mail. Delivery does not depend on any PM session running.

## Trust model

**Pull only. The public host holds no Tiding key.**

| Side | Holds | Does |
|---|---|---|
| Public site | the JSONL file | appends answers; never talks to Tiding |
| This sidecar | a Tiding bearer token (local file, mode 600) | `ssh … cat` the remote file, POST `/memory/send` for new ids |
| Memory server | mail | stores the message for the recipient (default `grokbot`) |

The sidecar never writes, moves or deletes on the remote. If ssh fails it
logs once, sends nothing, and exits 0 — the next run retries. A failed
POST leaves that id out of the ledger so the next run tries again.

## What it does

Each run (launchd `StartInterval` 300, or a systemd timer):

1. Reads the whole remote file: `ssh <target> cat <path>` with
   `BatchMode=yes` and `ConnectTimeout` from config.
2. Parses each line as JSON (`id`, `received_at`, `agents`, `hosted`,
   `worth`, `note`, `email`). Malformed lines are skipped and logged by
   **line number only** — never the content.
3. Sends only ids not already in the local ledger. An id is added only
   after the POST returns 2xx. The ledger is written atomically
   (temp file + rename) under `~/.local/state/tiding/`.
4. POSTs `{base_url}/memory/send` with `namespace`, `to`, `intent=fyi`,
   a subject like `Tiding survey answer: 3 agents, hosted=yes, worth=maybe`,
   and a body with every field on its own line (including email, so Hand
   can follow up). The log line never contains the email or the note.

## Setup

Provisioning the principal/token, the site receiver, and installing on
the box that will run this are **out of scope** here. The operator mints
the token; this README is the install shape after that.

1. **Write the token** to a file, mode 600, one value on one line.

2. **Write the config** at `~/.config/tiding/survey-relay.json`, mode 600.
   Start from [survey-relay.example.json](survey-relay.example.json):

   ```json
   {
     "ssh_target": "deploy@host.example.com",
     "remote_path": "/path/to/survey/answers.jsonl",
     "token_file": "/path/to/survey-relay.token",
     "base_url": "https://memory.example.com",
     "namespace": "example",
     "recipient": "grokbot"
   }
   ```

   The config file itself must be owner-only (`chmod 600`). The relay
   refuses to start otherwise, and it refuses a token file that is
   readable by group or other.

3. **Dry-run first.** This is the first-run guard: it prints what would
   be sent (email and note redacted) and sends nothing, so a backlog of
   old answers is not mailed by accident.

   ```bash
   python3 relay.py --dry-run --config ~/.config/tiding/survey-relay.json
   ```

4. **Run it as a service.** Templates:
   [launchd](sh.tiding.survey-relay.plist.template),
   [systemd service](tiding-survey-relay.service.template) plus
   [timer](tiding-survey-relay.timer.template). Both fire every 300 s.

## Config reference

| Key | Default | Meaning |
|---|---|---|
| `ssh_target` | — (required) | Argument to `ssh`. Host and user only; no command. |
| `remote_path` | — (required) | Remote JSONL path. Passed as an argument to `cat`. |
| `connect_timeout` | `15` | SSH `ConnectTimeout` in seconds. |
| `token_file` | — (required) | Bearer token, mode 600. Never inline, never in argv. |
| `base_url` | — (required) | Memory server origin (https, or http to loopback). |
| `namespace` | — (required) | Sent on `/memory/send` as the API requires. |
| `recipient` | `grokbot` | Mail `to` address. |
| `ledger` | `~/.local/state/tiding/survey-relay.json` | Sent ids. |
| `log` | `~/.local/state/tiding/survey-relay.log` | One summary line per run. |

The config path can also be set with `--config` or `TIDING_SURVEY_RELAY_CONFIG`.

## Reading the ledger

The ledger is JSON:

```json
{"sent": ["ans-1", "ans-2"]}
```

`sent` is the set of answer ids that got a 2xx. To re-deliver one answer,
remove its id and run again. To inspect without sending: `--dry-run`.

Each log line looks like:

```
fetched 12, new 2, sent 2, failed 0
```

On an unreachable host: `remote unreachable; fetched 0, new 0, sent 0, failed 0`.

## Security

- **Secrets:** the bearer token. Read from an owner-only file. Absent from
  logs and from exception messages.
- **Remote access:** read-only `cat`. No write tools in the ssh command.
- **Redirects are refused.** A 3xx is a failed send; the bearer is not
  forwarded.
- **https only**, except plain http to loopback.
- **PII in mail, not in logs.** Email and note go to Hand in the message
  body. The log records counts and ids' neighbours (fetched/new/sent/failed)
  and malformed **line numbers** only.

## Tests

```bash
cd integrations/survey-relay && PYENV_VERSION=engram-3.12 python -m pytest tests -q
```

No database. They cover a malformed line in the middle of the file, dedupe
across runs, a failed send leaving the id unsent, an atomic ledger write,
token file permissions, the token absent from logs and exceptions, ssh
failure exiting 0 with zero sends, and `--dry-run` redaction.
