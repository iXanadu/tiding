# Deployment: where engram lives and how to run it as a service

For an off-site read-only copy, see [Operate a read-only standby](standby.md).

## Docker (experimental)

`docker compose up -d` at the repo root defines the whole stack — server +
PostgreSQL/pgvector, ports bound to `127.0.0.1` only, data and the embedding
model cached in named volumes (`pgdata`, `hf-cache`); upgrade with
`git pull && docker compose up -d --build`. **Not yet CI-verified** — the
supported install is the native one below. `docker compose up -d postgres`
(database only) is well-trodden.

## Where to install (short answer: anywhere)

Engram has **no required install location**. `scripts/install.sh` derives
every path from wherever the repo actually sits — it writes the service
definition (launchd plist on macOS, systemd unit on Linux) with *your* clone's
absolute paths. Clone to `~/code/engram`, `/srv/engram`, wherever.

A superuser enables the extensions once in the application DB before the
first start (`psql -d <engram db> -c 'CREATE EXTENSION IF NOT EXISTS vector; CREATE EXTENSION IF NOT EXISTS pg_trgm;'`).
The service role stays unprivileged. Start the server once so it can create
schema (health is degraded while indexes are missing), then run
`python scripts/memories-indexes.py` (the only supported memories-index
operator). No start path repairs indexes; `install.sh` and `start.sh` print
that same operator command. Docker: `docker compose up -d` boots the server
only; `docker compose --profile indexes run --rm indexes` applies indexes.
Startup never CREATE/DROP memories indexes. Role-mail indexes are a
separate operator against the same database:
`psql -d <engram db> -v ON_ERROR_STOP=1 -f scripts/role-mail-indexes.sql`.
`/health` is fully ok only after both.

You'll see `/opt/srv/engram` in examples and in the static templates
(`launchd/com.engram.plist`, `systemd/engram.service`). That is a
**convention, not a requirement**: a stable, user-neutral path for
"services that run on this box," kept separate from anyone's home directory
so the daemon doesn't depend on a particular user's login environment. Adopt
it if you like the tidiness; ignore it freely. The static templates exist
only as reference — `install.sh` generates its own with correct paths.

**Changing location later:** move/re-clone the repo, run
`./scripts/install.sh` again from the new location (it rewrites the service
definition), and restart. Nothing else references the old path.

## Preflight doctor — run it anytime

```bash
python -m server.preflight
```

A read-only self-check that catches what silently breaks a deployment: a
self-refusing or insecure bind, a **Host allowlist that won't cover how clients
actually reach this box** (the #1 gotcha — a remote client over Tailscale or
LAN reaches you by hostname/IP, and the anti-rebinding guard rejects any Host
not in `ENGRAM_TRUSTED_HOSTS` with HTTP 400), a missing database or embedding
model, and world-readable secret files. Each finding prints an exact fix.
`install.sh` runs it, and `start.sh` **gates** on it (a FAIL blocks start;
override with `ENGRAM_SKIP_PREFLIGHT=1`). Exit code is non-zero on any FAIL.

## The service lifecycle

```bash
cd <your-clone>
./scripts/bootstrap-db.sh  # first time only: PostgreSQL 17 + pgvector + createdb
./scripts/install.sh    # pyenv env, deps, .env from example, service definition
./scripts/start.sh      # sudo under the hood (LaunchDaemon / systemd)
./scripts/stop.sh
./scripts/restart.sh    # after every git pull that touches server/ code
                          # (schema preflight + long-transaction check first;
                          #  a fail leaves the old process serving)
./scripts/uninstall.sh  # removes the service definition, leaves your data
```

macOS gets a **LaunchDaemon** (starts at boot, no login needed — correct for
a headless box; this is why it needs `sudo`, unlike a LaunchAgent). Linux
gets a **systemd unit** ordered after PostgreSQL. Logs land in
`<clone>/logs/`.

### Restart preflight and a failed start

`restart.sh` does not stop the running process until two checks from the
**new** tree succeed against the live database (the old process still
serves):

1. `python -m server.db --preflight` — the same catalog checks `init_pool`
   uses, no relation-locking DDL. Each startup statement prints as `current`
   or `needed` (`dml` backfills are restart-safe). Exit 0 only when nothing
   is `needed`. A needed migration is a separate, deliberate step, never a
   side effect of restart.

   Run `python -m server.db --preflight` or
   `python -m server.db --migrate --dry-run`
   or `python -m server.db --migrate` from the serving clone's
   directory, or export that clone's `ENGRAM_DB_HOST`, `ENGRAM_DB_PORT`,
   `ENGRAM_DB_USER`, `ENGRAM_DB_NAME`, and `ENGRAM_DB_PASSWORD`. A bare
   `python -m server.db` exits 2. Process env `TIDING_DB_*` overrides
   `ENGRAM_DB_*` (`server/config.py`). The CLI reads `.env` from its working
   directory. Do not print the values.

   From the **new** tree, before `restart.sh`, when preflight reports
   `needed`:

   `python -m server.db --migrate --dry-run`

   `python -m server.db --migrate`

   Classification reuses preflight's connect and timeout path. Apply uses
   `lock_timeout` and `statement_timeout` of 2s (`STARTUP_DDL_LOCK_TIMEOUT`).
   A large index build needs a reviewed maintenance step, not `--migrate`.

   `--migrate` applies **only** needed statements that are either in the
   `MIGRATE_APPROVED` opt-in registry or match a closed additive grammar,
   all in **one** transaction with `search_path = public` and
   `standard_conforming_strings = on`: simple
   `CREATE TABLE IF NOT EXISTS` (no serial, function defaults, CHECK, or
   FK; column `NOT NULL` / `PRIMARY KEY` / `UNIQUE` are allowed because a
   new table has no rows), `CREATE EXTENSION IF NOT EXISTS` for `vector`
   and `pg_trgm` only, `ALTER TABLE … ADD COLUMN IF NOT EXISTS` with a
   listed type and optional `DEFAULT` of a non-null literal (`NOT NULL`
   only together with that default), and indexes listed as named constants
   in `MIGRATE_APPROVED`. Membership in `SCHEMA_SQL`/`MIGRATE_SQL` never
   approves a statement. One statement per item: a leftover `;` refuses
   the run. `UPDATE` and `INSERT` are reported as `dml` and skipped: they
   do not trigger exit 3 and are left to startup. Anything else that is
   `needed` (DO blocks, `LOCK`, `DROP`, other `ALTER`, `CREATE OR REPLACE
   FUNCTION`/`TRIGGER`, `serial`, function-call defaults, unapproved
   indexes) prints `refused <stmt>: needs startup or a reviewed manual
   step`, applies nothing, and exits 3. `--dry-run` prints the same plan,
   including refusals, and applies nothing; it exits 1 when allowed
   statements are still pending.

   After apply, still inside that transaction, `--migrate` re-runs the
   shared classifier. If any statement is still `needed`, it rolls back
   and exits 1, naming the statement. A rollback means nothing from this
   run is kept. Success is printed only after COMMIT returns. If the
   COMMIT response is lost, it prints
   `outcome unknown: re-run --preflight before retrying`.

   Exit codes: **0** means no needed DDL at verification (applied, or
   nothing needed) — not proof of index validity; **1** apply error,
   timeout, verify failure, unknown commit, or dry-run with pending
   allowed DDL (rollback means catalog unchanged unless commit is
   unknown); **3** at least one needed statement is refused (nothing
   applied). On a non-zero exit: do not restart; fix or get a reviewed
   manual step; re-run preflight. Under a held lock, `--preflight` and
   `--migrate` can both exit 1 with a `TimeoutError` before printing any
   plan (PREFLIGHT-TIMEOUT-PLAN-1).

   The principals read that decides whether the default-key copy still
   has work is **bounded** (`lock_timeout` 2s) and fails closed
   (`needed`), not lock-free.
2. `python -m server.db --wait-xact` — wait up to
   `ENGRAM_RESTART_XACT_WAIT_S` (default 60) for transactions older than
   `ENGRAM_RESTART_XACT_AGE_S` (default 30) that hold locks on `memories` or
   `request_log`. One `asyncio.wait_for` covers connect, SET, and every
   poll (`ENGRAM_RESTART_CONNECT_TIMEOUT_S` plus that wait). Each probe
   SET then recomputes remaining time and caps `statement_timeout` at
   that remainder; remaining ≤ 0 fails closed (exit 1). Slack covers
   close only. On timeout it prints `pid`, `age_s`, and
   `application_name` — never query text — and refuses to stop.

**If preflight or wait-xact fails:** the old process is still serving. Do
not restart. For needed DDL, run `python -m server.db --migrate` from the
new tree (or wait for the writer). On a non-zero migrate or preflight
exit, fix or get a reviewed manual step, then re-run preflight before
`restart.sh`.

**If those pass and the new process then fails to start:** `restart.sh`
succeeds only when the supervisor command exited 0 **and** `/health`
serves this tree's sha (`git rev-parse HEAD` recorded before stop). Health
from the old process, or any other sha, is a failure: exit 1 with both
shas. After `ENGRAM_HEALTH_TIMEOUT` seconds (default 45) without a usable
matching `/health`, it exits 1. It does not change the git tree. Manual
rollback:

1. **Before** `git pull`, record the current sha
   (`git rev-parse HEAD`).
2. On a failed start, on a **clean** tree run `git checkout <old sha>`
   (a detached HEAD is expected).
3. If the old tree has `--preflight` (`python -m server.db --preflight`),
   run it from that tree; e24d162 does not. Then `./scripts/restart.sh`.
4. Afterwards return with `git checkout main && git pull --ff-only`.

Logs: `tail -f <clone>/logs/engram.err` (macOS) or
`journalctl -u engram -f` (Linux).

**Optional second unit — the inbox janitor** (`scripts/inbox-janitor.sh` +
`launchd/com.engram.inbox-janitor.plist`): an hourly climb+sweep pass so
unhandled asks at dead addresses surface where somebody live is listening
and old chatter drains (see [messaging.md](messaging.md#climb-and-sweep-unhandled-asks-rise-dead-chatter-drains)).
Run it as a **dedicated non-owner admin principal** whose token lives in a
mode-600 file read at runtime — never bake the owner's bearer into a
scheduled job.

## Deploy checklist

- [ ] **Schema changed? Re-roll the standby.** Before deploying, compare the
  schema creation and migration SQL between the SHA running on the primary
  and the release SHA:

  ```bash
  git diff "$running_sha" "$release_sha" -- server/db.py
  ```

  Set `running_sha` and `release_sha` to those commit IDs. If the SQL changes
  the schema and you operate a standby, deploy to the primary and let its
  startup migrations finish before taking a fresh dump. Use the release code
  on the standby and follow the [standby restore and swap procedure](standby.md#start-and-swap).

## The one file you configure: `.env`

`install.sh` seeds `.env` from `.env.example`. The three decisions that
matter on day one:

| Decision | Setting | Guidance |
|---|---|---|
| Database auth | `ENGRAM_DB_USER` / `ENGRAM_DB_PASSWORD` | Local peer auth: your username + empty password |
| Reachability | `ENGRAM_HOST` | Stays `127.0.0.1` until you've read the [security posture](getting-started.md#️-security-posture--read-this-before-exposing-anything) — a non-loopback bind without auth **refuses to start**, on purpose |
| Auth | `ENGRAM_REQUIRE_AUTH` + principals | Flip on before anything non-loopback; see the posture table |

## Dev alongside prod (two checkouts, one box)

A common working setup: a dev clone (e.g. `~/projects/engram`) where you
edit, and a serving clone (e.g. `/opt/srv/engram`) the service runs from.
The **server** is installed from the serving clone (`pip install -e` of
`server/` into the server venv). The **MCP bridge** is a separate immutable
release: `scripts/install-mcp-wrapper.sh --stage/--activate`. A pull of
either checkout does not move the bridge. Legacy editable boxes must freeze
the mapped tree, run the wrapper from a separate checkout, then `--stage`
and `--migrate`. Deploy the server by `git pull` in the serving clone
(`restart.sh` when `server/` changed). Single-checkout setups skip the
two-clone layout; they still sweep the bridge with the wrapper.

## Multi-machine

One engram serves a whole fleet: run the server on one box, point every
other machine's clients at it (`memory_api_url` in each identity file).
Reachability across machines means a non-loopback bind — do it with real
auth (`ENGRAM_REQUIRE_AUTH=true` + per-provider principal tokens), or on a
genuinely private overlay network (Tailscale/WireGuard) with the explicit
`ENGRAM_ALLOW_INSECURE_BIND=true` opt-out. The [security
posture](getting-started.md#️-security-posture--read-this-before-exposing-anything)
table is the law here.

### Person-mode rollback

Restore the pre-switch `.env` in `<install-dir>` and restart the service so
`ENGRAM_PROJECT_PARTITION` returns to `principal`. From `<install-dir>`, using
the server's Python environment, run
`python scripts/silo-rollback-report.py --since '<person-mode start time in ISO 8601>'`.
Review the report, then rerun the same command with `--retire` to supersede
redundant person copies so default cross-writer reads serve their writer twins.
Review the rows marked untouched before declaring the rollback complete.
Different or missing twins need an operator decision, including missing twins
with a successful forget in the audit log.

### Person-mode duplicate reconciliation

From `<install-dir>`, using the server's Python environment, run
`python scripts/silo-dup-report.py --person '<person>'` to review live project
duplicates across that person's partitions. Add `--json` for machine-readable
output. The report uses the same winner ordering as person-mode reads and
excludes per-principal `wip/*` keys. It runs in a read-only transaction. Review
the differing `decision/*` groups with the owner before archiving older copies.
The report includes excerpts from those decisions, so handle its output as
project memory.

## Release smoke check

After deploying, run the smoke check from the release checkout with Engram's
Python environment. Save stdout with the release record and compare its
`sha` to the deployed commit.

Reserve the entire `release-smoke-` prefix for disposable principals and
release smoke checks. Keep real principals, seats, projects, roles, and aliases
out of it. **Never bind a `release-smoke-*` address through `/admin/signal`.**

### Provisioned credentials

Enable provisioning after every serving instance has the guarded schema
migration and enforces smoke credential expiry. With enforced authentication
enabled, the configured owner uses their admin machine credential to set
`{"provision_smoke": true}` on the designated operator principal via
`PATCH /admin/principals/<operator>`. Review that principal's machine keys
before granting the flag.

For each run, choose two distinct names of the form
`release-smoke-<32 lowercase hex digits>`. Record both names before issuing
requests. Use the flagged operator's machine credential to send two
`POST /admin/principals/smoke` requests. The writer body is:

```json
{
  "name": "release-smoke-<writer hex>",
  "type": "agent",
  "read_namespaces": ["fleet"],
  "write_namespaces": ["fleet"]
}
```

For the sender, use its own name and set `write_namespaces` to `[]`.
Substitute the configured primary namespace for `fleet` in both requests and
on the command line. Each 201 response contains the one-time `raw_token`.
Copy the two tokens to the credentials file below. Each token expires two
hours after its principal was created.

```bash
python scripts/release_smoke.py https://engram.example.com \
  --namespace fleet --credentials ~/.config/engram/release-smoke.json --provisioned
```

P3 verifies storage and search. P5 sends a message from the sender to the
writer and verifies it through the writer's inbox. The script checks health,
cleans up the memory and message thread, and emits `NOT RUN (phase B)` for
P4, P1, and P8. If the checks and cleanup pass, the process exits 3 and
the final JSON line reports `{"exit_code": 3, "result": "PARTIAL"}`. The
release record uses the server SHA in this line.

```text
release smoke PARTIAL at <sha>: P3 PASS, P5 PASS, P1/P4/P8 NOT RUN (phase B, decision/smoke-provision-scope-r3-split-2026-12-30)
```

After the command, use the flagged machine credential to send
`DELETE /admin/principals/smoke/<name>` for each principal. Do this even if
setup or the run failed. If a create response was lost, try retiring the
recorded name as well. A 200 confirms retirement, and a 404 means there is
no active marked principal under that exact name. Investigate other
responses before closing the release check. Remove the local credentials
file after cleanup. Retire outstanding marked principals before rolling
back to a version without smoke expiry enforcement.

### Credential file

Provide the tokens in a regular file outside the checkout with permissions
`0600`, using the JSON
shape below. Substitute the issued tokens for the two placeholders.

```json
{"writer_token": "<writer machine bearer token>", "sender_token": "<sender machine bearer token>"}
```

### Ordinary credentials

For the seat checks, have an administrator create two disposable agents with
`POST /admin/principals`, using the same names and namespace grants described
above. Leave admin, key admin, and role assignment privileges off. Run the
same command without `--provisioned`, then retire both principals through
`DELETE /admin/principals/<name>`.

The ordinary run verifies the address information exposed by the non-admin
API before each send. It stops if it sees another run's smoke addresses or a
collision involving its own project, seat, or credential addresses.

The check prints one JSON line per path with its status, UTC time, the server's
SHA, and latency in milliseconds. P3 stores and finds a memory, P4 claims a
fresh seat, and P1 sends from the second principal to wake a held wait on that
seat. P5 sends a message and reads it through the inbox. A cleanup line
records the forgotten memory, retired inbox threads, and released seat.
Waking mail uses the inbox row itself. The final JSON line reports the exit
code and result. Exit 0 (`PASS`) requires every owner path, including P8,
to run and pass. Exit 3 (`PARTIAL`) means the checks and cleanup passed with
paths skipped. Any check or cleanup failure exits 1 (`FAIL`).

To include P8, add `--across-restart`. Wait for `Restart the service now.`
on stderr, then restart the service gracefully at the same SHA. The check has
two minutes for the old hold to return and the new process to become usable.
It then opens another hold and verifies that a second send wakes it.
