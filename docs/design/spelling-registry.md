# Principal spelling registry

PRINCIPAL-RENAME-2 · Proposed · Baseline `196a780`

Keep principal rename closed through the registry cutover and the acceptance
tests below. Two prior implementations checked parallel tables under different
locks. Among the review findings were a lock-order inversion, a seat check made
before its trigger obtained the lock, and disagreement between the alias lookup,
upsert, and delete keys. An occupancy helper used by several paths still leaves
several places able to decide ownership independently.

## Model

Use a table backed by a unique index. A constraint on any one existing table
cannot enforce uniqueness across all four producers.

- `spelling_registry(spelling text COLLATE "C" PRIMARY KEY, principal_id uuid
  REFERENCES principals(id), UNIQUE (spelling, principal_id))` has one
  committed row per reserved **family key**. UUIDs survive name changes
  and deactivation. The primary key is the one-owner constraint and the
  composite key backs the claims FK. A transaction can insert a provisional
  NULL-owner row to lock a free spelling for a planned ownership write.
  Route reservations use sorted `lock_names` advisories and never create
  provisional registry rows. By commit, every surviving registry row must
  have an owner and a matching claim.
- `spelling_claims` records a normalized full spelling, kind, stable source
  identity, family key, and owner UUID. Key it by kind and source identity:
  principal UUID, alias UUID, normalized role key, seat memory ID, or durable
  claimant row identity. A composite FK to the registry requires every claim
  on a family key to agree on owner. Index the referencing columns for last-claim
  deletion. Multiple sources may support the same owner. Canonical aliases get
  a separate unique index on normalized **full** alias and source for the
  existing source-scoped API.
- The registry, claims, `seat_claimants` and protected protocol state are
  owned by a dedicated database role distinct from the runtime role. Runtime
  cannot inherit or assume the owner or maintenance role. Revoke INSERT,
  UPDATE, DELETE and TRUNCATE from runtime, including grants to PUBLIC and
  inherited grants. Runtime can read durable claimants. Runtime writers of
  the protected tables are `SECURITY DEFINER` routines and source trigger
  functions with a pinned search path and restricted execution. Only the
  live-seat trigger and drained maintenance write durable claimants. Source
  triggers maintain the projection in the source transaction, including OLD
  claim removal on delete or key changes. Each
  claim has a non-NULL owner and spelling under an immediate composite FK.
  An authorized transfer removes departing claims, changes the registry
  owner and adds the replacement claims in that order. A deferred constraint
  trigger checks final state after registry or claim changes. Any registry
  row still present must have a non-NULL owner and a matching claim.
  Reconciliation compares the source rows and projection in both directions.
- Authority comes from the source records. Store role holder UUIDs and seat
  claimant UUIDs as structured fields with FKs. Treat old names and JSON text
  as compatibility/display data. A seat's server-verified claimant ID is the
  authority on new writes in every mode. A legacy claimant is resolved only
  against the canonical principal, with an audit of UUID/text disagreement.
  An unknown nonempty claimant needs review. A NULL claimant makes no owner
  claim. A mail-block marker alone makes no owner claim either, and continues
  to block inheritance independently of the registry.
- Include all alias sources, inactive canonicals and aliases, current roles,
  and both current and durable owned seat records. An ordinary seat with an
  unqualified key grants a bare route even if its metadata has a host. A death,
  release, or age-out removes or updates presence and keeps the durable claim.
  A qualified legacy seat spelling follows the same family-key rule as an alias.
  Project names, provider lanes, machine routes, mail signals, history, source
  labels, and seat homes do not create principal ownership. Keep their existing
  policies and audit project/route overlaps before enabling rename. Coordinate
  changes to route reservations by the affected spelling, including project
  membership, presence keys, homes and lanes where consulted by policy.

**Reservation and routing.** Each family has one owner. Bare spellings and
undotted host qualifications share a family. For example, `admin` and
`admin@<box>` share the key `admin`. A dotted suffix denotes a separate
exact-address family. An external alias such as `admin@example.com` reserves
that full address only. Its owner may differ from the owner of `admin` or of
an alias at a different domain. Multiple sources for the same full address
still have to agree on its owner. This keeps an external alias from making
the fleet family ambiguous and cutting off its existing mail. The suffix
rule needs no fleet inventory, DNS lookup or client data changes.

For bare addresses and undotted host qualifications, keep
`inbox_authz.held_addresses` precedence. Check the bare role, then the bare
name or alias, then the exact qualified alias, then seat and shared fallbacks. A host-qualified alias by itself grants only its
exact address. For a dotted destination with an exact family reservation,
resolve ordinary routes within that exact family. An exact alias routes to
its holder, subject to the existing guards, even if the same local part has
a bare owner. A foreign bare route cannot shadow the exact route or take
over if its owner is inactive. With no exact reservation or blocker, keep
the existing bare-first resolution and apply any bare-family reservation
to a route inherited from that family. The bound-session branch, active
flag, host match, blocked-mail bit, and role permissions still apply. Read
on the transaction's connection at authorization time. A registry hit alone
never authorizes inbox access.

**Owner relay.** Preserve the existing configured `server.auth.is_owner_relay`
branch in `held_addresses` before ordinary route resolution and registry
checks. Keep its current match against the configured owner's mailbox,
including qualified addresses that already match. Use the same inputs and
comparison as the legacy branch. Keep the existing authentication, endpoint
and mailbox limits. Relay eligibility confers no ownership and creates no
claim, reservation, or spelling lock on the owner's address. The relay's
own canonical name and aliases remain subject to the ordinary claim rules.

## Normalizer

Provide one SQL `normalize_spelling(text) RETURNS text` as `STRICT IMMUTABLE`
and a Python twin from the same checked-in constants. It returns a normalized
**full** spelling or NULL/None for malformed input. Both implementations
also provide `spelling_family_key` for normalized spellings. It returns the
full value if the part after `@` contains a dot. Otherwise it returns the
part before `@` (the whole value when unqualified). NULL propagates. This
rule applies to all producers and route-reservation keys without regard to
source, host metadata or the known hosts at evaluation time. Use bytewise
`"C"` collation for key equality, validation and ordering.

1. Trim exactly the code points in the audit query's `ws` literal from both
   ends of the whole string. The set includes tabs, line breaks, nonbreaking
   spaces, Unicode separators, and the four extra control separators trimmed
   by Python's current `str.strip()`. Interior whitespace is invalid,
   including whitespace adjacent to the separator. A zero-width space and a
   byte-order mark are outside this set.
2. Translate ASCII A–Z to a–z with SQL `translate` and Python
   `str.translate`. After trimming, reject any non-ASCII code point anywhere
   in the identifier, including the host. The accepted routing alphabet is
   `[a-z0-9._+:-]` with at most one `@` and two nonempty components if
   qualified. Pass raw input to the normalizer before any legacy lowercasing
   or case folding. Every client sends the raw spelling, including its host
   and edge characters. The server normalizer is the only authority for
   request and grant spellings. The MCP bridge removes its local
   `.strip().lower()` from request, grant comparison, and candidate selection
   paths. Display formatting may use the returned server spelling. Preserve
   tighter API grammar and length limits. Keep the host suffix and normalize
   its ASCII case. The normalizer has no locale,
   Unicode decomposition, IDNA or host-resolution dependency.
3. Use the full normalized value for alias lookup, upsert, and retire,
   including the source predicate when supplied. A source-agnostic resolve
   returns one principal even when several source rows match. Use the family
   key for ownership and reservation checks. Use the local part for legacy
   bare matching only where the routing rules call for it. Use these forms in
   `inbox_authz.principal_addresses`, `held_addresses`, and listen-set expansion,
   role lookup, and the seat allocator/register. Keep raw values available for
   display and audit. Never relabel an inbox's stored mail as a side effect
   of trimming a routing key.

CI compares SQL and Python outputs on mixed case, every trim character at
both edges and beside `@`, empty parts, multiple separators, non-ASCII
letter pairs, malformed bytes at the input boundary, and valid host-qualified
aliases and dotted-domain aliases. The fixture includes `K`, `k`, and their
undotted host qualifications in the `k` family. Dotted-domain variants
with the same local part get separate exact keys, with case and trim
variants of each full address converging on that key. Include Kelvin sign
(`U+212A`), which legacy Python lowercasing would put in the `k` family. Fullwidth K (`U+FF2B`) would also join `k`
under compatibility normalization plus case folding. Long s (`U+017F`)
would join `s` under Unicode case folding. The new normalizer rejects all
three, even in a host suffix, and the audit flags their raw rows. Compare
the family-key projection too. Test under multiple database locales. Include
vectors for `NULL`, a trim-only string, and the literal strings returned to
clients. Run the same fixture against the preflight expression below. Keep
every audited legacy value outside the grammar in the remediation report.

## Writers and transaction order

Use `READ COMMITTED` for writes. Discover the operation's complete set of
affected spellings with ordinary reads. Prepare only the keys required by
writes or transfers planned for this transaction. Include normalized OLD and
NEW family keys, any family the nested seat/durable writes will touch, affected
route reservations, and the current canonical spellings of the owners whose
claim sets can change. An optional ordinal that the allocator only inspects
or skips never gets a provisional row. A read of a skipped candidate can
linearize at the read. For a candidate selected for a write, rerun the
decision after preparation under the applicable locks. If the attempt now
skips, roll back its preparation before trying another candidate. Then
perform these steps in one transaction for each mutation attempt.

1. Call the protected prepare routine as a separate SQL statement. First
   acquire the existing sorted `lock_names` transaction advisories for the
   union of ownership and route keys, using one shared `spelling` lock kind.
   This lets a route-only writer and an ownership writer serialize on the
   same family key, including when the registry has no row. A dotted address
   uses the full key and an undotted host qualification uses the bare key.
   Prepare both advisories when a mutation's policy depends on both the exact
   key and a bare fallback. The shared local part alone adds no lock. Share
   the existing `lock_names` key derivation and sorted acquisition in one SQL
   primitive used by the Python helper and the protected prepare routine.
   Then visit only the keys needed for ownership writes in bytewise order. For
   each, attempt `INSERT ... (spelling, NULL) ON CONFLICT (spelling) DO NOTHING`,
   then `SELECT ... FOR UPDATE` on the same key. If a conflicting row
   disappeared between statements, repeat on that key before advancing. Keep
   both lock classes through commit. The routine records the advisory and
   row-lock sets in protected transaction-local state. Only privileged
   database code can certify preparation or change the registry. Use a
   pinned search path and restrict execution to the intended roles.
2. Reread the inventory and authorization in fresh statements. Take the
   applicable downstream locks in the order below, then verify occupancy,
   expected owners and binding nonces on the transaction's connection.
   If a reread requires an unprepared spelling, roll back and replan the
   whole transaction. For a fallback candidate that needs a write, start a
   fresh transaction with that attempt's complete set.
3. Write source rows. The triggers derive their OLD and NEW keys from the
   rows with the same normalizer and family-key function as preparation.
   They derive owners from the source authority. A trigger checks each
   affected key for its prepared advisory and each ownership change for
   its prepared registry row lock. It refuses an unprepared write
   before waiting on a spelling advisory or registry row while holding a
   source tuple. It also refuses an inconsistent owner, including an
   unowned seat write that would use a foreign reservation. This is a
   final invariant check on writes. It never chooses a fallback. On success
   it installs or removes the appropriate claims in that transaction.
   Keep a locked registry row until the operation is finished, even if
   its last claim is removed temporarily. A protected finish routine
   removes any prepared rows left without claims. The deferred check
   rejects leaked provisional rows or a final registry row without a claim.

Inventory before taking locks. Transactions needing several advisory locks
or source rows within a lock class use a consistent order. Take spelling
advisories first, then registry rows for ownership changes, then any
scoped locks needed for rewrite dependencies, then
binding-project and session-slot advisories, principal/parent-key rows where
needed, seat advisories in sorted order, and finally source rows. Prelock
any credential rows that a seat mutation will revoke in the credential lock
order before taking seat advisories or source tuples. If revalidation
discovers another credential, roll back and replan. Paths that
start downstream must finish there. Keep external I/O, hashing and cache
refresh outside the transaction. Admin jobs and bulk/direct DML use the
same preparation and triggers for ownership-sensitive changes.

Install the row-level projection trigger on `memories` as
`AFTER INSERT OR UPDATE OR DELETE` with no column list and no `WHEN` clause.
Today's `remember_seat_claimant` trigger, with `UPDATE OF metadata` and a
`WHEN` predicate on NEW, is the counterexample and is replaced. The new
trigger classifies OLD and NEW independently in its body, including a row
that enters or leaves the guarded seat shape. An INSERT classifies NEW, a
DELETE classifies OLD and drops the live claim while retaining durable
ownership, and an UPDATE checks both sides. For a live seat the guarded projection includes membership,
namespace, scope, key, project, user ID, and the claimant, host, mail-block
and session-binding fields. Guard route-reservation changes with the same
protocol. Check both sides of moves into or out of a guarded shape, and
check a guarded insert or delete even when there is no owner. Return without
taking registry locks when the actual transition changes neither guarded
fields nor a guarded reservation. Content edits, unrelated JSON metadata
and liveness stamps can proceed under ordinary row locks. No trigger
`WHEN` exemption or preflight classification can bypass rechecking the
actual transition. In particular, a whole-JSON update that happens to
change a claimant is a guarded write.

**Role handover.** The only role transfer entry point is one database
`SECURITY DEFINER` function, `handover(role, new_holder, expected_owner uuid)`,
with `new_holder` a verified principal UUID. After authorization and
preparation, it locks and revalidates the role, then performs the single
holder UPDATE and records history in the same transaction. The role
projection trigger reads the function's typed arguments from a private
handover record that the function installs immediately around that UPDATE.
PostgreSQL does not expose caller arguments to a trigger automatically.
Store the record in owner-only protocol state keyed by the current
transaction and the exact normalized role, and bind it to the expected
OLD holder and the requested NEW holder. Only the handover function
installs the record. The trigger requires an exact match, consumes it
once, and compares `expected_owner` with both the locked registry owner
and OLD holder before checking all surviving claims. Function exit and
rollback leave no reusable authorization. Use no GUC or `SET LOCAL` to
carry these arguments. Any assign INSERT or UPDATE outside this function
is a typed occupancy conflict when the locked registry owner is foreign,
even with valid spelling preparation. An INSERT can never use handover
authorization. The trigger removes the departing claim, changes the
registry owner, and projects the replacement claim only after these
checks succeed.

**Seat intent and decision.** The server records launcher grants through an
authenticated launcher operation. A grant binds the owner UUID (or the
authorized legacy launcher identity), namespace, project, session slot
and launch nonce to its seat and allocation mode. Claim and renewal verify
the grant against that binding, including with inbox authz off or session
keys disabled. A live binding retains the required-seat intent. A claim
with an assigned grant uses that seat even when `assigned_by` and
`runtime_seat` are omitted. Those fields confer no authority. Look up an
assignment by verified slot identity, independent of client mode or flags.
Refuse any attempt to make an assigned slot optional, including a request
to the optional allocation path. Refuse a mismatched seat or nonce.
A deliberate
pick uses an explicit, separately authorized seat-selection operation and
requires the selected spelling. An optional hint is allowed only on an
explicitly authorized optional allocation path. A claim presenting neither a
verifiable grant or binding nor an authorized allocation mode is refused
with a typed intent error. An unattested legacy hint conveys no verifiable allocation intent and
receives the typed refusal.

`allocation_decision` is the sole ownership skip decision. Both
`seat_claim` and the register availability view supply the normalized
candidate, claimant UUID, foreign registry owner (including ownership
with no live row), verified intent and existing occupancy/policy facts.
A foreign reservation maps to a typed occupancy conflict for an assigned,
required or deliberate candidate, and to a skip for a genuinely optional
candidate whose allocation mode permits fallback. That ownership outcome
takes precedence over any launcher continuity exception. Every claim path,
including binding refresh, takeover and reseat, consumes that decision.
A register preview reports the decision for the same claimant and intent
on its snapshot. A claim revalidates before writing. Neither callers nor
the bridge independently skip an ownership conflict.

| File and entry point | Enforcement and lock scope |
| --- | --- |
| `server/services/principal_service.py::create_principal`, including `server/main.py::_bootstrap_admin` and the principals router | Prepare the canonical key, recheck owner and protected-name policy, then insert the principal, canonical claim, initial credential and applicable audit. Bootstrap logs the typed conflict and creates nothing on refusal. The table-level alias lock goes away. |
| `server/services/principal_service.py::add_alias`, `remove_alias` and the principals router | Prepare the OLD and NEW alias family keys as applicable and the affected owner names, check protected policy and normalized full alias/source, then write. Same-owner adds are idempotent. Retire by owner UUID and normalized full spelling with optional source. A transfer requires the expected owner and a check of every supporting claim. |
| `server/services/address_roles.py::assign`, `unassign`, explicit handover and the admin router | Prepare the role and affected holder names. Any assign to a foreign-owned key returns the same typed occupancy conflict for owner, admin, internal and authz-off callers. Permission checks still apply to reaching the operation. For a free key, check reserved routes including the configured owner address, a project with memory, a project alias, a presence key and a login name. Validate verified target UUID and nonchaining policy. Only the `SECURITY DEFINER` handover function can supply the exact role, new holder and expected owner to the trigger for a transfer. Assign and retire update history only on a change. |
| `server/services/session_registry.py::seat_claim`, including `_lock_session_occupancy`, `_try_insert`, `_try_takeover`, `_retire_session_occupancy`, `_refresh_bound_claim` | Prepare the previous seats to be changed and the selected candidate for this write attempt, plus affected owner names. Recheck `allocation_decision` under locks in every authz and session-key mode. A required candidate's typed conflict ends the attempt. Only an optional preferred or generated candidate may be skipped by that decision. A project/lane fallback never reports the rejected spelling as granted. |
| `server/services/seat_homes.py::record_grant`, called by `seat_claim` on successful deliberate reseat, refresh of the held seat, fresh insert, and takeover | The `INSERT INTO seat_homes ... ON CONFLICT DO NOTHING` creates a route reservation. The outer claim prepares the granted spelling's sorted route advisory in the first lock phase, before binding, seat and source-row locks. Recheck home eligibility under that advisory on all four paths, including the off-mode insert. The insert validates the held route lock and takes only its downstream row locks. It creates no principal claim or provisional registry row. |
| Replacement for `server/db.py::remember_seat_claimant` and source projection triggers | The live-seat writer prepares its keys before DML. The AFTER trigger verifies the prepared keys before touching a durable row, and projects live and durable changes in the same transaction. Check guarded fields and OLD/NEW membership on every transition. Preserve durable ownership on ordinary deletes, NULL claimant or mail-block-only updates. A narrow heartbeat or death stamp that leaves all guarded fields intact requires no spelling preparation. |
| `server/services/session_registry.py::death_certify`, `seat_release`, `climb_pass`, `sweep_pass`, `sweep_idle_seats`, `prepare_session_mint` and `server/services/session_credentials.py::issue` | Plan guarded changes in the outer transaction before project/slot, principal/credential and seat locks. Session janitor and sweep deletes remove the live claim through the trigger and keep durable ownership. Recheck row ID, slot/nonce and the applicable expiry or liveness predicate after locking. Pure liveness work takes its downstream locks only. `server/db.py::revoke_displaced_session_key` acts on prelocked credentials and must not acquire an earlier lock from a seat tuple. |
| `server/services/seat_homes.py::_prepare_name`, `_merge_family`, `change_home` | Prepare affected seat and home reservations and owner names before seat advisories and home/live/durable rows. Replace `_merge_family`'s direct durable upsert and delete with a guarded live-seat merge operation. Its statement carries the merge plan through a protected entry point to the live-seat trigger, even when the surviving live tuple already has the canonical project. Under the prepared locks the trigger re-reads the family, rejects incompatible durable UUIDs with a typed conflict before consolidating, preserves the compatible owner and combines mail blocks. An explicit merge plan always enters that guard, including on a no-op live tuple update. The transaction includes live-row deletion, any binding revocation and merge snapshots. Durable-only repair belongs to drained maintenance. |
| `server/db.py::init_pool` and boot SQL | Move the `INSERT INTO seat_claimants ... ON CONFLICT DO UPDATE` mail-block backfill, `CREATE OR REPLACE FUNCTION` and trigger installation for `remember_seat_claimant`, and `LOCK TABLE principals, principal_keys IN SHARE ROW EXCLUSIVE MODE` with its legacy key backfill to versioned, drained maintenance. Boot checks the schema version and opens the pool under runtime grants. Runtime bootstrap still uses the principal-create path. |
| `server/services/inbox_authz.py::lock_names` and `seat_attempt` | Use the existing sorted, kind-scoped advisories for the shared spelling phase and for downstream seat, session and credential coordination. The helper touches no source or registry row. Callers that later write a guarded source complete the spelling phase before any downstream advisory. |
| `server/services/memory_service.py::inbox_send` and presence paths | Send's `lock_names(conn, "seat", ...)` protects recipient-seat coordination and writes inbox rows, which are outside the registry. `presence_farewell` takes the seat advisory when checking, reads the guarded seat without locking its tuple and writes only presence metadata. A watcher beat that updates seat `last_used_at` touches a seat row but changes no claim or route fields. Creation, deletion and relabel of a presence reservation coordinate on the affected spelling before source changes. |
| `server/services/mail_signal.py` | Issue/revoke use `mail-signal/{address}` advisories and mutate signal rows only. Poll lookup updates counters and reads principal state, without changing a guarded row. Rename and signal issue/revoke coordinate on affected address/principal references before the exact-address advisory or signal row locks. |
| `server/services/project_partition.py::lock_project_write` and `project_mutation_targets` | The advisory keys one namespace/key/project/user tuple and the target query locks project-scope memory rows. Neither changes a registry claim. Coordinate changes in project membership consulted by route policy before this advisory, using the affected project spelling. |
| `server/services/admin_service.py::update_memory` | Changes to namespace, scope, key, project, user ID or guarded metadata can change seat membership, identity or another route reservation. Inventory both sides, prepare affected keys and take applicable scoped, binding, credential and seat locks before locking target rows. Recheck the edit under lock and let the trigger validate the actual transition. Tags-only edits use ordinary row locks. |
| `server/services/memory_service.py::memory_set`, `memory_forget` | Generic data writes take existing partition and row locks, plus scoped reference locks when changing rename-sensitive references. Creation/removal of a project route reservation also prepares its project key before partition locks. Protocol-scope writes remain restricted at entry points. Any authorized service path reaching a guarded seat insert, metadata replacement or delete prepares the affected keys before applicable binding, credential, seat and row locks. The trigger checks the actual row, including the upsert UPDATE branch, and a live delete retains the durable claimant. |
| `server/services/memory_service.py::memory_flag_deletion` | Data scopes only. Take the existing project partition lock where applicable and `FOR UPDATE` before the metadata rewrite. The lifecycle stamp changes no guarded seat field or route reservation. Triggers allow it without spelling preparation. |
| `server/services/project_alias.py::relabel`, `reverse` | Prepare source, target and affected alias route keys, including flattened aliases on relabel, then scoped reference locks before alias and project-memory row locks. Repeat the clash check and plan under those locks. These writes change project/alias reservations and project-scope key/project/metadata. They create no principal claims and do not touch seat rows. Reservation guards validate the affected keys. |
| `server/services/principal_service.py::update_principal`, `deactivate_principal` | Keep principal row locks (including the promotion `FOR NO KEY UPDATE`) before credential rows for revocation. Namespace-grant edits take the scoped reference locks ahead of principal rows. Status, privilege and credential changes leave the canonical name and UUID intact. The principal trigger keeps the claim through deactivation and requires no spelling preparation for these changes. Any invoked seat retirement uses the guarded seat path and plans its locks before locking credentials. |
| `server/services/watch_claim.py::watch_claim` | Keep the seat occupancy `FOR SHARE` through the nonce check and watch-row write. Watch rows change no guarded fields or reservations. This path starts at downstream row locks and may finish there without spelling preparation. Any future occupancy mutation must start a separate prepared write. |
| `server/services/memory_service.py::estate_transfer` | Prepare no spelling keys. Acquire the scoped owner/custodian reference locks for both principals before data-row locks and recheck the controller predicate. The custodian-only rewrite is restricted to data scopes and changes no guarded projection fields. Dry-run reads only. |
| `server/services/cleanup_task.py::inbox_janitor_loop`, `seat_sweep_loop` and `server/services/session_credentials.py::janitor` | The loops delegate seat deletes and moves to the guarded climb, sweep and release paths above. The credential janitor works only on credential rows using existing ordered batch locks and `SKIP LOCKED`. It needs no spelling preparation and acquires no seat row locks. |
| `server/services/admin_service.py::bulk_delete`, `cleanup_expired` and `server/services/cleanup_task.py::expiration_cleanup_loop` | Inventory each delete batch before locking rows. Include OLD seat and owner keys and affected route reservations, then take applicable scoped, binding, credential and seat locks. Lock the planned row IDs and recheck the selection or expiry predicate and guarded identities before deleting. Replan a changed guarded set. Triggers remove live seat claims without erasing durable owners and apply the credential fence. Unrelated data batches need only their applicable reference/partition and row locks. |
| `server/services/principal_rename.py::rename` / `_apply` and the principals router | Inventory old and new canonicals, aliases, affected roles, guarded seat and route changes, and scoped rewrite references. Prepare planned write keys in sorted order before downstream locks. Replan on a changed lock set, then reauthorize and apply atomically. Remove rename's `LOCK TABLE ... IN SHARE ROW EXCLUSIVE MODE` and the direct `UPDATE seat_claimants` from the apply path (`_apply`). Resolve claimant display from the stable UUID and current canonical name, including durable-only rows. Any actual durable key migration required by a live-seat namespace or project move is performed by the live-seat trigger. Stop a runtime rename that requires moving a durable-only key and send that move through drained maintenance before retrying. Dry-run remains a read-only repeatable-read snapshot. |

Claim writers lock their owners' current canonical keys and recheck those
names after preparation. That lets rename detect new claim families added
before it locked the old canonical. A writer adding an unseen family after
that point waits for the old canonical and replans against the committed
name. First role assignment and competing project or presence reservation
changes serialize on the route key. A free key still requires the policy
checks.

For mutable text references that rename still moves outside the claim
projection, coordinate only the values the rename reads or rewrites. Use
scoped transaction locks on the old and new reference values, including
absent destinations, for namespace, grants, memory owner/custodian and
signal routing changes. Take them in deterministic order after spelling
preparation and before downstream locks. Recheck reference predicates and
write authorization under those locks. Writers introducing, removing or
relabeling those references use the same scoped locks on their affected
values. Content-only memory edits and signal poll counters use ordinary row
locks. Historical references stay historical. Include admin edits/expiry,
project relabel/reverse, jobs and standby promotion when establishing the
scoped protocol. Credential-only mutations take their regular parent/key
locks without entering the spelling protocol or seeking any earlier lock
afterward.

**Why it serializes.** A contender waits on the shared spelling advisory
before it can change a source or check whether a route reservation is free.
For ownership writes, the registry primary key and row lock give the
projection one locked owner slot per spelling. If the first writer commits
with a claim, the contender locks that row and sees its owner in a fresh
statement. If the first rolls back or removes the provisional row, the
contender can create and lock its own row. The insert/lock loop handles
deletion between the two statements. Different owners cannot commit claims
for the same spelling because the composite FK requires both to reference
the unique registry row with their own UUID. Transfers and final-claim
removal hold the same key lock through commit. Disjoint spelling sets need
no common spelling lock, except for incidental advisory hash collisions. Every wait on a
spelling happens during sorted preparation, before downstream locks, and
triggers can use only the already-held set. A rollback discards source and
projection changes together with history, credentials, audit and
notifications.

## Lifecycle rules

- Creating a principal conflicts with any other owner, including an inactive
  principal or protected alias. A reserve in configuration that has no
  principal row keeps its existing special-name policy. The registry does
  not replace owner-only authorization.
- A role-only spelling can be handed over as a unit, with its open role mail
  following the role. An occupied spelling with a surviving canonical, alias
  or seat claim of the previous holder cannot change hands through that API.
  A role target resolves to an explicit principal UUID. Existing roles routed
  to non-principals require a reviewed mapping before cutover.
- A fresh unowned legacy seat does not reserve a spelling. A mode-off
  anonymous claim cannot obtain an already owned spelling or erase an owned
  journal. Authenticated claims stamp the verified owner in every mode.
  Existing open-mail, project-home, occupancy and nonce rules apply even for
  the same UUID. Certified death and release are evidence about presence.
  When the existing seat-only handoff policy explicitly permits transfer,
  revalidate authorization, expected old owner, all live and durable seat
  claims on the family and inheritance conditions under the prepared spelling locks. Update
  them atomically, or leave prior mail blocked and retain its reservation.
  A mailbox held by non-seat claims cannot move through seat allocation.
- Refuse a normalized self-rename. Consume the destination rename alias
  of the same owner when promoting it. If the destination is the same
  owner's role, keep the role while the spelling is canonical, and prevent
  handover during that overlap. When leaving that spelling, retire the
  self-named role and close its history in the rename transaction. Apply
  `keep_alias` to the departing spelling, including on a round trip.
  With `keep_alias=false`, retain independent claims only if the plan
  explicitly lists them; refuse the operation if it promises to stop
  routing on the old spelling while an independent claim still routes it.
  For the initial build, refuse a destination held by an actively occupied
  seat even for the same UUID. Treat a same-owner durable seat without a live
  row as a separate decision about continuity; expose it in the plan and
  require an explicit retirement or move first.
- Alias retirement drops only the selected claim. The former-name listen
  expansion and wake routing cease on retirement of the last routing claim.
  If an independent role or other route survives, the response must say it
  still routes and identify any change in recipient. For a dotted alias,
  check the bare fallback when retiring the exact reservation.
  Use returned changed rows for history, audit and invalidation, including
  a role-only retirement. Invalidate relevant caches after commit across
  workers, and fence any authorization or routing decision that would
  otherwise trust a stale role/alias cache. Refresh from the primary or read
  the relevant records in the decision's database snapshot.

## Migration and rollback

### PM preflight

The legacy schema permits raw alias variants and multiple sources per alias,
role holders stored as text, a live claimant in seat metadata, a separate
durable claimant with the same spelling, and rows with no claimant or host.
Only a live UUID stamp can distinguish some older authenticated mode-off
rows from unstamped legacy rows. Historical holders may have changed
names, and role targets may be project or seat routes. An inactive principal
still owns its spellings. A parked seat may have only its durable row. Treat
all of these as cases to measure. On test Postgres the ASCII-only audit
reported the contested `k` family and the same-source ASCII variants.
It marked the Kelvin sign, fullwidth K and long s fixture rows invalid,
including Kelvin sign in a host suffix. A hostless
live/durable pair resolved to one owner, and the NULL-only blocked marker
had zero owners. Keep production counts and dispositions in the PM's
private preflight record.

Run the following as a read-only operator before scheduling any changes. It
uses only the current schema. Review all flagged families along with
per-kind counts, hostless claimants, and per-family counts for NULL and
unresolved holders. A NULL holder has neither a stamp nor holder text.
An unresolved holder has a stamp or holder text but no resolvable owner.
Flag a family as mixed when at least one resolved holder and one unresolved
holder coexist. A NULL-only marker contributes to the NULL count even if
it blocks mail. Review holder disagreements separately. The output contains private
routing identifiers. Report categories and counts publicly. The audit uses
the proposed trim, translation, validation and family-key rules. It retains
the intermediate value on invalid rows for review and excludes those rows
from ownership classification. Group dotted aliases by full normalized
address and count their owners separately from the bare family. A shared
local part alone is neither an owner conflict nor a normalized duplicate.
Different owners of the same normalized full address still block cutover.

```sql
BEGIN ISOLATION LEVEL REPEATABLE READ READ ONLY;
WITH constants AS (
    SELECT U&'\0009\000A\000B\000C\000D\001C\001D\001E\001F\0020\0085\00A0\1680'
           || U&'\2000\2001\2002\2003\2004\2005\2006\2007\2008\2009\200A'
           || U&'\2028\2029\202F\205F\3000' AS ws,
           'ABCDEFGHIJKLMNOPQRSTUVWXYZ' AS uppercase,
           'abcdefghijklmnopqrstuvwxyz' AS lowercase
), source_rows(kind, ref, raw, raw_holder, stamped_id, source, host, blocked) AS (
    SELECT 'canonical', p.id::text, p.name, p.name, p.id::text,
           NULL::text, NULL::text, false FROM principals p
    UNION ALL
    SELECT 'alias', a.id::text, a.alias, NULL, a.principal_id::text,
           a.source, NULL, false FROM principal_aliases a
    UNION ALL
    SELECT 'role', r.role, r.role, r.holder, NULL, NULL, NULL, false
    FROM address_roles r
    UNION ALL
    SELECT 'live-seat', m.id::text, substr(m.key, 6),
           m.metadata->>'claimant_principal', m.metadata->>'claimant_principal_id',
           NULL, m.metadata->>'host',
           COALESCE(m.metadata->>'inherited_mail_blocked' = 'true', false)
    FROM memories m WHERE m.scope = 'seat' AND m.key LIKE 'seat/%'
    UNION ALL
    SELECT 'durable-seat', jsonb_build_array(h.namespace, h.project, h.seat)::text,
           h.seat, h.claimant, NULL, NULL, h.host, h.mail_blocked
    FROM seat_claimants h
), folded AS (
    SELECT s.*,
           translate(btrim(raw, ws), uppercase, lowercase) COLLATE "C" AS full_key,
           translate(btrim(raw_holder, ws), uppercase, lowercase) COLLATE "C" AS holder_key
    FROM source_rows s CROSS JOIN constants
), canonical_by_key AS (
    SELECT full_key, count(*) AS owners, min(stamped_id) AS id
    FROM folded WHERE kind = 'canonical' GROUP BY full_key
), resolved AS (
    SELECT f.*,
           COALESCE(p.id::text, CASE WHEN c.owners = 1 THEN c.id END) AS owner_id,
           (f.full_key !~ '^[a-z0-9._+:-]+(@[a-z0-9._+:-]+)?$'
               OR (kind IN ('canonical', 'role') AND strpos(f.full_key, '@') > 0))
               AS invalid,
           ((stamped_id IS NOT NULL AND p.id IS NULL)
               OR (raw_holder IS NOT NULL AND holder_key <> ''
                   AND (c.owners IS DISTINCT FROM 1 OR
                        (p.id IS NOT NULL AND p.id::text IS DISTINCT FROM c.id)))
               OR (kind = 'role' AND (holder_key IS NULL OR holder_key = '')))
               AS holder_problem
    FROM folded f
    LEFT JOIN principals p ON p.id::text = f.stamped_id
    LEFT JOIN canonical_by_key c ON c.full_key = f.holder_key
), keyed AS (
    SELECT r.*,
           CASE WHEN r.invalid THEN NULL
                WHEN strpos(split_part(r.full_key, '@', 2), '.') > 0 THEN r.full_key
                ELSE split_part(r.full_key, '@', 1)
           END COLLATE "C" AS family_key
    FROM resolved r
), families AS (
    SELECT family_key, count(DISTINCT owner_id) AS owner_count,
           count(*) FILTER (WHERE owner_id IS NULL
                            AND stamped_id IS NULL
                            AND raw_holder IS NULL) AS null_holders,
           count(*) FILTER (WHERE owner_id IS NULL
                            AND (stamped_id IS NOT NULL
                                 OR raw_holder IS NOT NULL)) AS unresolved_holders
    FROM keyed WHERE NOT invalid GROUP BY family_key
), duplicate_rows AS (
    SELECT kind, full_key, source FROM resolved
    WHERE kind IN ('canonical', 'alias', 'role')
    GROUP BY kind, full_key, source HAVING count(*) > 1
)
SELECT r.kind, r.ref, r.raw, r.full_key, r.family_key, r.raw_holder, r.owner_id,
       r.source, r.host, r.blocked, r.invalid, r.holder_problem,
       r.raw <> r.full_key AS raw_variant,
       d.kind IS NOT NULL AS normalized_duplicate,
       COALESCE(f.owner_count, 0) AS family_owners,
       COALESCE(f.null_holders, 0) AS family_null_holders,
       COALESCE(f.unresolved_holders, 0) AS family_unresolved_holders,
       COALESCE(f.owner_count > 0 AND f.unresolved_holders > 0, false)
           AS family_mixed_holders,
       count(*) OVER (PARTITION BY r.kind) AS kind_total
FROM keyed r LEFT JOIN families f USING (family_key)
LEFT JOIN duplicate_rows d ON d.kind = r.kind AND d.full_key = r.full_key
                           AND d.source IS NOT DISTINCT FROM r.source
ORDER BY r.invalid DESC, r.holder_problem DESC, family_owners DESC,
         family_mixed_holders DESC, family_unresolved_holders DESC,
         normalized_duplicate DESC, r.family_key, r.kind, r.ref;
COMMIT;
```

Also enumerate malformed `scope='seat'` rows outside the `seat/%` key shape,
duplicate normalized seat routes within namespace/project, ambiguous live
and durable precedence, open mail under affected bare and qualified spellings,
project roots/lanes, and signals whose delivery changes. Verify source-specific
grammar and lengths against the actual validators. Run the current and
proposed resolvers over the union of these addresses and representative host
qualifications for each relevant caller. Record the current and proposed
owner and eligibility, including no owner, blocked mail and ambiguous cases.
The query above includes all seat namespaces because the proposed ownership
constraint is global; compare against the primary inbox namespace when
checking effective routing.


Update the PR 1a inventory and PR 1b routing comparison to these rules
before using their output to gate PR 2. From the configured server checkout,
run `python scripts/spelling-audit.py --json`. Omit `--json` for the text
report. The `routing_impact` section probes raw and normalized addresses,
bare forms and observed undotted host qualifications for bare families,
and stored open-mail and signal destinations affected by either exact or
inherited routes. A dotted alias supplies exact-address probes only. Its
domain supplies no host qualification for the bare family. Use the same
family keys for source grouping and proposed resolution. For example, a
separately owned `admin@example.com` leaves `admin` and its undotted
host-qualified routes with their existing recipients and without a
`registry-owner-conflict`. Report routing changes at the dotted address
itself for PM review.

Compare current authorization on the raw address with proposed authorization
on the normalized address for ordinary routes. For a configured owner-relay
principal, compare the existing relay decision on the same raw input on
both sides. Record eligibility with reason `owner-relay` on both sides when
the existing branch grants it. Apply registry blockers and foreign-owner
checks only to ordinary eligibility so they cannot convert that grant to
`registry-reservation` or a projection refusal. Report registry owners and
blockers separately from relay eligibility. The comparison uses the
primary inbox namespace for delivery, all namespaces for ownership, and
excludes the global admin override. Inactive principals retain ownership
evidence and are ineligible to receive.

A conflicting or unresolved family reports its blockers pending PM
disposition. A changed authorization reason can flag an address even when
neither side has an eligible recipient, for example when normalization
exposes ambiguous seats. Open-mail counts use exact stored destinations.
Signals show stored registrations and flag changes in the registered
principal's inbox eligibility. Project and lane evidence reports persisted
fields and cursor keys, including missing values as NULL.

### Cutover

1. Rehearse on a disposable prod-shaped restore. Review every multi-owner
   family, ambiguous/missing owner, out-of-grammar row, role target that is
   not a canonical principal, and change in mail access. Same-owner,
   same-source alias variants can be consolidated with a recorded survivor
   UUID. Preserve distinct sources and raw values needed for display or
   rollback. Leave live seat IDs, project tuples, mail addresses, credential
   bindings and role history intact unless a separately approved remediation
   explicitly changes them. Use the amended preflight and require a private
   disposition for each blocker. The dotted-domain rule requires no client
   data migration or manual reassignment of either family.
2. Drain all writers, workers, and operator jobs. Keep a consistent backup
   and record the recovery point. Acquire the migration DDL locks, rerun
   the audit and compare against the approved dispositions. In one
   transaction install the normalizer, registry, claims, structured owner
   columns and normalized indexes; backfill and validate both projection
   directions and all FKs; install trigger and privilege guards. Include the
   boot maintenance listed in the writer inventory. Validate that the
   mail-block backfill retains any existing owner and that boot no longer
   replaces the guarded trigger, writes `seat_claimants`, or takes the key
   migration's table locks. For each protected table, check
   `pg_tables.tableowner` in the expected schema. The table owner must differ
   from the runtime role, and runtime must be unable to inherit or assume it,
   including through role memberships. Use `has_table_privilege` as runtime
   for INSERT, UPDATE, DELETE and TRUNCATE on each table, counting effective
   rights including ownership, PUBLIC and inherited grants. Require false
   for every write privilege. Also check for column-level INSERT/UPDATE
   grants, verify that protected runtime writers are `SECURITY DEFINER`,
   and confirm runtime cannot assume the maintenance role. Reconcile owners
   and blocked markers. An unresolved conflict, a failed privilege check
   or a changed disposition aborts the transaction.
   Use the same migration path for empty installations.
3. Keep raw values stable where possible and stage read-path changes with
   the normalized keys. Bring up only compatible application versions,
   including startup/bootstrap, jobs and the standby projection
   (`server/standby.py`) before allowing promotion. Reject older writers
   while the guards are installed. Compare the resolver and register against
   preflight expectations, refresh routing caches, and check seat heartbeats,
   role handover and legacy aliases. Require both regression checks below
   for the fleet admin family and owner relay delivery.
   Establish the baseline on the restore before migration, then repeat
   against the migrated restore. On cutover, verify the same recipient and
   relay read evidence against existing destinations before reopening write
   traffic. Treat a lost fleet recipient or relay read as a cutover failure.
   Keep rename closed.
4. Before write traffic resumes, rollback is transaction abort or an ordered
   down migration under the same drain, restoring old triggers,
   grants and schema from the saved definitions. Restore raw rows via the
   recorded row IDs for approved consolidations. After new writes, retain
   the guard and prefer a forward fix with the compatible writer binary.
   To go back to the old schema, freeze writes, reconcile against the
   pre-cutover journal and preserve or explicitly disposition new
   owners/role history/credentials. Restore-and-replay is an operator
   recovery with an agreed recovery point. Simply dropping the registry or
   running an old binary after rename could re-expose conflicting routes.

## Acceptance matrix

Use synthetic A (holder) and B (other principal). Give B the permission
needed to reach the mutation under test, including separate runs as an
authorized operator and a direct service caller. Also test the separate
permission-denied case for ordinary B. Run the applicable cross-product
below. A state with a foreign owner must produce the same occupancy outcome
in every mode. Use the maintenance role for direct fixture setup and
teardown of protected tables. Exercise runtime tests with the actual
runtime role and grants.

| Dimension | Values to parameterize | Expected invariant |
| --- | --- | --- |
| Inbox authz | off, report, enforce | Ownership and mutation result identical. In enforce, check inbox authorization for A and B. In report, check the expected would-refuse decision. Off retains its existing read semantics. |
| Authentication and keys | authenticated, unauthenticated legacy where supported; session keys off, on in scope with a bound credential, on out of scope with a machine credential | Authenticated ownership uses the principal UUID. Unknown callers cannot displace an owner. A bound credential also needs the existing slot, nonce and binding proof. |
| Holder state | A canonical active or inactive, A alias for **each** source including rename, A role, A live seat (fresh, stale, certified dead; host present or NULL), A durable-only seat, A mail-blocked owned seat, NULL-only live/durable claimant, blocked NULL-only marker, A with mixed same-owner claims, free | Preserve all active reservations even when the owner or occupancy is inactive. NULL-only and free have no owner. Existing blocked mail and occupancy rules still apply. |
| Spelling | exact, ASCII case, edge space/tab/Unicode separator, normalized legacy alias and source, bare versus undotted host qualification in both directions, host-qualified siblings, dotted suffixes, malformed input | Bare and undotted host qualifications share one owner. Dotted spellings arbitrate by normalized full address. A qualified-only alias grants only its exact route. Malformed input is rejected without side effects. |
| Dotted alias beside the fleet admin family | A owns `admin` and its undotted host routes. B owns `admin@example.com`. Include existing open mail to both the bare and host-qualified fleet destinations. | Audit and lock preparation use distinct keys. Preflight agrees on the fleet recipients before and after migration, with no owner-conflict blocker. Read the same seeded message IDs from the bare and qualified fleet destinations as A. B can read the exact alias after migration and gains no access to the fleet mail. Exercise an alias upsert and retire under the trigger, and reject a foreign claim to the same normalized full address. |
| Owner relay delivery | Give a configured non-admin relay its own principal and credential. The configured owner has a separate canonical claim. Seed mail addressed to the owner and an already supported qualified owner destination, plus an unrelated mailbox. | Preflight reports the relay eligible with reason `owner-relay` on both sides and attributes the registry claim to the owner. Through the ordinary authenticated inbox endpoint, use the relay credential and its existing listen set to retrieve the same seeded owner message IDs before and after migration, including the qualified destination. Verify list access to the unrelated mailbox is still refused. |

| B's path | A owns the family | Unowned or free | Same owner or authorized transfer control |
| --- | --- | --- | --- |
| Principal create, bootstrap | Conflict even for a protected alias, held role or hostless seat. Bootstrap emits reason without creating credentials. | Create subject to ordinary constraints. | Existing canonical conflicts; bootstrap still recognizes an existing active admin. |
| Add alias, including internal add | Conflict across all sources. No exact raw or normalized variant changes A's owner. | Add, preserving source. | Idempotent add for the same normalized full spelling, source and owner. Additional sources add provenance. |
| Explicit alias transfer | Reject a stale expected owner or any surviving claim incompatible with the new owner. | Refuse a transfer with no source claim. | A separately authorized transfer checks the expected owner and every supporting claim under lock. A same-owner add leaves the owner and provenance intact. |
| Role assign | One typed occupancy conflict for a foreign target, for owner, admin, internal and authz-off callers. | Refuse the configured owner address, project with memory, project alias, presence key or login name. Otherwise assign only to a verified UUID subject to role policy. | Repeated same holder returns unchanged. First assignment still obeys reserved route policy. |
| Role handover and retire | The trigger refuses a stale expected-owner UUID passed by `handover`. Prepared direct INSERT or UPDATE cannot transfer the role. A compound claim prevents transfer to B. Unauthorized retirement leaves A's role and history intact. | No-current-role retirement is a no-op. First assign follows assign policy. | Authorized role-only handover changes one owner and one history interval; B receives open role mail and A loses role access. Authorized role-only retire reports a change and invalidates. |
| Required, launcher-assigned or deliberate seat claim, including deliberate runtime reseat | Typed conflict with no fallback. A's binding and durable ownership survive, including after death. | Verified claimant can reserve subject to the existing seat rules. A NULL claimant can use only a legacy unowned path. | Same-owner renew/reseat preserves claims and bindings. Test incumbent nonce and revocation with bound credentials. |
| Assigned seat, flag omitted | With a matching server-side grant, return the same typed occupancy conflict with no fallback even when both legacy flags are omitted. With missing or mismatched grant proof and no other authorized mode, refuse the claim with a typed intent error. | An authenticated matching grant supplies the required intent. An ambiguous legacy hint without proof is refused even on a free spelling. | A matching grant or binding renews subject to existing nonce and occupancy rules. |
| `seat_homes` merge with two incompatible durable claimants | Typed occupancy conflict and full rollback. The merge never chooses a survivor for durable ownership. | Merge compatible unowned rows and preserve any mail block. | Compatible UUIDs consolidate through the live-seat trigger and preserve ownership and mail blocking. |
| Optional preferred/generated seat and fallback | Skip the candidate only when the contract permits another candidate. A project/lane fallback never reports the conflicting spelling as granted. | Verified claimant can reserve subject to the existing seat rules. | Same-owner candidates still obey binding and occupancy rules. |
| Guarded seat insert/update, continuity/renewal and explicit handoff | Refuse a conflicting source write and preserve the durable owner. | NULL claimant creates no ownership. Blocked state still blocks mail. | Same-owner continuity preserves claims and bindings. Explicit seat-only handoff follows the documented mail and slot policy. |
| Admin or generic write changing namespace, key, project, user ID (`user_id`), or the whole metadata on A's live seat | Exercise each field separately. Refuse unprepared guarded updates, and refuse prepared foreign moves, claimant replacements or attempts to clear A's claim. Preserve A's durable ownership. | Prepared, authorized edits obey the destination route and binding checks. | Prepare OLD and NEW keys and check the actual change. A valid same-owner move updates the live projection and handles the durable record under the move policy. Whole-JSON replacements that change only unrelated fields need no preparation. |
| Admin or generic DELETE of a live seat | Refuse an unauthorized delete or a guarded delete without OLD-key preparation. A permitted administrative removal drops the live claim and retains A's durable ownership. | A prepared, authorized delete removes the live row and preserves any durable mail block. | Authorized release or delete removes only the live source and applies the credential fence. |
| Admin or generic `scope` flip into or out of `seat` | A flip into seat cannot claim A's spelling for B. A flip out requires authorization and OLD-key preparation, and preserves A's durable ownership. | On entry check NEW and project any verified claimant. On exit check OLD and drop the live claim. Preserve durable mail blocks. | A prepared, authorized flip projects the entering seat or removes the departing live claim and applies the credential fence. |
| Rename apply, dry-run, keep and drop alias | Conflict with no changes to either principal, mail, grants, signal, audit or roles. Dry-run and apply agree with no intervening writes. | Destination can become canonical. Old-name routes follow the validated retirement plan. | Promote own rename alias; reject self-rename and own seat destination as above. Rename onto own role, away, then round-trip with both alias settings; assert role closed on vacating, exact history counts, and expected old-name mail/listen behavior. |
| Alias retire, and seat release/death/merge | Another owner's claim cannot be retired via B's path. | Missing source returns unchanged or not found as appropriate. | Authorized retire only removes its own source. Last alias stops alias routing; a surviving independent claim remains reported. Seat maintenance preserves durable owner and mail blocking unless the explicit transfer is authorized. |

Run with two independent database connections and a barrier for every unordered
pair of mutation paths in the table, including each path paired with itself.
Exercise both transaction orders, and canonical/alias/role/seat inserts on
the same free family. An exclusive pair has exactly one winner. With an
authorized release/transfer, assert the outcome of the corresponding serial
order. With same-owner additions, keep both valid sources. Include races with
key rotation, seat release/trigger, role-only retire, and the ordinary memory
and signal write paths that intersect rename. Race each of the four
`record_grant` paths with a competing route or ownership change on the
granted spelling. Include a route-only reservation on a free key and
verify it creates no registry row even before commit. Pause after the
first writer acquires the spelling advisory or inserts its provisional row. Let the contender reach
the same key, then commit or roll back the first. Include last-claim removal
racing with create, opposite input orders on overlapping key sets, disjoint
key sets that complete independently (including a bare name and a dotted
alias with the same local part and different owners), and rename discovering an additional
family and retrying. Assert bounded completion, no deadlock, no uncommitted
success and a single committed owner. Include a failure after side effects
have been staged and a stale dry-run followed by an apply. Verify direct
registry, claim and durable-claimant DML is denied to the application,
guarded source DML without preparation is refused, and a prepared
inconsistent source write also fails. Attempt a direct role assign INSERT
and UPDATE after successful preparation, including in a transaction that
already ran a handover for another role. Verify that handover arguments
cannot authorize unrelated or subsequent DML, and that a failed handover
leaves role history and registry ownership intact. Exercise OLD/NEW shape changes and
whole-JSON rewrites against the guards. Run content-only edits, watch claims
and principal deactivation alongside guarded writes and verify that they
finish without spelling preparation, subject to their ordinary row locks.
Compare both allocator callers on raw mixed-case inputs and malformed
Unicode, including a bridge request. Verify that skipped ordinal candidates
never invoke prepare for those keys and that a stale write plan discards
its provisional rows on retry. Verify that requesting optional allocation
for an assigned slot cannot turn a conflict into a skip.
Exercise startup under runtime grants and the drained boot migration twice.
Compare row counts, audit and role intervals, credentials,
effective inbox reads, notifications and mail inheritance on success and
failure. Use separate processes for cache tests and rebuild the projection
from sources as the final consistency check.

## Phasing

1. Ship the read-only PM preflight in two PRs. Keep the new normalizer
   off the request path and rename closed.
   - PR 1a ships the raw inventory, SQL/Python normalization with parity
     tests, and a prod-shaped synthetic fixture. The operator command
     requires no schema install. It reads one repeatable-read, read-only
     snapshot. `--audit-timeout-ms` bounds the transaction in addition to
     the per-statement and lock limits.
   - PR 1b evaluates routing through the live inbox authorization entry
     point and adds the routing-impact evidence required by preflight.
   - Before PR 2 cutover, bring both preflight components into parity
     with the dotted-domain family rule and the existing relay branch.
2. Add the registry, trigger coverage and one writer protocol for create,
   aliases, roles, seats and their maintenance paths in one enforcement
   cutover. Install an unconditional server refusal for
   `POST /admin/principals/{name}/rename`, including dry-run, in PR 2. Return a stable `rename_unavailable` error
   before invoking the service. Guard the service entry point as well so a
   direct service caller cannot reach the legacy writer. Check both gates in
   acceptance. A partially routed registry may run in
   shadow for comparison, with no path treating it as authoritative.
3. Implement rename inventory, sorted locking and revalidation. Test scoped
   rewrite races, concurrent unrelated memory writes, and read paths on a
   prod-shaped restore. Measure lock waits and seat renewal latency, then
   seek the PM's approval to replace the PR 2 refusal and reopen rename
   through the guarded path. Clear the backlog entry when
   the acceptance tests pass and reopening is approved.

## Decisions for the PM and owner

| Question | Recommendation |
| --- | --- |
| Can aliases with the same local part have different owners? | Undotted host qualifications share the bare-family owner. Dotted-domain aliases have an independent owner per normalized full address. Review collisions within each family and effective delivery changes in preflight. |
| What should a role targeting a project, seat or missing name become? | Require a reviewed mapping to a principal or an explicit retirement. A future project-owned route needs its own ownership and authorization model. |
| Can a different principal automatically inherit a dead seat? | Require a verified, explicitly authorized seat-only transfer with expected-owner checking and existing mail/nonce guards. Confirm which existing launcher mechanisms qualify. Keep death and no-current-row semantics separate from ownership. |
| Can an owner move somebody else's alias as a convenience? | Require an explicit transfer with the expected owner and the full set of supporting claims under the spelling locks. Keep configured owner/protected policy as an independent check. |
| May an old spelling still route after rename or alias retire? | Preserve deliberately independent claims and enumerate them in the plan/result. Close the departing self-named role when vacating the canonical name. Require an explicit choice on independent seat or alias continuity. |
| What about legacy values outside the routing grammar and contested rows? | Stop cutover on unresolved values, preserve the raw evidence, and obtain per-family disposition. Never choose a winner from recency, source order, or row order. |
