# Role mail release rehearsal

The live rehearsal passed on synthetic PostgreSQL at `localhost:5433`
on 2026-12-28. It booted `05140e2` and tested candidate
`4633d07626f3946ba7dff8a673425cdf57235bd3`. The starting fixture contained 217,000 memories,
including 142,000 inbox records and 27 seat rows, plus 503 durable seat
claimants and 26 principals. Inbox records included subjects, threads,
read-state, lifecycle status and timestamps. Their role stamp fields
started empty, as they would before this feature is first enabled.

Run from the repository root with the existing server interpreter.

```sh
PYENV_VERSION=engram-3.12 pyenv exec python scripts/release-rehearsal-role-mail.py --candidate 4633d07 --port 0
```

The rehearsal chooses a loopback port, owns its scratch database and
processes, and emits a JSON report. Its port was released and its scratch
database was dropped. This seat had no authenticated port-registry
operation available. The production and standby databases were outside
the run.

## Index preparation and migration

| Index | Original ShareLock window (ms) | Original concurrent INSERT (ms) | Concurrent build elapsed (ms) | Observed concurrent lock span (ms) | Longest concurrent INSERT (ms) | Concurrent WAL bytes |
| --- | ---: | ---: | ---: | ---: | ---: | ---: |
| `role_mail_inbox_recipient` | 35.65 | 39.36 | 74.37 | 67.23 | 3.92 | 34,312 |
| `role_mail_inbox_sent_occupancy` | 29.95 | 33.11 | 75.60 | 67.57 | 3.68 | 24,728 |

The original DDL was tested one index at a time on the shaped table.
An INSERT started while its ShareLock was held. Each isolated build was
rolled back before running the shipped out-of-band variant. The old
startup transaction could retain the locks beyond the individual build
windows. The concurrent variant held ShareUpdateExclusiveLock in the
observed samples, with ten INSERT samples per index. The lock spans are
sampled lower bounds. Build elapsed time bounds the span from above.
The original probes were below two seconds in this fixture.

The out-of-band build retained the same valid index OIDs when rerun.
Run it with autocommit and stop on errors.

```sh
psql -h localhost -p 5433 -U engram -d "$REHEARSAL_DB" -v ON_ERROR_STOP=1 -f scripts/role-mail-indexes.sql
```

Candidate startup verified both indexes as valid. A separate live boot
with a deliberately invalid recipient index and an absent sender index
completed normally. Startup logged the invalid index and `/health`
reported both statuses. History remains available through PostgreSQL's
available query plans.

| Initial candidate startup measurement | Result |
| --- | ---: |
| Schema SQL | 13.32 ms |
| Migration SQL | 119.33 ms |
| Database initialization including commit, reconciliation and verification | 329.51 ms |
| WAL during database initialization | 528,928 bytes |
| Process launch to healthy HTTP | 25.20 s |

WAL deltas use `pg_current_wal_lsn()` and are instance-wide measurements.
The first startup INSERT sampler stopped before taking any samples because
it inherited an already-set stop event. The corrected sampler was verified
in a separate run using the same database shape, baseline and candidate.
It recorded 1,432 INSERTs through startup with a
maximum of 173.41 ms. That run measured
263.16 ms and
832,816 WAL bytes during database
initialization. The WAL window can include concurrent probe writes.

### Public row counts around the main migration

| Table | Before | After |
| --- | ---: | ---: |
| `address_role_history` | 0 | 0 |
| `address_roles` | 0 | 0 |
| `audit_log` | 6 | 6 |
| `consent_grants` | 0 | 0 |
| `lesson_reads` | 0 | 0 |
| `mail_signal` | 0 | 0 |
| `memories` | 217040 | 217040 |
| `principal_aliases` | 0 | 0 |
| `principal_keys` | 6 | 6 |
| `principals` | 26 | 26 |
| `project_aliases` | 0 | 0 |
| `request_log` | 0 | 0 |
| `role_mail_legacy_evidence` | absent | 0 |
| `role_mail_occupancies` | absent | 0 |
| `seat_claimants` | 506 | 506 |
| `seat_homes` | 3 | 506 |
| `seat_merge_snapshots` | 0 | 0 |

The seat-home startup preparation added 503 rows for seeded historical
claimants. It ran after database initialization and before the health
check used for the after-count.

## Beat writes during claims

| Build | Seat rows at end | Beat writes | Parallel claim requests | p50 (ms) | p95 (ms) | p99 (ms) |
| --- | ---: | ---: | ---: | ---: | ---: | ---: |
| `05140e2` | 42 | 80 | 4 | 19.43 | 23.68 | 24.31 |
| `4633d07` | 49 | 80 | 4 | 12.01 | 19.57 | 24.66 |

Each build received two waves of 40 simultaneous seat-row metadata
updates, 200 seconds apart. Eight database connections handled the beat
work and the latency measurement includes connection queue time. One
role-bearing worker was among the candidate's 40 beat targets. Each wave
ran with a real same-seat renewal and a separate fresh claim. Both
builds completed all requests without a reported deadlock.

A deterministic overlap held the seat row until PostgreSQL reported the
renewal waiting on it. The metadata write completed in
14.42 ms on the
baseline and 2.07
ms on the candidate. The renewal then completed on the same seat.

The ordinary claim acquires its project, credential and seat locks
before reaching the seat row and updating the durable claimant. A beat
holds the seat row and its trigger reaches the durable claimant in the
same row order. With an unchanged occupant the trigger has no claimant
row to update. There was no inverse lock dependency in the tested
steady-seat paths. Alias maintenance and concurrent schema changes were
outside the beat test.

Startup now commits the schema transaction before reconciling role
heads. Reconciliation skips locked rows and has a 250 ms table-lock
timeout. The boot regression test held a stale claimant row at the
transaction boundary, observed one deferred head, and completed. Once
unlocked, a reconciliation cleared the row and a repeat cleared zero.
The send-time guard still checks any deferred head.

## Bridge, rollback and role assertions

| Live path | Send-to-wake elapsed (ms) |
| --- | ---: |
| Baseline bridge claim and wake | 1024 |
| Existing watcher after upgrade | 835 |
| New current-bridge claim and wake | 458 |
| New old-bridge claim and wake | 453 |
| Existing watcher after rollback | 1340 |
| Existing watcher after return to candidate | 1106 |

The old watcher process and its claim nonce survived all three version
transitions. The rehearsal sent mail through the actual bridge client
and observed the running watcher's wake output. The same original
session credential continued to authenticate after the transitions. Both
bridge versions made new ordinary claims and woke with role assignment
absent.

The launcher received the exact accepted role echo. Certified PM mail
was readable by the successor. A worker received
`role_history_disabled`. The old server then reused the certified
predecessor's exact address for an ordinary claimant while leaving the
legacy durable pointer in place. Returning to the candidate cleared
one stale head. Mail to the replacement lacked the old role stamp, and
the successor could still read exactly the earlier stamped envelope.

All 32 focused release tests passed with CI enabled, including the
registered MCP tool over loopback, invalid-index handling, and the
locked-row boot regression. Use a unique scratch database name for
parallel runs.

```sh
CI=1 ENGRAM_TEST_DB_HOST=localhost ENGRAM_TEST_DB_PORT=5433 \
  ENGRAM_TEST_DB_USER=engram ENGRAM_TEST_DB_NAME=engram_test_gate \
  PYENV_VERSION=engram-3.12 pyenv exec python -m pytest -q \
  tests/test_role_successor_mail.py tests/test_role_mail_indexes.py
```
