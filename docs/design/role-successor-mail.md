# Role successor mail

ROLE-SUCCESSOR-MAIL-1, design for review. A live session with an assigned
role can read the original inbox records sent by or delivered to a
certified-dead predecessor in the same namespace, canonical project,
person and role. The server decides eligibility. A harness, provider,
model, principal and box can change between the two occupancies. They
supply attribution or credential evidence and do not partition the
transcript. Mail remains where it was delivered.

Today an inbox read by ID checks the sender and address holders.
`inbox_authz._resolve_routes` gives a retired address to its durable
claimant principal, which cannot authorize a successor using a different
principal. The role grant described here supplies a new message-level
read permission. Keep it out of `held_addresses`, inbox listing, wait,
signals, unread summaries, read cursors, reply identity and address
allocation.

## Role assignment at grant

This is the role-assignment portion of
[working state by role, phase 2 PR 3](working-state-by-role.md#role-authority-and-concurrency).
Reuse its person resolver, registered slot identity and canonical project.
The closed set is exactly `senior_staff`, `product`, `pm` and `worker`.
The launcher uses its stored role for each launch surface. A night-shift
PM is `pm`. Builders and reviewers are both `worker`, and launch labels
and display names are presentation. The reserved `admin` principal uses
its existing path. `unseated` is reserved for the later working-state
resolver.

Add `principals.assign_roles BOOLEAN NOT NULL DEFAULT false`. Principal
scope lets operators manage the dedicated launcher authority through
existing provisioning and key rotation. Set or clear the flag with
`PATCH /admin/principals/{name}` and audit the actor, target and old and
new values through the existing principal update audit. Only an
authenticated credential with `credential.kind == "machine"`, whose
principal has `assign_roles = true` and write access to the seat
namespace, may assign roles. The same check applies in enforce, observe
and legacy inbox modes. `is_admin` never implies `assign_roles`. Reject
role requests from session children and any other unauthorized caller
with 403 `role_assignment_required`. Give an authorized launcher a
sanitized 422 for an unknown, null or non-exact role. `assigned_by` retains its existing
allocation meaning and is never proof of who assigned the role.

The proposed launcher contract uses the existing pending session key
workflow. The machine parent for the intended holder calls
`POST /session/credentials` with the exact project, session key and
process nonce. It provides the pending key's public `key_name` to the
launcher through the trusted launch path and delivers the bearer only to
the child through the existing credential channel. The launcher sends
this JSON to `POST /session/claim` using its own machine credential.

```json
{
  "project": "example-project",
  "session_key": "<registered-slot-key>",
  "session_nonce": "<process-nonce>",
  "provider": "example",
  "host": "<host>",
  "preferred_seat": "example-project-example-2",
  "assigned_by": "launcher",
  "runtime_seat": false,
  "assigned_role": "pm",
  "holder_key_name": "<pending-session-key-name>"
}
```

The role and holder fields must appear together. Require project, session
key, nonce and a registered target slot. The example includes the existing
optional allocation fields. A numbered assignment still follows the
existing rule for `preferred_seat` and `assigned_by`. Reject runtime seat
moves on the role-grant path. Omission of both new fields preserves ordinary
claim semantics and cannot attach a role to a new occupancy.

In the claim transaction validate the launcher permission against current
principal and key records, resolve the pending key by its server-issued
name, and check it and its parent are usable. Check its namespace ceiling,
canonical project, exact session key, nonce and registered launch target.
Use the holder from that key for claimant checks and binding. Keep the
launcher as the assignment actor. Derive person from the authenticated
holder's principal record using exactly `COALESCE(person, name)` from
`project_partition.py`, and save that text at grant. The wire has no person,
principal, ordinal or namespace override. Use the seat and inbox services'
server-selected namespace. A grant returns the usual seat confirmation
and accepted `assigned_role`. The response never returns a holder bearer.
The child can renew its exact binding with the normal claim contract
without either new field. On an accepted launcher grant (including a
matching retry), the response adds exactly one field to the ordinary
claim response, `assigned_role`. The minimum success fields the launcher
must validate are:

```json
{
  "status": "ok",
  "seat": "example-project-example-2",
  "assigned_role": "pm"
}
```

Keep the current response fields and their semantics. An ordinary claim
or child renewal omits the acceptance echo. The launcher records a role
grant only when the response succeeds, has a granted seat and echoes the
exact requested `assigned_role`. A missing or mismatched echo is a
failed role grant. A 200 alone does not authorize using or recording a
role. Report the failed role grant to the launch caller. If an ordinary
launch is desired, handle it explicitly as unassigned.

| Server | Launcher claim | Result |
| --- | --- | --- |
| New | Sends both role fields | Authorized, valid grant returns the accepted `assigned_role`. The launcher validates the echo before recording the role. Invalid grants are refused. |
| New | Omits both role fields | Ordinary claim or renewal without an acceptance echo. A new occupancy has no role. |
| Old | Sends both role fields | The old request model ignores extra fields and can return 200 for an ordinary claim. The missing echo fails the role-grant check. The occupancy has no role. |
| Old | Omits both role fields | Ordinary legacy claim, with no role. |

Take the existing project rewrite and lifecycle locks in their established
order before writing the seat row, binding the child, storing the durable
assignment and auditing the grant. Commit those operations together.
A retry by the authorized launcher for the identical held assignment is
idempotent, including when the pending key is already bound to that grant.
Refuse role changes or a different holder on that retry. Role and person
are fixed for that occupancy. Fence a single held PM per namespace,
canonical project and person, as specified by the working-state design.
A close can release the fence. Only certified death confers predecessor
eligibility. Revalidate the live holder's effective person on every
history authorization, and require a new assignment after a person
change. Preserve the previous occupancy and its original person.

## Durable occupancy and mail evidence

Add `assigned_role`, effective person and the assignment reference to the
seat row and persist them with durable `seat_claimants` data. That table
currently has one mutable address head per namespace, seat and project.
Keep that head available to existing resolution, and retain append-only
occupancy records under it, for example in a child table keyed by grant ID.
Every role-bearing occupancy records the exact session key, nonce, seat and
verified child key ID, project, grant time, end boundary and authority.
A re-grant can update the head but must not overwrite the earlier role
or certification evidence. Keep credential material out of these records.
Seat relocation, relabel, merge, release and sweep have to preserve the
historical association or quarantine it when it cannot be proved. Clear
the live role on an unassigned re-grant. Use the exact held session
credential available today. Working-state writes will add the registered
slot ordinal and durable binding generations, with exact generation
validation and close/write fencing. The mail grant is an input to those
bindings and has no working-state write dependency.

On certification, link the server-accepted death certificate to the exact
occupancy under lifecycle locks. Require the same seat, namespace,
canonical project, session key and nonce, a death time at or after grant,
and authority from the existing exact-close policy. Under the same
lifecycle locks, pin the certificate ID and exact revision on the
durable occupancy row and retain that verified revision immutably.
Eligibility uses only the pinned proof. Never consult the replaceable
death head keyed by session key, even as fallback. A later certificate
at that head cannot qualify an earlier occupancy or invalidate its
independently retained, valid pinned proof. A release that removes the
live row still leaves the durable occupancy available for validation of
an exact certificate under the same close authority. Nonce-less, missing,
stale, mismatched or unverified certificates, and certificates known
only from the replaced or current mutable head, confer no access.
Release, expiry, heartbeats and watcher state supply no death evidence.

Use the original per-recipient inbox rows as the source of truth.

- Received mail uses the actual delivery address, including a qualified
  address when the host qualification matches the recorded route. Record
  server-resolved recipient occupancy on new seat deliveries in the send
  transaction under the seat lock. Include pre-grant queued mail only when
  the registry proves it was delivered to that occupancy. For a later
  delivery, the durable assignment must still match the current seat row's
  nonce, session key and child credential ID. A reused or absent seat
  receives no role stamp from the historical pointer.
- Sent mail uses the authenticated sender binding already stamped on sends
  (`from_seat`, `from_child_key_id`, `from_nonce` and bound project).
  Validate against the durable occupancy. A display `from`, a project
  header, a lane or a shared principal is insufficient evidence.
- For older envelopes, accept only delivery routes and time windows proved
  by durable occupant history or audited evidence. Apply a time window
  only where the exact address had a unique owner throughout that window.
  Older sent rows without authenticated seat provenance need an explicit
  per-message proof from a trusted source. Leave uncertain rows out.
- A group or project address and a thread's participant list do not expand
  authority. A successor can read the copy delivered to its predecessor,
  or copies its predecessor sent. It cannot read another recipient's copy
  merely because the predecessor was a participant.

An address may be reused across roles, people or projects. When a reused
address lacks an unambiguous historical mapping, deny that row even if
its text label is identical. Recognize project aliases with the existing
server alias resolver in a transaction snapshot. Compare canonical project
on both occupancy sides without rewriting seat addresses. Project relabel
and reversal must honor the same lock and reconcile assignment and PM fence
collisions before committing. Treat an approved alias family as one
disclosure boundary and include that fact in alias-change review. A rename
must neither orphan valid history nor admit a same-spelled seat from
another project.

## Read API and bridge

`POST /memory/role-history` requires an authenticated, currently held session
credential and namespace read access. Recheck the credential, effective
person and exact current role-bearing seat alongside the query. A machine
or principal bearer by itself, a pending or revoked child, a request header,
a supplied identity or a presence row cannot select a live seat. A closed,
superseded, quarantined or misbound seat receives a structured 403. Apply
the same rule in the get-by-ID fallback and every serving mode. If session
credentials or verified assignment are unavailable, close the new path.
Respect the existing admin and owner permissions on existing endpoints.
This endpoint has no override for listing another role or person.

History is on for `senior_staff`, `product` and `pm` in the proposed
initial policy. Concurrent `product` sessions for the same tuple share
the eligible predecessor history, as do concurrent `senior_staff`
sessions for their tuple. Neither sees a still-live peer's mail through
this grant. Store `worker` assignments but disable worker history
centrally, including get by ID. Builders and reviewers share `worker`, so
enabling it would give every reviewer the builders' correspondence and
vice versa. The stored roles have no defensible finer distinction today.
Return 403 `role_history_disabled` to an otherwise valid worker. Any
later decision to enable it must accept that exposure or define a genuine
role boundary with the launcher and the working-state design.

The request takes optional `query` (bounded literal case-insensitive
substring over subject and body), `since` (inclusive), `until`
(exclusive), `thread_id` (exact), `counterpart` (exact address),
`limit` (default 25, maximum 100) and an opaque `cursor`. Dates require
a timezone. For received mail the counterpart is the envelope sender,
and for sent mail it is the copy's delivered recipient. Bind SQL
parameters and escape literal search metacharacters. Apply the same
authorization predicate before filtering, ordering or limiting. Use
keyset pagination ordered by descending `created_at` and a unique
immutable row ID, fetch one extra authorized row and return
`next_cursor` or null. Bind the cursor to the session assignment and
normalized filters, and reauthorize every page. Changes in certification
or deletion can change subsequent results. Return no global counts.

Each item has message `id`, UTC `created_at`, `sender`, `recipients`,
`subject`, `body`, `thread_id` (nullable) and `matches` such as
`[{"direction":"to","seat":"example-project-example-2"}]`.
Use one result per stored envelope. Include both matched directions
when applicable. Expose original envelope recipients only where recorded
as part of the visible envelope. Otherwise return the actual delivery
address. Preserve verified owner and relay presentation from the
existing renderer. Render the source seat in each match as “to …” or
“from …”. Include retained resolved, archived and superseded messages
as history. Exclude expired, deletion-requested and purged rows.

Use one eligibility helper, called only by `POST /memory/role-history`
and the read-only fallback in `POST /memory/get` for an inbox message
by exact ID. The get fallback loads the candidate row by inbox namespace
and message ID. Any supplied legacy address selector must agree with its
delivery address. Preserve existing direct sender, address-holder and
operator reads. History and a role-only get perform no mail writes,
including updates to `last_used_at` or `read_by`, claim refresh and
signal changes. `_change_inbox`, reply-as, ack, archive, resolve and
resolve-thread stay on existing `held_addresses` and sender authority.

Implement one `memory_role_history` tool in the shared MCP bridge with
the same filters, cursor and attribution across every harness. Use the
ordinary scoped session credential and HTTP client without invoking the
inbox polling, ack or watcher path. Plain HTTP uses the same server
endpoint. The shared bridge advertises claim-grant support together with
history endpoint support from server capabilities and reports unavailable
support clearly on older servers. The launcher can use the capability to
avoid sending an unsupported role grant. The response echo is mandatory
even when support was advertised. The launcher app may surface this API
using equivalent authorization and the same stored role; its own
project/role grouping does not authorize access to server-held mail.
No new third-party dependency is required.

## Resolve and archive decision

Both options prohibit acknowledgments, impersonating the predecessor,
deletion and any successor-based expansion of inbox, thread or bulk
mutation authority.

- **A, read only.** Refuse resolve and archive when role succession is
  the only source of authority. Enable only A until the owner explicitly
  chooses B.
- **B, explicit open-message actions.** Allow resolve and archive for one
  authorized open envelope via a dedicated history action with a message
  ID. Recheck current holder, certificate, eligibility and open state in
  the mutation transaction under the lifecycle and message locks. Reuse
  the existing lifecycle transitions and never update `read_by`. One
  transition and one audit record commit together. A retry after a
  successful transition is a no-op. Record actor principal and seat,
  predecessor grant and seat, message ID, action and time. Render it as
  “by <successor> as role-successor of <seat>”. Existing archive is a
  global hide for that envelope and can affect a living correspondent.
  Keep the envelope visible in role history under the read policy above.
  Prefer B for closing inherited obligations if the owner approves that
  effect. Never delete.

## Backfill and exposure

New schema fields start empty. Pre-ship grants without approved mapping
confer zero successor access. Perform one owner-approved migration from
trusted launcher records beginning at launcher release 380 and explicit
owner-approved rows for older grants. A display name is never evidence.
Dry-run an inventory of exact namespaces, canonical projects, seats,
session keys, nonces, role, person evidence, grant windows, certificates
and proven envelope coverage. Keep bodies and credentials out of the
report. Review collisions, occupant reuse and uncertain identities
before approval. A mapping must establish the historical person with
verified identity evidence. A principal's current person alone cannot
prove past ownership.

Apply the approved manifest transactionally under the same lifecycle
locks. Pin its digest, evidence references, operator, approval, counts
and per-occupancy outcomes in the audit log. Skip ambiguous or missing
mappings and report them. Make retries idempotent by immutable
occupancy identity and manifest version. A conflicting repeat needs a
new audited repair decision. Preserve existing claimant behavior and
mail bodies. Recovery can disable role authorization and revoke an
erroneous mapping under audit, without rewriting transcripts. Ship the
server contract before enabling launcher role grants or the bridge tool.

The disclosure includes every retained, provable envelope to or from an
eligible predecessor, including old private DMs written before role
continuity existed. Content has no special treatment based on its
subject, sender or model. Approval of historical mappings authorizes
that exposure; recipients should be treated as role addresses for
future correspondence. A compromised launcher with assignment authority
can assign eligible roles across its authorized launch targets, so keep
the permission on dedicated operator-controlled credentials and audit
assignments. Session impersonation, spoofed labels, borrowed principal
tokens, another person's keys and stale credentials cannot substitute for
a current exact binding. A live predecessor remains outside the grant
even after a timeout or an uncertified takeover. The steady-state role
key contains only namespace, canonical project, person and role.
Admin and owner bypass behavior stays on existing paths.

## Implementation details

The pending child credential and its exact session key are the launch
registration for this slice. On send, record both the recipient occupancy
and the sender occupancy when their role authority can be verified. Check
the sender's effective person at send time as well as authenticating the
sender binding. This also fences an old seat whose principal has since
been assigned to another person. Ambiguous merged address heads stop
stamping new deliveries. Existing proven envelopes retain their provenance.

The send transaction checks the exact seat tuple for both recipient and
sender stamps and clears outdated address heads. Startup also reconciles
those heads and logs the count. Neither cleanup rewrites older envelopes
with verified stamps. A rollback release can leave stale address pointers,
so forward recovery performs reconciliation before serving requests. The
reconciliation runs after the migration commits, skips locked rows, and
logs both counts. A table-lock timeout schedules a backlog count outside
the timed transaction so startup can continue. A deferred head still has
to pass the send-time guard.

The shared bridge reads capabilities from `GET /session/role-capabilities`.
History reports the actual recipient of each stored envelope. It exposes
the server's verified owner marker and the original seat attribution.

`scripts/role-mail-backfill.py` consumes a UTF-8 JSON manifest. Each row
identifies an occupancy with `id` (UUID), `project`, `person`, `role`,
`seat`, `session_key`, `nonce`, `granted_at` and `evidence_ref`. Use the
canonical project name. Include `host` to validate qualified deliveries.
The `messages` array identifies the exact envelopes with a numeric
`row_id`, `direction` (`to` or `from`) and `evidence_ref`. An export may
include the session's `harness`, `model`, and `ended_at`; message details
may include `with_owner` (boolean), `sent_at`, `sender`, `recipients`,
`subject` and `body`. Dates should include the time zone.

Generate the owner review pages using only that manifest, and run the
default dry run against the intended database to validate the evidence.

```sh
python scripts/role-mail-approval-page.py manifest.json review-pages
python scripts/role-mail-backfill.py manifest.json
```

The generator creates a new private directory with one Markdown page per
project. Each page shows the first eight characters of the SHA-256 of the
manifest's exact bytes. Rows with a numeric `certificate_id` and a
`certificate_revision` are grouped by project, person, and role. Set
`certified: false` to flag a row for individual review. Rows missing the
certificate pair are also flagged. A certified group has one decision
line and each flagged row has its own. Each line shows an eight-character
check code. It is the first eight hex characters of SHA-256 over
`<full manifest digest>:<kind>:<occupancy UUID>`, using `certified` with
the first occupancy in a group or `flagged` with that row's occupancy.

Record the owner's answers in a JSON file with `reference` (where the
owner's decision was recorded), `digest_prefix` (the eight characters
named by the owner), `manifest_sha256` (the full digest from the dry run),
and `decisions` (a mapping of the pages' check codes to `yes` or `no`).
Record every check code across all project pages exactly once, including
explicit no answers. Apply rejects the entire record if a code is unknown,
missing, or repeated. Apply the approved rows with the recorded answers
and operator attribution.

```sh
python scripts/role-mail-backfill.py manifest.json --apply "$manifest_sha256" \
  --approval recorded-approval.json --operator example-operator
```

Apply still verifies an exact death certificate for every selected
occupancy. A flagged row needs its individual yes and matching
certificate evidence. If a row lacks that evidence, obtain it through the
usual certificate workflow, add it to the manifest and submit the new
digest for approval. Older envelopes without explicit evidence remain
unavailable.

## Inbox indexes at release

Before deploying the server, run `psql -v ON_ERROR_STOP=1 -f
scripts/role-mail-indexes.sql` against the intended database with autocommit.
The two inbox expression indexes build concurrently. No application
startup builds or repairs either index. A failed concurrent build can
leave an invalid index behind. Inspect the startup warning and the
`role_mail_indexes` object in `/health`. An operator must explicitly
drop an invalid index concurrently before rerunning the script.
History remains available if either index is missing or invalid.
PostgreSQL then chooses a slower plan. The primary reports degraded
health and sets `checks.role_mail_indexes` to false. Startup and mail
access continue. Standby reports the same index details and check using
read-only catalog queries against the replica. Standby does not serve
role history, so this check is informational there. Standby readiness
continues to depend on its regular database, embedding, and freshness
checks.

## Acceptance tests after design PASS

Write the tests before implementation.

- Parameterize successors over Claude Code, Codex, Cursor and Grok
  principals. Switch principal, model, provider and box and verify the
  same person/project/role gets the same received and sent records through
  the shared bridge and direct HTTP. Exercise a verified owner DM.
- Deny live, released-only and uncertified predecessors. Assert nonce-less,
  stale and mismatched certificates fail through both read paths. Replace
  the mutable death head under a reused session key and prove it cannot
  confer access. Prove an exact, pinned ID and revision continues to
  authorize its original occupancy independently of the new head. Reuse
  the address with a new occupant and test historical, post-certification
  and ambiguous delivery cases.
- Deny different role, namespace, canonical project and person. Exercise
  fallback person, person reassignment, an alias chain and a rename or
  reversal. Deny worker history even when a builder and reviewer share
  an assignment. Verify concurrent same-tuple product and senior staff
  sessions each share eligible certified history within their role.
- Test all four old/new server and launcher combinations. Exercise an
  old-server 200 that silently drops the unknown role fields, and assert
  the launcher records no role and neither read path grants successor
  access. Require an exact echo on success, including when capability
  discovery advertises support. Test the shared bridge on both versions.
- Verify the audited principal PATCH grants and revokes `assign_roles`.
  Require machine credential kind and namespace write access even in
  observe and legacy mode. An admin flag alone confers no grant authority.
- Refuse self-assigned roles, invalid labels, launcher keys without
  `assign_roles`, child-key grants and forged or stale pending bindings.
  Verify idempotent grant and renewal, conflicting retries, transactional
  rollback and the PM fence under concurrent grants.
- Verify a sent envelope survives with the predecessor attribution.
  Deny spoofed sender labels, adjacent thread copies and envelopes with
  missing proof. Verify visible archive and resolve history and deny
  expired and deletion-requested mail.
- Compare inbox listing, unread totals, read flags, wake events, signal
  cursors and delivery state before and after history and role-only get.
  Check ack, impersonation and delete denial, including attempts to pass
  the predecessor address or ID as a selector. Regression-test existing
  operator and direct-party paths. For option B, also verify open-only
  transitions, one audit event on retry and no mutation after revocation.
- Exercise literal text search, timezone boundaries, exact threads and
  counterparts, equal-timestamp page boundaries, cursor misuse and
  invalidation after session close. Show no unauthorized rows affect page
  order or page fullness.
- Prove a pre-ship seat is invisible before approved backfill. Verify
  audit, idempotence, incomplete evidence and refusal of inferred roles.
- Run a real local server against the disposable PostgreSQL instance on
  port 5433 with explicit `ENGRAM_TEST_DB_HOST`, `ENGRAM_TEST_DB_PORT`,
  `ENGRAM_TEST_DB_USER` and a unique `ENGRAM_TEST_DB_NAME`. Grant a PM
  seat under one harness principal, send and receive mail, certify its
  death, grant the successor under a different harness principal and run
  the tool and HTTP assertions through their normal entry points.
