# Project working state by role

PROJECT-SILO-1, phase 2. The project is the channel. The server uses the
person and the assigned role to place working state. It records the writer's
principal, harness and model as attribution.

## Keys

In project scope, the working-state prefixes are exactly `wip/`,
`startup/` and `handoff/`. Match after the server's existing key
normalization, including the slash. This covers `wip/current`,
`startup/next` and named handoffs. Every other project key uses phase 1
person partitioning, including `decision/`, `fix/`, `report/`,
`startup-guide/` and the bare key `startup`. Other scopes keep their
current routing.

Today the bridge's `resolve_partition` supplies a project name and a
principal-shaped `user_id`. The phase 1 server already chooses the actual
destination in person mode. It keeps `wip/` under the writer and writes
other project keys to the person and the writer. Its reads choose the
newest live candidate across the applicable legacy partitions. Phase 2
replaces that rule only for the three working-state families.

## Who gets a role

Use an explicit assignment in the server's launch-slot registry. The
authenticated launcher, with a separate permission to assign roles, registers
a role for a canonical namespace, project, person and stable launch slot.
The server verifies that assignment at bind and records it on the exact
held generation. For example, a launcher can register PM, builder and
reviewer slots displayed as `pm@project`, `builder@project` and
`reviewer@project`. The address is display and mail routing. The role comes
from the protected assignment record. The address spelling, mail roles,
presence, metadata and ordinary self-claims grant no working-state access.

Use the authenticated session credential to resolve the exact held
generation and its assignment. Check namespace and project, holder
principal, credential validity and current ownership under the
[session binding model](session-binding-model.md). Pending, closed,
superseded, quarantined and mismatched bindings cannot use a role. The
[spelling registry](spelling-registry.md) still controls address ownership.
Two people may both have PM assignments with distinct granted addresses.

Resolve the person from the active principal using phase 1's association.
Use the human principal UUID when the principal is linked to a person, or
the calling principal's UUID for phase 1's self fallback. This preserves
the partition across renames. A reassignment to another person requires a
fresh role binding and gives the newly bound session its new person's
partition. Prior state stays with the prior person.

A hand-started session using an ordinary authenticated principal credential
gets an unseated working-state partition under that person and principal
UUID. It can read and write its own state. Two hand-started sessions using
the same principal share that scratch state and can use `if_match` for
read-modify-write. A session credential with a missing or invalid role
binding gets a binding error. An anonymous request cannot use working
state.

## One routing rule

Extend `server/services/project_partition.py` with one server resolver,
`resolve_project_partition(key, actor, namespace, project)`. The actor is
the authenticated principal plus any verified session binding. The resolver
returns the partition and the ordered legacy candidates permitted for it.

| Normalized project key | Partition within the canonical namespace and project |
| --- | --- |
| Any knowledge key | Phase 1 person partition and its existing writer mirror and read rules |
| Working state from a PM | Person UUID, role `pm`, ordinal 1 |
| Working state from another assigned role | Person UUID, role, registered slot ordinal |
| Working state from an unseated principal | Person UUID, unseated, principal UUID |

Use typed partition components and a unique current row per
`(namespace, project, partition, key)`. Store working state outside the
legacy `memories` row set so even a rolled-back server's wildcard searches
cannot expose role rows. Reuse memory value, version, expiry, search and
lifecycle semantics. Include the role rows and history in backup, restore
and canonical project relabel. Relabel must report collisions before moving
rows, and preserve the original writer provenance. Principal renames do
not rekey UUID-based partitions.

The resolver owns key classification, actor mapping and legacy eligibility.
Exact get, search, keys, set and lifecycle mutations use it. For multi-key
reads, apply the same resolver as a set-based filter per candidate key.
Choose the visible row for each key before ranking, counting or limiting
results. A project working-state request needs a resolved project.
Scope-wide or project-less queries exclude working-state rows, including
the legacy copies. History reads are constrained to the same partition,
or use audited operator access. Normal lifecycle mutations use the resolved
partition and existing permissions. A working-state removal records a
tombstone and archives the value.

The bridge sends the key or query, scope, project, namespace and normal
authentication. It neither classifies keys nor sends a role, ordinal,
person or partition selector on ordinary project calls. The server accepts
older bridge `user_id` fields during upgrade without letting them redirect
a working-state operation. This includes `*`, a foreign identifier and
explicit targets on mutation verbs. Audited operator repair uses its own
entry point. All harnesses use this contract. Deploy the server first.
It advertises support for omitting the legacy selector and handles the
old wire defaults in legacy mode. The shared bridge drops the selector
on servers that advertise support. A binary rollback restores the old
wire contract for every harness.

## Concurrent seats

PM is singular per namespace, project and person. The server allows one
held PM assignment there, using a database uniqueness fence tied to the
held generation. An authorized close or successor frees or transfers the
fence. A Claude PM can close and a Codex PM can take over the same lane.
If the harness switch changes principal UUID, close the old generation and
claim a new one under the same person. The PM's state survives both steps.

Other roles use stable ordinals, allocated by the server per person and
project. Builder 1 and builder 2 each have their own `wip/current`. An
ordinal belongs to a registered launch slot and survives a restart of
that slot. A new slot receives a different ordinal. This prevents live
peers from overwriting one another while allowing the successor of a slot
to resume its work.

For writes, hold the binding and assignment stable through commit and lock
the resolved partition and key before checking `if_match` or updating a
row. Follow the session lifecycle lock order. The existing project rewrite
lock precedes binding checks. Take the per-key lock before the memory
rows. A write racing a close or successor either finishes under the old
generation before transfer or fails. Serialize fallback promotion with
live writes under the same per-key lock.

## Legacy reads, migration and rollback

Add `ENGRAM_PROJECT_WORKING_STATE=legacy|role`, default `legacy`.
Enable `role` with phase 1 person mode and working session bindings.
Record a cutover checkpoint per rollout. Before switching, run a read-only
working-state report over writer and person rows. It lists canonical
namespace and project, person, key, source version, proposed role and
ordinal, timestamps, status and whether copies match. It also lists missing
and ambiguous assignments. Existing phase 1 mirrors with verified common
origin count as one candidate. Values stay out of the default report.

Map an existing row version to one destination only with a verified
historical assignment or an operator-approved mapping for that exact
version. Identify the version by source row ID, write revision and
value version so rewriting the same value cannot inherit stale approval.
The mapping must agree with the source person's ownership.
Same-person principal partitions are the candidate set, including retired
principals with verified historical ownership. Principal, harness, key
prefix and recency alone cannot tell whether a row belonged to a PM or
builder. Show ambiguous rows in operator review and preserve them in place.
An old `wip/current` or `startup/next` remains readable in role mode once
its source is mapped. The same rule covers `handoff/` and unseated state.

Dual-read order in role mode, within one consistent snapshot:

1. Use the current role or unseated row if present. A tombstone, expiry or
   other hidden state at the destination stops fallback for that key.
2. If the destination has no row, choose the newest eligible live legacy
   copy mapped to the exact destination. Use phase 1's write timestamp
   with creation time as fallback, prefer the person copy on equal
   timestamps, then order by source partition and row ID. Return source
   provenance and surface compatibility fallback in the response.
3. Otherwise return missing. List unresolved mappings in the operator report.

Promote the selected version on backfill or on the first mutation. Check
the recorded source version again and preserve its value, timestamps,
expiry and attribution. A conditional mutation compares against the
effective value the caller read, including on fallback. Resume and retry
by destination and source version. If a destination already exists, its
current version or tombstone wins. Once the destination is materialized,
archive older approved copies with their full values, source identifiers
and replacement references. Keep the original legacy rows intact during
the rollback window. Phase 2 excludes archived alternatives from live
reads via the mapping. After the window, retire mapped legacy rows in
place as superseded, with restoration metadata. Keep unresolved rows for
review. Migration performs no physical deletes.

During role mode, write working state only to the role store. A mirror to
the old writer or person slot would put two roles back in competition for
one row. The old mode therefore has the pre-cutover view until deliberate
replay. Knowledge continues its phase 1 dual-write.

To roll back, pause working-state mutations, restore the working-state
flag to `legacy` and restart on the retained legacy rows. Run a phase 2
rollback report from the cutover checkpoint before reopening writes.
Like `scripts/silo-rollback-report.py`, it compares destinations with
legacy copies and lists equal, different and missing copies, plus
tombstones, missing mappings and many-to-one replay collisions. If
rollback follows retirement, the report also lists the exact legacy
lifecycle state to restore from the archive. Replay equivalent or
operator-approved changes under the drain with source and destination
version checks. Conflicts stay in the report until resolved. Preserve the
role store and its history. Before re-enabling role mode after legacy
writes, reconcile the legacy delta against the retained role versions.
A full phase 1 rollback remains a separate flag change and report.

## Phase 3

Keep `scripts/silo-dup-report.py` as the starting point for reconciling
pre-phase-1 knowledge duplicates. It currently excludes only `wip/`.
Have it use the server's knowledge classification so it also leaves
`startup/` and `handoff/` to the working-state migration. Skip verified
phase 1 mirror pairs. For the remaining knowledge groups, use the
newest live copy after review, obtain a person ruling for differing
`decision/` values, and archive the older copies in place.

## Acceptance tests

| Name | Exercise and expected result |
| --- | --- |
| CLAUDE-CODE-PM-WRITE | A bound Claude Code PM stores `startup/next`. It lands in that person's PM lane and records the writing harness. |
| CODEX-PM-READ | Close that generation and bind a Codex PM for the same person. Get, search and keys select the Claude Code value once. |
| CURSOR-GROK-ROLE-PARITY | Run Cursor and Grok as builder 1 and builder 2, then swap harnesses on restart. Both write `wip/current` concurrently. Each slot retains its own value. |
| PM-BUILDER-SAME-HARNESS | A PM and builder using the same principal and harness write the same key. Neither write changes the other's value. |
| TWO-PEOPLE-TWO-PMS | Two people's PMs use the same project and key. Each sees only their own result in get, search and keys. Explicit user and role fields cannot redirect a read or mutation. |
| HAND-STARTED | An authenticated hand-started session can round-trip isolated state. It cannot see the PM's keys, even with a PM address in request metadata. |
| BINDING-FENCE | Race a second PM claim and a stale generation write against close and replacement. At most one PM holds the assignment. The stale write cannot commit after replacement. |
| LEGACY-FALLBACK | Seed mapped per-writer `wip/current` and `startup/next`, a person mirror and a newer unmapped copy. Verify get, search and keys agree, promotion preserves versions, and a tombstone suppresses fallback. |
| KNOWLEDGE-BOUNDARY | Write `decision/example`, `startup-guide/example` and bare `startup`. Verify phase 1 person sharing and its writer mirrors. |
| ROLLBACK-REPLAY | Disable role mode with unapplied role writes and a replay collision. Verify the legacy view, report, preserved role history and version-checked reactivation. |
| LIVE-PM-SWITCH | On a test project with real launcher sessions, write `startup/next` in Claude Code, close, and read it in Codex as the same person's PM. Write the same `wip/current` key from PM and builder, then verify both values and check isolation from a second person's PM and a hand-started session. |

The design fails acceptance if a harness implements its own key
classification, role choice, partition mapping or fallback order.
