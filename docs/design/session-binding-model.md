# Session binding and seat ownership

Design for SESSION-KEYS-SCOPE-LEFTOVER-1. Baseline: `196a780`.

## Model

A stable session key identifies a launch slot. The nonce identifies a process
incarnation, and a seat is the address granted to that incarnation. Keep two
records with separate meanings:

| Record | Identity and fields | Used for |
| --- | --- | --- |
| Occupancy ownership | Namespace, stored project, granted seat, session key, nonce and server-generated generation ID. Store the holder's principal UUID, opening time, and disposition (`held`, `certified_dead`, `released`) with close event and certifier IDs. | Claimant, successor and close authorization. |
| Session-key binding | Optional parent and child key IDs attached to that generation. Preserve the original IDs as close-authority evidence if a key is disabled or pruned. Effective state is derived from the current selector policy and credential records. | Session child admission, parent continuity, and exact child revocation. |

Use a durable ownership table keyed by generation, with a unique held record
per (namespace, stored project, seat) and a lookup by (namespace, stored
project, session key). Historical nonces remain disqualified for that launch
slot, including after deletion, reseat or reclaim. Index the nonce history by
slot and reject reuse when opening a new generation. An occupancy and its
binding can be columns of the same row. The seat registry and
`seat_claimants` remain the address and mailbox-history projections. The
mailbox history can impose additional restrictions on a new holder, including
after a valid close.

Every mint, bound claim, and legacy claim first checks **all held
generations for the requested launch slot**, plus any target seat it will
refresh, reuse, move or replace. A live row with no binding is subject to the
same rule. A different principal or unknown holder conflicts. Check even
when the caller omits a nonce, the row is parked, or the credential route
will later reject the request. Same-principal callers still need to pass the
nonce and effective binding rules for their route. Exact refresh requires the
current nonce where one exists. A live binding requires the matching parent
or child and preserves the current same-parent successor constraints for
stale incumbents. A same-principal reseat or successor that is otherwise
allowed retires its previous generation and installs the next in one
transaction. There is no interval in which a different principal can claim
between those two writes.

Mint authorizes a pending, unclaimed child. A pending child confers no
holder or mailbox rights. Recheck the ownership gate at bind, even when mint
has already passed it. Preserve the existing atomic same-parent stale
takeover at mint when needed to fence a delayed heartbeat. Record the
reservation as a new generation held by the same principal and retire the
old nonce in that transaction. A nonce-less mint can never reserve, retire,
or move an incumbent generation.

The Inbox authorization modes are `off`, `report`, and `enforce`. The
session-key switch is independently `off` or `on` with selectors. The
ownership check is mandatory in every combination. A report-only Inbox
decision may add diagnostics, and enforce may require further permission or
mail inheritance checks. Neither grants authority to replace the holder.
Full session-key off disables credential issuance and child admission and
preserves same-principal legacy continuity on unbound rows. It preserves
ownership of previously bound rows and therefore changes the old full-off
fallback for those rows. A known holder also cannot be replaced by a
different principal on a legacy row. An anonymous request cannot resume a
known or quarantined holder. Where anonymous legacy allocation is still
supported, treat its occupancy as unknown and require operator recovery
before transferring it to another holder. Decide this compatibility trade
before rollout.

## Lifecycle

| Starting state and event | Ownership changes | Binding and other effects |
| --- | --- | --- |
| Vacant or closed slot, eligible claim | Create a held generation with the authenticated holder and a fresh nonce when required. | Record an optional exact binding. Publish the seat and update claimant history in the same transaction. |
| Live bound or live unbound, exact eligible refresh | Keep holder, generation, tuple and disposition. | Refresh activity. First binding on the same generation may add parent and child IDs after proving ownership and nonce. |
| Held, authorized exact death | Set `certified_dead`. Record the authorized certifier, generation and event time. Retain holder and tuple. | End the binding and revoke the exact child. Retire only this incarnation's heartbeat, preserving peer presence. Keep the seat as a dead projection until eligible reuse or release. |
| Held or certified dead, authorized exact release | Set `released` with actor and event. Retain holder, tuple and nonce history. | End the binding, revoke the exact child and delete the matched seat projection. Stamp presence only if the address and nonce fences still pass. Keep claimant history. |
| Held, parent leaves scope | Keep the generation held by the same principal. | Derive `out_of_scope` from the original parent's selector and slot, even with full session-key off. Reject continuity on this generation until authorized death or release. |
| Held, parent returns to scope | Keep the same holder and generation. | Reevaluate effective binding. An inactive, rotated-away or pruned child stays unusable. A still-authorized parent can use the existing same-parent recovery path where normal continuation rules allow it. |

A timeout, sweep, farewell, principal deactivation, key expiry, or key
revocation cannot close ownership. An inactive or missing parent leaves a
held generation blocked pending operator recovery. Rotation keeps the parent
ID and holder but deactivates the old child. The scope check evaluates the
persisted parent and slot under the same selector matcher as issuance. A
caller outside scope, including the holder using legacy continuity, gets a
conflict on an out-of-scope generation until it is properly closed. Scope
changes themselves need no row rewrite. A previously bound generation closed
by trusted evidence ceases to block new operations even if a dead address
projection is still present.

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
identity checked before writing. Key-only, seat-only or nonce-less testimony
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
operation and confers no permission to close a seat. Any death-driven mail
or lane update that treats death as authoritative consumes the trusted event,
rather than the legacy seat stamp or the last certificate for a stable key.

## Writers and transaction order

Start with one database-wide transaction advisory lock for seat lifecycle
writes. Measure wait and hold time before considering finer partitions.
A project lock by itself misses cross-project seat names, alias family
merges, credential changes covering multiple projects, and empty slots.

Take the lifecycle lock first, before any row, relation or existing
transaction advisory lock. Use READ COMMITTED and resolve aliases and re-read
the exact tuples and credentials inside the transaction after locking. Use
the existing seat advisory locks where needed to coordinate with mailbox
writers. Resolve the complete names set before the first seat lock, sort by
the actual advisory lock ID, deduplicate, and choose an allocation
candidate only from that set. On candidate discovery outside the set, restart
the transaction with the expanded set. Keep existing locks used by unrelated
paths only where they obey this order. Within a phase, sort row identities
and use the weakest sufficient row lock. Prelock all seat projection rows
before a write can fire their revocation and claimant-history triggers.
Changes are committed in one transaction. Avoid external I/O and nested
transactions on other connections while holding the lifecycle lock.

| Writer and current entry point | Required order after the lifecycle lock |
| --- | --- |
| `session_credentials.issue`, including stale takeover and pending replacement | Seat advisory names → principals and parent rows → ownership and seat projections → child rows → writes and audit. Read quota under the same lock. |
| `seat_claim` and bound refresh, machine, child or legacy. Includes assigned grants, runtime reseat, reclaim, retirement of duplicate rows and first allocation | Seat advisory names for old and new seats → principal and parent where used → ownership and seat projections → children → claimant and home rows → affected presence, watcher or mailbox rows as required. Claimant-history and displacement triggers execute in the same transaction. Validate an existing child before the refresh shortcut. |
| `death_certify` and `seat_release` | Seat advisory names → principal and parent → ownership and seat projections → referenced children → exact event and history → presence. If lane cursor or inbox side effects run separately, drive them from the committed trusted event and recheck any current-generation predicate. |
| Idle sweep and projected-seat cleanup | Same seat and occupancy lock order. Recheck activity and identity after locks. Sweep can clean closed projections. If policy keeps removing stale held projections for display, the durable held record still fences the seat and slot. Prefer leaving held projections intact. |
| Legacy and authenticated presence beats, watcher registration, watcher beat or farewell, and any read-touch that refreshes seat liveness | Any required seat advisory lock → seat rows before presence or watcher rows. Acquire lifecycle first when consulting or refreshing the held generation. In particular reverse the watcher presence-first refresh order or route it through the common helper. Late beats cannot reanimate a closed generation. Free-standing observation writes can remain outside the lifecycle lock when they only touch their own rows and never acquire an earlier lock afterward. |
| Key issue, rotation, revocation, principal activation or deactivation, namespace/role changes affecting certifiers, and key janitor | Existing principal/key advisory locks as needed → principal and parent rows → child rows → audit. Cleanup batches commit separately and do not acquire seat locks afterward. Auth middleware usage updates remain standalone single-key writes and finish before the request enters the lifecycle transaction. Revalidate the credential used to authorize the request after acquiring lifecycle locks. |
| Project relabel/reverse, seat family merge and home changes, principal rename | Validate the alias snapshot under the lifecycle lock. Alias changes refuse collisions requiring an ownership merge. Family merge and home changes take seat advisory locks before ownership, seat and history rows. Keep principal UUIDs stable. Refuse moving a held binding to another stored project until it is closed or an explicitly designed move preserves the entire tuple atomically. Run broad table-locking rename in a drained maintenance window until it is brought into this order. |
| Generic memory mutation, prefix purge, expiry cleanup, maintenance SQL and startup backfill | Exclude protected seat/death/ownership protocol records from generic writers. Treat an attempted generic write as an error even in off/report, with a DB guard on protected writes where feasible. Run DDL, bulk repair, and restore with writers drained, including janitors. Apply the same trusted close operation to any manual removal of a held record. |

Implement the table as an inventory of requirements, including embedded
writers in `memory_service`, `watch_claim`, `seat_homes`,
`principal_service`, `principal_rename`, `admin_service`, and database
triggers. Pure mail writers that need the seat advisory lock may take it
without lifecycle only if they never request lifecycle afterward, never
lock a holder or credential row for update, and follow seat advisory before
mail rows. Operations that combine mail writes with a protected-seat writer
must start with lifecycle. Take the exact child locks before triggering
revocation, and prelock claimant/history rows in the defined order where a
trigger would otherwise take them implicitly. Audit foreign-key reads must
remain compatible with non-key principal updates. Validate the inventory
against actual SQL, including trigger and foreign-key locks, before
enabling transitions.

**Proof sketch.** Two participating writers cannot hold inner locks at the
same time because lifecycle is acquired first and held through commit. This
also serializes discovery of an empty slot and the later insert. All
ownership, selector, nonce and certifier checks use state re-read inside the
lock. A concurrent close, claim, mint, merge, key change or beat is either
visible to validation or runs after the transaction commits and must
validate again. Seat-only mail and observation writers can delay lifecycle
writers at their shared locks but have no path back to lifecycle or an
earlier lock phase. Order their shared locks consistently and keep auth-use
writes in separate transactions. Table upgrades and restore run with
writers drained, eliminating table-lock inversions. The proof depends on
those entry-point exclusions and on a single selector policy per writer
epoch. Drain in-flight writers at selector rollout or publish one
database-backed policy epoch under the lifecycle lock. Mixed-config workers
cannot certify eligibility from different snapshots.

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
conflict. Import name-only holders only when the operator can establish that
the name still resolves to the original account. A mismatch, missing tuple,
ambiguous project family or unfamiliar principal is quarantined and continues
to block takeover. Preserve duplicate slot rows individually and mark
conflicting holders for reconciliation. Copy parent/child IDs and available
superseded nonce history. Mark orphan claimed children and unresolved
bindings for review, preserving any ownership fences. A legacy parked row
without reliable occupancy evidence retains its mailbox fence. A parked row
whose outstanding occupancy cannot be determined requires reconciliation
before reuse. Do not derive ownership from a pending child or from retained
mail history.

A legacy death flag, exact-nonce stamp, or inactive child is insufficient
proof of an authorized close. Default old dead-looking generations to held.
Have the original certifier re-certify the exact tuple or have the operator
review authoritative launch records and import an audited close through the
new path. The old certifier display name and deactivation reason are
corroboration only. Missing historical nonce or date requires the operator
recovery procedure. This explicitly handles pre-upgrade dead occupancies
without trusting old mode-dependent admission.

Before enabling new transitions, rollback is a drained return to the
previous writer using the untouched legacy projection. After activation,
prefer a forward rollback build that stops mint/bind and retains the
ownership guard, exact close authorization and all committed state. Do not
reactivate any revoked credential or synthesize ownership from the old
projection. A binary downgrade to a writer that ignores ownership requires
a separate operator decision and offline reconciliation of all post-cutover
transitions. Restoring a pre-cutover database would discard those writes.

## Acceptance matrix

Principal A holds the target slot or occupied seat. B is a different
authenticated principal with otherwise sufficient permissions. Use a free
mailbox when testing successful replacement, then repeat with retained mail.
Each cell gives the result for **fresh nonce present / nonce absent**.
Test exact old nonces separately. Use an eligible machine parent for mint
and eligible credentials for bound claim. Test legacy claim with session
keys on for other callers but B outside scope. The out-of-scope fixture
excludes A's recorded parent from the current policy. Certify and release
through each policy mode, then attempt the three routes under each mode.

- **H** — refuse because A still holds, with zero changes to A's occupancy,
  binding, credential or mailbox. Request validation may refuse an invalid
  nonce even earlier.
- **P** — mint may issue an unclaimed pending child under B. It grants no
  seat rights. For nonce-less mint, a claim still requires a fresh nonce.
- **G** — claim may grant a new generation to B, subject to ordinary
  allocation, credential and mailbox gates. Use a new nonce when binding.
- **N** — binding requires a nonce. Refuse.

| Inbox mode | B's path | Live bound | Live unbound | Certified dead | Released | Parent out of scope, held |
| --- | --- | --- | --- | --- | --- | --- |
| Off | Mint | H/H | H/H | P/P | P/P | H/H |
| Off | Binding claim | H/H | H/H | G/N | G/N | H/H |
| Off | Legacy claim | H/H | H/H | G/G | G/G | H/H |
| Report | Mint | H/H | H/H | P/P | P/P | H/H |
| Report | Binding claim | H/H | H/H | G/N | G/N | H/H |
| Report | Legacy claim | H/H | H/H | G/G | G/G | H/H |
| Enforce | Mint | H/H | H/H | P/P | P/P | H/H |
| Enforce | Binding claim | H/H | H/H | G/N | G/N | H/H |
| Enforce | Legacy claim | H/H | H/H | G/G | G/G | H/H |

A nonce-less legacy grant after close opens a distinct unbound generation
and carries no proof of the old generation. It must pass normal route
validation. With the session-key switch fully off, every mint and binding
claim is refused as disabled, and the legacy claim column rules are
identical across selector configurations.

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
- Race mint versus mint, mint versus claim, claim versus close, close
  versus close, stale beat versus close and sweep, claim versus merge,
  close versus key rotation or deactivation, and claim versus policy epoch
  change. Cover empty slots, duplicate project aliases, and failed
  transactions between ownership change, credential update and projection.
  Assert a serial outcome, no orphan authorization and no deadlock.
- Backfill fixtures include unbound ownership, unknown holder, pre-upgrade
  death stamps with and without nonce, exact inactive and mismatched child,
  missing parent, conflicting duplicate rows and pending children. Verify
  rollback preserves recorded disposal of credentials.

## Phasing

1. **Smallest safe first PR:** land the read-only census and synthetic
   fixture coverage for it, with stable aggregate diagnostics. Keep runtime
   decisions unchanged. Review census and operator recovery volume before
   choosing the compatibility policy.
2. Add the durable schema and backfill in shadow mode. Introduce the writer
   order and audit every entry point, including implicit writers, while
   retaining compatibility reads. Compare shadow and legacy projections.
3. After a writer drain, enable the common ownership gate and trusted
   exact close together across all paths. Reconcile legacy deaths and
   ambiguous owners through audited recovery. Verify the matrix before
   removing legacy marker-dependent branching or widening selector scope.

## Open questions

| Decision | Recommendation |
| --- | --- |
| Must full session-key off restore cross-principal newest-nonce-wins? | Preserve authenticated ownership across full off and partial rollback. If exact legacy compatibility is required, keep this design disabled pending a separately approved ownership policy. |
| What should happen to a held slot whose parent leaves scope? | Block all continuity until exact authorized death or release. Preserve the original parent as a close authority even outside scope. |
| Who may provide third-party death testimony? | Use explicit audited operator recovery initially. Approve a dedicated certifier only with recorded delegation for the exact generation. |
| What is the supported path for old clients without a nonce or an authenticated holder? | Audit their volume first. Upgrade them to exact nonce and bearer credentials. Use operator reconciliation for existing ambiguous records and avoid inferring ownership or termination. |
| Can the lifecycle lock be partitioned? | Benchmark the single-lock baseline with heartbeat and janitor load. Partition only after proving order across alias merges, multi-seat moves and parent-wide key changes. |
