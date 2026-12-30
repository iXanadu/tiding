# Multi-provider: Claude + Grok + Codex on one engram

Engram is provider-neutral by construction: it speaks plain HTTP with Bearer
tokens, so **any** agent — Claude Code via the bundled MCP bridge, Grok or
Codex via the same bridge or a raw HTTP client, your own harness — can share
one memory and one message bus. Two agents from different vendors read and
write the **same durable project memory** — each sees what the other decided
and picks up where the other left off — and message each other on top of it.
That shared memory, plus messaging, is what lets a Claude session and a Grok
session **work the same project as one team**.

The rules that make it safe come down to one sentence:

> **Share the bucket, never the identity.**

## The three things every provider agent gets

1. **Its own principal + token.** Mint one per provider
   (`grok`, `codex`, …) with the same namespace grants as your existing
   agent principal. Never let a second provider borrow the first one's
   token — every write and message is attributed to the authenticated
   principal (`from_principal`, audit log), and shared tokens destroy that
   provenance permanently.

2. **The same memory bucket.** Point the new agent at the *same* namespace
   and project scoping your existing agents use. Two providers co-developing
   in one project must read and write **one** project memory — never give a
   provider "its own namespace" for shared project work, or you split the
   project's brain in half. Provider identity is *provenance metadata*, not
   a partition axis.

3. **Its own inbox identity — allocated for you.** Two agents in one project
   folder need distinct addresses to DM each other and to keep read-receipts
   from colliding. The bridge **claims** one from the server at startup, so
   this is automatic: `foo` (Claude) and `foo-grok`, or `foo-claude` and
   `foo-claude-2` for two of the same provider. The project's `.engram.cfg`
   stays identity-free (`project = <name>` only). Every seat keeps the shared
   `foo` group address in its listen_set, so broadcasts still reach both
   agents. A launcher may *prefer* a seat (`ENGRAM_INBOX_IDENTITY=foo-audit`,
   granted when free); a raw-HTTP client passes `reader_identity=` / `from_=`
   per call. Full mechanics in [the seats section below](#a-second-session-in-the-same-folder-seats).

## The wiring playbook (per box, per provider)

One command does the exacting parts — principal, identity file, verification —
and prints the exact registration snippet for your provider's config:

```bash
# new provider, mint a principal (admin token from your secret store):
scripts/wire-provider.sh gpt --kind http --admin-token "$ADMIN_TOKEN"
# existing token:
scripts/wire-provider.sh grok --kind grok --token engram_xxx
```

The shared plumbing (the bridge package in its selected release venv) is
installed by `scripts/install-mcp-wrapper.sh`, never by `scripts/install.sh`
or `scripts/restart.sh`. Every provider on the box reuses the dispatcher at
`cc-memory-3.12/bin/engram-mcp`. Per provider, the
bridge needs an identity file and an environment block with the selector
and provider name. For details,
see [design/provider-credentials.md](design/provider-credentials.md) for the
resolution rules. A box's MCP bridge moves only when the bridge sweep
moves `$PYENV_ROOT/engram-bridge/current`.

**Project-side, the reference layout is provider-neutral** (a live example
pattern):

```
myproject/
  .engram.cfg                  # project = myproject  ← the ONLY engram line a repo carries
  AGENTS.md                    # provider-neutral project instructions (canonical)
  CLAUDE.md -> AGENTS.md       # symlink: Claude Code reads the same file
  skills/                      # provider-neutral startup/wrapup/init workflows (canonical)
  .claude/skills -> ../skills  # symlink: Claude's skill path resolves into it
  BACKLOG.md                   # lean open-items ledger (see backlog-standard.md)
```

One canonical artifact per concern; every provider-specific path is a symlink
into it. Nothing is duplicated, so nothing can drift.

Globally the same trick applies: keep one canonical agent-rules file (e.g.
`~/.agents/AGENTS.md`) and symlink/import it from each provider's global
config — provider files carry only provider-specific mechanics.

## Wiring a Grok / Codex agent (manual checklist)

```bash
# 1. Mint the principal (as an admin) — mirror your main agent's grants
curl -s -H "Authorization: Bearer $ADMIN_TOKEN" -H "Content-Type: application/json" \
  -d '{"name":"grok","type":"agent","read_namespaces":["fleet","grok"],"write_namespaces":["fleet"]}' \
  http://localhost:8920/admin/principals
# → raw token shown ONCE; store it in the provider's config (never the repo)

# 2. Point the agent at the same server (MCP bridge env block, or your
#    client's settings). The bridge uses memory_namespace from the environment
#    or identity file when set. Otherwise it keeps fleet if the token can
#    write there (including via *). If it can't, the bridge ignores shared
#    and selects the sole remaining writable namespace, falling back to fleet
#    when none or several remain.
#      memory_api_url   = http://localhost:8920
#      memory_api_token = <grok's token>
#      ENGRAM_PROVIDER = grok
#      ENGRAM_INBOX_IDENTITY = <project>-grok        # if sharing a folder

# 3. Verify identity end-to-end
curl -s -H "Authorization: Bearer $GROK_TOKEN" http://localhost:8920/whoami
```

First-run smoke test: have the new agent `memory_store` a note, `memory_search`
it back, send one message to a peer, and call `memory_roster` to see itself
listed. All four worked on the first live Grok onboarding — the only stumble
was addressing (it guessed an address instead of asking the roster; the
roster exists precisely so no agent has to guess).

## Service senders

Create a dedicated non-admin agent principal through `POST /admin/principals`.
Grant it write access only to the namespace it sends to. Grant read access
to the inbox namespace for send and wake, and to the seat namespace if the
service lists seats. With the default configuration, these are both `fleet`.

List the principal in the server's `ENGRAM_SERVICE_SENDER_PRINCIPALS` setting,
for example `ENGRAM_SERVICE_SENDER_PRINCIPALS=launcher-notices`. The setting
takes comma-separated principal names and ignores case and surrounding
whitespace. The token can use only `POST /memory/send`, `POST /memory/wake`,
`POST /session/seats`, `GET /whoami`, and `GET /health`. Existing namespace
and inbox authorization checks still apply.

## Give a machine its own key

Set `ENGRAM_PRINCIPAL` to the existing principal, `ENGRAM_KEY_NAME` to the
machine's key name, and `ENGRAM_IDENTITY` to a new local identity filename.
Both names use lowercase ASCII letters, digits, `.`, `_` or `-`, start with
a letter or digit, and have at most 63 characters. `default` is reserved for
the principal's legacy key. Set `ENGRAM_API_URL` to the primary's HTTPS URL
or local HTTP URL. Provide the admin credential through `ENGRAM_ADMIN_TOKEN`
or `ENGRAM_ADMIN_TOKEN_FILE` (a file containing the bare token), then run
`scripts/issue-principal-key.py`. It creates a `0600` file in
`~/.config/engram/identities/` and refuses to overwrite an existing file.
Use the same `ENGRAM_IDENTITY` in the machine's bridge configuration.
Use `ENGRAM_ADMIN_TOKEN_FILE` in a script that runs with shell tracing (`set -x`).
On a fresh install, create the owner principal before setting `ENGRAM_OWNER_PRINCIPAL_NAME`.

Plan a full primary restart for the named-key migration. Stop all old
primary workers before starting the new release so every worker uses the
same credential store. Restore a post-migration snapshot for the standby.

The admin principal API lists, rotates, and revokes keys by name. Rotation
or revocation takes effect at the next principal authentication on the
primary and after the next successful restore on the standby, where the
hard snapshot age limit also applies. If you revoke the reserved `default`
key, issue a replacement under a new name. The shared `ENGRAM_API_TOKEN` in
enrichment mode is a separate credential rotated through the environment.

## Add another name for a principal

Principal rename is unavailable until the guarded rename path lands.
`POST /admin/principals/{name}/rename` returns HTTP 409 with
`detail.code` set to `rename_unavailable`, including for dry runs.

To add another spelling, use an admin principal on the primary and post
`{"alias":"new-name","source":"operator"}` to
`/admin/principals/existing-name/aliases`. Use an available spelling.
Only the configured owner may change aliases for protected principals or
use a protected spelling.

Verify the alias with `GET /admin/principals/existing-name/aliases`.
Continue using the existing canonical name for credentials, namespace
grants, and principal settings. To retire the alias, send the same body
to `DELETE /admin/principals/existing-name/aliases`.

## Server-issued session credentials

Session credentials are opt-in. With `ENGRAM_SESSION_KEYS=off` (the default),
a machine key can claim a seat as usual and `POST /session/credentials`
returns `session_keys_disabled`.

With `ENGRAM_SESSION_KEYS=on`, a non-admin, non-relay machine key with
write access to the seat namespace can post `{session_key, project}` to
`/session/credentials`. The response includes a pending child
`raw_token` once. The caller claims with that bearer and the same project
and session key, supplying a nonempty `session_nonce` for that process.
A machine key can also call `/session/claim` directly to mint and bind the
child in one operation. The session uses the returned bearer to refresh its
claim with the same nonce. A refresh keeps the granted seat.

On a hand-started bridge, a claim that returns a child bearer switches the
bridge to that bearer for the rest of the session. The watcher reads it
from a private per-session sidecar under `~/.local/state/engram/seats/`.
If that file is missing or invalid for a bound watcher, the watcher
fails authentication. Launchers can supply the child bearer directly.
The identity file still holds the machine credential.

Mail and wakes from a claimed child carry the server-stamped principal,
parent and child key IDs, seat, occupancy nonce, and project. An open
wait checks the caller's credential again before delivering data. For
watchers that opted into early renewal headers, a late denial uses the
existing in-band `status_code: 401` response. With inbox authorization
reporting enabled, `GET /admin/inbox-authz/report` shows would-refuse
session decisions by principal and endpoint.

Both issuance paths can replace a pending child if the original response
was lost. A bound child holds its occupancy until release, recognized
death, or registry reclamation. A launcher using the exact parent key
can close that occupancy with its granted seat and original nonce.
Parent rotation or revocation also deactivates its children. `GET /whoami`
reports whether the key is a machine key, a pending session key, or a
session key bound to a seat.

Defaults are 30 successful mints per rolling minute per parent, 100
usable children per parent, and 500 per principal. The corresponding
settings are `ENGRAM_SESSION_KEY_MINTS_PER_MINUTE`,
`ENGRAM_SESSION_KEYS_PER_PARENT`, and `ENGRAM_SESSION_KEYS_PER_PRINCIPAL`.
Pending keys expire after `ENGRAM_SESSION_KEY_PENDING_SECONDS` (600).
Inactive child rows are pruned after `ENGRAM_SESSION_KEY_RETENTION_DAYS`
(7). Audit events survive pruning.

Upgrade the primary with session keys off. Restore a snapshot with the
migrated schema to the upgraded standby. Turn session keys on only after
the standby runs this build and serves machine credentials. Standby
requests with a session credential return HTTP 401. Before downgrading a
standby, turn the setting off, deactivate every child on the primary, and
restore a snapshot reflecting the deactivations.

### Start with one test seat

1. Update the bridges and launchers on the first box to support session keys.
2. Turn on `ENGRAM_SESSION_KEYS` with a disposable seat's
   `principal/keyname#session_key` in `ENGRAM_SESSION_KEYS_SCOPE`, for example
   `codex/test-box#codex-check-1`. The session suffix must match the stored
   session key exactly. Use `principal#session_key` to match that session
   across the principal's machine keys.
3. Check the configured scope and watch the session counters in
   `GET /admin/inbox-authz/report` with inbox authorization reporting enabled.
4. Expand one box at a time with `principal/keyname` entries for the verified
   machine keys. Separate entries with commas. A bare `principal` includes all
   its keys. An empty list includes every principal while session keys are on.

Children whose parent and session no longer match any scope entry receive
HTTP 401 on their next request.
To roll back the last entry, turn session keys off so the empty list does
not enable every principal.

## A second session in the same folder (seats)

**If you run one agent per folder, nothing here changes and nothing is
required of you.** Your session's address stays the plain project name
(`myproject`), exactly as before. Read on only when a second agent joins.

Put two agent sessions in one project folder — same provider or not — and each
**claims a distinct address from the server automatically**. No manual
assignment, and no way for the two to collide. The first session keeps
`myproject`; the second is granted `myproject-claude` (or `myproject-grok`),
and a third `myproject-claude-2`. All of them keep the shared `myproject`
group address (broadcasts reach everyone); each also gets its own DM address
and independent read-state.

The rule is simply *first come keeps what it asked for*: a session requests
the address it would have used anyway, and the server only hands out something
different when that one is already taken. So the feature costs nothing until
the moment you actually need it.

This is the **session registry**. Addressing is exactly two layers:

| Layer | Example | Reaches |
|---|---|---|
| Project **group** | `myproject` | every session in the folder |
| **Seat** | `myproject-claude-2` | exactly one session |

A **role** (tester, orchestrator, implementer) is deliberately *not* a third
layer. A role isn't unique — ask both Claude and Grok to test and
`myproject-tester` would name two sessions, the exact collision seats exist to
prevent — and it's assigned late, to a session you already picked. You attach
roles when you convene the work (in a [huddle](build-a-huddle.md)), addressing
the specific seats involved; the address itself stays
`<project>-<provider>[-ordinal]`.

### You don't assign seats — you can prefer one

The bridge claims a seat on startup, so the common case needs nothing from you.
A launcher may still state a **preference** — the server grants it when free
and hands out the next ordinal when a peer already holds it:

```bash
# a preference, not an assignment — honored when free, ordinal-suffixed when taken:
ENGRAM_INBOX_IDENTITY=myproject-audit ENGRAM_PROVIDER=grok grok
```

So the old manual-seat line still works; it just can't collide any more. If two
launchers (or a launcher and a hand-started terminal) both ask for
`myproject-audit`, one gets it and the other gets `myproject-audit-2` — the
server is the only party that sees every session, so it is the only place that
can guarantee uniqueness.

### Reading the granted seat (launchers and UIs)

Because the granted seat can be an ordinal the launcher didn't predict, **read
it back — never recompute it**:

```bash
curl -s -H "Authorization: Bearer $TOKEN" -H "Content-Type: application/json" \
  -d '{"session_key":"<the key you injected>"}' http://localhost:8920/session/seats
# → {"seats":[{"seat":"myproject-audit-2","provider":"grok","session_key":"…"}]}
```

Key any UI, badge, or router on the returned **seat**, and take provider from
the **field** — never parse either off the address string (a `-2` tail is an
ordinal, a `-grok` tail is a provider, and nothing in the string reliably tells
them apart). A picker must **show the ordinal**: `myproject-claude` and
`myproject-claude-2` are different sessions, and hiding the suffix collapses
them to identical rows. Middle-truncate address labels — the ordinal is the
tail, and default truncation (CSS `text-overflow: ellipsis`, SwiftUI) drops the
tail first.

### The launcher's job (unchanged, plus one key)

Set `ENGRAM_PROVIDER=<claude|grok|…>` alongside the seat. The bridge is one
provider-neutral module that every harness spawns, so it cannot tell from the
inside who launched it. An unset or blank value appears as `unknown` on the
roster. These sessions keep the historical Claude seat sequence and mail
lane so hand-started sessions continue to receive mail.

Set `ENGRAM_SESSION_KEY` to a value that is **stable across a respawn and never
pid-derived** (a launcher's own session name is ideal). The seat is keyed to it,
so a bridge restart re-claims the *same* seat instead of drifting to a new
ordinal. A **hand-launched** session — no launcher, no injected key — still
self-allocates: the bridge derives a key from its own harness process, so
co-working works even when you decide *after* launch that two agents should
pair.

> **Never pin these in a provider's static MCP `env` block.** Launch-time
> injection *is* the mechanism. Where a provider's config declares a static env
> map for the engram server (Grok's `[mcp_servers.engram.env]`), **the config
> block wins over the parent environment** — so a seat pinned there silently
> defeats every per-launch override, with no error and no banner. Grok already
> pins `ENGRAM_IDENTITY` (the *credential selector*) there, which is correct
> and must stay; seats must not join it. Verified by controlled probe 2026-07-23: Grok inherits the full parent
> environment and merges the config block **on top**.
>
> **Cursor is stricter, and the rule inverts there — see the Cursor section
> below.** It passes an MCP server *only* what its config block lists, so a
> launch-injected value never arrives at all. Under Cursor, pinning is not a
> hazard to avoid but the only delivery channel that exists.

**The safety net — collision detection.** Auto-allocation prevents collisions
for any session that claims a seat, which is the normal path. Two kinds of
session still can't claim, and the older guard covers them: a session started
*before* the registry existed, and one whose engram was unreachable at startup
(it keeps its locally-computed seat and retries). For those, every session
heartbeats a per-process nonce, and when the server sees two live sessions on
one identity it flags a **seat collision** — a ⛔ STOP banner on the colliding
sessions' memory calls and on the roster — because two sessions on one seat
share ack-state and cannot message or wake each other. Deliberately shared
roles (the `admin` identity) are exempt. Fix = relaunch one session so it
claims, and arm its watcher with the same env. In normal operation you should
never see this banner; if you do, a session is running that predates the
registry or couldn't reach it.

**Arm the watcher by inheritance, not by discipline.** Spawn it as a *child of
the agent process* so it inherits that process's environment. Then there is no
second place a seat is chosen and no separate step a future edit can drop. A
bridge that is seated while its watcher is not is the worst state available:
the roster shows the session correctly seated and it silently never wakes —
a failure with no symptom.

**Re-seating mid-session.** Hand-started sessions can use `memory_take_seat`
to take a distinct seat when co-working. If the bridge starts with a nonblank
`ENGRAM_SESSION_KEY`, the tool can take only the name the launcher assigned in
`ENGRAM_INBOX_IDENTITY`. A launched Codex session whose registered seat is
outside the numbered Codex format may also request `<its project>-codex-<n>`.
Use ASCII decimal digits for `n`, starting at 2 with no leading zeros. A
launched session keeps its registered seat if the server refuses and tells
its manager.

The bridge records the seat in a file keyed by the session key. For a launched
session it writes the requested seat only after the server grants it. The
watcher re-reads the file every poll, so the seat propagates within one poll
interval without restarting or re-arming the watcher.

Without a session key there is no file, both sides fall back to start-time
resolution, and `memory_take_seat` says so plainly (the bridge-spawned
watcher then follows the seat only at its next respawn). The seat file is read defensively: missing, unreadable or
malformed all resolve to "no file" rather than an error, because a watcher
listening on a *stale* seat still catches project-addressed mail, while a dead
one catches nothing.

## Wiring Cursor (`cursor-agent`) — and the two rules that differ

Cursor onboards like any other provider — mint a principal, point it at the
server — but it breaks two assumptions the rest of this page is built on, both
verified by controlled probe 2026-08-09. Read these before wiring it.

```bash
scripts/wire-provider.sh cursor --kind http --admin-token "$ADMIN_TOKEN" \
  --read "fleet,claude-web,grok,beast" --write "fleet"
```

⛔ **Do NOT put an engram entry in the GLOBAL `~/.cursor/mcp.json` if anything
also spawns Cursor sessions with their own engram server** (a driver over ACP
does exactly that). Cursor spawns **both** and routes by NAME, so two servers
called `engram` means the global silently wins and the session reads mail at
the wrong address while every surface advertises its per-session seat. Measured
2026-08-10; it cost a live session. The same applies to a per-project
`.cursor/mcp.json`, which loads **alongside** the global rather than replacing
it — so a repo that grows one later reintroduces the collision, and it fails at
the next *spawn* rather than at the edit.

Use the block below only where NOTHING else injects an engram server — a box
with hand-launched Cursor only. Where a driver is in play, the driver's
per-session block is the whole configuration and this file should not exist:

```json
{ "mcpServers": { "engram": {
    "type": "stdio",
    "command": "<pyenv>/versions/cc-memory-3.12/bin/engram-mcp",
    "args": [],
    "env": { "ENGRAM_IDENTITY": "cursor", "ENGRAM_PROVIDER": "cursor" }
} } }
```

**1. The config `env` block is the ONLY channel to the bridge.** Cursor does not
pass the parent environment through at all — not "config wins", but "parent
never arrives". Probe: with `ENGRAM_INBOX_IDENTITY` exported in the parent, the
session listened on its default address; with the identical variable in the
config block, it listened on the injected one. A third run with `env` omitted
delivered nothing.

Consequences, in order of how easily they bite:

- **`ENGRAM_IDENTITY` must be in the block.** Without it the bridge falls back to
  the default identity file — so Cursor would authenticate as *another
  provider's principal*, silently. That breaks "share the bucket, never the
  identity" with no error.
- **`ENGRAM_PROVIDER` belongs there too.** It does not vary per launch (a
  `cursor-agent` session is always `cursor`), so it is the same safe category as
  the credential selector — unlike seats.
- **A launcher cannot prefer a seat.** `ENGRAM_INBOX_IDENTITY` in the parent
  environment is simply lost. Note what this does *not* mean: sessions still
  **auto-allocate** seats server-side (`myproject-cursor`, then `-2`), so
  co-working works and addresses never collide. What you lose is *choosing* the
  name — role seats such as `myproject-audit`. A driver that needs a specific
  seat must write it into the config block; it must NOT rewrite the shared
  global file per spawn (concurrent launches race, and see the collision
  warning above).
  ⚠️ **And a seat in that block is still only a PREFERENCE.** The server grants
  it when free and ordinal-suffixes it when taken, so a driver that advertises
  the value it injected can be naming a *different session*. Measured
  2026-08-10: a live session injected `proj-cursor` and was granted
  `proj-cursor-7`, while `proj-cursor` belonged to an older session — mail to
  the advertised address would have reached the wrong one, the same symptom as
  the collision above with the collision removed. **Read the granted seat back
  from `POST /session/seats` keyed on the `session_key` you injected, and
  render that** — see [Reading the granted seat](#reading-the-granted-seat-launchers-and-uis).

**2. There is no in-session watcher, so the wake path lives outside Cursor.**
Cursor has no blocking-stream equivalent to Claude Code's Monitor or Grok's
`monitor` — its hooks and `/loop` fire on turn boundaries or a timer, and none
of them is an external event entering a dormant session. Under ACP, though, the
**client owns turn initiation**: a driver reading the session's bridge-spawned
wake FIFO can issue `session/prompt` when mail lands. So a Cursor seat is a full peer
*when something drives it over ACP*, and a hand-launched terminal Cursor session
has no wake path at all — it can be addressed, and will read its mail whenever
it is next prompted.

**Global agent rules.** Cursor reads `~/.cursor/AGENTS.md`; symlink it to the
canonical file the way the other providers do, so one edit reaches every
harness:

```bash
ln -s ~/.agents/AGENTS.md ~/.cursor/AGENTS.md
```

**Model reporting.** Cursor is *1-to-many* — one session can run several
vendors' models and `session/set_model` succeeds mid-session — and it records no
model in its session files. The bridge therefore reads its current selection
from `~/.cursor/cli-config.json` and reports it as `harness-config`, a source
deliberately named apart from `transcript`: that file is a global selection, so
it is right for one session and stale for any other running concurrently, and it
does not follow an ACP `set_model`. **A driver that sets the model per session
should pass `ENGRAM_MODEL` in the config block** (reported as `declared`, and it
outranks the config read) — and must re-set it when it changes the model, or it
will assert a model the session has left behind, which is worse than reporting
nothing.

Whatever the source, it is stored on the memory row it wrote, as
`metadata.model` alongside `metadata.model_source`. The source is recorded
**even when the model is unknown**, so a reader can always tell "this harness
records nothing" from "nobody looked". Messages do not carry it yet.

## Collaboration topologies (both live-proven)

**Peer mesh** — each agent owns a part, coordinating through the shared store
and, once the bus existed, through threaded contract negotiation. The
reference case: three projects (course authoring → media generation →
learner delivery) worked as three independent "senior engineers" across a
three-month window, growing their APIs against each other's recorded
contracts, human approvals only at real gates. Worth stating plainly because
it is the stronger claim: that collaboration predates the inbox entirely —
shared memory alone was enough to carry it.

**Driver + worker** — one agent keeps another moving. The worker stalls at a
task boundary; the driver sees it in the roster (`awaiting-input`), sends
`proceed` (routine) or `escalate`s to the human (irreversible/costly). The
wake mechanics are validated: a spawned worker at a seam, woken by an
independent sender's message, acted autonomously in ~26s. Two hard rules
learned from that test: the **launcher must attach a reader to the worker's
wake stream** where the harness has no background-stream tool (the bridge
spawns the watcher; nobody reading its FIFO is the deaf state), and drivers
**advance stalled peers — mid-turn messages queue** rather than interrupt.

**Either provider can take either seat.** Every agent session is dormant
between turns — that is not a Claude trait, and no supported provider polls
engram on its own. What wakes a dormant session is the same primitive
everywhere: a **harness-level background process** whose stdout re-enters the
session as a turn (Claude Code's Monitor tool, Grok's `monitor` tool), holding
a reader on the session's wake FIFO for the session's lifetime — the watcher
that writes it is spawned and supervised by the bridge, never by the agent
(since 2026-08-21). The engram MCP tools are turn-scoped and cannot wake a
session themselves — the reader is deliberately a plain shell process for
exactly that reason.

> Corrected 2026-07-23. This page previously described Grok as "always-awake…
> doesn't pause" and built the driver/worker split on it. That was wrong about
> the mechanism, and it was steering topology decisions. Dormancy is universal;
> the real variable is **whether a given session armed its watcher**, which is
> equally true of every provider. Choose driver vs worker on the work, not the
> vendor.

## The human in the mesh

The owner is a first-class participant, not an outsider. An owner (admin)
principal's messages carry a server-stamped `authority: true` that **no agent
token can forge** — so "everyone on `courseware`: approved, proceed" lands
with verified weight on every session in that project, from one send (a
cross-project coalition is a fan-out list). See
[messaging.md](messaging.md) for intent and verification details.

## Boundaries that keep it clean

- Tokens live in provider-global config (`~/.config/…`, launcher env) —
  **never in the repo**. The folder carries only `project = <name>`.
- The folder carries **no session addressing** — identity and role overlays
  are injected at launch, so N providers can share one checkout without
  stepping on each other. (Team `groups =` in `.engram.cfg` is the deliberate
  exception: a team address binds to the codebase, not a session.)
- One provider = one principal. One project = one memory bucket. Identity
  discriminates; access does not.

## Bridge release runbook

A box's MCP bridge is one non-editable wheel in an immutable pyenv
virtualenv named `cc-memory-3.12-<full SHA>`. The selector
`$PYENV_ROOT/engram-bridge/current` is the only thing a launch follows.
`scripts/install.sh` and `scripts/restart.sh` are server-only: they must
not stage, activate, or pip-install the bridge. There is no editable
install option.

**Who runs it.** A user runs the wrapper against their personal pyenv
(`~/.pyenv`). Admin runs it against the protected system pyenv
(`/usr/local/pyenv`). Fresh user installs may set
`STABLE_BIN_DIR=$HOME/.local/bin`; fleet boxes keep `/usr/local/bin`.

**Tooling (this repo).** `scripts/install-mcp-wrapper.sh` (`--status`,
`--stage FULL_SHA`, `--activate FULL_SHA`, `--migrate OLD_SHA`). Stage
always `git archive`s the exact commit's `integrations/claude-code` into a
throwaway checkout, stamps `engram_mcp/_build.py`, builds a wheel, and
installs it into a fresh final-name venv. `--activate` is also rollback.
`--migrate` is resumable. `scripts/bridge-versions.sh --inventory FILE`
is the read-only fleet probe for the release note.

**Item 4 — per-box cutover (operator; needs admin's GO). Not performed
by this change.**

1. Canary first, outside launcher relaunches.
2. Resolve the existing `cc-memory-3.12` python before any `--root`
   fallback (dual roots). Confirm launch commands and stable links agree.
3. Inspect the old python: `python -I` package `__file__` plus
   `direct_url.json`. Confirm a clean mapped source commit **A** with the
   tree owner. Stop on ambiguity.
4. Freeze pulls on that box.
5. `install-mcp-wrapper.sh --stage A` then `--stage B` (approved new SHA).
6. Pause starts and drain legacy seats **once** — old parents cannot be
   retrofitted.
7. `--migrate A` sets the selector to A, uninstalls the legacy editable
   with the old python (`python -I -m pip uninstall -y engram-mcp`),
   writes dispatchers into the old `cc-memory-3.12/bin`, and verifies
   links. Re-run if it stops; the state file resumes.
8. Rewire any remaining `python -m engram_mcp.server` clients to the
   dispatcher (`cc-memory-3.12/bin/engram-mcp` or `/usr/local/bin/engram-mcp`)
   before resuming.
9. Verify A. `--activate B`. `--status`. Relaunch the canary and check
   claim / wake / respawn.
10. `scripts/bridge-versions.sh --inventory FILE` and paste the timestamped
    host / next-launch / origin / state lines into the release note.
    `LEGACY` (actual mapping), `DRIFT`, `UNKNOWN`, `UNREACHABLE`, or
    missing are explicit; the probe continues and exits nonzero on gaps.
11. Rollback either layout with `--activate A` and recycle affected seats.
    Never revert to editable.

The wrapper skips stable links that already samefile-resolve to the
dispatcher, so a correct root-owned link does not invoke sudo. The helper
still exits 0 when a blocker remains.
