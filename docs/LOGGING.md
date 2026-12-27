# Logging and analytics

## One retained traffic history

`getbible-telemetry.service` continuously collects local traffic into
`/var/lib/getbible/telemetry/traffic.sqlite3`. Collection, basic system counters,
and capacity alerts continue while the dashboard sleeps. The dashboard and CLI
open read-only SQLite connections only when reports are requested.

nginx and runtime processes append records to short-lived transport spools.
They do not insert database rows or calculate statistics on the request path.
The collector commits batches and their input offsets together. The database
uses WAL mode with `synchronous=FULL`; a collector restart safely replays any
uncommitted input. An nginx record and its runtime semantic record share one
request row, joined by domain and request ID. Only the nginx record counts as
an origin request. Runtime rows still awaiting nginx are visible separately.

| Input | Information retained |
| --- | --- |
| `<log-root>/<domain>/access.log` | Client IP, URI/query, method, status, bytes, request/upstream duration, cache state, version, internal token ID, anonymous/valid/rejected authentication state, request ID, user agent, referer, transport details |
| `<log-root>/<domain>/app/<label>.log` | Runtime operation, translation, search text and criteria, scripture references, resolved/requested books, returned counts, worker PID, errors and generation information |
| `<log-root>/<domain>/error.log` | nginx diagnostic text, including malformed records as explicit diagnostic events |
| `<log-root>/dashboard/app/dashboard.log` | Administrative and authentication audit events with non-secret session references |
| getBible systemd journal units | Service/sync/timer diagnostics using a durable journal cursor |

nginx error logs are text; access and application spools are JSON lines.
Bearer headers are stripped at the proxy boundary. Credential-bearing fields,
cookies, passwords, OTPs, recognized sensitive URL parameters and Telegram bot
URLs are redacted again during collection. Internal token IDs identify accepted
API callers without exposing their bearer credentials. Producers must never
log dashboard credential bodies. Raw client addresses and request strings are
available only through authenticated dashboard/report interfaces.

Cloudflare responses served without contacting this origin do not appear in
local history. A separate Cloudflare analytics integration would be needed to
measure them.

## Stored request classification

The collector stores endpoint kind, version, operation, translation, book IDs
and book names when it ingests each request. Runtime-resolved fields take
precedence over path inference. Private response metadata carries resolved
translation and book identities into nginx access records, including origin
cache hits; nginx hides these headers from public responses. Query and search
text comes from their request paths/parameters and runtime records.

Static translation files, `books.json`, chapter/book files and their `.sha`
requests identify their translation. Numeric book IDs are resolved using the
local translation's `<version>/<translation>/books.json`, including additional books.
The collector caches this small metadata; reports use stored names and do not
read or download Bible data. Unknown names retain their book ID. Runtime
defaults are recorded as the translation actually selected (normally KJV).
Global discovery files, `robots.txt` and other non-scripture requests do not
become KJV requests merely because their translation is absent.

| Usage ranking | Included origin traffic |
| --- | --- |
| Popular translations | Successful static scripture/translation metadata and runtime query/search operations |
| Frequent searches | Successful operations on search endpoints, including references entered as searches |
| Scripture references | Successful scripture operations on query endpoints |
| Books of the Bible | Successful scripture operations with resolved book identities |

Success means HTTP 2xx or 304. Errors, redirects, preflights and unrelated
requests remain in Traffic and endpoint totals, but do not inflate these usage
rankings. Each ranking carries its own scope into the matching Traffic view.
Referrers and user agents are stored separately, with independent rankings,
exact filters and substring searches. Their audience counts include errors so
operators can investigate attempted access. Missing referrers are not replaced
by user agents. Traffic also supports a free-text search across request fields.

## Schema preparation and manual reset

The collector uses telemetry schema 3. Infrastructure installation and updates
prepare history before starting telemetry and reporting. A compatible database
is left unchanged. For the supported earlier schema, the manager first saves
a complete SQLite snapshot, including committed WAL records, under
`/var/backups/getbible/telemetry/traffic-schema-<version>-*.sqlite3`. This directory is
persistent in the supplied Docker configuration. After that backup is durable,
the manager converts the existing database in one transaction. Every original
request, event, metric, retention record, metadata value and ingestion cursor
stays in the active database. The version marker changes only when conversion
commits successfully; an interrupted or failed conversion rolls back.

Database versions are stored in SQLite's `PRAGMA user_version`, independently
of manager release numbers and Bible API versions. Definitions live in
`src/apps/telemetry/getbible_telemetry/schemas/`; registered conversions live in
`migrations/`. Schema 2 adds `endpoint_kind`,
`referrer` and `book_names`. The converter fills these from already-captured
facts where available. Unknown historical values remain empty or `{}`;
existing request values and raw JSON are preserved without fetching Bible data.

Schema 3 adds hourly reporting summaries and a resumable preparation cursor.
The migration creates these structures without scanning all historical requests.
The collector prepares existing history in bounded batches between ingestion
passes. Late request metadata and retention deletions invalidate affected hours,
which are rebuilt atomically from the canonical records. Exact partial-hour
records are combined with completed summaries when reporting a date range.
Unique visitors and tokens are counted across the whole range, not added from
hourly distinct counts. Report preparation never resets history.

The transition preserves producer offsets and the journal cursor. Unknown or
future schemas, unreadable databases and failed backups stop preparation while
preserving the existing history. The manager does not reset these automatically.
Repeating a completed update keeps the current history and creates no second
backup. A supported schema upgrade needs no manual reset.

The helper allows 900 seconds each for its backup and migration. Global settings
`TELEMETRY_BACKUP_SECONDS` and `TELEMETRY_MIGRATION_SECONDS` can be changed
through Settings or `getbible settings set KEY VALUE`. Docker deployments can
override these using `GETBIBLE_TELEMETRY_BACKUP_SECONDS` and
`GETBIBLE_TELEMETRY_MIGRATION_SECONDS` in their environment; those values are
captured for the background image-update service as well. For a direct helper
invocation, pass `--backup-seconds` and
`--migration-seconds` to `getbible-telemetry prepare`; each accepts 1–86400
seconds. A timeout preserves the prior database and any completed backup.
Public API serving continues while reporting storage is prepared.

To deliberately discard the active canonical history separately, run:

```sh
getbible logs reset --discard-history
```

The CLI **Logs > Start a fresh traffic history** menu and dashboard
**Manage > Logs > History** expose the same manual action. It pauses the
rotation timer and stops rotation, telemetry and dashboard services while
resetting canonical requests, events and metrics. It clears failed-service
restart limits and restores previously running services; enabled telemetry and
dashboard services also recover from a failed state. Authentication, settings,
API data and producer log files are retained. Producer offsets and the journal
cursor are retained, and a collection cutoff prevents earlier buffered records
from repopulating the new history. The reset itself is recorded as a retention
event. A manual reset does not create a backup and is irreversible for the
canonical history; already-pruned producer files cannot reconstruct it.

## Retention and durability

| Setting | Default | Purpose |
| --- | ---: | --- |
| `GETBIBLE_TELEMETRY_MAX_GIB` | 10 | Canonical history storage budget |
| `GETBIBLE_TELEMETRY_RETENTION_DAYS` | 180 | Maximum history age, also subject to the byte budget |
| `GETBIBLE_TELEMETRY_BATCH_SIZE` | 1000 | Maximum records per input-file transaction |
| `GETBIBLE_TELEMETRY_FLUSH_SECONDS` | 1 | Collection polling interval; backlog drains immediately |
| `GETBIBLE_TELEMETRY_METRICS_SECONDS` | 5 | Container metric sampling interval |
| `GETBIBLE_TELEMETRY_SPOOL_MAX_GIB` | 1 | Spool pressure alert threshold |
| `GETBIBLE_TELEMETRY_SPOOL_ROTATE_MIB` | 16 | Rotate an active transport file at this size |

The manager supplies effective values through `/run/getbible/telemetry.env`.
The collector reloads this file every 30 seconds, validates all accepted values,
and keeps the previous configuration if validation fails. Shell expressions
are never evaluated.

Pruning always removes the oldest stored records first, across requests,
diagnostics and system metrics. It never deletes API corpus publications or
rollback releases. The database records deleted time ranges and row counts;
the dashboard shows the earliest available request and retention gaps. A
180-day setting is a target, not a guarantee that six months of detailed
traffic fits in 10 GiB. Recent details take precedence over older details.

The collector performs incremental vacuum and WAL checkpoints. These limits
are application budgets, not filesystem quotas: concurrent readers, active
input files and a large batch can temporarily exceed them. A host filesystem
quota is required for a hard physical limit. Active-reader query deadlines
prevent unbounded report snapshots from pinning the WAL.

The collector rotates transport files and signals nginx to reopen them.
Committed `.spool` files are deleted only after their size stabilizes and no
producer still has them open. Unread files are never silently pruned; backlog,
oversized input, truncation and disk failures are reported explicitly. Existing
compressed archives can be imported through the same cursor reader; they are
retained for operator review rather than removed automatically. New traffic
has only one permanent history store. The compatibility logrotate timer now
asks the collector to rotate spools; independent logrotate rules are intentionally
empty so they cannot delete unread input.

Buffered logging is not a zero-loss guarantee under host power loss or full
disk failure. nginx flushes at most once per second or when its buffer fills;
the collector then commits a batch. Producer data still in userspace or kernel
writeback can be lost on a host failure. A full/unwritable spool can lose new
records; application warnings and collector failures also reach journald as
an emergency diagnostic channel. The system does not claim exact counts across
an unreported disk failure or journal vacuum gap.

## Reports and live data

```sh
getbible.sh analytics --window 24h --domain bible.example.com --json
getbible-telemetry summary --db /var/lib/getbible/telemetry/traffic.sqlite3 \
    --from 2026-06-01T00:00:00Z --to 2026-07-01T00:00:00Z
getbible-telemetry requests --endpoint bible.example.com --limit 100
getbible-telemetry events --from 0 --limit 100
getbible-telemetry storage
```

While historical summaries are being prepared, `getbible-telemetry summary`
and `series` return JSON with `state: "preparing"`, progress and a retry interval,
and exit with temporary-failure status 75. The collector continues preparation;
retry the same command after the indicated interval. Detailed requests and
events remain available during preparation.

Time ranges are half open: the start is included and the end excluded.
Request pagination follows ingestion ID so delayed runtime/rotation records
can be discovered; timestamps still determine all range filters and pruning.
Reports calculate over every retained matching row, with parameterized filters
and bounded result pages. They do not sample the first 200,000 requests or
re-read compressed archives when opened. Dashboard latency percentiles are
explicit histogram upper-bound estimates; histogram counts include every
matching request. The CLI analytics report preserves its exact percentile
query and its caller definition (IPv6 grouped by /64). It excludes preflights
from `total_calls`; dashboard origin calls include them and report preflights
separately. CLI reports do not print raw IP addresses.

Read-only connections have a total query deadline. An expensive range returns
a timeout rather than silently incomplete results; narrow the time range or
filter by endpoint. Live history normally trails an origin request by the
nginx flush and collection interval. Browser charts stop querying when the
dashboard sleeps; collection continues independently.

## System health

CPU usage is shown in CPU units and as a fraction of the visible cgroup quota.
Memory, swap, throttling, pressure, PIDs and filesystem free space come from
Linux counters. Temperatures appear only when sensors are exposed to the
container. Per-translation resident sizes are estimates supplied by the
runtime control API, separate from actual process/container memory counters.

`GETBIBLE_ALERT_CPU_PERCENT`, `MEMORY_PERCENT`, `DISK_PERCENT` and
`MEMORY_PRESSURE_PERCENT` select sustained capacity thresholds. The full
variable names share the `GETBIBLE_ALERT_` prefix. Hold and notification cooldown
are controlled by `GETBIBLE_ALERT_HOLD_SECONDS` and
`GETBIBLE_ALERT_COOLDOWN_SECONDS`; defaults are 60 and 900 seconds. Recovery
messages are emitted once when a previously alerted condition clears.

Managed failed services are checked without blocking traffic collection.
Sync freshness compares successful `LAST_CHECK` with the actual systemd timer
trigger plus `GETBIBLE_ALERT_SYNC_GRACE_SECONDS` (3600 seconds). An unchanged
repository with a successful monthly check is healthy even if its last
publication is old. Diagnostics and health alert state persist in the same
telemetry database.

## Capacity incidents and collector backlog

### Check a Docker installation

From the original Compose directory on the Docker host, run the
[read-only spool check](../scripts/check-spools.sh) with Bash. Use
`bash /usr/lib/getbible-api/scripts/check-spools.sh` if the signed
manager package is installed on that host. For a Docker-only host, copy
`scripts/check-spools.sh` from the reviewed source archive into that
directory and run `bash check-spools.sh`. Both distributions include
the script from 3.8.0 onward. You can inspect an older deployment without
installing a new manager. The check requires Docker Compose v2, existing
Docker access, GNU coreutils and jq 1.6 or newer.

The check compares two observations 65 seconds apart. It reads release
records, checks the telemetry service and runs the capacity reader under
the dashboard account. It also measures free space for logs, history,
backups and local Docker storage. These may share a filesystem. Never sum
the free space figures. On a remote Docker connection, inspect Docker
storage directly on the host. The script leaves that value unknown.

| Exit | Interpretation |
| --- | --- |
| 0 | Both observations were complete and advanced. Inspect the values to determine whether the incident persists. |
| 1 | The script could not verify a single stable service or complete the inspection safely. |
| 2 | Evidence is incomplete. Older collectors can lack fields, or the samples may be stale or repeated. |

Keep the JSON private. It excludes paths, hostnames, raw exceptions, journal
entries, configuration contents and container IDs. A manager version can
differ from the applied version after an update failure. A collector can
retain an older version label when its implementation is unchanged. Check
the [application status](DOCKER.md) separately. Before backing up or pulling
an image, confirm adequate space on the affected filesystems. Verify a
decline in retained bytes, reclaimed disk space, continued ingestion and
a Telegram recovery before closing an incident.

### Interpret capacity evidence

Run `getbible capacity` or `getbible capacity --json` (root), or open the dashboard's
Resources capacity panel. A spool alert is a capacity incident, not permission
to delete unread logs. Inspection separates unread bytes/files, budgeted transport
bytes, safely consumed rotated files and retained archival logs. Keeping consumed
archives does not mean those bytes are waiting for ingestion. Producers and the
collector are sampled over an observation window; repeated bounded ingestion
passes visit sources fairly, and backlog catch-up does not sleep for the normal
idle interval while complete records remain ready. Partial lines and active or
unverifiably open files remain intact. Reclamation failures stay diagnosable.

Incident state persists in the telemetry store across collector restarts.
Notifications identify sustained onset, meaningful deterioration, a bounded long
reminder or sustained recovery rather than resending an unchanged message at
every short cooldown. Missing/stale measurements never imply recovery. Inspect
open incidents and the collector journal when capacity is still saturated.

An older Telegram alert may round a partial record down to 0.0 MiB or call
an ingested archive closed while a writer still holds it. Compare two fresh
`getbible capacity --json` samples over at least a minute. Check `sampled_at`,
`collection.unread_bytes`, `unread_files` and `compressed_pending_bytes` together.
Only when all three counts are zero does the sample show no ingestion backlog.
`consumed_rotated_bytes` measures committed data still on disk. It does not
prove writer closure. Check free space on both log and history filesystems,
and compare cleanup timestamps, counts and retained bytes across batches.
Missing, future or stale timestamps cannot establish recovery. The
last `spool_cleanup` observation records attempted/removed/retained bytes, reason
counts and bounded failure details including errno. An open writer points to a
producer that has not closed its rotated file; inspect nginx reopen failures.
The collector retries nginx reopening for writer-held nginx archives. For an idle
runtime producer, Gunicorn's USR1 handling reopens application log files in its
master and workers. Administrative event producers close their append streams
after each event, so idle dashboard auditing no longer holds rotated files open.
Unsupported leases or denied permissions point to the mounted filesystem or
service identity rather than a need for a larger budget. Inspect current evidence
with `getbible capacity --json` and `journalctl -u getbible-telemetry --since '1 hour ago'`.
Safe cleanup retries automatically; do not delete a transport file merely because
the unread count is zero, since a producer may still append to it.

Use `collection.active_bytes` and `active_files` to identify live transport.
The budget adds those active bytes, `rotated_spool_bytes` and
`pending_archive_bytes`. Unread and already ingested counts describe
overlapping subsets of this total. An empty or unavailable log mount
requires independent verification.

The dashboard, capacity command and reporting summaries omit paths and
raw exception messages from collection diagnostics. `problems.rotation_error`
reports the number of affected files and up to eight examples with timestamps
and available OS error numbers. Check free space, permissions and the nginx
PID file. `problems.settings_error` means an invalid or unreadable reload
left the previous settings active. Correct the configuration at its source.
For direct telemetry commands in a Compose shell, empty optional environment
entries use the command defaults. Nonempty overrides are still validated and
an explicit zero for retention days is preserved. The managed service reads
its effective settings from the systemd snapshot.
The collector retries settings every 30 seconds. A successful retry clears
the respective error. For file-level evidence, inspect
`getbible-telemetry storage` locally under the operator account and never
publish its unfiltered output.

The collector alternates active and archived work, including after a slow
transaction. Immediate catch-up passes reuse file discovery for at most one
second while checking each file again at read time. Reclamation examines
up to 512 cursor records per pass and sends at most 32 stable candidates
to the helper. It verifies committed offsets, unchanged file identity and
a Linux read lease before removing any file. A blocked writer or unavailable
lease leaves the file in place.

Recommendations use measured demand/high-water usage, saturation observations and
available headroom, and explain their headroom assumptions. A growing or stalled
unread backlog requires fixing collection before relying on a larger spool
allowance. Advice is withheld when evidence/headroom is insufficient; no limit is
automatically raised and no unread history is discarded to silence an alarm.
Transport sizing uses the peak active/pending demand after subtracting ingested
rotated spools; the total occupied high-water remains visible as pressure evidence.
Older observations that lack this distinction do not justify an increased
allowance: sizing waits for at least 60 observed seconds and six new samples.
Configured values controlled by deployment environment or host cgroups are shown
as such. Collector restart retains the incident, while real recovery clears it
after the configured stability interval.
