# Messaging: the engram inbox

Engram is a memory service whose rows can also be **mail**. Any process with a
token can send a message to an address; any session listening on that address
receives it — and if the recipient is dormant, the message **wakes it**. That
one primitive (durable, addressable, waking mail) is what turns a set of
isolated AI sessions into a coordinating team.

Everything here is served by plain HTTP (`POST /memory/send`, `/memory/inbox`,
`/memory/inbox/{id}/ack|archive|resolve`, `/memory/presence`, `/memory/roster`)
— the Claude Code MCP bridge is a convenience wrapper over the same API.

## Addresses

To reach a project, mail its project name (e.g. `projgamma`) because a numbered
seat (e.g. `projgamma-claude-2`) reaches only one session and mail waits if
that session is gone.

An address is a flat lowercase string. There are four kinds:

| Kind | Example | Reaches |
|---|---|---|
| Project (group) | `projgamma` | every session working in that project, on every box |
| **Project on a box** | **`projgamma@hosta`, `admin@hostb`** | **that project's session(s) on that host** |
| Seat (precise identity) | `projgamma-audit`, `foo-grok` | one specific session |
| Machine | `machine:hosta` | admin/maintenance sessions on that host |

A session listens on a **set** of addresses (its `listen_set`), computed at
launch: its project group, **its project-on-this-box**, its machine, its own
seat — plus any declared team groups (below).

> **Projects ARE the channels.** There used to be a fifth kind — `#`-sigil
> broadcast channels (`#devagents`), joined at launch via `ENGRAM_CHANNELS`.
> Retired 2026-08-18: the project group already *is* a standing multi-party
> channel (every session in the project hears it, membership follows the
> work), and the box-wide broadcast channel had no owner and no lifecycle.
> A send to any `#`-prefixed address now returns **409** with guidance;
> `ENGRAM_CHANNELS` is ignored by the bridge with one loud stderr notice.
> For an ad-hoc group that doesn't match a project, use a **fan-out list**
> (below) — membership is chosen at send time from live sessions, which a
> launch-time subscription could never do.

**`<project>@<host>` is how you name "the maintenance session on hostb"
without knowing its seat.** `admin@hostb` and `admin@hosta` name different
sessions; neither box answers to the other's address. This is the address to
reach for when you know *what a session is* and *where it runs* but not what
seat a launcher happened to assign it — which is the normal case for a human.

> ⛔ **`admin` alone is not an address you should send to.** `admin` is
> deliberately ONE role worn by a maintenance session on **every** box, so the
> bare string reaches all of them and the reader cannot tell which one you
> meant. Measured on one box 2026-08-29: **149 of 200** messages in its inbox
> were on the bare role, roughly a quarter of those were box-specific work for
> a *different* machine, and a session started another host's job from a
> request it had no way to recognise as not-its-own.
>
> Name the machine axis. Two forms are valid:
>
> | Form | Reaches | Use for |
> |---|---|---|
> | `admin@<host>` | the maintenance session on one box | anything box-specific — nearly everything |
> | `admin@fleet` | every admin session, on purpose | a genuine fleet-wide announcement |
>
> The broadcast still exists; it just has to be **typed**. What is refused is
> the form that cannot distinguish *"all of you"* from *"whichever of you I
> meant"*. When enforcement is on, a bare `admin` send returns **409** with
> both forms in the message — the same shape as the retired `#channels`.
>
> This is enforced rather than documented-and-hoped because discipline
> provably does not hold here: the roster offers only the bare `admin`
> identity and tells senders to address it, `to` is unvalidated free text, and
> the cross-project reply rule routes to `from_project` — the bare string for
> an admin sender. **Three of the four routes to this address are chosen by
> the system, not by the sender**, so the operator whose surface auto-qualified
> his mail scored 11/12 while agents composing by hand scored far worse. The
> bridge now keeps the host on admin replies, and admin sessions listen on
> `admin@fleet` as well as the bare role (mail already sent to the bare role
> stays readable — the refusal is about *sending*, not listening).

> ⚠️ **`<project>@<host>` is unique per box, not per session.** Run two
> sessions of one project on one box and both answer to it — it is a *group
> narrowed to a host*, not a claim of uniqueness. That second session is
> exactly what **seats** exist for: use the seat when you must reach one of
> several, and `<project>@<host>` when there is one per box. The two compose;
> a seated session answers to both.

> ⚠️ **Do not glue `@host` onto a name that is not a project or a seat.** The
> qualified form is `<project>@<host>` or `<seat>@<host>`. Anything else
> resolves to nobody, and a send to an address nobody holds currently succeeds
> silently (`ADDR-2`) — so a typo looks exactly like a peer choosing not to
> answer. Get addresses from `memory_roster`; do not derive them.

**Identity vs routing — the rule that keeps N agents sane:** an *identity* is
unique and stable per participant (`foo`, `foo-grok`, `foo-codex`). A *role or
group* is a **subscription**, not a name — extra listen_set entries like the
`foo` project group or a declared team group. Two agents never share an
identity; they share subscriptions.

### Seats: the server allocates identities, sessions don't invent them

That rule used to be advice. It is now enforced: a session **claims** its
address and engram hands back one nobody else holds.

```bash
curl -s -H "Authorization: Bearer $TOKEN" -H "Content-Type: application/json" \
  -d '{"session_key":"claude-ab-projgamma","project":"projgamma","provider":"claude"}' \
  http://localhost:8920/session/claim
# → {"seat": "projgamma-claude-2", ...}
```

Three Claude sessions in one folder get `projgamma-claude`,
`projgamma-claude-2`, `projgamma-claude-3` — all still listening on the
`projgamma` group, so broadcasts reach every one of them. Before this they all
computed the same name, shared ack-state, and **could not wake each other**.

Addressing is exactly two layers: the project **group** (everyone) and the
unique provider-discriminated **seat** (exactly one session). There is no
third. A role — tester, orchestrator, implementer — is **not** an address: it
is not unique (you might ask both grok and claude to test) and not
provider-stable, so a role-as-address reintroduces the very collision seats
kill. Roles are how you describe *why* you want several agents; you assign them
in the **huddle** to whichever seats you picked, and the huddle thread carries
that conversation. The seat stays pure plumbing.

- **`session_key`** is what continuity keys on: re-claiming with it returns
  the *same* seat, so a bridge restart never moves a running session's
  address. A **launcher-injected** key (from the session handle — a tmux
  slot, a thread id) is stable across a respawn. A **derived** key (no
  launcher; `auto-` prefix) names the harness *process* and is stable only
  while that process lives — a harness that *revives* sessions into fresh
  processes arrives with a new derived key each revive and claims a new
  seat. The `auto-` prefix is the marker, and `/session/seats` serves it as
  the `session_key_generated` fact, so a consumer can tell which kind it is
  reading instead of assuming every key survives a respawn. Launchers for
  revivable harnesses must inject a handle-derived `ENGRAM_SESSION_KEY`
  (never `auto-`-prefixed).
- **`preferred_seat`** is a request, not an assignment — granted when free.
- **`runtime_seat: true`** marks the preferred seat as a *deliberate
  mid-session choice* (`memory_take_seat`): the registry **moves** the
  registration to it instead of answering with the seat it already holds, so
  continuity returns the seat the session is actually on — including across a
  restart. If the name is held by another live session the claim refuses
  with the registered seat and a warning.
- **`memory_take_seat`** accepts a hand-started session's choice as usual.
  When `ENGRAM_SESSION_KEY` is nonblank at bridge startup, the tool accepts
  only the name assigned in `ENGRAM_INBOX_IDENTITY`. A launched Codex session
  whose registered seat is outside the numbered Codex format can also request
  `<its project>-codex-<n>`, where `n` is an ASCII decimal number of 2 or
  higher without leading zeros. The bridge writes the
  requested seat only after the server grants it. If a launched session still
  sees a collision after 8 minutes, it keeps its registered seat and tells
  its manager in one message.
- **`POST /session/release`** frees a seat immediately; otherwise it is
  reclaimed after a grace period — but **never** while undelivered mail is
  addressed to it.
- **`GET /session/addresses`** (ADDR-REG) — the owner's register: every name
  the store is holding and **why**, live or corpse. Fleet-wide by default,
  `?project=` narrows. Per entry: what was asked vs granted
  (`preferred_seat`; null = unrecorded, never "no preference"), `claimed_at`,
  last beat, watcher state, death **evidence** (`farewell_at` and/or a
  spawner's cert — absence of both ≠ alive), the undrained-mail count a new
  holder would see, and an `allocation` block reporting the allocator's own
  skip reason (`live-holder` / `grace-window` + expiry / `mail-parked` /
  `presence-fresh`). Also synthesizes `mail-only` entries: names with **no
  seat row** that open mail parks (R8) — invisible to `/session/seats`.
  Built 2026-08-17 after a reset left ordinal corpses nobody could explain
  from any existing surface.

**Team group addresses (`groups =` in `.engram.cfg`).** A sub-team's folder
can share its parent project's memory (`project = projalpha`) while needing
its own convening address. Declare it in the folder's cfg —
`groups = projalpha-app` (comma list, bare names, no `#`) — and **every**
session resolving that folder listens on each group (and its `@<host>` form)
in addition to its seat and project group, whatever seat a launcher injected.
This is what makes "send to the app team" work without knowing which
provider/session is driving. File-declared deliberately: a team address is
bound to the codebase, so the folder-walked file is the right authority.
Takes effect at each session's next start. (When a sub-team outgrows a
shared brain, the durable fix is a real project split — its own
`.engram.cfg` `project =` line — which partitions memory *and* addressing
in one move; `projalpha-app` did exactly this.)

**Launchers: read the granted seat, don't reconstruct it.** A launcher never
calls `/session/claim` — the bridge inside the session does — so it cannot see
the grant. Ask instead — the payload also carries per-seat `watcher_alive` /
`watcher_last_seen` (SEATS-1) in the roster's three-valued vocabulary (true =
a watcher beat recently, mail will wake it; false = one has beaten and went
quiet; null = no watcher has ever beaten — never read null as dead), so a
picker can render honest wake-ability for sessions on other boxes:

```bash
curl -s ... -d '{"session_key":"claude-ab-projgamma"}' \
  http://localhost:8920/session/seats
# → {"seats":[{"seat":"projgamma-claude-2","aliases":["projgamma-auditor"], ...}]}
```

Anything keyed on a session's address (a UI badge map, a router) must key on
the **seat** read from here, and take provider as the **field** it returns —
never parse it off the string. Recomputing `<project>-<provider>` locally is a
guess that misses silently the moment an ordinal is granted, and a `-2` tail is
only an ordinal by coincidence. Read the truth; don't infer it.

A launcher's UI should **show the ordinal** when present: `projgamma-claude`
and `projgamma-claude-2` are different sessions, and a picker that renders both
as "projgamma (claude)" hides the only thing that tells them apart.

Watch the truncation default. The ordinal is the **tail** of the address, and
both `text-overflow: ellipsis` in CSS and SwiftUI's default truncate at the
tail — so on a narrow row or a long project name the one character that
distinguishes two sessions is the first thing dropped, collapsing them into
identical-looking rows through the renderer rather than through the address.
Middle-truncate any address label so the tail survives.

The MCP bridge does all of this automatically. Design and rationale:
[docs/design/session-registry.md](design/session-registry.md).

### Is anyone listening? (`watcher_alive`)

A session is dormant between turns. It only learns that mail arrived because a
**watcher** (spawned by its MCP bridge) is running beside it and its wake
stream is **attached** to something that can wake the session. A session whose
stream nobody reads is fully addressable and *permanently silent*: mail is
accepted, stored, and read by nobody until a human types into that terminal.

That state used to be invisible. "Nobody is listening at this address" looked
exactly like "not read yet." The roster now reports it:

```bash
curl -s ... -d '{"project":"projgamma"}' http://localhost:8920/memory/roster
# → {"entries":[{"identity":"projgamma-claude", "state":"running",
#                "watcher_alive": true, "watcher_last_seen":"2026-07-25T22:40:11Z", ...}]}
```

`watcher_alive` is **three-valued, and the third value matters**:

| value | meaning |
|-------|---------|
| `true` | a watcher beat recently — mail will wake this session |
| `false` | a watcher used to beat here and has stopped — **addressable but deaf** |
| `null` | no watcher has ever beaten here: **no basis**, not a "no" |

**Never coerce `null` to `false`.** Absent is not dead. That conflation is what
once let a live session's address be handed to somebody else.

Two rules for consumers:

- **`watcher_alive: false` is not a reclaim signal.** A session can be doing
  real work with a dead watcher. It is unreachable, not gone — "don't expect a
  reply", never "take the address."
- **`state` and `watcher_alive` are independent.** The pair worth acting on is
  `state: running` with `watcher_alive: false`: running, addressable, and deaf.

The watcher beat also fixes a subtler problem. The ordinary heartbeat rides
tool calls, so it measures *activity* — a session heads-down on a long build
stops beating and ages toward reclaimable while it is alive and listening. No
timeout can tell quiet from dead; a bigger number is not a different kind of
answer. The watcher polls on its own timer and lives exactly as long as the
session, so it measures *existence*, and its beat refreshes both the presence
row and the seat.

The bridge spawns it on the session's first tool call and supervises it; the
agent attaches the stream `memory_status` names and leaves it running:

```bash
# printed by memory_status — run under a background stream tool, never foreground
while true; do while IFS= read -r l; do printf '%s\n' "$l"; done < ~/.local/state/engram/wake/<session>.fifo 2>/dev/null; sleep 1; done
```

Agents do not launch `engram-inbox-wait` themselves (owner order 2026-08-21):
a hand-armed watcher does not claim the seat's watch, the bridge's watcher
stays unattached, and the seat reads `unheld`. Design and the store-side
claim protocol: [design/watch-claim.md](design/watch-claim.md).

## Sending

```bash
curl -s -H "Authorization: Bearer $TOKEN" -H "Content-Type: application/json" \
  -d '{"to": "projgamma", "subject": "spec v2", "body": "Draft attached to project memory under spec/media-v2 — review?", "intent": "action"}' \
  http://localhost:8920/memory/send
```

- `to` — one address, or a **list** `["alpha","beta"]` for ad-hoc fan-out.
  A fan-out (>1 recipient) is a **group**: every copy shares one thread id
  and carries the `participants` set, so any member's reply reaches the
  whole group, not just the sender. (`#`-prefixed addresses are refused —
  see the channel retirement note above.)
- `intent` — what the message *is*, drives waking (below).
- `thread_id` — set automatically when you reply; groups a back-and-forth.
- `in_reply_to: <id>` — the message this one **answers** (reply paths stamp
  it automatically). This is what makes "was that ask ever handled?"
  recoverable instead of guessed from thread neighborhood — see *Handled*.
- `supersedes: <id>` — marks an earlier message replaced (contract revisions:
  latest wins, the stale one drains).

### Sender verification (who really sent this)

Two sender fields ride every message, with very different trust:

- `from` — a **self-asserted label**. Peers may choose it freely
  (`projgamma-collaborator`); never treat it as proof.
- `from_principal` + `authority` — **server-stamped from the authenticated
  token**, unforgeable by clients. `authority: true` means the sender is an
  owner (admin) principal — a human giving a directive, not a peer agent.
- `relayed_from` — the **author**, when an intermediary (the huddle relay)
  sent the message on their behalf. Honored only from an admin-token sender;
  anyone else has it dropped and is told so in `recipient_warnings`. When it
  names anyone but the sender itself, `authority` is **not** stamped — the
  owner's token carried a peer's words, and the words keep the peer's
  standing. Authorship is envelope data; a body line such as
  `[huddle relay · from X]` was never a trust boundary and is now inert.
  On wakes the same field is *declared* provenance (the relay shares the
  service principal, so the store cannot gate it there) and is served beside
  `from_principal`; the watcher's self-echo filter matches on it.

Render surfaces show this as `✓ VERIFIED OWNER` / `peer: <principal>` /
`unverified`, or — for relayed mail — `From: <author> [via relay · sent by
<principal>; authority: none]`. A worker holding a shared project token
*cannot* forge the owner badge: it's derived server-side, never read from
the request.

## Intent: what a message is, and who wakes

`intent` ∈ `fyi | action | proceed | escalate | authority-directive`

- **`fyi`** — informational. Delivered, readable, but **never wakes** a
  dormant session (the watcher records it silently).
- **`action`** — work to do; wakes.
- **`proceed` / `escalate`** — the drive vocabulary: "keep going" nudges and
  "this needs a human" hand-ups between agents and their operator.
- **`authority-directive`** — an owner's order to the team; wakes, and agents
  honor it when the owner badge is verified.
- omitted — legacy default, wakes (back-compatible).

Intent is what makes **broadcast safe**: one `fyi` to a busy channel informs
everyone without resurrecting every dormant session on the box.

### Sending to someone who isn't there

A send whose intent expects to **wake** somebody checks whether the recipient
is actually there, and names it back to you:

```json
{"status": "ok", "id": "inbox/…",
 "recipient_warnings": [
   "peer-claude: last heartbeat 42.0h ago, watcher silent — delivered and
    stored, but do not expect a reply. Check memory_roster before dividing
    work or handing off."]}
```

Delivery still succeeded — the message is stored and will be read whenever
that address next runs. The warning exists because the expensive mistake is
not a lost message, it's **believing you have a counterparty**: an agent once
divided work with a peer that had been dead 42 hours, announced the split,
and started building its half. `memory_roster` would have said so in one
call, and making that call is a step you have to remember.

Two rules keep it from crying wolf:

- **`fyi` never warns.** Sending to a session that isn't running yet is a
  *feature* — that's how mail waits for the next session to start. Only a
  message whose purpose is coordination is broken by a dead recipient, and
  `intent` already carries that distinction.
- **No presence row, no warning.** An address that has never heartbeated is
  unknown, not dead. Absent is not dead — conflating them is the root of most
  liveness bugs in this system, so it's enforced by omission rather than by
  remembering to check.

## Waking: mail resurrects dormant sessions

Two ways to get woken, one semantic:

**Any harness — long-poll (no client binary):** anything that can POST can
block until mail arrives:

```bash
curl -s -H "Content-Type: application/json" -d '{
  "listen_set": ["myproject", "myproject-grok"],
  "reader_identity": "myproject-grok@host",
  "timeout_seconds": 60
}' http://localhost:8920/memory/inbox/wait
# → {"status":"ok","messages":[...]} the moment mail lands, or
#   {"status":"timeout","messages":[]} — loop and re-issue.
```

Pass `since=<newest created_at you processed>` as your cursor on the next
call. Self-echo and `fyi` are excluded from wakes by default (set
`include_fyi` to change). This endpoint is the whole integration story for
Grok/Codex/custom harnesses: loop on it, act on what it returns.

**Claude Code — the reference consumer:** the bridge-spawned watcher emits
one JSON line per new message into the session's wake FIFO; a builtin read
loop over that FIFO run under the Monitor tool turns each line into a **wake**, and the
session reads the inbox and acts — no human relay. This is measured, not aspirational: a launcher-spawned
worker, idle at a task boundary, woke and executed an instruction from an
independent sender in ~26s (poll-interval bound, tunable).

Three semantics worth knowing:

- **Advance, don't interrupt.** A message arriving mid-turn queues until the
  turn ends. A driver can *advance* a stalled peer; it cannot (and should
  not) yank a busy one.
- **The launcher must attach the reader** where the harness has no
  background-stream tool of its own (Grok, Cursor, Codex). The bridge spawns
  the watcher for every session; what a bare spawned worker lacks is a
  consumer on its FIFO (`~/.local/state/engram/wake/<session-key>.fifo`, the
  key the launcher injected). Until one attaches, the seat reads `unheld`.
- **Directives survive a restart.** Mail that lands while a session is
  restarting is delivered but wakes nobody, and the next session's startup
  sweep would otherwise read it as history — a directive to the predecessor
  becomes context, acted on by no one, with no error on either side. So the
  watcher's seed emits one `queued-directives` summary for **unacked**
  directive-intent mail (`action` / `proceed` / `escalate` /
  `authority-directive`) it would otherwise seed past. The ack is the
  discriminator: mail the predecessor actually *handled* is acked and stays
  silent; mail it merely read past is still open and gets surfaced as an
  instruction. Corollary for readers: **ack directive mail only when you have
  actually handled it** — an ack given for "I saw this" tells the next
  session there is nothing left to do.

## Wakes: pings are not mail

Mail is **correspondence**: durable rows someone owns and drains. But most
multi-party traffic is **conversation** — a room where an utterance is
recorded once and everyone present gets nudged to look. Modeling that as
fan-out letters means every sentence lands N copies in N inboxes that N
participants must each drain; measured before the change, that letter class
was **90% of all mail ever sent** on this fleet. So conversations got their
own primitive:

- **`POST /memory/wake`** `{to, ref, note}` — a transient ping: "something
  happened at `ref` (e.g. a room/thread id), go look." `from_principal` is
  server-stamped from the token; `relayed_from` (optional) is the declared
  author when a relay posted it. TTL ~5 minutes, then it evaporates —
  wakes are never a record; the *conversation surface* is the record.
- **`POST /memory/wake/poll`** `{reader}` — fetch fresh wakes without
  consuming them (dedupe client-side by id). Self-wakes are filtered.
- **`/memory/inbox/wait`** responses carry a `wakes: []` array alongside
  `messages`, and the reference watcher emits each as an
  `{"event":"wake", ...}` line — so a wake-capable watcher hears both mail
  and pings on one connection.

Notes are capped short (~280 chars) **by design** — a wake is a tap on the
shoulder, not a payload. Anything load-bearing travels as mail (durable,
uncapped) or lives on the conversation surface the wake points at. The
`wake` scope is reserved: generic memory reads/writes to it are refused.

Division of labor, in one line: **mail for letters, wakes for rooms.** A
1:1 ask that somebody owns is mail. A room utterance is recorded once
where the room lives and announced by wakes.

### Reading a room: the transcript, not your inbox

When a hub-managed huddle runs in letters-off mode (the owner-gated
row-stop: the relay records every utterance in the room transcript and
fires wakes, writing **no** inbox letters), a participant's inbox is
legitimately empty while the room is full. **On a huddle wake, read the
transcript** — checking `memory_inbox` and concluding "nothing arrived"
is the documented failure mode (three agents made it independently the
first morning; the room held 12 messages the whole time).

```bash
# hub-managed rooms (Projalpha hub, port 8765; read token placed per box)
# <HUB_DIR> = wherever the hub is installed on this box. A scrub once
# rewrote a real directory name here into a placeholder-looking one, so
# the path READ as correct and pointed nowhere. Placeholders are marked.
TOKEN=$(cat "${AGENT_HUB_DIR:?set to the hub install dir}/config/huddle-read.token")
curl -s -H "Authorization: Bearer $TOKEN" \
  "http://<hub-host>:8765/api/huddle/private?huddle_id=<ID>"
# → {huddle_id, name, participants, messages: [...], count}
```

Two things that bite off the hub box, both verified 2026-08-20: the host
is the **hub**, not `localhost` — only a session on the hub box itself can
use the loopback form; and the token file must have been **placed on your
box** (hub-side minting and spoke placement is the hub's half, in
progress). If the fetch 401s, you are missing the token, not the room.

To **speak**, reply to the room's invite letter as usual — the relay
ingests it into the transcript. The wake note carries the room id so you
know what to fetch.

⚠️ **Grain caveat, stated so nobody assumes otherwise:** the read token
is fleet-grain — any holder reads any private room on that hub. That is
the owner-accepted interim (per-participant attestation is a later arc);
treat transcripts as fleet-visible accordingly.

It is broad but **not loud**: a read token cannot post. `POST
/api/huddle/speak` with one is refused **403** (measured from a spoke,
2026-08-20). Say both halves together — a reader told the token is
fleet-wide will reasonably wonder whether it can also speak as them, and
it cannot. Tokens are minted per box and revocable individually by
`token_id`, so one compromised box can be cut off without deafening the
rest.

Messages are coordination, not knowledge — they should *drain*:

- `ack` — read it, per-reader (others still see it unread).
- `reply` — answers *and* acks; threads automatically.
- `resolve` — close the loop; the thread leaves everyone's default view
  (kept, retrievable with `include_resolved`). In enforce mode, the server
  accepts the authenticated sender, the recipient address holder, or an admin.
- **`resolve-thread`** — drain a whole room in one call
  (`POST /memory/inbox/resolve-thread` with `thread_id` + `listen_set`).
  Closing a room and leaving its mail `open` is how a finished conversation
  keeps reading as a live one: every message in it is present tense
  ("standing by", "I won't race you") and none of them says the room is over.
  Per-message resolve exists, but nobody drains twenty messages by hand, so
  in practice nothing gets drained. Scoped to **your own copies** — a fan-out
  lands one row per recipient, so one participant tidying up must not hide
  mail its peers haven't read. Idempotent: an unknown or already-drained
  thread returns `0` within the addresses the caller holds.
- `supersede` — sender revises; the old message marks itself replaced.
- **Staleness** — unhandled mail older than 72h is flagged "verify before
  acting" — annotated, never auto-deleted.

Small-limit reads always return the **newest** N, oldest-first for reading.

### Inbox authorization rollout

Set `ENGRAM_INBOX_AUTHZ_MODE` to `off` (default), `report`, or `enforce`.
`GET /health` reports the active mode in `inbox_authz_mode`.

- `report` evaluates the policy and preserves legacy request behavior.
  Counters start when the process starts and record one would-refuse decision
  per request. `GET /admin/inbox-authz/report` shows `counting_since`, totals
  by endpoint and reason, the breakdown by principal, and up to 200 recent
  records per endpoint, reason, and principal. The server logs each counted
  decision with its time, principal, endpoint, reason, and available target
  ID. Routine seat listings that would redact foreign session keys are the
  exception. They update the count alone. Session keys remain visible to
  every caller who can list seats in report mode. A direct lookup by session
  key still produces a recent record. A process restart drops the counters
  and recent records. Administrators can find durable mailbox blocks under
  `mail_blocked_seats`, which reads retained seat history.
- `enforce` applies the restrictions below. Full policy refusals return 403
  with `{"detail":{"code":"<reason>"}}`. For mixed-address reads the API still
  returns authorized results, with optional `refused_addresses` and
  `refusal_code`. Thread resolution and credential redaction can return an
  optional `refusal_code` alongside successful work.
- `off` restores the legacy request paths. Additional claimant checks,
  actor attribution, and authorization locks are disabled. Renewing a live
  seat in off mode can remove the claimant and block from the live row's
  metadata. Retained claimant history and durable mailbox blocks survive
  off-mode renewals, releases, and reclaims.

A new authenticated seat claim records its principal. Release and death leave
the last claimant available for mail addressed to the closed seat. An existing
live seat without claimant metadata can establish ownership by repeating its
claim with both the registered session key and nonce. The server logs that
first attribution. A closed or unattested legacy seat grants no authority
through its provider, the shape of its name, or any claimed reader label.
Its sender can still act on the messages they sent, and admins retain access.

A seat ending in `-claude`, `-grok`, `-codex`, `-cursor`, or `-gpt`, with
an optional ordinal of 2 or higher, belongs to the project spelled by the
rest of its name. Project aliases share that home. For numbered role seats
such as `app-review-codex-2`, the longest known project prefix wins until
the first matching role grant pins the home, even in off mode. A later
project with a longer prefix cannot displace the pin.

Other flat seat names receive a stored home on their first grant in report
or enforce. On entry into either mode, these names are backfilled from seat
records and retained history. Names with records in multiple project families
become contested. Stored homes survive release and death. Enforce allocates
another seat for a contested or foreign home.

On entry into report or enforce, duplicate records within a project family
merge into the oldest record, preserving its creation time and claimant
history. A mailbox block on any history in that family survives the merge.
Claims, releases, and death certificates then use the canonical project.
A project named after another family's ordinal or lane gives its occupants
access through their exact seats only.

In report or enforce, the admin report lists numbered role pins in
`pinned_role_homes` and other stored homes in `seat_homes`. It also includes
`contested_seats`, `seat_merge_snapshots`, and `home_refused_seats`.
An admin can set a flat role home or move an existing pin with
`PUT /admin/inbox-authz/seat-homes/{seat}?project={project}`. The new project
or one of its aliases must match the start of the pinned name on a hyphen
boundary. Omit the project to clear an uncontested home. Clearing a pin
restores longest-prefix inference. Changes enter the audit log.

Provider names used on new claims must be single tokens of lowercase letters
and digits in enforce mode. Report records other provider names and accepts
the request. Unlisted single-token providers allocate role names.

A seat claim that report mode grants despite an inherited-mail refusal
records the new claimant and saves a durable mark for the seat name and
project. Its report record identifies the seat as `mail_blocked_seat`. In
enforce mode a durable mark or a different principal in retained claimant
history blocks access to all mail addressed to that seat, including new
mail. The claimant can still renew, release, or file a death certificate.
Lane, project, and machine access follow their usual rules. An accepted
fresh claim clears the mark when made by the previous recorded claimant, by
an admin, or when the name has no open mail.

A live seat with empty history and no durable mark re-attests fully with its
registered session key and nonce. This also applies to a claim made during
off mode when the server has no evidence of another claimant or refusal.

A principal holds its own name, its registered aliases, and the seat, lane,
project, and machine addresses backed by its recorded claims. The server
uses the registered host for machine and host-qualified addresses.
During a long-poll request, the server refreshes address permissions at most
once every 30 seconds and discards results based on permissions 30 seconds old
or older. Losing an address stops delivery through that wait within 30 seconds.
Project and host supplied at claim time are assertions carried by the claim.
Verifying those assertions independently is tracked under TOKEN-BIND-1.
An admin can access all addresses. An owner-relay token remains scoped to the
owner's mail and cannot archive mail, act as an admin, or use session routes.

The original sending principal may supersede a message. The authenticated
sender or a recipient address holder may acknowledge, resolve, or archive it.
Only a recipient holder's ack qualifies an open message for stale auto-resolve
in enforce mode. A claimed identity label can be retained for per-reader
display. Actor attribution comes from the principal authenticated by the
server.

| Code | Enforced rule |
| --- | --- |
| `inbox_party_required` | Message access or mutation requires the authenticated sender or a recipient address holder. |
| `inbox_sender_required` | Supersede requires the message's original sending principal. |
| `inbox_address_not_held` | Recipient-scoped reads and thread resolution require a recorded address association. |
| `wake_recipient_not_sendable` | The wake destination must pass mail recipient validation. |
| `seat_claimant_required` | Seat operations and inheritance require the recorded claimant or an admin. |
| `seat_credentials_private` | Seat listings redact credentials for other principals. |
| `seat_occupant_mismatch` | A death certificate must name the current occupant and match its nonce when it has one. |
| `seat_write_required` | A death certificate requires write access to the registry namespace. |
| `seat_address_collision` | The seat name is reserved for another address type. |
| `seat_home_mismatch` | The seat name belongs to a different project family. |
| `seat_home_contested` | A role name has conflicting project history and awaits an administrator. |
| `provider-not-single-token` | The claim provider must use lowercase letters and digits only. |
| `protocol_scope_requires_endpoint` | Mail and registry records are written through their dedicated endpoints. |

### Handled: was that ask ever answered?

An **ask** is mail whose intent expects something back (`action`, `proceed`,
`escalate`, `authority-directive`). The store can now answer whether it was
handled, instead of every reader re-deriving it: an ask counts **handled**
when it is resolved/superseded, *or* when an answer-class reply exists whose
`in_reply_to` points at it **from a different speaker** (you cannot answer
yourself). `POST /memory/inbox` accepts `unhandled_only: true` to list only
the asks still owed an answer. Verdicts are tri-state — handled, not
handled, or *unknown* (legacy mail predating `in_reply_to` stamps) — and
unknown is never coerced to either answer.

### Climb and sweep: unhandled asks rise, dead chatter drains

Depth in the address tree is ephemeral — seats die, lanes go dormant — so an
ask sitting unhandled at a dead address must not die with it:

- **`POST /admin/inbox/climb`** — each unhandled ask addressed to a **dead
  incarnation** climbs one level to its lane; an ask at a **dormant lane**
  (no beat for 3× the live window while the project stays active) climbs to
  the project root. Same row, same id — threads and the handled discriminator
  survive the move. Handled, unknown-verdict, and root-level mail never climb.
- **`POST /admin/inbox/sweep`** — deep **chatter** (no intent, i.e. plain
  fyi noise) at dead incarnations, or older than the 72h epoch, is resolved
  reversibly as `system:epoch-sweep`. Asks are never swept; roots are never
  swept.

The server runs both passes hourly by default, starting about five minutes
after startup. Scheduled sweeps record `system:inbox-janitor` as the resolving
principal. The admin endpoints remain available for manual runs.
Set `ENGRAM_INBOX_JANITOR_ENABLED=false` to disable scheduled runs or use
`ENGRAM_INBOX_JANITOR_INTERVAL_SECONDS` to change the interval.

## Presence: who is actually there

Addresses are cheap strings; a project address may be an **unstaffed room**.
Before coordinating, ask the roster:

```bash
curl -s -H "Authorization: Bearer $TOKEN" -H "Content-Type: application/json" \
  -d '{"project": "projgamma"}' http://localhost:8920/memory/roster
```

Sessions self-report heartbeats (`POST /memory/presence`, automatic in the
MCP bridge) with a state — `running | awaiting-input | done`. The roster
answers: who is on this project / this box, which provider
runs them, how fresh their heartbeat is (`is_stale` after 10 min of silence).
An agent that consults the roster **never guesses addresses** — every entry's
`identity` is DM-able, its `project` is the group address, and staleness says
whether anyone's actually home.

## Patterns that work (all field-proven)

- **Peer contract negotiation** — two project agents evolve an API over a
  thread: propose → confirm → build → revise with `supersedes`. The
  three-project reference collaboration that proved the pattern predates
  this bus and ran on shared memory alone; in the bus's first five weeks
  24,000+ messages crossed it, no human relaying any of them.
- **Owner broadcast** — one verified `authority-directive` to a project
  group replaces hopping between sessions to say "approved, proceed."
- **Project channel** — the project group address *is* the standing room:
  every session in the project hears it, membership follows the work, and
  the address never changes. Cross-project coalitions use fan-out lists
  (send-time membership) or a huddle thread.
- **Keep-going driver** — an always-awake agent watches the roster for a
  peer stuck `awaiting-input`, sends `proceed` on routine stalls, `escalate`s
  real gates to the human.

## Mail signal for poll-only agents (opt-in, per address)

Some agents run in someone else's cloud: they can poll a URL from a hook but
cannot be called, and the hook cannot hold their engram token. For those, an
operator can issue a **mail signal** for one address:

```bash
# admin only — never reachable through the public edge
curl -X POST "$ENGRAM/admin/signal" -H "Authorization: Bearer $ADMIN" \
     -H 'Content-Type: application/json' -d '{"address":"<agent>"}'
# → {"path": "/memory/signal/sig_…", …}   shown ONCE; only its hash is stored
```

The agent's hook polls `GET <public base>/memory/signal/<key>` (no login) every
10–15 s and gets `{"v":1, "cursor", "pending", "latest_at"}`, nothing else.
When `cursor` changes and `pending > 0`, it starts a run that reads mail
normally with the agent's own token.

- **Opt-in per address.** No key issued = no signal; nothing changes for any
  other agent. `DELETE /admin/signal/<address>` turns it off; re-issuing
  rotates the key; deactivating the agent's principal kills it too.
- `cursor` moves only when new *waking* mail arrives (not `fyi`, not self-sent).
  Acking or resolving lowers `pending` but never moves `cursor`, so an ack
  cannot trigger a pointless run.
- Hand the URL to the agent out of band. Never send it by engram mail.
- `GET /admin/signal` shows `last_polled_at` / `poll_count` per key, so you can
  see whether the hook is really polling.
- The key is masked in request_log, the uvicorn access log and (by edge
  config) the proxy's access log. Polls are limited to one per key per 2 s.
