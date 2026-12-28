# Role mail release rehearsal

## Release candidate re-run

With 40 live FIFO watchers, the no-wake gap was
92.06 / 92.31 / 156.36 s (min / median / max) on upgrade and
88.19 / 101.55 / 154.47 s when restarting the old
build into itself. All 40 seats regained fresh COVERED status within
21.98 s of healthy HTTP on upgrade, and all 40 queued
messages woke their seats exactly once. The timed repeat also delivered
all 40 queued wakes once, with fresh COVERED on the final seat
41.47 s after healthy HTTP.

On 2026-12-28 the live rehearsal passed on
`e12e4459538a22aef0f620b861ddf5f7cb2b6015`. It merges the rehearsal fixes from
`7e3507aeeac1f3c6aaee595a071783b5eeff05e6` into `9ef26ee8cd481d824f03e7d8a2c334073175345a`, the merge of
`origin/main` at `c60c2e9` and the approval-page tip `9ea5a86`.
The server, bridge and migration files are byte-identical to `9ea5a86`.
The diff against that tip contains `BACKLOG.md`, the acceptance driver,
the rehearsal script and the focused tool test.
The earlier measurement below used `4633d07`.

The first rerun stopped when the harness's long-lived PostgreSQL
connection closed before the final candidate seat count. The postmaster
start time predates the failure and both idle-session timeout settings
were zero. The test role had a 20-connection cap and concurrent suites
were reported. Access to the PostgreSQL log was denied, so the disconnect
trigger remains unverified. The harness now opens a connection for each
database phase, opens a fresh connection for each post-beat count, and
writes partial JSON on failure. Bridge calls and watchers use the same
`cc-memory-3.12` resolver as the deployed wrapper.

Run this command from the repository root with the existing server interpreter.

```sh
ENGRAM_TEST_DB_HOST=localhost ENGRAM_TEST_DB_PORT=5433 ENGRAM_TEST_DB_USER=engram \
  PYENV_VERSION=engram-3.12 pyenv exec python scripts/release-rehearsal-role-mail.py \
  --candidate e12e4459538a22aef0f620b861ddf5f7cb2b6015 --port 0
```

The script used its default synthetic fixture of 217,000 memories, including
142,000 inbox records and 27 initial seat rows, with
503 durable claimants and 26 principals.
It allocated a unique scratch database on test PostgreSQL. The FIFO probe
and focused test suite each ran serially in their own scratch database.
The baseline comparison and each isolated startup sample also used a fresh
scratch database. Every scratch database was dropped, and all services
used loopback.

### Indexes and database initialization

| Index | Candidate | Original lock ms | Original INSERT ms | Concurrent build ms | Observed lock span ms | Longest concurrent INSERT ms | Concurrent WAL bytes | INSERT samples |
| --- | --- | --- | --- | --- | --- | --- | --- | --- |
| `role_mail_inbox_recipient` | `4633d07` | 35.65 | 39.36 | 74.37 | 67.23 | 3.92 | 34,312 | 10 |
| `role_mail_inbox_recipient` | `e12e445` | 63.49 | 69.54 | 89.25 | 64.70 | 7.39 | 4,908,064 | 6 |
| `role_mail_inbox_sent_occupancy` | `4633d07` | 29.95 | 33.11 | 75.60 | 67.57 | 3.68 | 24,728 | 10 |
| `role_mail_inbox_sent_occupancy` | `e12e445` | 25.53 | 27.78 | 54.39 | 42.59 | 3.41 | 17,664 | 6 |

The concurrent builds observed `ShareUpdateExclusiveLock` and the rerun
preserved both valid index OIDs. A separate candidate boot reported an invalid
recipient index and a missing sender index through `/health` and logged the
invalid index. That boot became ready in 11.89 s.

| Measurement | Earlier | `e12e445` |
| --- | --- | --- |
| Schema SQL (ms) | 13.32 | 16.48 |
| Migration SQL (ms) | 119.33 | 207.86 |
| DB initialization (ms) | 329.51 initial / 263.16 corrected | 295.59 |
| DB initialization WAL (bytes) | 528,928 initial / 832,816 corrected | 6,881,224 |
| Process launch to healthy HTTP (s) | 25.20 | 20.69 |
| Startup INSERT samples | 1,432 corrected | 1,291 |
| Longest startup INSERT (ms) | 173.41 corrected | 761.80 |

The startup INSERT sampler ran through database initialization. The
longest observed INSERT was 761.80 ms
compared with 173.41 ms in the earlier corrected run. WAL deltas measure
the whole PostgreSQL instance and can include the probe writes and other
work on that instance.

| Isolated startup run | Fixture memories | Samples | Longest INSERT ms | DB initialization ms | WAL bytes |
| --- | --- | --- | --- | --- | --- |
| 1 | 217,030 | 661 | 70.97 | 94.62 | 440,400 |
| 2 | 217,029 | 661 | 73.30 | 100.39 | 192,064 |

Startup sample 1 took 12 activity snapshots at roughly 500 ms intervals.

Database 1 peaked at 0 client sessions (0 non-idle) and recorded 2 commits and 0 rollbacks. Database 2 peaked at 0 client sessions (0 non-idle) and recorded 1 commits and 0 rollbacks.

Startup sample 2 took 12 activity snapshots at roughly 500 ms intervals.

Database 1 peaked at 0 client sessions (0 non-idle) and recorded 10 commits and 0 rollbacks. Database 2 peaked at 0 client sessions (0 non-idle) and recorded 21 commits and 0 rollbacks.

The 761.80 ms INSERT did not reproduce above 250 ms in either follow-up. The earlier stall's blocker remains unverified.

| Table | Earlier before | Earlier after | Re-run before | Re-run after |
| --- | --- | --- | --- | --- |
| `address_role_history` | 0 | 0 | 0 | 0 |
| `address_roles` | 0 | 0 | 0 | 0 |
| `audit_log` | 6 | 6 | 6 | 6 |
| `consent_grants` | 0 | 0 | 0 | 0 |
| `lesson_reads` | 0 | 0 | 0 | 0 |
| `mail_signal` | 0 | 0 | 0 | 0 |
| `memories` | 217040 | 217040 | 217,032 | 218,323 |
| `principal_aliases` | 0 | 0 | 0 | 0 |
| `principal_keys` | 6 | 6 | 6 | 6 |
| `principals` | 26 | 26 | 26 | 26 |
| `project_aliases` | 0 | 0 | 0 | 0 |
| `request_log` | 0 | 0 | 0 | 0 |
| `role_mail_legacy_evidence` | absent | 0 | absent | 0 |
| `role_mail_occupancies` | absent | 0 | absent | 0 |
| `seat_claimants` | 506 | 506 | 506 | 506 |
| `seat_homes` | 3 | 506 | 3 | 506 |
| `seat_merge_snapshots` | 0 | 0 | 0 | 0 |

The added 1,291 memories match the startup INSERT samples. The earlier row counts came
from the run whose startup sampler recorded zero samples.

### Beat and wake continuity

| Run | Build | Seat rows | Beat writes | Parallel claims | p50 ms | p95 ms | p99 ms | Deadlocks | Forced-overlap beat ms |
| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |
| Earlier | `05140e2` | 42 | 80 | 4 | 19.43 | 23.68 | 24.31 | 0 | 14.42 |
| Earlier | `4633d07` | 49 | 80 | 4 | 12.01 | 19.57 | 24.66 | 0 | 2.07 |
| Re-run | `05140e2` | 42 | 80 | 4 | 15.86 | 52.55 | 60.02 | 0 | 1.05 |
| Re-run | `e12e445` | 49 | 80 | 4 | 12.14 | 17.67 | 19.70 | 0 | 4.60 |

Each build ran two waves of 40 beats at the 200 s cadence with eight
beat connections and two claim requests per wave. Both servers used a
four-connection application pool. The candidate wave included one
role-bearing worker.

| Path | Earlier (ms) | Re-run (ms) |
| --- | --- | --- |
| Baseline bridge claim and wake | 1024 | 416.37 |
| Existing watcher after upgrade | 835 | 972.44 |
| New current-bridge claim and wake | 458 | 708.60 |
| New old-bridge claim and wake | 453 | 899.96 |
| Existing watcher after rollback | 1340 | 1,057.26 |
| Existing watcher after return to candidate | 1106 | 932.38 |

The original watcher process and claim nonce survived upgrade, rollback
and forward. The original session credential remained valid. Both bridge
versions made fresh ordinary claims and woke on the candidate.
The role test returned the accepted PM role to the launcher, exposed the
certified predecessor envelope to the successor, and returned
`role_history_disabled` to the worker. Rollback reused the predecessor's
exact address for an ordinary claimant. The forward boot reconciled
one stale role head, leaving the replacement's mail unstamped and
the successor's history limited to the original envelope.

The focused CI gate passed 34 tests, including the registered MCP
tool, invalid-index behavior and the locked-claimant boot regression. It
ran with pyenv off `PATH`, using the deployed interpreter resolver.

### What a seat owner saw during upgrade

A separate probe ran 40 baseline bridge watchers with attached FIFO readers
on the same synthetic scale and upgraded the server from `05140e2` to
`e12e445`. Both application pools were capped at 10 connections, with no
beat pool during this probe. A preflight with a four-connection pool
recorded 24 COVERED seats by its 45 s cutoff. With a 10-connection pool,
the 120 s preflight reached 40 COVERED in 57.42 s.
To queue known mail, a loopback relay briefly disconnected only
the watcher HTTP connections before clean shutdown while the mail API was
still available to senders. Watcher processes and FIFO readers stayed in
place. The relay reopened immediately after server exit and before
candidate launch. The no-wake clock starts at shutdown request, and the
table also shows time from server exit.

All 40 watchers were COVERED before upgrade. All 40 reported COVERED with
a fresh reader observation within 105.33 s of candidate launch
and within 21.98 s of healthy HTTP. Graceful shutdown took
0.20 s and launch to healthy HTTP took
83.36 s. The per-seat gap to the first wake
was 92.06–156.36 s from the stop request and
91.86–156.16 s from server exit.

Each of the 40 queued messages woke its seat once. The 40 earlier wake
lines did not replay. Another 40 messages sent after recovery each woke
their seat once. The inbox API returned one unread copy of each of the
120 messages, with zero missing or duplicate wakes during the check,
including ten seconds after the last control wake. All 40 claim nonces
were preserved.

| Server restart | Launch to healthy s | No wake from stop min / median / max s | Healthy to COVERED min / median / max s | All COVERED from launch s | COVERED before / after |
| --- | --- | --- | --- | --- | --- |
| `05140e2` → `05140e2` | 79.92 | 88.19 / 101.55 / 154.47 | 9.14 / 19.43 / 22.27 | 102.19 | 40/40 |
| `05140e2` → `e12e445` | 83.36 | 92.06 / 92.31 / 156.36 | 10.16 / 10.98 / 21.98 | 105.33 | 40/40 |
| `05140e2` → `e12e445` (timed repeat) | 84.36 | 91.58 / 91.74 / 158.94 | 8.23 / 8.83 / 41.47 | 125.83 | 40/40 |

The same no-wake tail appeared on the old-build restart. On the first
upgrade, launch to healthy took 83.36 s, and the last queued wake arrived
72.80 s after healthy HTTP. On the old-to-old restart these times were
79.92 s and 74.39 s. The timed candidate repeat measured the startup
boundaries directly.

| Restart phase (s) | Old to old | Timed candidate |
| --- | ---: | ---: |
| Launch to Python entry | 0.208 | 0.289 |
| Python and application imports | 62.053 | 66.823 |
| Imports complete to DB setup | 0.098 | 0.495 |
| Schema SQL (within DB setup) | 0.460 | 0.014 |
| Migration SQL (within DB setup) | 0.175 | 0.094 |
| DB setup total | 0.693 | 0.211 |
| DB setup complete to model initialization | 1.920 | 1.183 |
| Embedding model initialization | 14.857 | 15.207 |
| Model initialization complete to healthy HTTP | 0.090 | 0.149 |
| Launch to healthy HTTP | 79.921 | 84.359 |
| Healthy HTTP to first proxy reconnect | 0.291 | 0.548 |
| Healthy HTTP to earliest queued wake | 8.102 | 7.066 |
| Healthy HTTP to latest queued wake | 74.388 | 74.427 |

The embedding and watcher implementations are byte-identical between
the baseline and the candidate. Both 40-watcher runs spent most of the
startup in imports and model initialization before serving HTTP. The
post-health times include watcher retries, watch processing and time to
read the FIFO. The proxy reconnect timer measures the first successful
upstream connection across the 40 watchers. Each restart preserved all
40 watch nonces and delivered all 40 queued wakes once.

| Seat | Baseline no wake from stop (s) | Candidate no wake from stop (s) | Candidate no wake from server exit (s) | Baseline fresh COVERED from healthy (s) | Candidate fresh COVERED from healthy (s) |
| --- | --- | --- | --- | --- | --- |
| rehearsal-example | 149.11 | 137.92 | 137.72 | 9.14 | 16.87 |
| rehearsal-example-2 | 149.46 | 139.44 | 139.24 | 9.20 | 19.63 |
| rehearsal-example-3 | 154.40 | 156.36 | 156.16 | 13.17 | 20.21 |
| rehearsal-example-4 | 153.03 | 132.47 | 132.27 | 13.26 | 10.23 |
| rehearsal-example-5 | 154.47 | 139.10 | 138.90 | 13.20 | 20.53 |
| rehearsal-example-6 | 153.33 | 140.42 | 140.22 | 12.14 | 21.98 |
| rehearsal-example-7 | 154.22 | 92.17 | 91.97 | 13.79 | 10.77 |
| rehearsal-example-8 | 154.23 | 92.06 | 91.86 | 13.43 | 10.16 |
| rehearsal-example-9 | 136.70 | 92.22 | 92.02 | 15.65 | 10.22 |
| rehearsal-example-10 | 137.96 | 92.20 | 92.00 | 15.67 | 10.24 |
| rehearsal-example-11 | 95.26 | 92.20 | 92.00 | 16.58 | 10.28 |
| rehearsal-example-12 | 95.07 | 92.17 | 91.97 | 14.88 | 11.15 |
| rehearsal-example-13 | 140.36 | 92.17 | 91.97 | 19.42 | 10.26 |
| rehearsal-example-14 | 96.77 | 92.23 | 92.03 | 17.03 | 10.88 |
| rehearsal-example-15 | 96.40 | 93.72 | 93.52 | 17.42 | 10.52 |
| rehearsal-example-16 | 97.90 | 92.22 | 92.02 | 18.34 | 10.41 |
| rehearsal-example-17 | 97.50 | 92.22 | 92.02 | 18.94 | 10.48 |
| rehearsal-example-18 | 97.54 | 92.20 | 92.00 | 18.49 | 10.67 |
| rehearsal-example-19 | 100.16 | 92.07 | 91.87 | 20.43 | 11.13 |
| rehearsal-example-20 | 100.21 | 92.17 | 91.97 | 20.44 | 10.51 |
| rehearsal-example-21 | 100.80 | 92.17 | 91.97 | 20.68 | 11.12 |
| rehearsal-example-22 | 99.27 | 92.31 | 92.11 | 19.44 | 11.15 |
| rehearsal-example-23 | 100.78 | 92.08 | 91.88 | 20.61 | 10.71 |
| rehearsal-example-24 | 100.48 | 92.20 | 92.00 | 20.44 | 10.69 |
| rehearsal-example-25 | 98.75 | 92.90 | 92.70 | 18.93 | 11.07 |
| rehearsal-example-26 | 100.78 | 92.78 | 92.58 | 20.68 | 11.15 |
| rehearsal-example-27 | 100.51 | 92.22 | 92.02 | 20.69 | 10.72 |
| rehearsal-example-28 | 102.11 | 92.31 | 92.11 | 22.25 | 11.07 |
| rehearsal-example-29 | 102.19 | 92.31 | 92.11 | 22.25 | 10.86 |
| rehearsal-example-30 | 102.19 | 92.94 | 92.74 | 22.27 | 11.13 |
| rehearsal-example-31 | 101.42 | 92.67 | 92.47 | 21.32 | 10.88 |
| rehearsal-example-32 | 101.55 | 92.69 | 92.49 | 21.84 | 10.87 |
| rehearsal-example-33 | 100.99 | 92.23 | 92.04 | 21.33 | 11.16 |
| rehearsal-example-34 | 102.08 | 93.20 | 93.00 | 22.27 | 11.15 |
| rehearsal-example-35 | 101.55 | 92.90 | 92.70 | 21.89 | 10.90 |
| rehearsal-example-36 | 101.55 | 92.97 | 92.77 | 21.89 | 11.16 |
| rehearsal-example-37 | 88.19 | 92.47 | 92.27 | 9.97 | 11.13 |
| rehearsal-example-38 | 102.35 | 93.09 | 92.89 | 22.26 | 11.14 |
| rehearsal-example-39 | 102.35 | 92.64 | 92.44 | 22.27 | 11.12 |
| rehearsal-example-40 | 102.32 | 92.46 | 92.26 | 22.27 | 11.05 |

## Earlier rehearsal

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
