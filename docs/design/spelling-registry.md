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
  NOT NULL REFERENCES principals(id), UNIQUE (spelling, principal_id))` has
  one row per reserved **bare** spelling. UUIDs survive name changes and
  deactivation. The primary key is the database's one-owner constraint. The
  composite key lets a foreign key check an individual claim's owner.
- `spelling_claims` records a normalized full spelling, kind, stable source
  identity, bare key, and owner UUID. Key it by kind and source identity:
  principal UUID, alias UUID, normalized role key, seat memory ID, or durable
  claimant row identity. A composite FK to the registry requires every claim
  on a bare key to agree on owner. Index the referencing columns for last-claim
  deletion. Multiple sources may support the same owner. Canonical aliases get
  a separate unique index on normalized **full** alias and source for the
  existing source-scoped API.
- The application role cannot edit the registry or its claim projection.
  Source-table triggers maintain it in the same transaction, including OLD
  claim removal on delete or key changes. Claims have deterministic source
  identity and are rebuilt from the new rows, with a reconciliation query that
  compares both directions. A protected database routine checks that every owned source row has its expected claim,
  and that every registry row has a claim at commit. Use an immediate composite FK
  for claim inserts and an explicit remove-old/add-new sequence in the
  transaction for authorized transfers. Use a deferred constraint trigger for
  the last-claim invariant so a claim can be replaced during a rename.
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
  A qualified legacy seat spelling participates in the same family reservation.
  Project names, provider lanes, machine routes, mail signals, history, source
  labels, and seat homes do not create principal ownership. Keep their existing
  policies and audit project/route overlaps before enabling rename. Writers of project roots, homes or lane reservations that
participate in these cross-checks enter the gate before checking or changing
the corresponding route state.

**Reservation and routing.** Reserve the whole bare family to one owner.
A qualified-only alias can still be exact-only as a route. Reserving
`chair@host.example.com` reserves the bare family `chair` but grants access only
where the original route grants it. A second host may be registered by the same
owner. A qualified alias for another owner on that bare family is refused even
where the two routes were previously distinct. This is a deliberate compatibility
decision for PM approval. It prevents a later bare route from changing what a
qualified destination means. Keep `inbox_authz.held_addresses` precedence:
bare role, bare name or alias, then exact qualified alias, then seat and shared
fallbacks subject to their existing guards. The bound-session branch, active
flag, host match, blocked-mail bit, and role permissions still apply. Read on
the transaction's connection at authorization time. A registry hit alone
never authorizes inbox access.

## Normalizer

Provide one SQL `normalize_spelling(text) RETURNS text` as `STRICT IMMUTABLE`
and a Python twin from the same checked-in constants. It returns a normalized
**full** spelling or NULL/None for malformed input. The reservation key is
`split_part(normalize_spelling(value), '@', 1)`; Python uses
`.partition("@")[0]` on the same result. Use bytewise `"C"` collation for key
equality, validation and ordering.

1. Trim exactly the code points in the audit query's `ws` literal from both
   ends of the whole string. The set includes tabs, line breaks, nonbreaking
   spaces, Unicode separators, and the four extra control separators trimmed
   by Python's current `str.strip()`. Interior whitespace is invalid,
   including whitespace adjacent to the separator. A zero-width space and a
   byte-order mark are outside this set.
2. Translate ASCII A–Z to a–z, plus Kelvin sign to `k` to preserve its
   existing Python lower-to-ASCII result. Use SQL `translate` and Python
   `str.translate`, with no runtime locale or Unicode database dependency.
   The accepted routing alphabet after folding is ASCII
   `[a-z0-9._+:-]` with at most one `@` and two nonempty components if
   qualified. Non-ASCII letters remaining after folding are invalid. Preserve
   the tighter name, role, and seat validation and length limits at each API.
   No compatibility decomposition, IDNA conversion, DNS lookup or host
   shorthand. Keep the host suffix and normalize its case.
3. Use the full normalized value for alias lookup, upsert, and retire,
   including the source predicate when supplied. A source-agnostic resolve
   returns one principal even when several source rows match. Use the bare projection only
   for reservation and bare-first matching. Use these same forms in
   `inbox_authz.principal_addresses`, `held_addresses`, and listen-set expansion,
   role lookup, and the seat allocator/register. Keep raw values available for
   display and audit. Never relabel an inbox's stored mail as a side effect
   of trimming a routing key.

CI compares SQL and Python outputs on mixed case, every trim character at
both edges and beside `@`, empty parts, multiple separators, Kelvin sign,
non-ASCII letter pairs, malformed bytes at the input boundary, and valid
host-qualified aliases. Compare the bare projection too. Test under multiple
database locales. Include vectors for `NULL`, a trim-only string, and the
literal strings returned to clients. Run the same fixture against the
preflight expression below. An audited legacy value outside the grammar is
an exception for remediation; it never disappears from the report.

## Writers and transaction order

Use one dedicated transaction-scoped advisory gate for address mutation on
the primary. Reserve its key for exclusive transaction locks only.
A global gate is the initial choice: it covers absent keys, multi-key reseats,
and a rename that reads affected spellings before it knows all of them. It
also avoids cross-key ordering and retries inside the allocator. Keep external
I/O, cache refresh, hashing and expensive preparation outside the transaction.
Use `READ COMMITTED` and re-read state in a statement **after** acquiring the
gate. A savepoint may undo a rejected seat candidate; the enclosing
transaction owns the gate until it commits or rolls back.

The gate is acquired as a separate SQL statement before authorization reads
that govern mutation, existing advisory locks, row locks, or source DML.
Keep existing project, session and seat locks for their other obligations.
Within a transaction that uses them, the order is gate, binding-project
advisory lock, session-slot advisory lock, principal/parent-key locks required
for binding, seat advisory locks in sorted flat-name order per attempt, then
the existing occupancy/key row writes and their trigger writes. Re-read
occupancy under the locks before granting or taking over. If an existing
binding branch locks an occupancy or child row to discover an additional seat
before locking it, discover it first with a plain read under the gate, then
lock/re-read in the order above. Preserve the session's nonce checks.

| File and entry point | Order after the gate and commit behavior |
| --- | --- |
| `server/services/principal_service.py::create_principal`, called by the principals router and `server/main.py::_bootstrap_admin` | Read family owner and applicable protected-name policy, insert principal and its canonical claim, then initial credential and applicable audit. Drop the old table-level alias spelling lock. Bootstrap logs the conflict kind and creates nothing on conflict. |
| `server/services/principal_service.py::add_alias` and `remove_alias` (HTTP adapters in `server/routers/principals.py`) | Resolve target principal and existing normalized alias/source, check policies, write alias and projection. An exact same-owner add is idempotent. Retire by owner UUID and normalized full spelling, with optional source. Transfer is an explicit operation with the expected current owner and all supporting claims checked. Remove implicit alias reassignment and protected overrides as ways to acquire an occupied spelling, including for internal callers. |
| `server/services/address_roles.py::assign`, `unassign` (admin assign/retire in `server/routers/admin.py`) | Validate current role, target UUID, nonchaining policy and the family under the gate. Lock current role row if any, then claim/transfer, write role, finish history, insert its new interval for assign. For handover, compare the expected current holder UUID and change owner only if every remaining claim agrees with the successor after replacing the old role claim. Retire ends the interval and releases just the role's claim. A confirmed no-op produces no history. |
| `server/services/session_registry.py::seat_claim`, including `_lock_session_occupancy`, `_try_insert`, `_try_takeover`, `_retire_session_occupancy`, `_refresh_bound_claim` | Use the seat order above for assigned, continuity, preferred, runtime, generated and fallback candidates, even with inbox authz and session keys off. Read the candidate's registry state before choosing it. Skip a foreign reservation and continue only where the allocation contract permits a fallback; return a typed conflict on a required or deliberate seat. Never return a conflicting name as an unseated fallback. Reuse the same decision in `address_register` for its availability view. |
| `server/db.py::remember_seat_claimant` and new projection triggers | The seat writer already owns the gate. PostgreSQL holds the seat tuple before the AFTER trigger runs. The trigger verifies the gate without waiting, then validates/projects the live and durable claims as part of the write. Cover scope/key/project/namespace moves, claimant/host/marker updates and deletion, including old source identities. A skipped or unchanged update must not clear a durable owner. The trigger is a final database check even if the allocator passes the wrong candidate. |
| `server/services/session_registry.py::death_certify`, `seat_release`, `climb_pass`, `sweep_pass`, `sweep_idle_seats`, and `prepare_session_mint` | Same seat order before row mutations, including claimant-aware farewell in `memory_service.py::presence_farewell` and credential revocation via `server/db.py::revoke_displaced_session_key`. Mint enters the gate at the outer transaction in `server/services/session_credentials.py::issue`, before project/slot locks. Deletion of occupancy alone leaves its durable claim. Transactional rehome/reassignment must account for both claim sources. |
| `server/services/seat_homes.py::_prepare_name` / `_merge_family`, `change_home`, and startup backfill in `server/db.py::init_pool` | Gate before seat advisory and home, occupancy and durable rows. Merges combine only compatible claims and retain blocked inheritance. Startup migration uses the separate sequence below. Any domain operation touching multiple families uses one gate and one transaction or independent transactions per family. |
| `server/services/principal_rename.py::rename` / `_apply`, authorized by `server/routers/principals.py::rename_principal` | Gate before protected-target check and plan; replace the existing SHARE ROW EXCLUSIVE table locks. Apply canonical and alias changes, role/history changes, claimant/name compatibility fields, grants, memory and signal rewrites, then audit in one transaction. Dry-run uses a read-only repeatable-read snapshot. Apply always replans. |
| Non-claim mutations that touch the same rows | Before reopening rename, acquire the same gate for every write transaction that can touch these rows, including ordinary memory/grant writes in `server/services/memory_service.py`, `server/services/admin_service.py` edits/deletes/expiry, `project_alias.py::relabel` / `reverse`, `mail_signal.py::issue_signal` / `revoke_signal` / `lookup_signal`, and principal/key changes in `principal_service.py` and `session_credentials.py`. Inventory their SQL, maintenance scripts, admin jobs and standby promotion. In particular, a path that starts with a credential lock or a memory row cannot later join the protocol. |

Each source trigger must refuse a sensitive mutation without a held exclusive
transaction gate. The assertion happens before locking another row and has
no advisory-lock acquisition in it. For tables swept by rename, install the
same assertion at statement entry for *all* writes, including narrow updates
and bulk deletes, and grant sensitive DML only to the coordinated application
and maintenance roles. Keep schema owner credentials separate. Enforce this
contract for SQL operators as well as services. Multi-statement write jobs
enter the gate once at the outermost transaction. The migration runs with
writers drained before taking DDL locks. Restrict startup schema work to that
maintenance path once enforcement is enabled.

**Why it serializes.** Two participating writer transactions cannot simultaneously
hold downstream locks because they acquire the same exclusive gate first.
Ordinary reads take no row locks. Any path taking a lock that a participating
writer can wait on either enters the same gate first or must be shown unable
to wait back on the writer; otherwise it belongs in the gated set. DDL, table
locks and operator writes follow the maintenance protocol. An unauthorized
source statement fails the assertion; a trigger cannot wait for the gate
while holding an occupancy row. The next writer sees committed state only
after acquiring the gate, even if waiting for an absent spelling. The PK
and owner FK additionally reject an inconsistent projection. A failed write,
trigger, or audit rolls back the entire transaction, including role history,
credentials, and notifications. Measure transaction/lock wait time and seat
heartbeat latency on a prod-shaped restore before reopening rename. The gate
is intentionally broad; narrowing it needs a fresh lock proof.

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
  claims on the family and inheritance conditions under the gate. Update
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
  If a role survives independently, the response must say it still routes.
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
all of these as cases to measure. The audit query was exercised against 13 synthetic source rows on test
Postgres. It found one two-owner family, two same-source variant rows, one
malformed spelling and one unresolved role holder. A hostless live/durable
pair resolved to one owner, and the NULL-only blocked marker had zero owners.
Actual production counts and dispositions belong in the PM's private
preflight record.

Run the following as a read-only operator before scheduling any changes. It
uses only the current schema. Review all flagged families along with
per-kind counts, hostless and NULL claimants. The output contains private
routing identifiers; report categories and counts publicly. The normalization
expression here is the body of the proposed SQL function, inlined for the
pre-migration audit.

```sql
BEGIN ISOLATION LEVEL REPEATABLE READ READ ONLY;
WITH constants AS (
    SELECT U&'\0009\000A\000B\000C\000D\001C\001D\001E\001F\0020\0085\00A0\1680'
           || U&'\2000\2001\2002\2003\2004\2005\2006\2007\2008\2009\200A'
           || U&'\2028\2029\202F\205F\3000' AS ws,
           U&'ABCDEFGHIJKLMNOPQRSTUVWXYZ\212A' AS uppercase,
           'abcdefghijklmnopqrstuvwxyzk' AS lowercase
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
    SELECT f.*, split_part(f.full_key, '@', 1) AS bare,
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
), families AS (
    SELECT bare, count(DISTINCT owner_id) AS owner_count
    FROM resolved WHERE NOT invalid GROUP BY bare
), duplicate_rows AS (
    SELECT kind, full_key, source FROM resolved
    WHERE kind IN ('canonical', 'alias', 'role')
    GROUP BY kind, full_key, source HAVING count(*) > 1
)
SELECT r.kind, r.ref, r.raw, r.full_key, r.bare, r.raw_holder, r.owner_id,
       r.source, r.host, r.blocked, r.invalid, r.holder_problem,
       r.raw <> r.full_key AS raw_variant,
       d.kind IS NOT NULL AS normalized_duplicate,
       COALESCE(f.owner_count, 0) AS family_owners,
       count(*) OVER (PARTITION BY r.kind) AS kind_total
FROM resolved r LEFT JOIN families f USING (bare)
LEFT JOIN duplicate_rows d ON d.kind = r.kind AND d.full_key = r.full_key
                           AND d.source IS NOT DISTINCT FROM r.source
ORDER BY r.invalid DESC, r.holder_problem DESC, family_owners DESC,
         normalized_duplicate DESC, r.bare, r.kind, r.ref;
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

### Cutover

1. Rehearse on a disposable prod-shaped restore. Review every multi-owner
   family, ambiguous/missing owner, out-of-grammar row, role target that is
   not a canonical principal, and change in mail access. Same-owner,
   same-source alias variants can be consolidated with a recorded survivor
   UUID. Preserve distinct sources and raw values needed for display or
   rollback. Leave live seat IDs, project tuples, mail addresses, credential
   bindings and role history intact unless a separately approved remediation
   explicitly changes them. Require a private disposition for each blocker.
2. Drain all writers, workers, and operator jobs. Keep a consistent backup
   and record the recovery point. Acquire the gate, then migration DDL locks,
   re-run the audit, and compare against the approved dispositions. In one
   transaction install the normalizer, registry, claims, structured owner
   columns and normalized indexes; backfill and validate both projection
   directions and all FKs; install trigger and privilege guards. Include the
   behavior of the existing `remember_seat_claimant` backfill in the
   reconciliation. An unresolved conflict or a changed disposition aborts
   the transaction. Use the same migration for empty installations.
3. Keep raw values stable where possible and stage read-path changes with
   the normalized keys. Bring up only compatible application versions,
   including startup/bootstrap, jobs and the standby projection
   (`server/standby.py`) before allowing promotion. Reject older writers
   while the guards are installed. Compare the resolver and register against
   preflight expectations, refresh routing caches, and check seat heartbeats,
   role handover and legacy aliases before ending the write outage. Keep
   rename closed.
4. Before write traffic resumes, rollback is transaction abort or an ordered
   down migration under the same drain and gate, restoring old triggers,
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
in every mode.

| Dimension | Values to parameterize | Expected invariant |
| --- | --- | --- |
| Inbox authz | off, report, enforce | Ownership and mutation result identical. In enforce, check inbox authorization for A and B. In report, check the expected would-refuse decision. Off retains its existing read semantics. |
| Authentication and keys | authenticated, unauthenticated legacy where supported; session keys off, on in scope with a bound credential, on out of scope with a machine credential | Authenticated ownership uses the principal UUID. Unknown callers cannot displace an owner. A bound credential also needs the existing slot, nonce and binding proof. |
| Holder state | A canonical active or inactive, A alias for **each** source including rename, A role, A live seat (fresh, stale, certified dead; host present or NULL), A durable-only seat, A mail-blocked owned seat, NULL-only live/durable claimant, blocked NULL-only marker, A with mixed same-owner claims, free | Preserve all active reservations even when the owner or occupancy is inactive. NULL-only and free have no owner. Existing blocked mail and occupancy rules still apply. |
| Spelling | exact, ASCII case, edge space/tab/Unicode separator, normalized legacy alias and source, bare versus qualified in both directions, qualified siblings, malformed input | Same bare family arbitrates conflicts. Qualified-only routes remain exact in the absence of a bare route. Malformed input is rejected without side effects. |

| B's path | A owns the family | Unowned or free | Same owner or authorized transfer control |
| --- | --- | --- | --- |
| Principal create, bootstrap | Conflict even for a protected alias, held role or hostless seat. Bootstrap emits reason without creating credentials. | Create subject to ordinary constraints. | Existing canonical conflicts; bootstrap still recognizes an existing active admin. |
| Add alias, internal add/reassign | Conflict across all sources. No exact raw or normalized variant changes A's owner. | Add, preserving source. | Same normalized full spelling/source is idempotent for the same owner. Additional sources add provenance. Explicit transfer requires every surviving claim to agree. |
| Role assign | Conflict or existing authorization refusal. | Assign to verified UUID if role policy allows. | Repeated same holder returns unchanged. First assignment still obeys reserved route policy. |
| Role handover and retire | Stale expected holder fails. A compound claim prevents transfer to B. Unauthorized retirement leaves A's role and history intact. | No-current-role retirement is a no-op. First assign follows assign policy. | Authorized role-only handover changes one owner and one history interval; B receives open role mail and A loses role access. Authorized role-only retire reports a change and invalidates. |
| Seat claim, required launcher assignment, runtime reseat, continuity/renewal, preferred and generated candidates, fallback, trigger-only guarded insert/update | Decline contender's candidate or refuse an exact grant; A's durable ownership and binding survive. Project/lane fallback never reports the conflicting spelling as granted. Death alone does not transfer ownership. | Verified claimant can reserve if seat rules allow. NULL claimant can use only a legacy unowned path; blocked state still blocks mail. A trigger-only write checks the same invariant. | Same-owner renew/reseat preserves bindings and source claims. Explicit seat-only handoff follows the documented mail and slot policy. Bound-credential cases also test the incumbent nonce and revocation behavior. |
| Rename apply, dry-run, keep and drop alias | Conflict with no changes to either principal, mail, grants, signal, audit or roles. Dry-run and apply agree with no intervening writes. | Destination can become canonical. Old-name routes follow the validated retirement plan. | Promote own rename alias; reject self-rename and own seat destination as above. Rename onto own role, away, then round-trip with both alias settings; assert role closed on vacating, exact history counts, and expected old-name mail/listen behavior. |
| Alias retire, and seat release/death/merge | Another owner's claim cannot be retired via B's path. | Missing source returns unchanged or not found as appropriate. | Authorized retire only removes its own source. Last alias stops alias routing; a surviving independent claim remains reported. Seat maintenance preserves durable owner and mail blocking unless the explicit transfer is authorized. |

Run with two independent database connections and a barrier for every unordered
pair of mutation paths in the table, including each path paired with itself.
Exercise both transaction orders, and canonical/alias/role/seat inserts on
the same free family. An exclusive pair has exactly one winner. With an
authorized release/transfer, assert the outcome of the corresponding serial
order. With same-owner additions, keep both valid sources. Include races with
key rotation, seat release/trigger, role-only retire, and the ordinary memory
and signal write paths that intersect rename. Pause after the first writer
takes the gate, let the second reach its gate, then commit or roll back the
first. Assert bounded completion, no deadlock, no uncommitted success and a
single committed owner. Include a failure after side effects have been staged
and a stale dry-run followed by an apply. Verify guarded direct DML refusal
without the gate and constraint refusal for an inconsistent source write
with the gate. Compare row counts, audit and role intervals, credentials,
effective inbox reads, notifications and mail inheritance on success and
failure. Use separate processes for cache tests and rebuild the projection
from sources as the final consistency check.

## Phasing

1. First implementation PR is the read-only audit, pure SQL/Python
   normalization with parity tests, and a prod-shaped synthetic fixture.
   Ship the audit as an operator command that requires no schema install.
   Keep the new normalizer off the request path and rename closed. This PR
   can stand alone and gives the PM the data needed to approve the next one.
2. Add the registry, trigger coverage and one writer protocol for create,
   aliases, roles, seats and their maintenance paths in one enforcement
   cutover. Keep rename closed. A partially routed registry may run in
   shadow for comparison, with no path treating it as authoritative.
3. Complete the rename-wide writer inventory and guard enforcement, test
   read paths and all races on a prod-shaped restore, then seek the PM's
   approval to reopen rename. Clear the backlog entry when the acceptance
   tests pass and reopening is approved.

## Decisions for the PM and owner

| Question | Recommendation |
| --- | --- |
| Can qualified aliases with different owners coexist in one bare family? | Reserve the family to one owner. Keep exact-only routing and review each audit collision. If coexistence is required, design a separate qualified ownership model with a database-checked bare overlap rule before implementing. |
| What should a role targeting a project, seat or missing name become? | Require a reviewed mapping to a principal or an explicit retirement. A future project-owned route needs its own ownership and authorization model. |
| Can a different principal automatically inherit a dead seat? | Require a verified, explicitly authorized seat-only transfer with expected-owner checking and existing mail/nonce guards. Confirm which existing launcher mechanisms qualify. Keep death and no-current-row semantics separate from ownership. |
| Can an owner move somebody else's alias as a convenience? | Require an explicit transfer with the expected owner and the full set of supporting claims under the gate. Keep configured owner/protected policy as an independent check. |
| May an old spelling still route after rename or alias retire? | Preserve deliberately independent claims and enumerate them in the plan/result. Close the departing self-named role when vacating the canonical name. Require an explicit choice on independent seat or alias continuity. |
| What about legacy values outside the routing grammar and contested rows? | Stop cutover on unresolved values, preserve the raw evidence, and obtain per-family disposition. Never choose a winner from recency, source order, or row order. |
| Is the global gate acceptable? | Require throughput, gate wait, and renewal latency measurements on the restore before cutover and before reopening rename. Keep rename closed if the broad write fence is too expensive. |
