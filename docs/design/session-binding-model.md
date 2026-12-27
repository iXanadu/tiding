# Session binding and seat ownership

Design for SESSION-KEYS-SCOPE-LEFTOVER-1. Baseline: `196a780`.

## Model

A stable session key identifies a launch slot. The nonce identifies a process
incarnation, and the seat is the address granted to it.

| Record | Identity and fields | Used for |
| --- | --- | --- |
| Durable ownership | Server-generated generation ID, namespace, stored project, granted seat, stable session key, nonce, holder principal UUID, opening time and disposition. Record the actor and event for every retirement. | Claimant, successor and close authorization, including after projection removal. |
| Ownership fence | One row per blocking seat or slot key. Each row belongs to a held generation or an unresolved quarantine group. | Database enforcement of exclusive occupancy. |
| Nonce history | Unique reservation for each recorded non-null nonce within a canonical launch slot. | Reject nonce reuse across ownership and quarantine. |
| Quarantine history | One evidence row per source record, linked to its quarantine group. Preserve raw tuples, candidate keys, actors, events and nonces. | Reconciliation and audit. Duplicate seat and slot tuples are allowed. |
| Credential binding | Optional original parent and child key IDs recorded on the durable generation. Retain the IDs as evidence after credential expiry or pruning. Derive effective binding from current selectors and credential records. | Session child admission, parent continuity and exact child revocation. |
| Address and mail projections | Seat registry rows, presence, watch claims and `seat_claimants` history. | Address display, liveness and mailbox inheritance. |

Store ownership in a mandatory separate table keyed by generation. A held
generation has a complete address and stable session key. Keep both seat and
slot uniqueness in one fence table with primary key
`(namespace, project, key_kind, key_value)`. A `seat` key stores the granted
seat as its value and a `session_key` key stores the stable session key. Use the
canonical project under the writer epoch's alias map for both keys. Retain
the actual stored project on the generation for exact tuple checks. Both
fence owner columns are foreign keys. Enforce exactly one owner with
`CHECK ((generation_id IS NOT NULL) <> (quarantine_group_id IS NOT NULL))`.

Require a non-null disposition and a table CHECK that a held row has a
complete fence tuple. Namespace, stored project, canonical project, granted
seat and stable session key must all be non-null and nonempty. Holder and
nonce remain nullable for the expressly admitted unknown-holder and
nonce-less legacy cases. Authenticated grants record the holder UUID, and
bound grants require a nonce. The generation ID is always non-null.

The ownership, fence, nonce-history and quarantine tables and their
protected routines belong to a dedicated database owner. The serving app
role cannot inherit or assume the owner or maintenance role. Revoke
table-wide UPDATE on ownership and explicitly revoke column UPDATE on
holder_principal_id, generation_id, predecessor, namespace, granted seat,
stable slot, stored and canonical project, and nonce. Remove equivalent
PUBLIC and inherited grants. Grant app UPDATE only on disposition and
activity columns. The protected lifecycle routines record retirement actor
and event and write eligible binding fields under the ordered locks.
Projection and credential deletions never cascade to ownership. Deny app
DELETE and TRUNCATE on ownership and all direct DML and TRUNCATE on fences,
nonce history and quarantine. Allow app reads of fences. Revoke TRIGGER
privileges on the protected tables. The app lacks superuser and permission
to change `session_replication_role`. Only the table owner can disable
triggers.

Use one row-level `AFTER INSERT OR UPDATE OR DELETE` occupancy trigger on
ownership, with no column list and no `WHEN` clause. Its
`SECURITY DEFINER` function branches on `TG_OP` and the dispositions of
the available OLD and NEW rows. The function schema-qualifies protected
relations, pins the search path to trusted schemas with `pg_temp` last and
has no app-callable mutation entry point. Revoke PUBLIC execution on the
protected routines. A narrowly scoped definer routine lets the app lock the
supplied fence keys in order without a fence UPDATE grant. Only the
occupancy trigger and audited maintenance under a writer drain can write
fences.

- **INSERT.** Reserve a supplied nonce under the rule below. A NEW held
  generation acquires both fence keys in fence-key order. A plain insert
  for an unshared key makes any existing fence, including a quarantine
  fence, fail on the primary key. A successor insert names its exact
  predecessor through an immutable, unique predecessor FK. Under the
  phase 4 write locks, verify the predecessor is held by the same
  authorized holder in the same canonical slot and owns both expected
  fences. Transfer shared keys in place by updating their generation FK
  and insert new-only keys. The INSERT branch leaves the predecessor row
  untouched. The protected lifecycle writer issues a separate UPDATE to
  mark the predecessor `superseded` after the INSERT succeeds and both
  successor fences are in place. That statement invokes the UPDATE branch
  without re-entering the trigger from the INSERT branch. Shared rows stay
  present throughout handoff. Rollback restores ownership and fences.
- **UPDATE.** Compare OLD and NEW with `IS DISTINCT FROM`. Reject changes
  to the generation ID, holder UUID and predecessor on every UPDATE.
  Freeze the historical namespace, granted seat, stable slot, stored
  project and nonce, including on an UPDATE that also retires a held row.
  The drained historical nonce import below may fill a missing nonce on a
  non-held generation. Only drained alias maintenance can rekey the derived
  canonical project and dependent references. Require OLD to have been held
  whenever NEW is held. A held-to-held refresh keeps both fences. On
  departure from held, remove only fences still owned by OLD. Require the
  linked held successor to own both expected fences before accepting a
  transition to `superseded`. A non-held row owns no generation fences.
- **DELETE.** For OLD held, remove only fences still owned by OLD. For OLD
  non-held there are no fences to remove. DELETE is available only during
  drained maintenance subject to the historical record and FK rules.
  The trigger never deletes nonce reservations.

For successor grants, restrict INSERT with a predecessor to the protected
lifecycle routine. It executes both statements and verifies retirement of the
exact predecessor before returning. In the interval between those statements
the routine holds the affected ownership and fence locks. At transaction
completion the generation-owned fence rows are exactly the two keys for each
held generation. The quarantine fences are maintained under the drain. Keep
the fence primary key immediate.
Use deferred NO ACTION checks on the fence-to-generation FK for DELETE
cleanup and on the ownership-to-nonce FK for reservation in the AFTER
trigger. Initialize those checks deferred so
the statement can complete its projection before they are verified.

Keep a single append-only nonce history table with non-null key columns and
`UNIQUE (namespace, canonical_project, slot, nonce)`. The occupancy
trigger reserves a non-null nonce with a plain insert on INSERT or on any
permitted UPDATE setting a nonce. The app's nonce UPDATE privilege is
revoked. A privileged import that fills a missing nonce on a non-held row
must supply the complete reservation key and use the same uniqueness rule.
A conflict rejects the write, including after the earlier generation closes
or quarantine is resolved. Ownership and quarantine nonce references use FKs
to this same reservation key. A unique FK on the ownership side lets each
reservation back at most one generation. Multiple quarantine evidence rows
can reference one reservation. Reserve known superseded nonces and bounded
candidate tuples from incomplete quarantine evidence. Keep raw evidence and
keep activation drained wherever known nonces cannot yet be mapped to
bounded keys. A drained promotion may attach an existing reservation only to
the verified historical incarnation it already represents, after verifying
that no ownership generation references it. The trigger accepts this
attachment only from the authorized drained promotion path. That path
carries the exact reservation and incarnation through owner-only state for
the one insert. The unique FK still applies. A nonce-less legacy generation
makes no reservation. Exact refresh uses the existing reservation and
creates no nonce history row.

Every server path that can write a pending child or occupancy must consult
the fence for the launch slot and any target seat it will refresh, reuse,
move or replace. Resolve the fence owner for authorization, continuity and
conflict reporting. The primary key decides whether a new hold can acquire
both keys. These rules apply in every policy mode, including fully off.
Authentication or request validation may reject a request before it reaches
a writer. The writer requires both the fence verdict and policy permission
before it can change pending children or occupancy. An incompatible holder
or unresolved quarantine conflicts even when the request supplies no nonce
or the projection is parked or gone. Same-principal continuity still needs
the current nonce where one exists and the appropriate parent or child for
an effective binding. A claim may retire its own
predecessor only under the applicable successor and mailbox rules. It records
`superseded` and opens the replacement in one transaction. A close may
retire only the authorized exact generation.

Mint can issue an unclaimed pending child. It never reserves a seat or slot,
replaces a claimed child, or retires ownership. A pending child confers no
seat or mailbox rights. Recheck ownership at bind, including on children
minted while the slot was empty. A same-parent stale successor uses the
machine-authenticated claim path, which can retire the predecessor, revoke
its exact child and mint and bind the replacement atomically.

Inbox authorization (`off`, `report`, `enforce`) and session-key scope are
independent. The ownership and exact close gates apply in every combination.
Inbox policy still governs additional route and mail inheritance checks.
Full session-key off preserves all authenticated ownership. Cross-principal
newest-nonce-wins is never restored, for bound or unbound generations. Full
off disables new mint and bind and child admission. The same holder can
continue through the legacy route for an eligible unbound generation.
Previously bound generations are out of scope under full off and require
authorized close or restoration of eligible scope before continuation.

Anonymous legacy allocation, where already admitted, can open an
unknown-holder generation only on a free launch slot and a vacant,
mail-clear address. An anonymous request cannot continue or replace a held
or quarantined generation. An authenticated request also needs audited
operator recovery before replacing an unknown holder. Pending children,
presence and mail history alone cannot establish ownership.

## Lifecycle

| Starting state and event | Ownership changes | Binding and other effects |
| --- | --- | --- |
| Vacant or closed slot, eligible claim | Create a held generation with the authenticated holder and a fresh nonce when required. | Record an optional exact binding. Publish the seat and update claimant history in the same transaction. |
| Held, exact eligible refresh | Keep holder, generation, tuple and disposition. | Refresh activity. First binding on the same generation may add parent and child IDs after proving ownership and nonce. |
| Held, eligible same-principal successor claim or reseat | Mark the predecessor `superseded` and insert the replacement atomically. | Revoke the old exact child. Park the old address if it has open mail. Preserve the mailbox fence and nonce history. |
| Held, authorized exact death | Set `certified_dead`, free both keys and record the trusted generation event. Retain holder and tuple. | End the binding and revoke the exact child. Retire only this incarnation's heartbeat. Keep the seat as a dead projection until eligible reuse or release. |
| Held or certified dead, authorized exact release | Set `released` with actor and event. Free the generation's keys if held. Retain holder, tuple and nonce history. | End the binding, revoke the exact child and delete the exact seat projection. Stamp presence only if the address and nonce fences pass. Keep claimant history. |
| Held, legacy death stamp without a trusted close | Keep the generation held. | Treat the stamp as diagnostic. It cannot qualify a new incarnation or trigger mail or presence retirement. |
| Held, parent leaves scope | Keep the generation held. | Derive `out_of_scope` from the original parent and slot. Block continuation while out of scope. |
| Held, parent returns to scope | Keep the same holder and generation. | Reevaluate binding. An inactive or pruned child stays unusable. An eligible original parent can recover through claim under the ordinary continuation rules. |

Timeout, sweep, farewell, principal deactivation, key expiry and revocation
cannot close ownership. An inactive or missing parent leaves a held
generation blocked pending operator recovery. Parent rotation keeps the parent
ID and holder but deactivates the old child. Scope changes themselves require
no row rewrite. A trusted close frees the ownership slot even if a dead or
parked projection remains. Open mail can still keep the address parked.

## Who may close an occupancy

Apply this authorization under the transaction locks in all three modes.
Use the revalidated principal UUID, current active credential and namespace
write permission. For a bound occupancy, allow the original parent machine
key belonging to the holder, or the exact claimed child on its own tuple.
Parent close authorization survives a selector removal, since that change
disables child admission and leaves the parent machine credential usable.
A child that cannot authenticate under current policy cannot file a close.
For an unbound occupancy with an established holder, allow that holder's
authenticated machine credential. An explicit audited operator recovery
path may close either kind after independently verifying identity and death
or authorized release, including when original credentials are unavailable.
Ordinary admin status and namespace write alone confer no close authority on
the ordinary endpoint. Start with holder/parent/child and explicit operator
recovery. Add a distinct launcher certifier later only with a server-side,
per-generation delegation from an authorized grant.

| Inbox mode | Unauthorized or ambiguous death or release | Authorized exact close |
| --- | --- | --- |
| Off | Refuse ownership transition. Legacy testimony may be recorded as diagnostic evidence only. | Commit the exact transition. |
| Report | Record the refusal reason and refuse the transition. Diagnostic testimony has no ownership, liveness, or mail-cursor effects. | Commit the exact transition. |
| Enforce | Refuse the transition and apply existing namespace and route restrictions. | Commit the exact transition when all restrictions pass. |

Death requires direct testimony from an authorized certifier who observed
termination, including a process certifying its own exit. Apply the existing
incarnation-time sanity check against when the generation opened. Release
requires an authorized relinquishment or an operator-observed stop.
Inferred cleanup and generic testimony remain advisory. Replaying a close
against the same closed generation is idempotent. A stale close for an
earlier generation leaves the successor and its presence untouched.

For either close, resolve namespace and project and match the **stored
project, granted seat, stable session key and exact nonce**, with generation
identity checked before writing. A claim-retired generation cannot certify
its successor's death. Key-only, seat-only or nonce-less testimony
cannot close a protected occupancy. Approve legacy rows with no nonce only
through audited operator recovery against a locked generation and reviewed
row identity. There is no child revocation against a null nonce. Legacy
multi-row release must process every independently authorized exact match,
with a per-row seat fence and per-row presence cleanup. A multi-seat
launcher can explicitly enumerate its exact tuples or send one request per
seat. Preserve the existing single-seat response for single-target clients.
Move a client from key-only release to exact enumeration before enabling
the new behavior for it.

Use the same revocation predicate as
[`revoke_displaced_session_key`](../../server/db.py#L584): referenced child
ID, active session kind, bound project, bound seat, bound session key and
bound nonce. An ended generation may keep historical IDs while its binding
is ineffective. Disagreement between a seat projection and the credential
tuple leaves the unrelated credential untouched and raises an operator
diagnostic. Only the authorized exact event can close the ownership record.
Revocation for credential administration or expiry remains a credential
operation and confers no permission to close a seat. Death-driven mail and
lane updates use the trusted event for the exact generation as authority.

Write the trusted death event in the close transaction, keyed by the
server-generated generation ID, with the authorized actor, event time and
exact tuple. Keep pre-cutover `death_scope` records under their legacy
`death/<session_key>` key (or `death/<seat>|<died_at>` when no key was supplied).
Retain new untrusted testimony only as diagnostic evidence keyed by
`(namespace, reported_project, server_generated_report_id)`. Reported seat,
stable key and nonce are evidence fields. Diagnostic writes cannot stamp the
seat, mutate presence or advance a lane cursor.

`address_register`, `allocation_decision` and `_cert_is_for_this_occupant`,
`roster_directory`, `roster_list` (including `_death_by_seat`),
`recipient_liveness`, `_session_occupancy_live`, and
`inbox_autoresolve_dead_seats`, `climb_pass`, `sweep_pass` and
`_apply_lane_inheritance` use only the trusted event matched to the exact
generation and tuple when deriving death. All death readers ignore
key-keyed certificates, farewell observations and untrusted or legacy
projection stamps for this purpose. An event for a prior incarnation supplies
no death verdict for a successor at the same address or slot. Mail autoresolution
keeps any address protected by a held or quarantined fence.

## Writers and transaction order

Use READ COMMITTED. The [accepted spelling registry](spelling-registry.md#writers-and-transaction-order)
governs both designs' shared writers and locks. The table gives its lock
order with ownership and fence rows inserted after principal and parent-key
locks and before the credential prelock. The fence primary key arbitrates
empty-slot and empty-seat races. Remove the existing session and
session-credential project advisories from the lifecycle paths once fences
are active. Retain the sibling's scoped rewrite and coordination locks
where still required.

Inventory all keys and row identities before locking, including OLD and
NEW spellings, predecessor keys, child rows and seat mail addresses. Use
the registry's protected preparation statement before downstream locks.
Revalidate from fresh reads under the applicable locks. If the inventory
expands or changes after waiting, including discovery of another child to
prelock, roll back and replan. Paths that start downstream finish there.

| Phase | Lock class | Acquisition and scope |
| --- | --- | --- |
| 1 | Spelling advisories and registry rows | Take sorted spelling advisories for ownership and route keys, then lock registry rows for ownership writes in bytewise order. Hold both through commit. |
| 2 | Scoped dependencies | Take applicable scoped reference locks for rewrites and route dependencies, then any binding-project and session-slot coordination advisories still required by a sibling writer. A project partition lock, where required, follows spelling and scoped reference preparation and precedes its project rows. |
| 3 | Principal and parent-key rows | Lock by primary key within each table. Use `FOR NO KEY UPDATE` for principal serialization where credential admission or quota requires it. Identify the child and parent by preliminary read and revalidate under the ordered locks. |
| 4 | Durable ownership and fence rows | Resolve fence owners. Lock existing ownership rows by generation ID, then participating fence rows by fence key, including both predecessor keys for a successor and any quarantine fences. Claim and close take write locks. Mint and watcher admission can share-lock held rows and fences. Unresolved quarantine stays fixed while serving. Drained maintenance locks quarantine evidence after its fences. |
| 5 | Credential prelock | Lock affected child keys in key ID order, including every exact child that a seat mutation will revoke. Complete this phase before seat advisories, source tuples or projection DML. Revalidate credential activity, generation, nonce and effective selectors before applying changes. |
| 6 | Seat advisories | Take required seat advisories sorted and deduplicated by actual lock ID. These coordinate with mail writers on parking, inheritance and seat-scoped mail authorization. |
| 7 | Source tuples | Lock seat projections in stable row identity order, then claimant history and seat homes, presence and watchers, generation death records, lane cursors and inbox rows. Sort identities within each group. Reserve needed history rows before projection DML can upsert them. Append audit records at the triggering operation with FK checks compatible with phase 3 locks. |

Claim inserts a replacement held row and acquires both fences in phase 4.
A successor uses the in-place fence handoff described above. Complete
validation under the later locks before publishing any effects. A failed
check rolls back the whole transaction, including fence changes. On a fence
primary key conflict, restart
allocation or classify the conflict from a fresh transaction. Never turn a
conflict into a holder overwrite. For batch close, collect all required
rows before mutating any of them. Retry PostgreSQL deadlock or serialization
failures from a fresh transaction with bounded retries. Return credentials
and receipts only after commit.

### Inventory checked against the baseline

Phase numbers refer to the single lock order above. Skip a phase only
when it has no participating locks for that transaction. Apply the same
phases in every Inbox mode. Audit appends run at the triggering operation.

| Writer | Baseline lock or write | Phases and constraints |
| --- | --- | --- |
| [`session_credentials.issue`](../../server/services/session_credentials.py) and `prepare_session_mint` | Takes the credential project advisory lock, then locks principal and request key. `prepare_session_mint` can lock seat names and occupancy and advance a stale projection nonce. Pending replacement updates children and writes audit. | 3–5. Hold the principal lock across quota and pending replacement. `prepare_session_mint` checks the slot fence and its owner in phase 4 even for nonce-less mint. Direct mint writes only pending children and audit. It never reserves occupancy or runs a stale takeover. |
| `seat_claim`, including assigned grant, legacy claim, runtime reseat and `_refresh_bound_claim` | Takes project or session advisories and can lock the calling child before projection, or acquire seat mail locks during allocation. Refresh writes the seat `last_used_at` and calls `_supersede_presence_exit`. | 1–7 as applicable to every claim mode. Validate the exact active child and nonce before any refresh shortcut. The project-root census upsert can remain an independent observation. |
| `_try_insert` and `_try_takeover` | `_try_insert` inserts a projection with conflict handling. `_try_takeover` updates a projection under its idle timestamp predicate. | Validate in phase 4 and write projections in phase 7. Require the durable grant and both fences before inserting or replacing the exact projection. Projection vacancy and idle timestamps cannot establish a grant. Any displacement trigger uses credentials prelocked in phase 5 by the caller. |
| `finish_grant` and `_retire_session_occupancy` | Reads open mail, then strips or deletes old projections. Projection DML can fire displacement revocation. `finish_grant` also calls `_supersede_presence_exit`. | Write in phase 7 with the caller's locks held, including the phase 5 credential prelock. Publish or retire only the validated projections and update their associated history and presence. `finish_grant` may clear predecessor exit observations. Park an exact retired address when open mail requires it. The phase 4 claim transition is the authority for retirement. |
| [`session_credentials.bind`](../../server/services/session_credentials.py) | Updates seat metadata first, marks the pending child claimed second, then inserts audit. The caller may already hold the child lock. | Runs inside claim with its locks held and participates in phases 4, 5 and 7. Verify both fences belong to the exact held generation. Recheck holder, projection tuple, parent, child state, expiry and nonce. Update the ownership binding, exact projection and pending child together. A failed child update rolls back the grant. |
| `death_certify` and `seat_release` | Death locks bound projections, may update the child, upserts a death-scope row keyed by the stable key, stamps the seat, removes presence and reads/updates or inserts a lane cursor. Release deletes projections and then updates presence. | 1–7 as applicable, with phase 6 covering every affected seat advisory and phase 4 covering the exact generations and their fences. Persist a trusted death event by generation. Only that event authorizes death stamps and cursor consequences. Keep diagnostic report IDs out of lane cursors. In phase 7 upsert the cursor shell on the full lane identity and lock it before reading and merging IDs, including when no cursor exists yet. Claim's `_apply_lane_inheritance` takes the same cursor lock before inbox writes and the cursor's applied update. Keep these effects in the lifecycle transaction. |
| `_supersede_presence_exit` | Voids predecessor exit evidence at the address granted by `finish_grant` or `_refresh_bound_claim`. | Phase 7 with the caller's mail and ownership locks held. Check the exact granted generation and nonce before updating presence. Voiding an observation conveys no close authority. |
| `_stamp_presence_released` and `_remove_presence_session` | Update JSON on the address row. The stamp checks projection absence and, when available, incarnation evidence. Removal keys by nonce and optionally death time. | Phase 7 with the caller's locks held. Recheck address and nonce before stamping and remove only the named heartbeat. |
| `sweep_idle_seats` | Selects idle projections and calls `seat_release` with inferred evidence. | 1–7 as applicable, including the exact ownership and fences in phase 4 and any credential prelock in phase 5. Replace the release call with projection-only cleanup. Recheck idle status and exact closed generation under lock, including any current fence on its seat or slot. Skip held, quarantined and unidentified projections. Sweep cannot close ownership, free fences, revoke credentials or advance mail cursors. |
| [`memory_service`](../../server/services/memory_service.py) `presence_update`, `presence_watcher_beat` and seat heartbeat | `presence_update` updates seat `last_used_at` before locking presence. `presence_watcher_beat` writes presence first and later touches the seat in a separate statement. | 4, 6, 7 for grant-linked writes, and 3 or 5 when revalidating a principal or credential. Move the watcher refresh into one transaction. Match the exact held generation and fences under lock before touching the seat or writing a grant-linked beat. An unfenced observation uses phase 7 alone and cannot touch seat `last_used_at`. Late beats cannot restore closed ownership or refresh a successor. |
| `presence_farewell` | Can take a seat advisory lock and update presence exit metadata. | 6 and 7 for an observation only. Use phases 3–5 and 7 for any principal, credential, occupancy or projection checks that authorize an exact grant-linked stamp. Revalidate the reported incarnation before modifying its presence. Farewell is never a close path and conveys no trusted death authority. |
| `inbox_autoresolve_dead_seats` | Reads flat-address mail, registry and presence in a repeatable-read transaction, then resolves eligible inbox rows. | 4, 6, 7. Take the mail locks for affected addresses in phase 6 and recheck eligibility and open status under lock. Refuse to drain an address with a held or quarantine fence, including a slot fence protecting that occupant or a seat fence without a projection. For a flat address, check every project that can protect it. Ignore key-keyed certificates and untrusted stamps. Use only trusted exact-generation events for death decisions and preserve the ordinary mail eligibility filters. |
| `climb_pass` and `sweep_pass` | Read inbox candidates and an address-register snapshot. Climb moves unhandled asks up one level on death or lane dormancy. Sweep resolves eligible deep chatter on death or epoch expiry. | 4, 6, 7 for mail-only work, with phases 1–7 as applicable for guarded seat changes. Lock ownership and seat/slot fences in phase 4, including all plausible projects for flat addresses. Take source and climb destination seat advisories in phase 6. Lock projections and revalidate inbox status, occupant, trusted death and the applicable handled, dormancy or age gates in the same transaction as the write. Restart if the address or lock set changes. A held or quarantined source blocks death-driven climb or drain, even when a projection is missing. Farewell supplies no death authority. Keep the independent lane-dormancy and age paths subject to their existing policy and the same ordered locking. |
| [`watch_claim`](../../server/services/watch_claim.py), watch beat and watch release | Non-exempt claim uses `FOR SHARE` on the seat projection before inserting or replacing a watcher row. Exempt shared-watch coalescing touches watcher rows directly. | 4 and 7 for grant-linked admission, with phases 3, 5 and 6 where mail coordination or credential admission participates. Share-lock the exact held ownership, fences and projection and recheck the nonce before writing the watch row. Exempt paths and watch-only beats or releases can stay in phase 7. |
| Key issue, rotation, revocation, principal changes and credential janitor | Principal administration locks principal or machine-key rows before child updates. The janitor updates or prunes children in batches. Authentication usage touches a key independently. | 3 and 5 as applicable. A janitor batch can use phase 5 alone with audit. Finish auth usage writes before entering lifecycle operations. Hard principal deletion and bulk parent cleanup run under a maintenance drain. |
| [`project_partition.lock_project_write`](../../server/services/project_partition.py) | The project partition helper locks the namespace, key, project and user ID before project memory rows. | Project data only. Apply phases 1 and 2 where changing a route reservation or scoped reference, then lock the data rows in phase 7. |
| `admin_service.update_memory` | Can edit the identity and scope of an existing tuple. | Refuse generic edits entering or leaving death or lane scope, or editing rows already in those scopes. For authorized seat edits, inventory OLD and NEW, prepare every affected spelling and take applicable locks in phases 1–7. Recheck the edit under lock. Tags-only seat edits use ordinary phase 7 row locks when the actual edit leaves guarded fields intact. |
| `memory_service.memory_set` and `memory_service.memory_forget` | Generic upsert or delete can target protocol rows. | Refuse generic writes at seat, death and lane scopes. An authorized internal service path that reaches a guarded seat write takes applicable locks in phases 1–7 and uses the shared trigger, including for an upsert UPDATE or a live-seat DELETE. Generic data writes use applicable route and reference preparation and row locks. |
| `admin_service.bulk_delete` and `admin_service.cleanup_expired` | Batch predicates can include seat projections and other protocol rows. | Refuse explicit death or lane deletes and exclude those scopes from broad delete and expiry scans. For authorized seat deletes, inventory the planned IDs, OLD seats, owners and affected reservations before locking. Take applicable locks in phases 1–7, then recheck the predicate and guarded identities under row lock. Replan a changed guarded set. The trigger drops the live claim, preserves the durable claimant and applies the exact credential fence. Removing a projection leaves durable occupancy and its fences intact. |
| [`address_roles.assign`](../../server/services/address_roles.py) and `unassign` | Assignment takes `FOR UPDATE` on the role before upsert and history updates. Unassign deletes the role before updating history. | Outside lifecycle phases. Lock the role before role history. Lifecycle checks may read role mappings without row locks. Roles confer no authority to close and a role transaction never calls ownership or credential mutation. |
| [Project relabel and reverse](../../server/services/project_alias.py) and [principal rename](../../server/services/principal_rename.py) | Relabel locks and moves memory rows. Principal rename takes broad table locks, including roles. | Follow spelling registry preparation and scoped rewrite locking. Drain for a writer-epoch alias change, fence rekey or durable-only repair. Reject alias changes that collapse distinct held or quarantined fences and forbid moving a held tuple to a different stored project. Principal UUIDs stay stable. |
| `seat_homes.record_grant` | Inserts a home reservation on a grant or refresh. | The outer claim prepares the granted spelling in phase 1, including a legacy grant with session keys off. Recheck home eligibility under that advisory, then validate the held route lock before taking the phase 7 home row lock. |
| `seat_homes._merge_family` | Takes a seat advisory before moving or deleting projections and directly updates claimant history. | Seat and home maintenance only. Death and lane rows are outside this operation. Prepare the family, home reservations and owners in phase 1 and take applicable downstream locks through phase 7, including ownership and fences, revoked credentials and seat advisories. Pass the protected merge plan to the shared live-seat trigger, including on a no-op live tuple UPDATE. Recheck the family under lock, refuse conflicting durable UUIDs, preserve the compatible claimant and combine mail blocks. Retain the held-tuple guard and drain for any alias or fence rekey. |
| [`db.py` startup `INSERT INTO seat_claimants`](../../server/db.py) | Upserts claimant history from marked projections in the startup DDL transaction. | Move the claimant import to drained migration. Projection and history rows are phase 7. DDL, backfill, restore and durable-only repair require a drain. |
| Shared spelling-registry live-seat trigger | Projects live and durable claimant changes and applies displacement revocation. | Executes at phase 7 DML with preparation and downstream locks already held, including phase 5 for any exact child to revoke and phase 6 for concurrent history upserts. Projection writes cannot retire ownership. |
| `audit_session_key_deactivation` and `preserve_sender_binding` triggers | Child deactivation reads principal and parent names and appends an audit row with principal FKs. The sender trigger rewrites `NEW.metadata` from `OLD` on the already locked memory row. | The audit trigger's principal FK key-share checks are compatible with non-key principal row updates in phase 3. Keep name reads ordinary and FK-changing principal maintenance drained. Sender binding takes no additional row locks. Mail mutations participate in phases 6 and 7 where coordination is required. |

### Existing lifecycle triggers

The sole replacement for `remember_seat_claimant` is the accepted
[spelling-registry live-seat trigger](spelling-registry.md#writers-and-transaction-order).
It classifies OLD and NEW independently and projects claimant changes under
the registry's preparation and durable claimant rules. Put occupancy logic in
the single occupancy trigger on this design's ownership table. The shared
live-seat trigger is the only all-events seat trigger on `memories`.

Move the existing `revoke_displaced_session_key` behavior into that shared
projection function. INSERT has no departing binding. On DELETE or UPDATE
with departing or changed seat membership, identity or binding, check the
exact OLD reference and deactivate only the matching child prelocked in
phase 5. An UPDATE that preserves the exact binding has no revocation
effect. The function verifies preparation before projection writes and
cannot acquire an earlier lock from a source tuple.

Declare `audit_session_key_deactivation` as row-level
`INSERT OR UPDATE OR DELETE` with no column list or `WHEN` clause.

- `audit_session_key_deactivation` runs BEFORE on `principal_keys`.
  INSERT and DELETE have no active-to-inactive transition. An UPDATE from
  an active session child to inactive sets the deactivation timestamp and
  appends one audit record using the locked credential identity, actor
  and reason. Pruning and unchanged activity produce no deactivation audit.

**Concurrency.** The fence primary key arbitrates the first insertion across
principals, including different slots competing for one seat. Held generations
and their fence rows serialize refresh, replacement and close. Revalidate
after waits. A mint that sees an empty slot fence can still return a pending
child when a concurrent claim takes the slot. The empty-fence read is the
mint decision point and reserves nothing. Bind rechecks the fences and must
acquire or validate both for the held generation before the child becomes
usable. The same-principal quota and
pending key rules are serialized by the principal row. A stale heartbeat
must match the still-held generation under lock. Mail and observation
writers finish without asking for earlier-phase locks. Use a single
selector and alias snapshot per writer epoch. Drain in-flight writers for
policy, alias and schema changes before activating the new snapshot. Rekey
affected fences, nonce reservations and their references atomically under
the drain for a permitted alias change. Reject collisions between distinct
nonce reservations before activating the alias map. Preserve the underlying
generation's stored tuple.

## Audit, migration and rollback

Expect a mix of legacy rows with a name, UUID, both or neither, rows with a
parent marker but no active child, dead-looking rows with the old marker,
and multiple seat rows for one slot. A parked name may have claimant history
but no current session key. A released seat may have only claimant history
and presence. Neither history nor presence by itself proves a held generation
or an authorized close. Claimed children may have lost their projection, and
pending children have no granted seat. Production counts are an input to the
cutover decision.

Run this read-only census first on a production-shaped snapshot or through a
read-only production connection. Replace the namespace placeholder. The query
compares key IDs as text so malformed historical metadata is counted without a
cast failure. It emits counts only. Review the configured selector match for
each recorded parent and slot separately using the proposed policy and the
same snapshot, including current aliases and proposed changes.
The second report counts claimant-history names without seat projections,
including those parked by open mail at the same seat and project. For the
bare inbox addresses in this report, use the mail row's stored recipient
project when available and the seat home for flat mail without a project.
A row with neither attribution does not establish project-specific parking
in this census. The serving mail guard still protects flat legacy mail.
The report also counts presence rows without a seat projection, nonce-bearing
heartbeat entries without an exact matching projection, and legacy death
certificates. These joins use stored identities (`user_id` carries the
project for presence). The alias report follows the
snapshot's full project alias chains and counts duplicate groups and their
members when different stored projects resolve to the same project. Apply the
same calculation to any proposed alias map without changing the database.
Treat alias cycles as unresolved.

```sql
BEGIN ISOLATION LEVEL REPEATABLE READ READ ONLY;

WITH seat AS (
    SELECT m.*, substr(key, 6) AS seat_name,
           nullif(metadata->>'session_key', '') AS slot,
           nullif(metadata->>'session_nonce', '') AS nonce,
           nullif(metadata->>'claimant_principal_id', '') AS holder_id,
           nullif(metadata->>'claimant_principal', '') AS holder_name,
           nullif(metadata->>'session_parent_key_id', '') AS parent_id,
           nullif(metadata->>'session_credential_id', '') AS child_id
    FROM memories m
    WHERE namespace = '<primary-namespace>'
      AND scope = 'seat' AND user_id = 'global' AND key LIKE 'seat/%'
), census AS (
    SELECT CASE
               WHEN s.slot IS NULL THEN 'no current slot recorded'
               WHEN s.project IS NULL THEN 'missing stored project'
               WHEN s.holder_id IS NOT NULL AND (
                   p.id IS NULL OR (pn.id IS NOT NULL AND pn.id <> p.id)
               ) THEN 'holder ID unresolved or conflicts'
               WHEN p.id IS NOT NULL THEN 'holder ID resolves'
               WHEN pn.id IS NOT NULL THEN 'name-only holder resolves'
               ELSE 'unknown holder'
           END AS holder,
           CASE
               WHEN s.parent_id IS NULL AND s.child_id IS NULL THEN 'unbound'
               WHEN parent.id IS NULL THEN 'parent absent or malformed'
               WHEN NOT parent.active THEN 'parent inactive'
               WHEN s.child_id IS NULL THEN 'parent marker only'
               WHEN child.id IS NULL THEN 'child absent or malformed'
               WHEN (child.bound_project, child.bound_seat,
                     child.bound_session_key, child.bound_nonce)
                     IS DISTINCT FROM (s.project, s.seat_name, s.slot, s.nonce)
                 OR child.parent_key_id IS DISTINCT FROM parent.id
                 OR child.principal_id IS DISTINCT FROM parent.principal_id
                 OR coalesce(p.id, pn.id) IS DISTINCT FROM parent.principal_id
                 THEN 'binding mismatch or holder unresolved'
               WHEN NOT child.active THEN 'exact inactive child'
               WHEN child.claimed_at IS NULL THEN 'referenced pending child'
               ELSE 'exact active claimed child'
           END AS binding,
           s.nonce IS NULL AS nonce_missing,
           coalesce(s.metadata->>'death_certified' = 'true', false) AS legacy_death,
           s.slot IS NOT NULL AND
               count(*) OVER (PARTITION BY s.project, s.slot) > 1 AS shared_slot
    FROM seat s
    LEFT JOIN principals p ON p.id::text = s.holder_id
    LEFT JOIN principals pn ON pn.name = s.holder_name
    LEFT JOIN principal_keys parent ON parent.id::text = s.parent_id
                                   AND parent.kind = 'machine'
    LEFT JOIN principal_keys child ON child.id::text = s.child_id
                                  AND child.kind = 'session'
)
SELECT holder, binding, nonce_missing, legacy_death, shared_slot, count(*)
FROM census
GROUP BY 1, 2, 3, 4, 5
ORDER BY 1, 2, 3, 4, 5;

SELECT count(*) FILTER (WHERE k.claimed_at IS NULL) AS active_pending,
       count(*) FILTER (
           WHERE k.claimed_at IS NOT NULL AND NOT EXISTS (
               SELECT 1 FROM memories s
               WHERE s.namespace = '<primary-namespace>'
                 AND s.scope = 'seat' AND s.user_id = 'global'
                 AND s.key = 'seat/' || k.bound_seat
                 AND s.project = k.bound_project
                 AND s.metadata->>'session_key' = k.bound_session_key
                 AND s.metadata->>'session_nonce' = k.bound_nonce
                 AND s.metadata->>'session_credential_id' = k.id::text
           )
       ) AS active_claimed_without_exact_projection
FROM principal_keys k WHERE k.kind = 'session' AND k.active;

WITH seat AS (
    SELECT namespace, project, substr(key, 6) AS seat_name,
           nullif(metadata->>'session_nonce', '') AS nonce
    FROM memories
    WHERE namespace = '<primary-namespace>'
      AND scope = 'seat' AND user_id = 'global' AND key LIKE 'seat/%'
), claimant_only AS (
    SELECT c.namespace, c.project, c.seat
    FROM seat_claimants c
    WHERE c.namespace = '<primary-namespace>'
      AND NOT EXISTS (
          SELECT 1 FROM seat s
          WHERE (s.namespace, s.project, s.seat_name) =
                (c.namespace, c.project, c.seat)
      )
), presence AS (
    SELECT namespace, user_id AS project, substr(key, 10) AS seat_name,
           CASE WHEN jsonb_typeof(metadata->'sessions') = 'object'
                THEN metadata->'sessions' ELSE '{}'::jsonb END AS sessions
    FROM memories
    WHERE namespace = '<primary-namespace>'
      AND scope = 'presence' AND key LIKE 'presence/%'
)
SELECT 'claimant history without a seat projection' AS category, count(*)
FROM claimant_only
UNION ALL
SELECT 'claimant history without a seat projection, parked by open mail', count(*)
FROM claimant_only c
WHERE EXISTS (
    SELECT 1 FROM memories m
    LEFT JOIN seat_homes h ON (h.namespace, h.seat) = (m.namespace, m.user_id)
    WHERE m.scope = 'inbox'
      AND (m.namespace, coalesce(m.project, h.project), m.user_id) =
          (c.namespace, c.project, c.seat)
      AND coalesce((m.metadata->>'archived')::boolean, false) = false
      AND coalesce(m.metadata->>'status', 'open') = 'open'
)
UNION ALL
SELECT 'presence rows without a seat projection', count(*)
FROM presence p
WHERE NOT EXISTS (
    SELECT 1 FROM seat s
    WHERE (s.namespace, s.project, s.seat_name) =
          (p.namespace, p.project, p.seat_name)
)
UNION ALL
SELECT 'presence heartbeat nonces without an exact seat projection', count(*)
FROM presence p
CROSS JOIN LATERAL jsonb_object_keys(p.sessions) AS heartbeat(nonce)
WHERE NOT EXISTS (
    SELECT 1 FROM seat s
    WHERE (s.namespace, s.project, s.seat_name, s.nonce) =
          (p.namespace, p.project, p.seat_name, heartbeat.nonce)
)
UNION ALL
SELECT 'legacy death_scope certificates', count(*)
FROM memories
WHERE namespace = '<primary-namespace>' AND scope = 'death';

WITH RECURSIVE seat AS (
    SELECT project AS stored_project, substr(key, 6) AS seat_name,
           nullif(metadata->>'session_key', '') AS slot
    FROM memories
    WHERE namespace = '<primary-namespace>' AND project IS NOT NULL
      AND scope = 'seat' AND user_id = 'global' AND key LIKE 'seat/%'
), walk AS (
    SELECT DISTINCT stored_project, lower(btrim(stored_project)) AS project,
           ARRAY[lower(btrim(stored_project))] AS path, false AS cycle
    FROM seat
    UNION ALL
    SELECT w.stored_project, a.new_name, w.path || a.new_name,
           a.new_name = ANY(w.path)
    FROM walk w JOIN project_aliases a ON a.old_name = w.project
    WHERE NOT w.cycle
), candidate_keys AS (
    SELECT s.stored_project, w.project, k.kind, k.value
    FROM seat s JOIN walk w USING (stored_project)
    CROSS JOIN LATERAL (VALUES ('seat', s.seat_name), ('session_key', s.slot))
        AS k(kind, value)
    WHERE k.value IS NOT NULL AND NOT w.cycle
      AND NOT EXISTS (SELECT 1 FROM project_aliases a WHERE a.old_name = w.project)
), duplicates AS (
    SELECT kind, count(*) AS members
    FROM candidate_keys
    GROUP BY project, kind, value
    HAVING count(DISTINCT stored_project) > 1
)
SELECT kinds.kind, count(d.kind) AS alias_collapsed_groups,
       coalesce(sum(d.members), 0) AS group_members
FROM (VALUES ('seat'), ('session_key')) AS kinds(kind)
LEFT JOIN duplicates d USING (kind)
GROUP BY kinds.kind
UNION ALL
SELECT 'alias cycle', count(DISTINCT stored_project), NULL
FROM walk WHERE cycle;

ROLLBACK;
```

Backfill additively with the old metadata intact. Take a recovery snapshot
and reconcile counts under a writer drain. For each current seat generation,
prefer the stable claimant UUID after checking any resolved name for
conflict. Import a name-only holder only when evidence ties that name to the
original account. Copy parent and child IDs and available superseded nonce
history. Flag orphan claimed children and unresolved bindings for review.
Pending children, retained mail and presence alone do not establish ownership.

Import every member of a duplicate seat or slot group into quarantine
history, including duplicates revealed by alias resolution and records that
agree on the holder. Also quarantine unresolved holders, conflicting metadata
and incomplete or ambiguous occupancy tuples. Group records connected by
any shared seat or slot key. Insert one fence row per distinct known key
for the group, including bounded candidate keys for an ambiguous record.
The group owns those rows even when there is no held generation. Mint reads
the same slot fence and refuses without writing a pending child. A held insert
against any of the group's keys fails on the fence primary key. If the
affected partition or candidate keys cannot be bounded reliably, hold
activation for the affected namespace until an operator establishes those
keys. A parked address with only mailbox history keeps its mailbox fence.
Evidence of unresolved occupancy at a parked address also creates a
quarantine fence.

Reconcile a quarantine group in one audited maintenance transaction while
affected writers are drained. Lock the group's fence and evidence rows and
any held generations linked by the evidence under review, in the common
order. Review authoritative launch and identity records for each exact tuple.
Record a trusted close for each verified ended incarnation, with actor,
evidence and disposition. Promote a verified live incarnation only if its
complete tuple and holder are established and competing rows on both keys
have been reconciled. Release the group's fence rows only for keys with no
unresolved competing evidence. For a verified live incarnation, release its
two reconciled keys and acquire both for its held generation through the
INSERT branch of the occupancy trigger in the same transaction. Attach
the existing nonce reservation to that verified incarnation through the
drained promotion path.
Preserve every historical ID and nonce and repair only the verified
projection and exact child.
Operator recovery must never choose a winner by recency, collapse different
incarnations into one row, or discard conflicting evidence.

A legacy death flag, exact-nonce stamp or inactive child does not establish a
trusted close. Import a resolved, non-duplicate old generation with this
evidence as held. Keep an ambiguous one quarantined. Have an authorized
certifier re-certify the exact tuple or have an operator verify authoritative
launch records and record an audited close. A legacy certifier name and
deactivation reason are corroboration. Missing historical nonce or date
requires audited operator recovery.

Under the cutover drain, reconcile the final projection delta and switch
every writer to the same ownership and selector policy. Install the fence
primary key, owner check and FKs, nonce-history uniqueness, the held-tuple
CHECK, the all-events triggers and role restrictions before serving resumes.
Backfill and serving writes use the same database constraints. As the actual runtime role,
verify the effective table and column privileges, owner separation,
inability to assume maintenance, and restricted execution of definer
functions before lifting the drain.

Before enabling new transitions, rollback is a drained return to the
previous writer using the untouched legacy projection. After activation,
prefer a forward rollback build that stops mint/bind and retains the
ownership guard, exact close authorization and all committed state. Do not
reactivate any revoked credential or synthesize ownership from the old
projection. A binary downgrade to a writer that ignores ownership requires
a separate operator decision and offline reconciliation of all post-cutover
transitions. Restoring a pre-cutover database would discard those writes.

## Acceptance matrix

Principal A holds the target slot or seat in the held-state fixtures.
B is a different authenticated principal with otherwise sufficient
permissions. Each cell gives the result for **fresh nonce present / nonce
absent**. Test exact old nonces separately. For mint, use an eligible machine
parent. For bound claim, use otherwise eligible credentials. Test legacy
claim with session keys on for other callers and B outside scope. Certify
and release through each Inbox mode, then exercise every attempt mode.
Certified-dead and released columns use mail-clear fixtures only. See the
parked-with-open-mail cases below for an address with mail after close.

- **H** means A's held ownership causes refusal. Assert zero changes to
  occupancy, binding, credentials, presence and mail.
- **Q** means an unresolved quarantine fence causes refusal with the same
  zero changes.
- **P** means mint may issue a pending child. The child must still claim
  with a fresh nonce and pass the ownership gate.
- **G** means claim may grant a new generation, subject to route, allocation
  and mailbox gates. Binding requires a fresh nonce.
- **N** means refuse because binding requires a nonce.
- **M** means the ordinary allocation keeps the open-mail address parked.
  An alternate mail-clear seat can be chosen if the route allows fallback.
- **A** means anonymous legacy allocation is eligible only if the route
  admits it and the candidate is vacant and mail-clear. It records an
  unknown holder.
- **O** means refuse the incumbent's own continuation until authorized close
  or scope restoration. Assert the same zero changes as for **H**.
- **F** means refresh the exact bound generation after verifying its binding
  and incumbent nonce.
- **R** means refresh the exact unbound generation via the legacy route.
  Both refresh outcomes preserve the holder, tuple, disposition, nonce
  reservation and both fences.

| Inbox mode | B's path, session keys on | Live bound | Live unbound | Legacy death stamp, held | Certified dead | Released | Parent out of scope, held |
| --- | --- | --- | --- | --- | --- | --- | --- |
| Off | Mint | H/H | H/H | H/H | P/P | P/P | H/H |
| Off | Binding claim | H/H | H/H | H/H | G/N | G/N | H/H |
| Off | Legacy claim | H/H | H/H | H/H | G/G | G/G | H/H |
| Report | Mint | H/H | H/H | H/H | P/P | P/P | H/H |
| Report | Binding claim | H/H | H/H | H/H | G/N | G/N | H/H |
| Report | Legacy claim | H/H | H/H | H/H | G/G | G/G | H/H |
| Enforce | Mint | H/H | H/H | H/H | P/P | P/P | H/H |
| Enforce | Binding claim | H/H | H/H | H/H | G/N | G/N | H/H |
| Enforce | Legacy claim | H/H | H/H | H/H | G/G | G/G | H/H |

Run each row below in **all three Inbox modes**. The parked fixture uses
ordinary allocation and open mail for an earlier holder. Test any separately
authorized inheritance path under its existing mail policy and the same
ownership fence.

| Session-key policy | Caller and path | Fixture | Expected |
| --- | --- | --- | --- |
| On | B mint | Slot free, former address parked with open mail | P/P. Mint has no target seat and confers no rights to that address. |
| On | B binding claim | Ordinary allocation targets a parked address with open mail | M/N |
| On or fully off | B legacy claim | Ordinary allocation targets a parked address with open mail | M/M |
| On or fully off | B legacy claim | Parked projection or missing projection, durable holder A still held | H/H |
| On or fully off | Anonymous legacy claim | A holds, including a held legacy death stamp | H/H |
| On or fully off | Anonymous legacy claim | Vacant slot and vacant address | A/A where admitted, otherwise route refusal. |
| On or fully off | Anonymous legacy claim | Earlier holder closed, address still parked with open mail | M/M |
| On | B mint or binding claim | Quarantine fence for the requested slot or binding target | Q/Q |
| On or fully off | B legacy claim | Quarantine fence for the slot or target seat | Q/Q |
| On or fully off | A's own legacy claim | A's held generation was bound and its parent is out of scope | O/O |
| Fully off | B legacy claim | Previously bound or unbound A still held | H/H |
| Fully off | B legacy claim | Trusted close and mail-clear target | G/G |

For A's continuation tests below, use the otherwise eligible original
machine parent for claims. For exact refresh, exercise the incumbent nonce
through the legacy route and the bound refresh entry point when applicable.
The ownership verdict applies even if the route rejects earlier. In
particular, cover the internal guard with session keys fully off.

| Session-key policy | A's path and fixture | Inbox Off | Inbox Report | Inbox Enforce |
| --- | --- | --- | --- | --- |
| On | Own exact binding claim, held bound generation with original parent in scope and incumbent nonce | F | F | F |
| On | Exact-incumbent-nonce refresh, held bound generation with original parent in scope and eligible binding | F | F | F |
| On | Own legacy claim without binding proof, held bound generation with original parent in scope, including with the incumbent nonce | Refuse | Refuse | Refuse |
| On | Own legacy claim on the exact held unbound generation, in scope and otherwise eligible | R | R | R |
| On | Own binding claim, held generation with parent out of scope, fresh nonce / absent | O/O | O/O | O/O |
| Fully off | Own binding claim, previously bound held generation, fresh nonce / absent | O/O | O/O | O/O |
| On | Exact-incumbent-nonce refresh, held generation with parent out of scope | O | O | O |
| Fully off | Exact-incumbent-nonce refresh, previously bound held generation | O | O | O |
| Fully off | Exact-incumbent-nonce legacy self-refresh, eligible held unbound generation | R | R | R |

With session keys fully off, policy disables mint and bind in every row
below. Run each row in all three Inbox modes. The final column records the
ownership verdict for each nonce variant. **Clear** means ownership permits
an attempt on both keys in scope for the operation. All rows must leave
pending children, occupancy, projections and bindings untouched. Cover both
HTTP rejection and the internal writer entry points so a policy rejection
cannot mask a missing fence check on a pending-child or occupancy write path.

| Caller and path | Fixture | Ownership verdict (fresh nonce / absent) |
| --- | --- | --- |
| B mint or bind | A holds the slot or the seat considered by the operation, including a held legacy death stamp | H/H |
| B mint or bind | Unresolved quarantine owns either key considered by the operation | Q/Q |
| B mint or bind | Vacant or closed slot and no target-seat fence | Clear/Clear |

A nonce-less legacy grant after close creates a distinct unbound
generation if the route admits it. It carries no authority for an earlier
generation. Turning session keys fully off leaves fences for both held
authenticated ownership and unresolved quarantine in force.

Additional assertions for the build:

- B's purported death or release never changes an H case in any mode.
  Repeat with missing certifier, unauthorized writer, missing nonce,
  wrong project, wrong seat, wrong stable key, stale nonce and stale
  generation. Test authorized parent, child self-close, holder of an
  unbound row, and operator recovery separately.
- Closing one exact tuple leaves peer seat rows, children and presence
  intact even when a stable key is shared. Multiple independently eligible
  release targets all close. Credential references with a mismatched
  tuple never deactivate that credential. Replay old close and old claim
  after successor grant.
- Seed a legacy key-keyed certificate and a diagnostic report carrying the
  exact current nonce. Assert every death reader ignores both for death,
  reuse and mail decisions. Assert an idle held generation survives
  `sweep_idle_seats` and that sweeping an already-closed projection leaves
  its disposition, credentials, mail and any successor untouched. Exercise
  `inbox_autoresolve_dead_seats`, `climb_pass` and `sweep_pass` with an
  otherwise eligible address that has a held fence, a quarantine fence
  without a projection, or a concurrent grant. Assert the mail stays at
  its address and remains open whenever the fence blocks the death-driven
  write. Verify that the trusted death of the exact former holder enables
  the applicable write on an unprotected address under ordinary mail policy.
- Exercise preferred seat, default allocation, explicit assignment,
  runtime reseat, direct credential issuance, and already-claimed child
  refresh through their normal entry points. A different slot name cannot
  bypass the target seat's ownership check. Mail inheritance remains
  subject to its existing protection after valid close.
- As the app role, try direct fence DML and trigger disablement on the
  fence and ownership tables, including via `session_replication_role`.
  Assert database refusal. Attempt direct updates to every frozen column,
  including holder UUID, generation ID, predecessor, and null-to-value and
  value-to-null nonce edits, both alone and while retiring a row. Verify
  the effective revokes on each column. Use the maintenance role with the
  trigger enabled to exercise the database invariants independently of
  app privileges. Attempt an incomplete held INSERT and an UPDATE into
  held from each non-held disposition. Exercise permitted held refresh,
  departure and maintenance DELETE and compare fences to current held rows
  after each operation. Check the fence owner constraint rejects rows
  with both FKs set or both absent.
- Exercise the shared live-seat trigger and credential audit trigger through
  INSERT, UPDATE and DELETE. Include seat membership changes and
  whole-metadata UPDATEs for the live-seat trigger.
  Verify the shared spelling-registry trigger projects claimant changes
  once, departure revokes only the exact referenced child, and the
  active-to-inactive child transition emits exactly one deactivation audit.
  An update of unrelated fields and pruning an inactive child must leave
  revocation and deactivation audit unchanged. Exercise authorized admin
  scope flips, bulk deletion, expiry and seat-home merges through the same
  preparation path. Assert refused or excluded protocol scopes leave their
  records untouched.
- For a successor with an unchanged seat, verify both existing fence rows
  change owner in place. For a reseat, verify the shared slot fence changes
  owner in place and the old seat fence is freed only after the replacement
  holds both keys. Verify the writer issues the predecessor UPDATE after
  the successor INSERT. Refuse a direct successor INSERT outside the
  protected routine. Race a competing claim on each shared key and inject a
  failure between those statements to verify rollback.
- Attempt nonce reuse after close, after quarantine resolution and across
  stored project aliases of one canonical slot. Exercise duplicate evidence
  attached to one reservation, cross-slot nonce reuse and exact refresh.
  Exercise a permitted maintenance UPDATE filling a missing historical
  nonce with both a fresh nonce and a conflicting nonce. Require the same
  unique reservation on UPDATE as on INSERT. Assert that only a fresh
  grant inserts a serving reservation and that a losing write leaves no
  extra reservation.
- Race two authenticated claims for an empty slot with different target
  seats, and two claims for an empty seat with different slots. Assert the
  fence primary key prevents the second grant. Exercise a held insert
  directly against each kind of quarantine-owned key and assert the same
  constraint rejects it without a writer-side precheck. Race mint versus
  mint, mint versus claim, pending bind versus a competing claim, claim
  versus close, close versus close, heartbeat versus close or sweep, and key
  deactivation versus bind or close. Assert that no losing attempt leaves a usable
  credential or partial projection. Cover failed transactions between each
  write stage, two seats updating one lane cursor, and drains for project
  merges and policy changes.
- Backfill fixtures include unbound ownership, unknown holder, pre-upgrade
  death stamps with and without nonce, exact inactive and mismatched child,
  missing parent, conflicting duplicate rows and pending children. Exercise
  census-only evidence with a history-only parked name that has open mail in
  its own project and a same-seat claimant in another project. Count only
  the matching project as parked. Include presence-only beats, legacy death
  certificates and duplicate seats and slots across a project alias chain.
  Verify rollback preserves recorded disposal of credentials.

## Phasing

1. **PR 1** lands the read-only census and synthetic fixture coverage for
   its aggregate diagnostics. Use the results to size reconciliation and
   identify clients that need an exact close tuple before cutover.
2. **PR 2** ships the schema, fence, backfill, ordered writers, trusted
   close and its readers as one change. Use the spelling-registry live-seat
   trigger for claimant projection and exact-child revocation, and the
   ownership-table trigger for occupancy. Rehearse the backfill
   against the legacy projections. Keep the existing advisories through the
   drain. Reconcile the final delta and switch all writers and readers together,
   including climb, sweep and inbox autoresolution. Remove the superseded
   session and credential project advisories only in that switch, when every
   serving grant acquires or transfers its fences through the occupancy
   trigger. Verify the acceptance matrix before resuming writers or widening
   selector scope.

PR 1 can stay deployed on its own. PR 2 is safe to leave in service
indefinitely after cutover, with no follow-up PR required for protection.
