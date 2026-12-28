# Project working state by role

PROJECT-SILO-1, phase 2. The project is the channel. The server places
working state by person and assigned role and records the writer's principal,
harness and model as attribution.

## One routing rule

Project working-state prefixes are exactly `wip/`, `startup/` and `handoff/`,
matched after existing server key normalization, including the slash.
`startup-guide/example` and bare `startup` are knowledge keys.

Extend the server resolver in `server/services/project_partition.py` to
produce the key family, storage scope and partition, and eligible legacy
sources from the normalized key, authenticated actor and canonical project
and namespace. Replace `ProjectPartition.is_wip`, `_WIP_PREFIX` and the inline
SQL prefix branch with its shared classifier. Generate the set-based SQL
predicate from that classifier for multi-key reads. The dual-write branch in
`memory_service.py` uses the resolver's classification and write targets.
`scripts/silo-dup-report.py` imports the same classifier in this phase and
drops its own `wip/` test. The migration and rollback reports use it too.

| Project key and mode | Destination and read rule |
| --- | --- |
| Knowledge in person mode | Phase 1 person partition, writer mirror and newest live read across eligible same-person copies |
| Working state in legacy mode | Existing phase 1 behavior in person mode: `wip/` stays under the writer, `startup/` and `handoff/` use person routing. Principal mode retains its existing behavior. The rollback write gate applies to all three families. |
| Working state in role mode, assigned PM | Person, `pm`, ordinal 1 |
| Working state in role mode, other assigned role | Person, role, registered slot ordinal |
| Working state in role mode, ordinary authenticated principal | Person, reserved `unseated` role, principal UUID as the slot discriminator |

Run the resolver for get, search, keys, history, set and lifecycle mutations
from every harness and plain HTTP. Select the visible row per key before
ranking, counting or limiting multi-key results. Require a resolved project
for role-mode working state. Exclude it and its legacy copies from project
queries without a project and from cross-project queries in role mode.
History and lifecycle operations use the same partition and permissions.
Removal archives the value and leaves a tombstone.

The server derives the destination from authenticated context. Legacy wire
selectors including `*` and foreign `user_id` values may be accepted for
compatibility. They cannot alter a working-state read or write, including
explicit lifecycle targets. Reject unsupported role fields or disregard
them for routing. An address in metadata carries no authority. Audited
operator repair uses a dedicated path. Ship the server first, then have the
shared bridge omit the legacy selector when the server advertises support.
The same HTTP contract covers each harness, including older bridges and
plain clients.

## Storage and person identity

Store working rows in `memories` under the new internal `scope='working'`.
Encode `user_id` as a canonical, typed JSON array of person, role and ordinal
(or principal UUID for `unseated`). Construct the array server-side after
request normalization and keep the encoded person text intact. The existing
unique key `(namespace, key, scope, user_id, project)` enforces one current row
per lane and key. The storage scope is internal to the resolver and audited
maintenance. Reserve it on ordinary read and write routes, including generic
admin routes with omitted or explicit scope. Older binaries'
`scope='project'` reads with `user_id='*'` cannot select these rows. Current
generic routes accept arbitrary scope strings, so reserve `working` before
any working rows exist. That reservation sets the minimum serving binary
for rollback while those rows remain in the database.

Use phase 1's exact effective person text, `COALESCE(person, name)`
(`server/services/project_partition.py:61–79` at the design baseline).
The UUID in the unseated slot distinguishes principals within that person.
If UUID-based rename stability is needed later, migrate the person component
of both phases together. A reassignment to another person requires a new
role binding. Prior state stays with the prior person.

Reuse memory versioning, expiry, search, history and lifecycle semantics.
Backup, restore and project relabel already cover `memories`. Include
`working` and its history wherever these paths enumerate scopes. Relabel
reports collisions before moving rows and preserves writer attribution.

## Role authority and concurrency

Today the launch-slot registry tracks occupancy. Role and ordinal
assignments on registered slots are **UNBUILT**. The launcher's separate
permission to assign roles is **UNBUILT**. Exact held binding generations
from [session binding PR 2](session-binding-model.md#phasing) are **UNBUILT**.

An authorized launcher registers a role for a canonical namespace, project,
person and stable slot. At bind the server verifies the assignment and
records it on the exact held generation. Resolve it from the session
credential and check current ownership, holder, credential validity,
person, namespace and project. Missing, pending, closed, superseded,
quarantined or mismatched role bindings produce a binding error. Ordinary
authenticated principal credentials use the unseated lane, which is shared
by hand-started sessions using that principal. Anonymous callers have no
working-state access. Mail addresses, presence and self-claims grant no
role access.

Fence a single held PM per namespace, project and person in the database.
Authorized close or succession releases or transfers the fence. A harness
switch within the same person's PM assignment resumes that lane. Two
different people can each have a PM. For other roles, allocate stable
ordinals per person, project and role. A restart of a registered slot keeps
its ordinal. Per-slot lanes let concurrent peers write the same key.

Follow the session lifecycle lock order. Take the project rewrite lock
before binding checks and hold binding and assignment stable through commit.
Lock the resolved lane and key before the memory rows and `if_match` checks.
A write racing a close or successor either finishes before transfer or
fails. Fallback promotion uses the same lane and key lock.

## Cutover and rollback

Default `ENGRAM_PROJECT_WORKING_STATE=legacy`. Refuse to activate `role`
unless phase 1 person mode, registered role and ordinal assignments, launcher
assign-roles permission and exact binding generations are active. Require
the rollout checkpoint and replay gate before serving role writes. If a
dependency goes away while serving, fail closed for role operations.

Before cutover, record a checkpoint and report legacy writer and person
versions with proposed lanes, timestamps, status and copy agreement. Values
stay out of the default report. Count verified phase 1 mirrors with a common
origin once. A legacy version is eligible for exactly one lane with a
verified historical assignment or an audited operator mapping. Pin this
mapping to the source row ID, write revision and value version, and verify
same-person ownership, including for retired principals. Leave missing or
ambiguous mappings in place for review. Harness, principal, key prefix and
recency alone convey no role.

Role-mode read order within one snapshot:

1. Use the destination row if present. A tombstone, expiry or other hidden
   state at the destination suppresses fallback.
2. Otherwise choose the newest live legacy version mapped to that exact
   lane. Use write time with creation time as fallback, prefer the person
   copy on ties, then order by source partition and row ID. Surface fallback
   and source provenance.
3. Return missing when there is no eligible source.

Promote on backfill or first mutation under the lane and key lock. Recheck
the source version and preserve its value, expiry, timestamps, version and
attribution. A conditional mutation compares against the effective value
read by the caller, including fallback. Retry by destination and source
version. An existing destination or tombstone wins. Archive older approved
copies with their values, source identifiers and replacement references.
Keep the original legacy rows intact through the rollback window. Exclude
archived alternatives via the mapping. Retire mapped legacy rows in place
as superseded after the window and retain restoration metadata. Preserve
unresolved rows. Migration performs no physical deletes.

In role mode, working-state writes land only in `scope='working'`. Knowledge
continues its phase 1 dual-write. Legacy readers see their pre-cutover view
until replay.

Rollback requires a write drain and replay. Set the flag to `legacy` on the
phase 2 server. It refuses all legacy mutations of the three working-state
families while the rollback gate is pending, including explicit targets
and bulk operations. From the checkpoint, report equivalent, different and
missing legacy copies, tombstones, missing mappings and many-to-one replay
collisions. Include any legacy lifecycle state to restore after retirement.
Replay eligible changes under the drain with source and destination version
checks. Resolve conflicts or acknowledge the outstanding entries in an
audited operator decision tied to the exact report revision. The server
reopens writes only after the mandatory replay produces a clean report or
the operator acknowledges the remaining findings. Keep the gate durable
across restarts. Keep binaries without the replay gate behind the write
drain until it clears and serve only from binaries with the scope reservation.
Retain the working rows and history and reconcile any
legacy delta before re-enabling role mode. A full phase 1 rollback has its
own flag and report.

## Build order

1. **PR 1, UNBUILT.** Replace the phase 1 classifier and switch the service
   and duplicate report to it. Reserve the internal scope on generic routes.
   Ship the read-only working-state inventory first. Live routing stays in
   legacy mode.
2. **PR 2, UNBUILT external dependency.** Land session-binding PR 2 with
   durable generations, exact close and ownership fences.
3. **PR 3, UNBUILT.** Add registered role and ordinal assignments, the
   launcher permission and assignment verification at bind, with PM
   uniqueness. Existing occupancy alone supplies no role.
4. **PR 4, UNBUILT.** Add the internal scope, role routing, lifecycle and
   maintenance coverage, mappings, cutover checkpoint and gated rollback
   replay. First useful serving slice: a PM-only pilot in a test project
   after PRs 1–3. Enable the pilot for approved projects only and require
   a verified PM assignment for bound sessions there.
5. **PR 5, UNBUILT.** Enable other assigned roles and stable slot ordinals
   in serving projects. Validate concurrent seats and cross-harness
   succession, then adopt selector omission in the shared bridge.

Phase 3 uses the updated duplicate report for knowledge reconciliation.
Skip verified phase 1 mirror pairs, review differing `decision/` values
with the person, and archive older copies in place after review.

## Acceptance tests

| Case | Expected result |
| --- | --- |
| Cross-harness PM | Bound Claude Code PM stores `startup/next`. After close, a Codex PM for the same person gets the value once in get, search and keys, with Claude Code attribution. |
| Concurrent builders | Cursor and Grok write `wip/current` concurrently in slots 1 and 2, then swap harnesses on restart. Each slot retains its value. |
| PM and builder | Same principal and harness write the same key from distinct assigned roles. Each reads its own value. |
| Two people | Two PMs in one project use the same key. Get, search and keys return only the caller's lane. |
| Hand-started | An authenticated unseated principal round-trips its own state without seeing a PM lane. |
| Selectors | For reads and mutations, try `*`, foreign `user_id`, explicit role or ordinal fields and a foreign address in metadata. Requests are rejected or stay in the resolved lane. |
| Binding validation | A missing, invalid or stale role binding errors. No role or unseated lane is inferred for a session credential. Role activation fails with any required dependency off. |
| Plain HTTP | Direct authenticated HTTP get, set, search, keys and lifecycle calls produce the same routing and selector behavior as the bridge. |
| Binding fence | Race a second PM claim and a stale write against replacement. At most one PM holds the assignment. The stale write cannot commit after transfer. |
| Fallback | Seed mapped writer copies, a person mirror and a newer unmapped copy. Get, search and keys agree. Promotion preserves versions and a tombstone suppresses fallback. |
| Knowledge boundary | Phase 1 routing and mirror behavior hold for `decision/example`, `startup-guide/example` and bare `startup`. Duplicate reporting excludes all three working families. |
| Scope and maintenance | An older binary's project wildcard omits working rows. The minimum serving binary also blocks direct scope selection and omits working rows from broad lists. Backup and restore preserve them and their history. Relabel detects collisions and preserves attribution. |
| Rollback replay | With unreplayed writes and a replay collision, legacy reads work and working-state mutations fail across restart. Reopen after replay and a clean or acknowledged report. Preserve working history and verify version-checked reactivation. |
| Live PM switch | In a test project with real launcher sessions, hand off Claude Code PM state to Codex, then verify PM and builder can write the same key and stay isolated from another person's PM and an unseated session. |

Acceptance requires the same classification, role choice, partition mapping
and fallback order across all clients.
