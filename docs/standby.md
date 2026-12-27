# Operate a read-only standby

Run the standby from a regularly restored copy of the primary database. It
serves memory get, search, and keys, plus `/health`, `/whoami`, and
`/namespaces`. Keep every client's `memory_api_url` pointed at the primary.
Use a separate standby address for clients that support read fallback.

For the MCP bridge, set `ENGRAM_STANDBY_API_URL=https://standby.example.org`
in the bridge environment or its selected identity file. Leave it empty to
disable fallback. The bridge sends the same bearer token to both addresses.
Use a trusted standby on the private network. The standby URL must use HTTPS.
HTTP is also accepted for loopback hosts, IPv4 addresses in `100.64.0.0/10`,
and hostnames ending in `.ts.net`. An invalid standby URL disables fallback
and produces a warning at bridge startup and in `memory_status`.

Each call starts at the primary. Only connection failures allow a read from
the standby. With fallback enabled, connection attempts have a five-second
timeout. Read timeouts and HTTP errors stay on the primary. The fallback
covers memory get, search, keys, and whoami. Status uses only `/health` and
`/whoami` in fallback mode. Search leaves out inbox addressing. Each fallback
result starts with the snapshot's `data_as_of` timestamp. A snapshot from the
primary URL carries the same label. Missing or invalid timestamps display as
`unknown`. Get, keys, and search require the primary for the `inbox`,
`presence`, `seat`, and `wake` scopes. Get and keys also require the primary
for inbox addresses. Those requests, writes, mail, and session operations
report `primary unreachable` when they cannot connect.

## Before first start

- Run the same server commit and pinned embedding model as the primary.
  Install the model and its code into the service user's cache before
  starting the service. The model loads once, on CPU, from local files.
- Bind the HTTP service to the private network interface and list its
  accepted hostnames. Keep PostgreSQL socket-only. Run as a dedicated OS
  user with PostgreSQL peer authentication and a matching role.
- Give the standby role `CONNECT` only to the named live copy, `USAGE` on its
  `public` schema, and `SELECT` on its tables. Keep it outside the owner and
  writer roles. Remove table writes, `CREATE` on `public`, `UPDATE` and
  `USAGE` on public sequences, and `EXECUTE` on volatile public functions
  outside extensions. Check inherited and `PUBLIC` grants. The role's default
  transaction mode should be read-only. The server also restores that
  default when it returns a connection to the pool.
- Prepare the extensions `vector` and `pg_trgm` when provisioning the
  database. Extension versions appear on health. A different pgvector
  version is allowed and can change approximate search ranking.
- Null every `principals.password_hash` in the restored copy. Restore the
  `request_log` table with its data excluded. Disk encryption on the
  standby host is the operator's risk decision: the copy is a full copy of
  the store, so weigh it as you would any other copy of the primary's data.
  The copy includes `principal_keys` and its lookup index. The standby
  verifies the copied keys without updating their last-used times. Revisit
  this setup before using any lower-entropy principal credential.

Use these settings as a starting point.

```ini
ENGRAM_STANDBY_MODE=true
ENGRAM_REQUIRE_AUTH=true
ENGRAM_HOST=192.0.2.10
ENGRAM_TRUSTED_HOSTS=standby.example.org
ENGRAM_DB_HOST=/var/run/postgresql
ENGRAM_DB_PORT=5432
ENGRAM_DB_NAME=engram
ENGRAM_DB_USER=engram_standby
ENGRAM_DB_PASSWORD=
ENGRAM_STANDBY_STAMP_PATH=/var/lib/engram/standby/dump.stamp
ENGRAM_STANDBY_RESTORE_MARKER=/var/lib/engram/standby/restoring
ENGRAM_STANDBY_STALE_WARN_SECONDS=7200
ENGRAM_STANDBY_STALE_HARD_SECONDS=604800
ENGRAM_STANDBY_TORCH_THREADS=1
HF_HUB_OFFLINE=1
```

The example socket DSN is
`postgresql:///engram?host=%2Fvar%2Frun%2Fpostgresql&port=5432&user=engram_standby`.
Set `MemoryMax=1536M` in the systemd unit and use `python -m server` as the
entrypoint. During installation, measure the unit's cgroup `memory.peak`
from a cold start through a burst of 50 searches. Stop the installation
if measured memory exceeds 1536 MiB or the unit is killed.

## Start and swap

Standby mode defaults to off. The following conditions prevent it from starting.

- Principal enforcement is disabled. `ENGRAM_REQUIRE_AUTH=true` is
  mandatory. A legacy API token and `ENGRAM_ALLOW_INSECURE_BIND` do not
  satisfy this gate.
- The configured database is unavailable, the role lacks required read
  access, or any write privileges described above remain. The connection
  checks effective privileges through catalog reads.
- The restored schema does not match the server's expected tables, column
  types, and required indexes, or it lacks a required extension. The
  standby runs without schema creation or migrations.
- The pinned model cannot load from the service user's local files.
- The restored copy contains a principal password hash or request log rows.
- The restore marker is present, the stamp is missing, malformed, or more
  than five minutes in the future, or the standby settings are invalid.

The operator owns the one-way restore from the primary to the standby.
For a schema-changing release, let the primary finish migrating before taking
the dump for the standby and re-rolling the standby on the same release.
Never restore the standby copy onto the primary.
Restore only into a separate database and swap by rename. Never restore
into the live database.

1. Restore into an incoming database using the operator's restore role.
   Set up the read role, strip password hashes, and exclude request log
   data.
2. Create the configured restore marker immediately before taking the live
   database out of service. Leave the marker present through publication.
3. Terminate the old database's connections, move the old database aside,
   and rename the incoming database to the configured live name. Keep the
   old database inaccessible to the service role.
4. Write the dump time as one UTC ISO-8601 line, for example
   `2026-01-01T12:00:00Z`, and atomically rename the stamp file into place
   as part of the swap. Remove the marker after both the database and
   stamp are in place.

The server reconnects by name and repeats the privilege and schema checks
on new connections. Keep the marker present if a swap stops halfway.

## Health, refusals, and credentials

Every JSON response includes `standby: true` and `data_as_of`, from the
restore job's stamp. Health also reports `extensions`. The restore marker
uses the last cached stamp, even if the operator is replacing the stamp
file. A missing, invalid, or excessively future-dated stamp after startup
yields `data_as_of: null` and is treated as hard stale.

At `STALE_WARN` (two hours by default), the health body's `status` becomes
`degraded` and reads continue. At `STALE_HARD` (seven days by default),
requests carrying a bearer token receive the stale refusal. An
unauthenticated health check can still report the age of a valid stamp.

| HTTP status | Code | Meaning |
| --- | --- | --- |
| 403 | `standby-read-only` | Operation or scope unavailable on the standby |
| 503 | `standby-restoring` | Restore marker present |
| 503 | `standby-unavailable` | Database or read failure, reconnect validation failed, or the read handler exceeded eight seconds |
| 503 | `standby-stale` | Hard age limit exceeded or the dump stamp is invalid |

Writes, admin and principal management, mail and its signal endpoint,
presence, watches, sessions, roster, projects, and roles all return the
read-only refusal in normal standby operation. The memory read routes also
refuse `inbox`, `presence`, `seat`, and `wake` scopes. Search ignores
`listen_set` and leaves out the inbox banner.

The standby accepts active principals from the restored database. With the
primary up, a revocation reaches the standby after the next successful
restore cycle. During a primary outage, the standby continues serving its
last copy until `STALE_HARD`. If restores stop, that threshold is the
credential backstop. After revoking a leaked token, stop the standby service
until the next restore if minutes matter.

## Probing the standby

Run `scripts/standby-probe.py` from an operator-managed monitoring host. It
checks health and the restore timestamp, searches for one shared memory in
the selected namespace, and fetches the returned key. Both memory operations
use the API's read-only POST routes. Verify that the fixed query
`standby health check` matches a shared memory in the selected namespace.
If needed, seed a shared memory with that text on the primary before a
restore. Probe output contains check timings and health metadata. Use
`--json` for structured output.

The probe stops at the first failed check. It exits 0 on success, 1 for a
failed check, 2 when the snapshot exceeds `--max-lag` (26 hours by default),
and 3 for invalid arguments or an unusable token file. A degraded health
response within the lag threshold is a failed health check. The probe checks
health anonymously so it can classify stale snapshots even after the standby
starts refusing authenticated reads.

### Probe credential

`scripts/issue-principal-key.py` issues named keys for existing principals.
Their permissions come from the principal. Before issuing a key, an
administrator must provision a dedicated agent through
`POST /admin/principals` on the primary. Set `type` to `agent`, `is_admin`
to `false`, `read_namespaces` to a list containing the selected namespace,
and `write_namespaces` to an empty list. Issue a key for that principal using
`ENGRAM_PRINCIPAL`, a dedicated `ENGRAM_IDENTITY` and `ENGRAM_KEY_NAME`, the
primary's `ENGRAM_API_URL`, and `ENGRAM_ADMIN_TOKEN_FILE`.

The issuer writes a 0600 identity file containing URL and token settings.
Copy only the `memory_api_token` value into a separate file with mode 0600,
owned by the probe service user. Supply that file with `--token-file`. Wait
for a restore containing the principal and its key before enabling the probe.
Use HTTPS for a remote standby.

### Schedule and alerts

Adapt this systemd example to run the probe every 15 minutes. Replace the
user and paths with local values and configure the named alert unit to
notify your monitoring system whenever the probe exits nonzero.

`engram-standby-probe.service`

```ini
[Unit]
Description=Check standby memory reads
OnFailure=engram-standby-probe-alert.service

[Service]
Type=oneshot
User=probe-user
Environment=ENGRAM_STANDBY_API_URL=https://standby.example.org
ExecStart=/usr/bin/python3 /path/to/engram/scripts/standby-probe.py --token-file /path/to/standby-probe.token
TimeoutStartSec=45s
```

`engram-standby-probe.timer`

```ini
[Unit]
Description=Schedule standby memory read checks

[Timer]
OnCalendar=*-*-* *:00/15:00

[Install]
WantedBy=timers.target
```

Enable the timer after testing the service and its alert handler. Monitor
increases in the standby server unit's restart count as a second signal,
using `systemctl show --property=NRestarts <standby-unit>.service`.
