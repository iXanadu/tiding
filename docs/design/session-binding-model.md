# Session binding and seat ownership

Design for SESSION-KEYS-SCOPE-LEFTOVER-1. Baseline: `196a780`.

## Model

A stable session key identifies a launch slot. The nonce identifies a process
incarnation, and the seat is the address granted to it.

| Record | Identity and fields | Used for |
| --- | --- | --- |
| Durable ownership | Server-generated generation ID, namespace, stored project, granted seat, stable session key, nonce, holder principal UUID, opening time and disposition. Record the actor and event for every retirement. | Claimant, successor and close authorization, including after projection removal. |
| Credential binding | Optional original parent and child key IDs recorded on the durable generation. Retain the IDs as evidence after credential expiry or pruning. Derive effective binding from current selectors and credential records. | Session child admission, parent continuity and exact child revocation. |
| Address and mail projections | Seat registry rows, presence, watch claims and `seat_claimants` history. | Address display, liveness and mailbox inheritance. |

Store ownership in a mandatory separate table keyed by generation. Enforce
both partial unique indexes with predicate `disposition = 'held'`:

- `UNIQUE (namespace, stored_project, seat)`
- `UNIQUE (namespace, stored_project, session_key)`

A held row has all three address components and its stable session key.
Preserve retired and quarantined rows, including their evidence and nonce
history. Never cascade projection or credential deletion to ownership. No
close path deletes an ownership row. Index nonce history by launch slot and
reject reuse of a recorded nonce when opening a generation. Exact refresh is
the only use of an incumbent nonce for an existing generation.

Every mint, bound claim and legacy claim checks the held generation for the
launch slot and any target seat it will refresh, reuse, move or replace.
Check quarantine fences on the same keys. A different principal or unknown
holder conflicts even when the request supplies no nonce, the projection is
parked or gone, or the credential route has been disabled. Same-principal
continuity still needs the current nonce where one exists and the appropriate
parent or child for an effective binding. A claim may retire its own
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
| Held, authorized exact death | Set `certified_dead`. Record the authorized certifier, generation and event time. Retain holder and tuple. | End the binding and revoke the exact child. Retire only this incarnation's heartbeat. Keep the seat as a dead projection until eligible reuse or release. |
| Held or certified dead, authorized exact release | Set `released` with actor and event. Retain holder, tuple and nonce history. | End the binding, revoke the exact child and delete the exact seat projection. Stamp presence only if the address and nonce fences pass. Keep claimant history. |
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

## Writers and transaction order

Use READ COMMITTED. Lock existing durable ownership rows and let the two
held unique indexes arbitrate empty-slot and empty-seat claim races. Remove
the existing session and session-credential project advisory locks from the
lifecycle paths. Keep seat advisory locks solely to coordinate with mail
writers, including address parking, inheritance and seat-scoped mail
authorization. Discover candidate names before taking locks. Acquire all
needed seat mail locks, sorted and deduplicated by actual lock ID. If a
later read discovers another required name, restart with the expanded set.

For a transaction spanning multiple phases, take locks in this order:

1. Required seat mail advisory locks.
2. Revalidated principal rows and machine key rows, sorted within each
   table by primary key. Use `FOR NO KEY UPDATE` where credential admission
   or quota requires serialization. Identify child and parent IDs by a
   preliminary read and revalidate them under the ordered locks.
3. Existing ownership rows, in generation ID order. Refresh the slot and
   target-seat lookup after waiting. Restart if the set of rows to lock
   changed. Claim and close take write locks. Mint and watcher admission
   can share-lock held rows. Read quarantine fences here.
4. Seat projections in stable row identity order, then affected child keys
   in key ID order. Lock participating projections before child keys even
   when the first write is to a child. Lock exact referenced child rows
   before a projection update or delete can fire revocation. Revalidate
   active credentials, generation, nonce and effective selectors before
   applying changes.
5. Claimant history and seat home rows, then presence and watcher rows,
   then generation death records, lane cursors and inbox rows. Sort
   identities within each group. Reserve needed history rows before
   projection DML can upsert them. Append audit records at their triggering
   operation, with FK checks compatible with phase 2 locks.

Claim inserts a replacement held row in phase 3 before taking projection
or child locks. For a successor, retire the locked old row and insert the
replacement tentatively in that phase. Complete validation under the later
locks before publishing any effects. A failed check rolls back both writes.
If either unique index rejects an insert, roll back the whole transaction and
retry allocation or return the conflict from a fresh read. Never turn an
index conflict into a holder overwrite. For batch close, collect all required
rows before mutating any of them. Retry PostgreSQL deadlock or serialization
failures from a fresh transaction with bounded retries. Return credentials
and receipts only after commit.

### Inventory checked against the baseline

The middle column records the baseline SQL or lock edge that matters for
this order. The last column specifies the required change or allowed order.

| Writer | Baseline lock or write | Required order and constraints |
| --- | --- | --- |
| [`session_credentials.issue`](../../server/services/session_credentials.py) | Takes the credential project advisory lock, then locks principal and request key before `prepare_session_mint` locks seat names and occupancy. Pending replacement updates child rows and writes audit. | Change the order to principal and machine key → held ownership → pending child → audit. Direct mint has no seat mail lock, no projection write and no stale takeover. Hold the principal lock across quota and pending replacement. Read both slot and quarantine even for nonce-less mint. |
| `seat_claim`, including assigned grant, legacy claim, runtime reseat and `_refresh_bound_claim` | Takes project or session advisories and can lock the calling child before projection, or acquire seat mail locks during allocation. Refresh writes the seat `last_used_at` and supersedes presence exit. | Required mail locks → principal and machine key → ownership → seat projections → children → history/home → presence/watch → lane/inbox. Use the same transaction for all claim modes. Validate the exact active child and nonce before any refresh shortcut. The project-root census upsert can remain an independent observation. |
| [`session_credentials.bind`](../../server/services/session_credentials.py) | Updates seat metadata first, marks the pending child claimed second, then inserts audit. The caller may already hold the child lock. | Run inside claim with the ordered locks already held. Recheck held generation and holder, projection tuple, parent, child state, expiry and nonce. Update the ownership binding, exact projection and pending child together. A failed child update rolls back the grant. |
| `_retire_session_occupancy` | Reads open mail, then strips the old projection or deletes it. Both can fire displacement revocation. | Claim only, after the mail lock and ordered ownership, projection, exact child and history locks. The caller retires the authorized durable generation. This helper only parks or deletes its exact projection. |
| `death_certify` and `seat_release` | Death locks bound projections, may update the child, upserts a death-scope row keyed by the stable key, stamps the seat, removes presence and reads/updates or inserts a lane cursor. Release deletes projections and then updates presence. | Use mail locks where applicable, then principal and keys in the common order, exact durable generation and projection, child and history, then presence. Persist the trusted death-scope event by generation. Only that event authorizes the seat stamp and cursor consequences. Upsert the cursor shell on the full lane identity and lock it before reading and merging IDs, including when no cursor exists yet. Claim's `_apply_lane_inheritance` takes the same cursor lock before inbox writes and the cursor's applied update. Keep these effects in the lifecycle transaction. |
| `_stamp_presence_released`, `_remove_presence_session` and idle sweep | Presence helpers update JSON on the address row. The stamp checks projection absence and, when available, incarnation evidence. Removal keys by nonce and optionally death time. Sweep can delete the confirmed projection. | Helpers run after the caller has locked and validated ownership and projection. Recheck the address and nonce fences before stamping, and remove only the named heartbeat. Sweep uses the same order, rechecks activity, and cleans closed projections. A sweep cannot retire a held generation. |
| [`memory_service`](../../server/services/memory_service.py) presence writers and seat heartbeat | `presence_update` updates seat `last_used_at` before locking presence. `presence_watcher_beat` writes presence first and later touches the seat in a separate statement. Farewell can take a seat advisory lock and update presence. | A grant-linked heartbeat locks the exact held generation and seat before presence or watch writes. Move the watcher refresh into that order in one transaction. Unfenced legacy beats may remain observations but cannot touch seat `last_used_at`. Late beats cannot restore closed ownership or refresh a successor. Presence-only observations can write independently if they never acquire ownership or projection locks afterward. |
| [`watch_claim`](../../server/services/watch_claim.py), watch beat and watch release | Non-exempt claim uses `FOR SHARE` on the seat projection before inserting or replacing a watcher row. Exempt shared-watch coalescing touches watcher rows directly. | Allow `FOR SHARE` on the exact held ownership and then on its matching projection through watch admission. Recheck the nonce while both are locked, then write the watch row. Exempt paths and watch-only beats/releases can stay watch-only. No path may lock a watch row and then seek ownership or a seat lock. |
| Key issue, rotation, revocation, principal changes and credential janitor | Principal administration locks principal or machine-key rows before child updates. The janitor updates or prunes children in batches. Authentication usage touches a key independently. | Keep any principal administration locks first, then principal → machine key → child → audit. A janitor batch using only child locks and audit may run independently, with no later principal, machine key or occupancy lock. Finish auth usage writes before entering lifecycle operations. Hard principal deletion and bulk parent cleanup run under maintenance drain. |
| [`project_partition.lock_project_write`](../../server/services/project_partition.py) and generic memory/admin writers | The project partition helper takes a transaction advisory lock on namespace, key, project and user ID before locking project-scope memory rows. Admin purge and generic expiry can issue broad memory DML. | Keep the partition lock solely in project-scope store and mutation transactions, before their memory rows. Exclude ownership, seat, death and lane protocol records from generic mutation, purge and expiry. Those paths must not call a lifecycle writer while holding a project partition or memory row lock. |
| [`address_roles.assign`](../../server/services/address_roles.py) and `unassign` | Assignment takes `FOR UPDATE` on the role before upsert and history updates. Unassign deletes the role before updating history. | Role row → role history. Lifecycle checks may read role mappings. Roles confer no authority to close and lifecycle writers take no role row locks. A role transaction never calls into ownership or credential mutation. |
| [Project relabel and reverse](../../server/services/project_alias.py), [seat homes](../../server/services/seat_homes.py), [principal rename](../../server/services/principal_rename.py) | Relabel locks and moves memory rows. Family merge takes a seat advisory lock before moving or deleting projections and updating claimant history. Principal rename takes broad table locks, including roles. | Run relabel, reverse, family merge and broad rename under a writer drain. Resolve aliases before backfill or activation, reject alias changes that collapse distinct held or quarantined fences, and forbid moving a held tuple to a different stored project. Home changes that only update a home or history use the seat mail lock before their rows. Principal UUIDs stay stable. |
| [`db.py` startup `INSERT INTO seat_claimants`](../../server/db.py) | Reads marked seat projections, then inserts or updates claimant-history rows in the startup DDL transaction. The transaction later takes relation locks. | Run DDL and backfill with writers drained. Move the claimant import to a drained migration step instead of repeating it in serving-worker startup. Restore and bulk repair also require a drain. |
| `remember_seat_claimant` and `revoke_displaced_session_key` triggers | Projection DML can upsert history and update an exact referenced child. | Prelock existing projection, child and history rows in the common order. For missing history rows, any concurrent upsert for the same address follows the same mail coordination before projection locks. Revocation stays tuple-exact. Trigger writes cannot retire ownership. |
| `audit_session_key_deactivation` and `preserve_sender_binding` triggers | Child deactivation reads principal and parent names and appends an audit row with principal FKs. The sender trigger rewrites `NEW.metadata` from `OLD` on the already locked memory row. | The audit trigger's principal FK key-share checks are compatible with non-key principal row updates. Keep name reads ordinary and FK-changing principal maintenance drained. Sender binding takes no additional row locks. Mail mutations run under existing mail locks where required, then inbox rows, with no later acquisition of lifecycle locks. |

**Concurrency.** The held indexes arbitrate the first insertion across
principals, including different slots competing for one seat. Held rows
serialize refresh, replacement and close, and all participants revalidate
after waits. Mint can observe an empty slot concurrently with a claim and
return a pending child. The empty-slot read is the mint decision point.
Bind takes the ownership locks again and must win or validate the held
generation before the child becomes usable. The same-principal quota and
pending key rules are serialized by the principal row. A stale heartbeat
must match the still-held generation under lock. Mail and observation
writers finish without asking for earlier-phase locks. Use a single
selector and alias snapshot per writer epoch. Drain in-flight writers for
policy, alias and schema changes before activating the new snapshot.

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

ROLLBACK;
```

Backfill additively with the old metadata intact. Take a recovery snapshot
and reconcile counts under a writer drain. For each current seat generation,
prefer the stable claimant UUID after checking any resolved name for
conflict. Import a name-only holder only when evidence ties that name to the
original account. Copy parent and child IDs and available superseded nonce
history. Flag orphan claimed children and unresolved bindings for review.
Pending children, retained mail and presence alone do not establish ownership.

Import every member of a duplicate seat or slot group as an individual
`quarantined` row, including duplicates revealed by alias resolution. This
applies even when the recorded holders agree. Quarantined rows are **non-held**
and excluded from both unique predicates. Also quarantine unresolved holders,
conflicting metadata and incomplete or ambiguous occupancy tuples. Keep
all known seat and slot keys as fences. The common gate refuses any request
matching a quarantine fence, including nonce-less mint, even when the held
index has no match. If the affected partition or candidate keys cannot be
bounded reliably, hold activation for the affected namespace until an
operator establishes those keys. A parked address with only mailbox history
keeps its mailbox fence. Evidence of unresolved occupancy at a parked address
also creates a quarantine fence.

Reconcile a quarantine group in one audited maintenance transaction while
affected writers are drained. Lock all rows connected by a conflicting seat
or slot key, including any held row. Review authoritative launch and identity
records for each exact tuple. Record a trusted close for each verified ended
incarnation, with actor, evidence and disposition. Promote a verified live
incarnation only if its complete tuple and holder are established and
competing rows on both keys have been reconciled. Both indexes must accept
the promotion. Preserve unresolved rows and their fences, keep all historical
IDs and nonces, and repair only the verified projection and exact child.
Operator recovery must never choose a winner by recency, collapse different
incarnations into one row, or discard conflicting evidence.

A legacy death flag, exact-nonce stamp or inactive child does not establish a
trusted close. Import a resolved, non-duplicate old generation with this
evidence as held. Keep an ambiguous one quarantined. Have an authorized
certifier re-certify the exact tuple or have an operator verify authoritative
launch records and record an audited close. A legacy certifier name and
deactivation reason are corroboration. Missing historical nonce or date
requires audited operator recovery.

Validate both held unique indexes and the quarantine fences before enabling
any ownership transition. Under the cutover drain, reconcile the final
projection delta and switch every writer to the same ownership and selector
policy. Refuse activation if a writer can still bypass the gate.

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
- **D** means session-key policy disables the operation. At the HTTP
  boundary, disabled credential admission or request validation can refuse
  before a handler reaches the ownership gate. The matrix records the
  expected ownership verdict wherever there is a fence to check.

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
authorized inheritance path under its existing mail policy, with the same
ownership and quarantine gate.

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
| Fully off | B mint or bind | Any held state, including legacy death stamp | H/H on ownership. The operation is also disabled. |
| Fully off | B mint or bind | Vacant or closed slot and no target-seat fence | D/D |
| Fully off | B legacy claim | Previously bound or unbound A still held | H/H |
| Fully off | B legacy claim | Trusted close and mail-clear target | G/G |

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
- Exercise preferred seat, default allocation, explicit assignment,
  runtime reseat, direct credential issuance, and already-claimed child
  refresh through their normal entry points. A different slot name cannot
  bypass the target seat's ownership check. Mail inheritance remains
  subject to its existing protection after valid close.
- Race two authenticated claims for an empty slot with different target
  seats, and two claims for an empty seat with different slots. Assert the
  appropriate index prevents the second grant. Race mint versus mint, mint
  versus claim, pending bind versus a competing claim, claim versus close,
  close versus close, heartbeat versus close or sweep, and key deactivation
  versus bind or close. Assert that no losing attempt leaves a usable
  credential or partial projection. Cover failed transactions between each
  write stage, two seats updating one lane cursor, and drains for project
  merges and policy changes.
- Backfill fixtures include unbound ownership, unknown holder, pre-upgrade
  death stamps with and without nonce, exact inactive and mismatched child,
  missing parent, conflicting duplicate rows and pending children. Verify
  rollback preserves recorded disposal of credentials.

## Phasing

1. **PR 1** lands the read-only census and synthetic fixture coverage for
   its aggregate diagnostics. Use the results to size reconciliation and
   identify clients that need an exact close tuple before cutover.
2. Add the durable schema, both held indexes and the quarantine read path.
   Backfill a shadow copy and compare it with legacy projections. Implement
   the transaction order from the checked inventory.
3. Drain writers, reconcile the final delta, validate the held indexes and
   enable the common gate and trusted close together. Verify the acceptance
   matrix before removing legacy marker-dependent branches or widening
   selector scope.
