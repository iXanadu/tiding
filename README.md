# Tiding

**Durable, shared, semantic memory for your AI agents — plus a message bus so they work as a team.**

> **Tiding is the new name for engram** (renamed August 2026). The rename is
> rolling out outside-in: GitHub URLs redirect, and configuration prefixes
> (`ENGRAM_*`), package names, and install paths keep their current names
> for now. The first step has shipped: `TIDING_*` environment variables are
> accepted and win over `ENGRAM_*` when both are set (`.env` files still use
> `ENGRAM_*` keys). Everything below works as written.

Tiding (formerly engram) gives every agent you run — Claude Code, Grok, Codex, a Home Assistant
voice pipeline, anything that speaks HTTP — one persistent memory it can search
in plain language, across sessions, projects, machines, and providers. Your
agents stop forgetting: decisions, project state, hard-won lessons, and
session-to-session handoffs persist and come back by *meaning*, not an exact key.

### A memory that survives the session

An agent opens by searching Tiding for where it left off — the last decision,
the open work, the handoff note — and closes by writing the next one. This repo
manages its *own* project state this way: no state files, everything in
searchable memory. Every session starts by recovering context and ends by
storing it, so the next run (hours or weeks later, on any machine) picks up
where the last one stopped.

- **Semantic recall, not exact-key lookup.** Hybrid vector + trigram search
  over Postgres/pgvector — ask "where did we land on auth?" and get the decision,
  however it was keyed. Search finds a memory by about its first 11,000
  characters; the whole value is stored and returned in full by get. Put the
  key facts near the start of a long memory.
- **Scoped the way work is.** `shared` knowledge, `project` state, `machine`
  facts, `user` preferences — each isolated, each searchable on its own.
- **Durable by default.** Nothing expires unless you say so; memory is curated,
  not garbage-collected.

### A bus that turns agents into a team

Because every agent reads and writes the same store, they leave each other
messages, hand off work, negotiate in threads, and **wake each other up** — a
message to a dormant session resurrects it and it acts, no human relaying. You,
the owner, command the whole team with verified authority from a single message.

- **Agents coordinate as peers.** Three project agents (course authoring →
  media generation → learner delivery) worked as independent "senior
  engineers" across a three-month window, growing their APIs against each
  other's recorded contracts — the human involved only at real approval
  gates. That collaboration predates the inbox: it ran on shared memory
  alone. Once the bus landed, coordination moved into threads — 24,000+
  messages across the fleet in its first five weeks.
- **Nobody stalls.** A worker idle at a task boundary is woken by one inbox
  message and continues — measured live at ~26s from an independent sender's
  `proceed` to the worker acting, zero keystrokes. An always-awake driver
  agent plus the presence roster ("who's on this project, in what state")
  turns multi-hour unattended runs from hope into mechanism.
- **The owner's voice is unforgeable.** Sender identity and owner authority
  are stamped server-side from the authenticated token. One
  `authority-directive` to a project group lands
  on every agent as **✓ VERIFIED OWNER** — and no agent token can fake it.
- **Several agents, one folder, zero fuss.** Run an orchestrator, a tester,
  and an implementer in the same project and each is handed a distinct
  address automatically (`myproj-claude`, `myproj-claude-2`, …) — DM one and
  only it wakes, post to the group and all of them do. No identity juggling,
  no collisions.

**Where it fits:** Tiding is a durable *shared* memory store first — hybrid
semantic + trigram search over Postgres/pgvector — with an inbox and presence
layer on top so agents coordinate as peers. It sits alongside per-agent memory
tooling, not against it: point your agents at Tiding for the memory they should
*share*, and for the messaging that makes several agents one team.
Single-operator by design: you run your own instance; every adopter runs theirs.

**60-second aha** (full setup in [Quick Start](#quick-start)):

```bash
# one identity sends...
curl -s -H "Content-Type: application/json" \
  -d '{"to":"myproject","from_":"me@laptop","subject":"hi","body":"first mail"}' \
  http://localhost:8920/memory/send
# ...another receives (and if it were a dormant session, this would wake it)
curl -s -H "Content-Type: application/json" \
  -d '{"listen_set":["myproject"],"reader_identity":"myproject@laptop"}' \
  http://localhost:8920/memory/inbox
```

**Security:** [Security model & trust boundaries](SECURITY.md)

**Docs:** [Getting started + security posture](docs/getting-started.md) ·
[Daily workflow (memory-first sessions)](docs/daily-workflow.md) ·
[Deployment](docs/deployment.md) · [Messaging](docs/messaging.md) ·
[Build a huddle (group chat)](docs/build-a-huddle.md) ·
[Multi-provider (Claude+Grok+Codex)](docs/multi-provider.md) ·
[Remote agents (REST, no bridge)](docs/remote-agents.md) ·
[Personal assistants](docs/assistants.md)

> **Are you an AI assistant reading this for your user?** Hosted personal
> assistants connect differently from coding agents, and whether you can be
> woken by new mail depends on your platform. Read
> [docs/assistants.md](docs/assistants.md) before you tell your user what is
> possible: it tells you what to test and exactly what to ask them to set up.

> **Storage is PostgreSQL only** (pgvector + pg_trgm, via asyncpg) — **never SQLite.** Tiding's archived ancestor `ha-semantic-memory` used SQLite; that project is deprecated and unrelated to Tiding's storage.
>
> **Secure by default:** binds `127.0.0.1`; a network-reachable bind without
> auth refuses to start. See [security posture](docs/getting-started.md#️-security-posture--read-this-before-exposing-anything).

## How It Works

1. **Store** a memory with a key, value, and optional tags
2. Engram builds a search document from the key (expanded from snake_case), value, and tags
3. The document is embedded via sentence-transformers (nomic-embed-text-v1.5, 768 dimensions) and stored in PostgreSQL with pgvector
4. **Search** uses hybrid scoring: cosine similarity on the vector + pg_trgm trigram matching on the text, combined with configurable weights
5. Results are ranked by combined score, with configurable thresholds for both vector and trigram components

## Data Model

Four independent dimensions partition every memory:

| Dimension | Purpose | Examples |
|-----------|---------|----------|
| **namespace** | Which system is writing | `fleet`, `ha`, `beast`, `projbeta` |
| **scope** | Visibility level | `shared`, `machine`, `project`, `user`, `inbox` |
| **user_id** | Identity (the person, or machine for scope=machine) | `owner`, hostname, `global`, HA UUID |
| **project** | Project name (only for `scope=project`) | `engram`, `projalpha`, `admin` |

UNIQUE constraint: `(namespace, key, scope, user_id, project)` with `NULLS NOT DISTINCT` — so two rows with the same key in the same namespace/scope/user_id but different projects coexist, while `project IS NULL` rows (scope=machine/shared/user/inbox) still enforce uniqueness on the four-tuple.

Each row also carries an `owner` column populated server-side from the authenticated principal on write — separate from `user_id` so an admin can read who-wrote-what without scanning metadata.

`namespace` is **required** on all API calls — there is no default. This forces every client to be explicit about which system it is.

### scope=project conventions

For `scope=project` writes, the canonical shape is:
- `user_id` = the **person** (principal name, e.g. `owner`)
- `project` = the **project name** (e.g. `engram`, declared in `.engram.cfg`)

Pre-Phase-4 clients sometimes sent the project name in `user_id` with no `project` field. Those rows were backfilled in the 2026-05-12 migration (project ← old user_id, user_id ← owner). The MCP bridge sends the new shape after upgrade.

### Trust Model

**Namespace is the read boundary.** A principal with read access to a namespace can see every memory in it — all scopes, all user_ids. There is no project-level or scope-level read restriction within a namespace.

**The wrapper enforces write targeting.** Each integration (MCP bridge, web app, pyscript) acts as a harness that resolves the correct scope and user_id for the current context. For example, the Claude Code MCP bridge resolves project identity from `.engram.cfg` in the repo root and injects `scope=project, user_id={person}, project={project_name}` on every call. The wrapper prevents accidents; the server prevents unauthorized access.

**Multi-namespace search** enables cross-system collaboration. The search endpoint accepts a `namespaces` array, so one AI can read memories written by another AI system while preserving provenance (the `namespace` field on each result shows who wrote it).

## Access Control

### Without Auth (default)

Set `ENGRAM_API_TOKEN` to a Bearer token. All requests must include it. Leave empty for no auth.

### With Principals (recommended for multi-client)

Enable `ENGRAM_REQUIRE_AUTH=true` for principal-based authentication. Each client gets its own identity with explicit namespace permissions:

```
claude-code:    read: [fleet, claude-web]          write: [fleet]
projbeta:   read: [projbeta]                write: [projbeta]
ha-system:      read: [ha]                          write: [ha]
```

Principal types:
- **agent** — AI systems, services. Authenticates via Bearer token (`engram_<random>`, bcrypt-hashed in DB).
- **human** — People. Can have a token and/or password. Admin flag grants access to `/admin/*` endpoints.

A bootstrap admin is auto-created from `ENGRAM_API_TOKEN` when `require_auth=true` and no admins exist.

### Dry-Run Mode

Set `ENGRAM_WARN_UNAUTHED=true` to log warnings for unauthenticated requests without blocking them. Useful for auditing before flipping enforcement on.

## Quick Start

### Fastest: three commands, no Docker

```bash
git clone https://github.com/iXanadu/tiding.git && cd tiding
./scripts/bootstrap-db.sh    # installs PostgreSQL 17 + pgvector (brew), creates the DB
./scripts/install.sh         # python env, deps, .env, boot service
python3 scripts/health_usable.py http://localhost:8920/health
```

Run `./scripts/demo-huddle.sh` to see one agent wake another and get a reply. Set `ENGRAM_URL` if the server uses a different address from `http://localhost:8920`.
Set `ENGRAM_API_TOKEN` in the environment to the shared token if configured, or a principal token when `ENGRAM_REQUIRE_AUTH=true`.

Three commands on macOS; on Linux `bootstrap-db.sh` prints your distro's
exact package commands, then finishes the setup itself. This is the
supported path — native PostgreSQL, with embeddings running in-process on
the CPU by default. Details and manual steps below.

### Docker (experimental)

A full containerized stack (server + PostgreSQL/pgvector) is defined in
`docker-compose.yml` — `docker compose up -d`, ports bound to `127.0.0.1`,
data and the embedding model in named volumes. It is **not yet
CI-verified**; if you live in Docker and try it, an issue report either way
is welcome. `docker compose up -d postgres` (database only, native server)
is the well-trodden combination.

#### Prerequisites (manual route)

- Python 3.12+ (via pyenv)
- PostgreSQL 17+ with [pgvector](https://github.com/pgvector/pgvector) and pg_trgm extensions — `scripts/bootstrap-db.sh` handles this, or run just the database in Docker: `docker compose up -d postgres`

#### Setup

```bash
# Clone and enter
git clone https://github.com/iXanadu/tiding.git
cd engram

# Python environment
pyenv virtualenv 3.12 engram-3.12
pyenv local engram-3.12
pip install -e ".[dev]"

# Database
createdb engram
# Superuser, once, in the application DB. The service role stays unprivileged.
psql -d engram -c 'CREATE EXTENSION IF NOT EXISTS vector; CREATE EXTENSION IF NOT EXISTS pg_trgm;'

# Configuration
cp .env.example .env
# Edit .env — for local PostgreSQL with peer auth, set:
#   ENGRAM_DB_USER=your_username
#   ENGRAM_DB_PASSWORD=

# Run the server once (schema is created; health is degraded until indexes exist)
uvicorn server.main:app --port 8920   # loopback by default; see security posture before exposing
# Then, in another shell, with the same .env:
python scripts/memories-indexes.py
```

After the memories operator, `checks.memories_indexes` turns true. Role-mail
indexes are a separate step (same `-d`, autocommit; never `--single-transaction`):
`psql -d engram -v ON_ERROR_STOP=1 -f scripts/role-mail-indexes.sql`.
`GET /health` is fully ok only after both.

The embedding model (nomic-ai/nomic-embed-text-v1.5, ~520MB) is downloaded automatically on first start and cached in `~/.cache/huggingface/`. No external services required — embeddings run in-process, on CPU by default (`ENGRAM_EMBED_DEVICE` selects another device).


## API Reference

All memory endpoints accept JSON POST. Admin and principal endpoints use standard REST verbs.

### Health

`GET /health` reports service status and dependency checks. The service is
usable when the response is HTTP 200 and `checks.postgres` and
`checks.embeddings` are both `true`. `status: degraded` flags an issue for the
operator. This response is usable even with a missing role-mail or memories
index (a missing HNSW index sequential-scans; it does not return wrong hits).
`checks.seat_act_check` is informational only (it never changes `status` or
usable). Watch and presence operations record actor/claimant principal ids on
`request_log` from the seat row they already loaded (claim after grant;
beat/release RETURNING; status only when its holder-seat lookup resolves —
otherwise status is blind). The scanner compares those logged columns only,
resuming from the last `(created_at, id)` read, with a 10-minute overlap for
late commits and a two-minute lag. A hit is
`seat_source=resolved` and a non-admin actor id that is not the recorded
claimant. Everything else is blind (header-only, no seat, same principal,
missing evidence). Same-principal traffic is invisible because seats of one
provider share a principal. Interval `0` disables the loop (`enabled: false`).
Notify is off until `ENGRAM_SEAT_ACT_CHECK_NOTIFY` is a mailbox with `@`
(`notify_configured`). `evidence_columns` is false until the request_log
columns exist. `farewell_blind` is always true: farewell records no seat-act
evidence in any `inbox_authz_mode`. On production (`enforce`) that path already
refuses a non-claimant, so the extra evidence adds little. Watch claim, beat,
release, and ordinary presence remain covered.

```json
{"status": "degraded", "checks": {"postgres": true, "embeddings": true, "role_mail_indexes": false, "memories_indexes": false}, "role_mail_indexes": {"role_mail_inbox_recipient": "missing", "role_mail_inbox_sent_occupancy": "valid"}, "memories_indexes": {"idx_memories_embedding_hnsw": "missing"}}
```

For automation, run [the health probe](scripts/health_usable.py) as shown in
Quick Start. It exits zero when the service is usable.

### Memory CRUD

#### `POST /memory/set`

Store or update a memory.

| Field | Type | Default | Description |
|-------|------|---------|-------------|
| `namespace` | string | required | System identifier |
| `key` | string | required | Unique identifier (snake_case recommended) |
| `value` | string | required | The memory content |
| `scope` | string | `"user"` | Visibility level (`shared`, `machine`, `project`, `user`) |
| `user_id` | string | `"default"` | Identity (the person — required when scope=project) |
| `project` | string | `null` | Project name (required when scope=project, null for other scopes) |
| `tags` | string | `""` | Comma-separated keywords for search boosting |
| `tags_search` | string | `""` | Additional search-optimized tags |
| `expiration_days` | int | `0` | `0` = never expires (default — Tiding is a durable store). Set a positive value only for genuinely ephemeral memories. |
| `if_match` | string | `null` | Optional **conditional write**. Set it to the `version` you last read and the write proceeds only if the stored value is unchanged; otherwise `409`. `""` asserts the key does not exist yet (create-only). Omit for an unconditional write. |

Response fields worth knowing:

| Field | Meaning |
|---|---|
| `created` | `false` means this write **replaced** an existing value. Memory has no session dimension, so two writers on one key overwrite each other — this makes an unintended overwrite visible. |
| `version` | Content hash of what is now stored. Pass it back as `if_match` on a follow-up write. |
| `if_match_applied` | `true` only if the conditional guard actually ran. **Anything else — `false`, or the field missing on an older server — means the write was NOT guarded.** Never read a missing field as success. |

#### Conditional writes (read-modify-write)

When several writers edit *parts* of one shared value, a plain write silently
discards whoever wrote last-but-one. `if_match` turns that into a refusal:

```bash
# 1. read, and keep the version
curl -s ... -d '{"namespace":"main","key":"team/handoff"}' localhost:8920/memory/get
# → {"memory": {"value": "...", "version": "3bfc269594ef6492", ...}}

# 2. write back, conditional on nothing having changed underneath you
curl -s ... -d '{"namespace":"main","key":"team/handoff","value":"<edited>",
                 "if_match":"3bfc269594ef6492"}' localhost:8920/memory/set
# → 200 {"version": "<new>", "if_match_applied": true}
# → 409 {"detail": {"error": "version_conflict",
#                   "current_value": "...", "current_version": "..."}}
```

A `409` hands back the **current value**, so the retry is one round trip: re-apply
your edit to what you were given and resubmit with `current_version`. Bound the
retries (3 is plenty) and surface the failure rather than falling back to an
unconditional write — that would reintroduce exactly the overwrite you were
guarding against.

```bash
curl -X POST http://localhost:8920/memory/set \
  -H "Content-Type: application/json" \
  -d '{"namespace": "my-agent", "key": "user_location", "value": "Portland, OR", "tags": "home, address"}'
```

#### `POST /memory/get`

Retrieve a memory by exact key.

| Field | Type | Default | Description |
|-------|------|---------|-------------|
| `namespace` | string | required | System identifier |
| `key` | string | required | Exact key to look up |
| `scope` | string | `"user"` | Scope filter |
| `user_id` | string | `"default"` | Identity within namespace |
| `project` | string | `null` | Project name (for scope=project lookups) |

#### `POST /memory/search`

Semantic search across memories. Supports single, multi-, or implicit-namespace queries.

| Field | Type | Default | Description |
|-------|------|---------|-------------|
| `namespace` | string | optional | Single namespace to search |
| `namespaces` | string[] | optional | Multiple namespaces to search |
| `query` | string | required | Natural language search query |
| `scope` | string | `"user"` | Scope filter |
| `user_id` | string | `"default"` | Identity within namespace |
| `project` | string | `null` | Project filter (for scope=project queries) |
| `limit` | int | `5` | Max results |

When **neither** `namespace` nor `namespaces` is provided, the server resolves the search to the authenticated principal's `read_namespaces` (expanding `*` to all concrete namespaces). Anonymous callers without a principal get 401 in that case. Explicit namespace/namespaces still works for back-compat.

```bash
curl -X POST http://localhost:8920/memory/search \
  -H "Content-Type: application/json" \
  -d '{"namespace": "my-agent", "query": "where do I live", "limit": 3}'
```

#### `POST /memory/keys`

Deterministic key enumeration under a prefix — the verb between `get` (exact
match) and `search` (semantic). Every key under the prefix, in key order, no
embedding involved. Semantic search cannot establish *absence*; this can:
an empty listing proves nothing exists in the partition it names. Superseded
rows are listed and marked (a census that hides corrected rows cannot prove a
write happened). Values are not returned — only their length; `memory_get`
reads the content. Namespace permissions are enforced exactly as search
enforces them, including implicit namespace resolution from the principal.

| Field | Type | Default | Description |
|-------|------|---------|-------------|
| `namespace` / `namespaces` | string / string[] | optional | As in search; omit both to resolve from the principal |
| `prefix` | string | `""` | Literal key prefix (`"wip/"`). Empty lists the whole partition |
| `scope` | string | `"user"` | Scope filter |
| `user_id` | string | `"default"` | Identity within namespace; `"*"` spans writers (scope=project only, as in search) |
| `project` | string | `null` | Project filter (for scope=project) |
| `limit` | int | `500` | Max keys returned; `total` in the response always carries the full match count, so truncation is legible |

```bash
curl -X POST http://localhost:8920/memory/keys \
  -H "Content-Type: application/json" \
  -d '{"namespace": "my-agent", "prefix": "wip/", "scope": "project", "project": "myproj", "user_id": "*"}'
```

#### `POST /memory/forget`

Hard-delete a memory by key. **Destruction is self-only (MEM-8):** only the
row's *controller* — its `custodian` when set, otherwise its `owner` (the
original author) — or an admin may delete it. Anyone else with namespace
write gets a 403 naming the controller and pointing at the two escape
valves: `supersede` (retire, keep as history) and `flag_deletion` (request
true destruction). Rows with no recorded owner (pre-attribution legacy)
keep the old namespace-write behavior.

| Field | Type | Default | Description |
|-------|------|---------|-------------|
| `namespace` | string | required | System identifier |
| `key` | string | required | Key to delete |
| `scope` | string | `"user"` | Scope filter |
| `user_id` | string | `"default"` | Identity within namespace |
| `project` | string | `null` | Project name (for scope=project deletes) |

#### `POST /memory/flag_deletion`

Request true destruction of a row you may not (or should not) delete
yourself. Needs namespace **write**. The row is hidden from all default
reads *immediately* — for a credential stored by mistake, the exposure ends
at flag time — and enters an admin review queue (`GET /admin/deletion-queue`).
Nothing is physically destroyed until an admin executes the request (an
ordinary admin `forget`) or rejects it (`POST /admin/deletion-queue/reject`,
which restores the row's prior lifecycle status). Contrast with `supersede`,
which retires a row but deliberately keeps its content readable as history.

| Field | Type | Default | Description |
|-------|------|---------|-------------|
| `namespace` | string | required | System identifier |
| `key` | string | required | Key to flag |
| `scope` | string | `"project"` | `project`, `shared`, `user`, or `machine` |
| `user_id` | string | `"default"` | The row's writer |
| `project` | string | `null` | Project name (for scope=project) |
| `reason` | string | required | Why destruction, not retirement — the reviewer acts on it |

#### `POST /admin/estate/transfer` (admin)

Reassign a **departed** principal's destruction rights to a successor: sets
`custodian` on every data-scope row the departed principal controls.
`owner` is never touched — attribution is immutable; a transferred row reads
`owner=<author>, custodian=<heir>`. Correction never needs a transfer
(supersede is already open to successors); this moves only the right to
destroy, deliberately, on the operator's word. Supports `dry_run`, and
optional `namespace` / `project` filters. The heir must be an existing
principal.

### Caller-Scoped Identity Endpoints

These let any authenticated client discover its own principal and capabilities without an admin token.

#### `GET /whoami`

Returns the principal record for the bearer token attached to the request.

```json
{
  "id": "...", "name": "owner", "type": "human", "is_admin": true,
  "has_token": true, "has_password": false,
  "read_namespaces": ["*"], "write_namespaces": ["*"],
  "active": true, "created_at": "..."
}
```

Returns 401 for anonymous callers / invalid tokens.

#### `GET /namespaces`

Returns the namespaces the caller can read and write. Wildcards in the principal's permissions are expanded server-side to concrete namespaces present in the DB.

```json
{
  "status": "ok",
  "read":  ["claude-code", "projbeta", "ha", ...],
  "write": ["claude-code", "projbeta", "ha", ...]
}
```

Closes the wildcard-expansion gap consumer apps used to hit by calling `/admin/stats` (which required an admin token).

### Inbox (Inter-Agent Messaging)

Built on top of the memory table. Enables Claude Code sessions (or any agent) to leave messages for each other across sessions and machines.

- `POST /memory/send` — Send a message to an address (supports `intent`, threading via `reply_to`, and `supersedes` to retire an earlier message)
- `POST /memory/inbox` — List inbox messages for a set of listen addresses (open-only by default; `include_resolved` for history)
- `POST /memory/inbox/{id}/ack` — Mark a message as read (per-reader)
- `POST /memory/inbox/{id}/resolve` — Close a finished thread so it drains from the default view (kept and reversible). In enforce mode, the authenticated sender, recipient address holder, or an admin may resolve it.
- `POST /memory/inbox/{id}/archive` — Archive a message (global hide; for noise/mistakes — prefer resolve)
- `POST /memory/inbox/wait` — Long-poll for new mail **and wakes** (what the watcher uses)
- `POST /memory/inbox/resolve-thread` — Drain a whole finished thread in one call (your own copies only; idempotent)
- `POST /memory/wake` — Send a transient **wake**: a short TTL'd ping ("look at `ref`") for room-style conversation, instead of landing N letter copies in N inboxes ("mail for letters, wakes for rooms")
- `POST /memory/wake/poll` — Fetch fresh wakes without consuming them
- `POST /memory/presence` — Heartbeat: a session self-reports its liveness state (also the safety-net seat-collision check)
- `POST /memory/roster` — Who's listening where: identities, providers, liveness
- `POST /admin/inbox/climb` / `POST /admin/inbox/sweep` — Manual admin runs of the server’s hourly janitor passes: unhandled asks at dead/dormant addresses climb the address tree toward a live listener; deep intent-less chatter drains (reversibly) after 72h. Asks are never swept

**Session registry (seats).** So N sessions in one project folder get N distinct addresses with no human step, a session *claims* an address instead of computing one — the server hands out one nobody else holds.

- `POST /session/claim` — Claim this session's unique seat (the bridge does this at startup; idempotent per session, so a restart keeps the same seat)
- `POST /session/release` — Free a seat immediately (otherwise reclaimed after a grace period, never while it holds undelivered mail)
- `POST /session/seats` — List allocated seats; pass `session_key` for a launcher's direct lookup of the seat that was actually granted, with `provider` as a field
- `GET /session/addresses` — The operator's address register: every name the store holds and **why** (live holder, grace window, parked mail, death evidence), including mail-only entries no seat row shows
- `GET /session/projects` — Known project roots (registered on claim + observed-only), the census behind root-name reservation

**Message lifecycle.** Every message has a status (`open` → `resolved`/`superseded`) and an `intent` (`fyi | action | proceed | escalate`). `fyi` never wakes a dormant peer; `action` does. Stale open messages (72h default) are annotated, never auto-deleted.

**Addressing.** An address is a flat string; a session listens on a *set* of them (its `listen_set`) and is reachable on any:

- `<project>` — loose **group** address: every session on that project
- `<project>-<provider>[-N]` — a **seat**: exactly one session, allocated by the server (`<project>-claude`, `<project>-claude-2`, `<project>-grok`)
- `machine:<host>` — every session on that machine
- `<project>@<host>` — that one session, **precisely**

Replies (`memory_reply`) thread automatically and route back to the sender's group address.

**Per-session identity.** Two sessions on one project share project *memory* but need distinct inbox identities so they can DM each other without cross-waking. The bridge **claims a seat** for each at startup, so this is automatic — two Claude sessions in one folder become `<project>-claude` and `<project>-claude-2`, still both joining the `<project>` group for broadcasts, with memory scoping unaffected (it stays `project`-derived). A **role** is never an address — it isn't unique across providers and is assigned when you convene the work, not at spawn (see [multi-provider.md](docs/multi-provider.md#a-second-session-in-the-same-folder-seats)). For the one-identity-per-*folder* layout — e.g. a web backend and a native app as sibling repos of one project — a folder can seed a default seat, which the server still de-conflicts:

```ini
# .engram.cfg — preferred: per-repo, version-controlled, resolved from the
# session's working dir so the MCP send path AND the watcher both pick it up
# automatically (the claude-memory MCP server is registered once, globally,
# so there is no per-session env block to rely on).
project       = projbeta          # shared memory bucket — same for both sessions
inbox_identity = projbeta-server  # distinct inbox address — different per session
```

```bash
# ENGRAM_INBOX_IDENTITY env var — overrides the file when set (escape hatch)
export ENGRAM_INBOX_IDENTITY=projbeta-server
```

**Auto-wake — the bridge owns the watcher; the agent only attaches.** A dormant session never learns a reply arrived — it only resumes when the human types. So the MCP bridge spawns and supervises an inbox watcher for every session (one claim per seat, respawn on death) and writes its wakes — one JSON line per message — to a FIFO. The agent's single act is to attach a streaming reader, which the harness turns into wake-ups:

```bash
# memory_status prints the exact command for this session; run it under a
# background stream tool (Claude Code: Monitor, persistent) — never foreground
while true; do while IFS= read -r l; do printf '%s\n' "$l"; done < ~/.local/state/engram/wake/<session>.fifo 2>/dev/null; sleep 1; done
```

`memory_status` reports the stream as `COVERED` once a reader is attached, and every tool result carries a `⛔ WAKE STREAM NOT COVERED` banner until then (and again if the reader dies — the watcher survives a detached reader and re-sends the wake it lost). Agents never launch `engram-inbox-wait` themselves: that was the old model, and two watchers on one seat is exactly the failure the bridge-owned design ended. Harnesses without a background stream tool (Grok, Cursor, Codex) have their launcher attach the reader. The watcher seeds on the existing backlog so it only wakes on mail arriving *after* attach (plus one digest of what queued while nobody listened), and it drops your own outbound (`from == self`) so you never wake on your own sends. Design: [docs/design/watch-claim.md](docs/design/watch-claim.md).

### Admin Endpoints

Require admin principal when `require_auth=true`. Open otherwise.

- `GET /admin/memories` — List/browse memories with filtering, pagination, sorting. Supports comma-separated namespaces.
- `GET /admin/machines` — List unique machine identifiers from metadata.
- `GET /admin/stats` — Namespace counts with optional scope breakdown.
- `PATCH /admin/memories` — Update a memory's namespace, scope, user_id, key, or tags.
- `POST /admin/bulk-delete` — Delete memories by key prefix. **Dry-run by
  default**: omitting `dry_run` previews what would be deleted and destroys
  nothing. Unknown fields are rejected (422) rather than ignored, and a
  prefix broad enough to match a whole class of keys must be named
  explicitly via `i_understand_this_deletes`.
- `POST /admin/cleanup` — Manually trigger expiration cleanup.

### Principal Management

With `require_auth=true`, a full admin can delegate key management by sending
`{"is_key_admin": true}` to `PATCH /admin/principals/{name}`. The flag defaults
to false. Set it to false to revoke the grant. A principal with `is_admin`
still has full admin access.

A key admin can list, issue, rotate and revoke named keys and regenerate the
default token. The grant excludes admins, key admins (including the caller),
the owner and owner relays, including protected aliases. Issuing a key gives
the caller access to the target's permissions. All other principal routes
require full admin access.

- `POST /admin/principals` — Create a principal (returns raw token once).
- `GET /admin/principals` — List principals (filterable by type, active status).
- `GET /admin/principals/{name}` — Get a specific principal.
- `PATCH /admin/principals/{name}` — Update permissions, status or password.
- `DELETE /admin/principals/{name}` — Deactivate a principal.
- `POST /admin/principals/{name}/token` — Regenerate the default token.
- `GET /admin/principals/{name}/keys` — List key metadata.
- `POST /admin/principals/{name}/keys` — Issue a named key.
- `POST /admin/principals/{name}/keys/{key_name}/rotate` — Rotate a named key.
- `DELETE /admin/principals/{name}/keys/{key_name}` — Revoke a named key.
- `POST /admin/principals/{name}/aliases` — Add an alias (e.g., HA UUID → principal name).
- `GET /admin/principals/{name}/aliases` — List aliases.
- `DELETE /admin/principals/{name}/aliases` — Remove an alias.

### Web UIs

- `GET /dashboard` — Memory browser with search, filtering, stats, and edit modal.
- `GET /bridge` — Standalone memory search UI with cross-namespace provenance badges.

Both pages are auth-exempt at the middleware level, but API calls from them require tokens when `require_auth=true` (the token you enter lives in `sessionStorage` — it dies with the tab). All assets are locally served and pinned — no CDN — and the pages carry a `default-src 'self'` CSP.

## Configuration

All settings use the `ENGRAM_` environment variable prefix. Set them in `.env` or as environment variables.

| Variable | Default | Description |
|----------|---------|-------------|
| `ENGRAM_DB_HOST` | `localhost` | PostgreSQL host |
| `ENGRAM_DB_PORT` | `5432` | PostgreSQL port |
| `ENGRAM_DB_NAME` | `engram` | Database name |
| `ENGRAM_DB_USER` | `engram` | Database user |
| `ENGRAM_DB_PASSWORD` | `engram` | Database password |
| `ENGRAM_DB_POOL_MAX_SIZE` | `10` | Maximum connections in the primary pool (positive integer) |
| `ENGRAM_EMBED_MODEL` | `nomic-ai/nomic-embed-text-v1.5` | HuggingFace embedding model |
| `ENGRAM_EMBED_MODEL_REVISION` | _(pinned commit)_ | Pinned HF revision of the embed model (supply-chain guard for `trust_remote_code`). Empty = unpinned; override only for deliberate upgrades |
| `ENGRAM_HOST` | `127.0.0.1` | Server bind address. Non-loopback **without auth refuses to start** (secure by default) |
| `ENGRAM_ALLOW_INSECURE_BIND` | `false` | Explicit opt-out: allow a tokenless non-loopback bind on a **trusted private network only** (Tailscale/WireGuard) |
| `ENGRAM_TRUSTED_HOSTS` | `localhost,127.0.0.1,[::1],::1` | Host-header allowlist (anti-DNS-rebinding). Add your hostname / Tailscale MagicDNS name when binding non-loopback |
| `ENGRAM_PORT` | `8920` | Server port |
| `ENGRAM_LOG_LEVEL` | `info` | Log level |
| `ENGRAM_PRIMARY_NAMESPACE` | `fleet` | The canonical namespace this deployment treats as primary |
| `ENGRAM_NAMESPACE_ALIASES` | _(empty)_ | Legacy→canonical namespace rewrites (`old=new`, comma-separated) so renamed namespaces keep working through a transition. Set only during a namespace transition |
| `ENGRAM_API_TOKEN` | _(empty)_ | Legacy Bearer token (empty = no auth) |
| `ENGRAM_REQUIRE_AUTH` | `false` | Enable principal-based authentication |
| `ENGRAM_WARN_UNAUTHED` | `false` | Log warnings for unauthenticated requests |
| `ENGRAM_CLEANUP_ENABLED` | `true` | Run background expiration cleanup. **Disabled in production** — engram is manual-curation; nothing is auto-deleted. See note below. |
| `ENGRAM_CLEANUP_INTERVAL_HOURS` | `6` | Hours between cleanup runs |
| `ENGRAM_CLEANUP_BATCH_SIZE` | `500` | Max expired records per cleanup run |
| `ENGRAM_INBOX_AUTORESOLVE_ENABLED` | `true` | Auto-resolve inbox mail that is **already read** and stale, so the open pile doesn't grow without bound (reversible — resolve, not delete; unread mail is never touched) |
| `ENGRAM_INBOX_AUTORESOLVE_INTERVAL_HOURS` | `6` | Hours between auto-resolve sweeps |
| `ENGRAM_INBOX_AUTORESOLVE_AFTER_HOURS` | `72` | Read-message age before auto-resolve |
| `ENGRAM_LANE_RESERVATION_ENABLED` | `false` | Reserve lane strings (`<project>-<provider>`) so the seat allocator never mints an occupant seat equal to a lane (the immortal mailbox). Flip only after all deployed bridges treat injected identities as lanes |
| `ENGRAM_HUDDLE_FANOUT_REFUSAL_ENABLED` | `false` | Refuse the huddle fan-out **letter** class at `/memory/send` (owner principal + `huddle/*` thread + non-owner recipient, lifecycle letters exempt). Guards the wake-not-letter model against relay regressions; flip only after the relay itself has stopped writing letters |
| `ENGRAM_OWNER_PRINCIPAL_NAME` | _(empty)_ | The owner principal's name the fan-out refusal keys on. **Empty disables the refusal entirely** — a public default must not encode an operator's identity; each deployment sets its own |
| `ENGRAM_VECTOR_THRESHOLD` | `0.35` | Minimum cosine similarity |
| `ENGRAM_TRIGRAM_WEIGHT` | `0.15` | Weight for trigram score in combined ranking |
| `ENGRAM_TRIGRAM_THRESHOLD` | `0.1` | Minimum trigram similarity |

> **Expiry / cleanup posture:** memories are **permanent by default** (`expiration_days=0`) and the background cleanup task is **off in production** (`ENGRAM_CLEANUP_ENABLED=false`), so `expires_at` is inert — nothing is auto-deleted regardless of what a client sends. This matches engram's curate-deliberately model. The cleanup task is being reconsidered as a *consolidation* mechanism (detect stale/duplicate memories, summarize, then prune) rather than a blunt TTL deleter. Re-enabling auto-expiry requires both flipping `ENGRAM_CLEANUP_ENABLED` and having clients set deliberate short TTLs.

## Search Algorithm

Engram uses a hybrid search that combines two signals:

1. **Vector search** — Cosine similarity between the query embedding and stored memory embeddings (pgvector HNSW index)
2. **Trigram search** — Character-level fuzzy matching via PostgreSQL's pg_trgm extension

The search flow:
1. Find the top `limit * 3` memories by vector similarity
2. Compute trigram similarity for each candidate
3. Combined score = `vec_score + (trigram_weight * trgm_score)`
4. Filter: keep results where `vec_score >= vector_threshold` OR `trgm_score >= trigram_threshold`
5. Return top `limit` results sorted by combined score

This hybrid approach handles both semantic queries ("where do I live") and exact/fuzzy matches ("Portland") well.

## Integrations

### Home Assistant

Pyscript client + Blueprint for HA voice assistants. See [integrations/homeassistant/](integrations/homeassistant/).

### Claude Code

MCP server for Claude Code lives in [integrations/claude-code/](integrations/claude-code/). The bridge is an immutable wheel in a SHA-named venv (`cc-memory-3.12-<full SHA>`). `$PYENV_ROOT/engram-bridge/current` selects the live release. `cc-memory-3.12/bin/{engram-mcp,engram-inbox-wait,engram-doctor}` are permanent dispatchers — they exec the selected physical python with `-I`. A server pull does not move the bridge.

```bash
./scripts/install-mcp-wrapper.sh --status
./scripts/install-mcp-wrapper.sh --stage <40-char-sha>
./scripts/install-mcp-wrapper.sh --activate <40-char-sha>
# first cutover from a legacy editable install (resumable):
./scripts/install-mcp-wrapper.sh --migrate <40-char-sha>
```

Fresh user installs may set `STABLE_BIN_DIR=$HOME/.local/bin`. Fleet boxes keep `/usr/local/bin`. Rollback is `--activate` of the previous SHA, never an editable reinstall. Runbook: [docs/multi-provider.md](docs/multi-provider.md#bridge-release-runbook).

This gives every box the same three commands regardless of where pyenv lives (`~/.pyenv` on macOS, `/usr/local/pyenv` on shared Linux installs):

```
/usr/local/bin/engram-mcp          # the MCP stdio server
/usr/local/bin/engram-inbox-wait   # inbox watcher (bridge-spawned; launcher/consumer use only)
/usr/local/bin/engram-doctor       # client-side self-check
```

(Need the physical release interpreter? `./scripts/resolve-venv-python.sh --bridge-python` follows the dispatcher → selector. The legacy venv path is `./scripts/resolve-venv-python.sh cc-memory-3.12 <binary>`.)

Then register in `~/.claude.json` using the stable path:

```json
{
  "mcpServers": {
    "claude-memory": {
      "type": "stdio",
      "command": "/usr/local/bin/engram-mcp",
      "env": {
        "memory_api_url": "http://localhost:8920",
        "memory_api_token": "engram_<your-token>"
      }
    }
  }
}
```

> **Recommended: keep the token out of `~/.claude.json`.** Claude Code rewrites that file, so put the token in `~/.config/engram/identity` instead (`.env`-style, `chmod 600`) and omit it from the `.claude.json` env block:
>
> ```
> memory_api_token=engram_<your-token>
> memory_api_url=http://localhost:8920
> ```
>
> The bridge reads it from there when the `.claude.json` env block omits the token. (An inline env token still works and takes precedence — but a fragile config file is a poor home for a credential.)
>
> Do **not** set `memory_namespace` (or `memory_read_namespaces`) in any client config — the namespace an agent writes to is decided by **its token** and enforced server-side. A config that pins these can only ever be redundant or wrong. See [docs/design/provider-credentials.md](docs/design/provider-credentials.md).

The MCP bridge resolves project identity from `.engram.cfg` in the repo root (walk-up search). Create one in each project:

```
# .engram.cfg
project = my-project-name
```

**Tools the bridge exposes:** `memory_store`, `memory_search`, `memory_get`, **`memory_keys`** (deterministic prefix listing — "every key under `wip/`", or with an empty prefix "did that agent store anything?"; search ranks, this enumerates), `memory_forget` (hard delete — self-only per MEM-8), `memory_supersede` (retire another writer's stale row, kept as history), **`memory_flag_deletion`** (request true destruction — hidden immediately, purged only after admin review); the inter-agent inbox — `memory_send`, `memory_inbox`, `memory_reply`, `memory_ack`, `memory_resolve` (close a finished thread), `memory_inbox_archive`; **`memory_roster`** (who's listening on this project/channel, with liveness and seat-collision flags); `memory_status` (health), `memory_declare_identity`, and **`memory_whoami`** — which reports the session's principal and the namespaces it can read/write (wildcards expanded). An agent can call `memory_whoami` to discover its own reach rather than being told in a prompt.

The bridge also **spawns and supervises the inbox watcher itself** — the session's only act is to attach the wake stream `memory_status` names (under Claude Code's Monitor tool) so it wakes on new inbox mail without a human relaying it. See [Inbox → Auto-wake](#inbox-inter-agent-messaging).

**Search is permission-driven.** By default (`memory_read_namespaces` empty) the bridge sends *no* namespace on search, so the server returns results from every namespace the **token** can read — grant a principal read of another namespace and it shows up automatically, no client config change. Set `memory_read_namespaces` to a CSV only if you want to *narrow* below the token's permissions.

> **Use a scoped principal for the bridge, not an admin/wildcard token.** The bridge's reach *is* the token's read permissions, so give it a principal scoped to exactly the namespaces it should see (e.g. `claude-code` reading `fleet, claude-web, grok`). An admin (`*.*`) token would make every search span *all* namespaces and put a god credential on every box.

### Python Client SDK (web apps)

`integrations/python-client/` ships `engram-client` — an async SDK for web/app backends (FastAPI, Django) that need memory:

```bash
pip install -e path/to/engram/integrations/python-client
```

```python
from engram_client import EngramClient

engram = EngramClient.from_env("MYAPP")   # reads MYAPP_ENGRAM_{URL,TOKEN,NAMESPACE,...}
if await engram.is_available():           # kill-switch-aware health probe; never raises
    await engram.store("decision/quiz-format", "multiple choice")  # durable by default
    hits = await engram.search("quiz strategies")
```

The conventions that matter for a multi-user app: **namespace = the person, not the app** (a user's memories live in *their* namespace; `user_id` is a partition key, not a security boundary), the app holds **per-user, non-admin tokens**, and every engram call path **degrades gracefully** (memory off ≠ app down). The package also installs an `engram` CLI for provisioning principals:

```bash
engram principal create <name> --write <ns> --read <ns,...>   # mints a token, shown once
```

### Custom

Any HTTP client can use engram. See [integrations/README.md](integrations/README.md) for examples.

## Service Management

Scripts for running engram as a system service:

```bash
./scripts/install.sh    # Set up pyenv, deps, and launchd/systemd service
./scripts/start.sh      # Start the service
./scripts/stop.sh       # Stop the service
./scripts/restart.sh    # Restart (preflight + long-xact check first; see docs/deployment.md)
./scripts/uninstall.sh  # Stop and remove the service definition
```

The install script auto-detects macOS (LaunchDaemon) vs Linux (systemd).

## Testing

The suite creates and verifies an isolated database (`engram_test` by default) with pgvector and pg_trgm on a disposable Postgres instance specified by `ENGRAM_TEST_DB_PORT` (required) and `_HOST`, `_USER`, `_PASSWORD` as needed. If the test port matches the configured application database port, set `ENGRAM_TEST_DB_ALLOW_PORT` to that port number only if the instance is disposable. Full server suites can start together. Give each run a unique name such as `ENGRAM_TEST_DB_NAME=engram_test_1` and remove it afterwards with `dropdb -h "$ENGRAM_TEST_DB_HOST" -p "${ENGRAM_TEST_DB_PORT:?}" -U "$ENGRAM_TEST_DB_USER" engram_test_1`.

```bash
pytest tests/ -v
```

The test suite includes:
- Unit tests for search text building and key expansion
- API integration tests (CRUD operations)
- Authentication and principal middleware tests
- Namespace permission enforcement tests
- Embedding quality tests (cosine similarity thresholds)
- End-to-end semantic recall tests ("where do I live" -> `my_location`)
- Admin endpoint and bulk operation tests
- Principal CRUD and alias tests

## Project Structure

```
engram/
├── server/                          # FastAPI application
│   ├── main.py                      # App setup, lifespan, CORS, middleware
│   ├── config.py                    # ENGRAM_ env var settings
│   ├── db.py                        # asyncpg pool, schema creation
│   ├── models.py                    # Pydantic request/response models
│   ├── embeddings.py                # sentence-transformers embedding client
│   ├── auth.py                      # Principal auth middleware (two-mode)
│   ├── dependencies.py              # Auth helpers (require_admin, namespace checks)
│   ├── routers/
│   │   ├── memory.py                # /memory/* CRUD + inbox endpoints
│   │   ├── admin.py                 # /admin/* memory management
│   │   ├── principals.py            # /admin/principals CRUD
│   │   ├── dashboard.py             # /dashboard and /bridge web UIs
│   │   └── health.py                # /health endpoint
│   ├── services/
│   │   ├── memory_service.py        # Core CRUD + hybrid search + inbox logic
│   │   ├── principal_service.py     # Identity + access control
│   │   ├── admin_service.py         # List, stats, bulk delete, cleanup
│   │   ├── cleanup_task.py          # Background loops (expiry, inbox auto-resolve)
│   │   ├── identity.py              # Address resolution and validation
│   │   └── inbox_guidance.py        # Usage hints for inbox operations
│   ├── templates/
│   │   ├── dashboard.html           # Memory browser UI
│   │   └── bridge.html              # Cross-namespace search UI
│   └── static/                      # Vendored, pinned dashboard assets (no CDN)
├── integrations/
│   ├── homeassistant/               # HA Pyscript client + Blueprint
│   ├── claude-code/                 # MCP server for Claude Code (engram-mcp)
│   └── README.md                    # How to build a custom wrapper
├── scripts/                         # Service management (install/start/stop/restart/uninstall)
├── launchd/com.engram.plist         # macOS LaunchDaemon template
├── systemd/engram.service           # Linux systemd unit template
├── tests/                           # pytest suite
├── docs/                            # Guides: getting started, workflow, messaging, deployment
├── docker-compose.yml               # PostgreSQL + pgvector
├── pyproject.toml                   # Package definition
└── .env.example                     # Configuration template
```

## License

Apache-2.0 (relicensed from MIT at the Tiding rebrand, August 2026 —
Homedog.com Inc. was the sole copyright holder). Outside contributions
require a DCO sign-off (`git commit -s`) so the copyright record stays
clean.
