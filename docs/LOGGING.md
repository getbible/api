# API logs in 4.0

getBible keeps the API manager and whiptail TUI on the origin. Request
reporting belongs on a separate machine. The origin does no live traffic
database inserts, indexing, reporting queries or retention pruning. It
still has ordinary working files, application caches, a storage accounting
scanner and the operating system journal.

## Request path and failure boundary

The existing Nginx access and error logs and structured runtime logs are
local handoffs under `/var/log/getbible`. No endpoint authenticates to
RustFS, compresses a payload or waits for an upload. Local append and disk
space still matter. A full filesystem or a crash before a buffered write
reaches disk can lose events. Reserve space, monitor the filesystem and
use persistent volumes. Do not put the spool on a network filesystem.

`getbible-shipper.service` rotates nonempty files by age or size with an
atomic exchange and requests a log reopen from Nginx using USR1. It checks
for writers using Linux leases. It encodes closed segments as Zstandard-compressed Parquet
parts, signs a conditional PUT and removes a live segment only after all
parts are acknowledged and the same file is still closed. Unavailable
leases, oversized live records (over 2 MiB), unreadable files and delivery
failures preserve the affected segment. Delivery can lag during outages.
New and older files share the queue. The rotation interval is a target.
Local queue alerts never authorize discarding unacknowledged events.

Each runtime thread opens its own descriptor, issues one local `O_APPEND`
write for the complete event and closes it. A slow append can delay that
request. Other threads do not wait for the handler to release a shared
stream lock. The filesystem and CPU remain shared resources. A leading tab
(legal JSON whitespace) lets the reader separate the next complete event after an
interrupted write. Check the service warning and `incomplete_appends` in
the affected envelope. Lost bytes cannot be recreated. Invalid UTF-8 bytes
in an otherwise structured line become replacement characters, with an
`encoding_error` marker and ordinary field redaction.

The OS journal keeps its own local retention. The shipper also exports
redacted messages from `getbible-*` units, including retained messages on
its first read. `live.journal` and `live.delivery_healthy` report collection
and PUT health independently. A failed read leaves the last good cursor
intact. A `journal_cursor_gap` requires investigation of journal retention
and the saved `/var/lib/getbible/shipper/journal.json`. Before intentionally
starting over, stop the shipper, preserve that checkpoint separately and
record the gap. Restarting without the checkpoint replays retained entries
and cannot recover vacuumed events. Deduplicate by source ID and journal
cursor off-host with the `journal_events` view. The live worker never
consults legacy SQLite.

The collector writes UTF-8. If a redacted entry would exceed 2 MiB on
disk, the worker splits it into numbered fragments before committing the
journal cursor. The off-host view checks the count and digest, then
reassembles complete entries. A missing fragment leaves that entry out
of the view while neighboring events remain readable. Include all parts
when reading a time range that crosses an object boundary.

## Configure RustFS

Create a private bucket on RustFS. Grant the writer `s3:PutObject` only
under its dedicated prefix and source ID. Keep other writers away from this
namespace. Disable expiry on archived history and plan independent backups
and retention on RustFS. The origin needs no read, list or delete grant.
Use the S3 API endpoint with HTTPS and a trusted certificate. An unrelated
virtual host can use separate, read-only credentials for analytics.

Compose reads the following settings from the deployment environment.
Examples of endpoint and credential paths are in [Docker](DOCKER.md).
In Docker, the existing host directory `$GETBIBLE_DATA_ROOT/config/secrets`
maps to `/etc/getbible/secrets`. Use two root-only key files (mode 0600),
each containing one credential. Keep credentials out of Git, the CLI
arguments, endpoint URLs and the Compose environment.

| Variable | Meaning |
| --- | --- |
| `GETBIBLE_RUSTFS_ENDPOINT` | HTTPS S3 origin including optional port, without bucket or credentials |
| `GETBIBLE_RUSTFS_BUCKET` | Existing private bucket |
| `GETBIBLE_RUSTFS_SOURCE_ID` | Stable, unique producer ID for this origin |
| `GETBIBLE_RUSTFS_ACCESS_KEY_FILE` | Absolute path to access key inside the deployment |
| `GETBIBLE_RUSTFS_SECRET_KEY_FILE` | Absolute path to secret key inside the deployment |
| `GETBIBLE_RUSTFS_REGION` | Signing region, default `us-east-1` |
| `GETBIBLE_RUSTFS_PREFIX` | Parent directory, default `getbible` |
| `GETBIBLE_RUSTFS_CA_FILE` | Optional mounted PEM trust bundle for private TLS |
| `GETBIBLE_RUSTFS_ALLOW_HTTP` | Default `false`. Keep disabled in production |
| `GETBIBLE_RUSTFS_ROTATE_MIB` | Default 8, range 1–256 |
| `GETBIBLE_RUSTFS_ROTATE_SECONDS` | Default 15, range 1–3600. See [rotation measurements](benchmark-rustfs.md) |
| `GETBIBLE_RUSTFS_SPOOL_ALERT_GIB` | Alert threshold, default 1 GiB |
| `GETBIBLE_RUSTFS_BACKFILL_MIB_PER_SECOND` | Historical job pacing budget, default 4, range 1–256 |

Set the deployment variables before replacing the image. Recreate the
container to apply environment changes. A restart alone retains the current
environment. When changing key contents at unchanged paths, restart the
shipper and resume any running import with the new credentials. Keep the
destination and source ID stable during retries.

## Check live delivery

Run these as root inside the 4.0 installation. The check writes one small
probe under `_probe/` with a fresh name. It uploads no real traffic.

```bash
getbible logs check
getbible logs status --json
getbible capacity
```

Check that the live heartbeat advances, `healthy` is true, new traffic
advances `last_success` and pending bytes drain. Uploaded counters cover
the current process. A probe alone does not show that rotation works.
Check `live.spool_failures` for counts by producer, operation and errno.
Both workers use systemd's default system account. They need CAP_SETUID
to take a read lease as the producer in an isolated helper. A writer that
still has the file open prevents removal. No Docker capability needs to
be added. Watch `live.oldest_pending_age_seconds` even while uploads
succeed. A five-minute age or a journal failure triggers an independent
alert after the configured hold period.
An unconfigured or inaccessible bucket leaves data on disk. Check
`journalctl -u getbible-shipper.service` and available disk space when
the queue grows. A `batch_held` error can indicate a changed source,
a different destination or missing or damaged in-flight bytes.
The job isolates the batch, retains its receipt and available files
for investigation, and continues with unrelated logs. Never clean the queue
by hand. A retry blocked by an open writer keeps the original ordered
members and object key in a separate receipt. Unrelated closed files keep
moving while local checks retry. A destination error still backs off the
whole uploader. The delivery budget starts after lease verification.
When Nginx flushes a final buffer into the same newly rotated file, the
worker waits for fresh metadata and a new lease check on the next pass.
Once prepared, every delivery requires an exact source match.

A failed removal after acknowledgement leaves only the remaining members
in a `batch-*.cleanup` receipt. Private on-disk reservations keep parked
files out of new batches. An eligible pass selects at most one parked
upload and one cleanup group, without loading the entire set into memory.
The cleanup group needs no PUT. Keep the log and state mounts together
through upgrades and restores, including the `reserved`, `payloads` and
`parts` directories under `/var/lib/getbible/shipper`.

## Move 3.x history to RustFS

**Starting backfill authorizes automatic removal of exported local history**
once RustFS acknowledges the entire move. No age or size threshold triggers
deletion.

1. Before upgrading, stop the 3.x collector and its rotation jobs and confirm
   they stay stopped. Closing the dashboard does not do this. Confirm that
   Nginx and public APIs still serve. Reserve disk for ongoing writes. Keep
   a consistent, independent backup of the state and log volumes including
   `telemetry/traffic.sqlite3`, its WAL, SHM, `traffic.collector.lock`,
   active logs and every archive. Preserve file identities on the original
   volumes for source-offset matching. Follow [Upgrading](UPDATING.md).
2. Start 4.0 with those same volumes. The shipper isolates preexisting
   nonempty active files as legacy inputs when prior history or archives
   are present. It records the cutover under `/var/lib/getbible/shipper`
   and starts normal delivery without waiting for historical import.
3. Confirm live delivery, then start the separate low-priority job once.

```bash
getbible logs backfill start
getbible logs backfill status
```

`start` submits a systemd job asynchronously. Use `getbible logs backfill stop`
to pause it, then `start` to resume. Inspect
`journalctl -u getbible-backfill.service` on failure. The importer locks the
original collector lock, inventories closed sources and reads SQLite in
read-only mode. A nonempty WAL requires its matching SHM on the read-only
mount. Before opening SQLite the importer checks the original index
headers, salts and committed frame checksums, then compares the snapshot
SQLite actually reads. An unreconciled commit stops the job with the
originals intact. Missing sidecars or changed inputs require investigation. Never
discard a WAL to force an import. Checkpoints live in
`/var/lib/getbible/shipper-backfill` and are scoped to the source and
destination. Preserve both state directories for retries.

The job exports retained request, event, metric and retention rows and
remaining 3.x archives. It excludes dashboard accounts and derived reporting
tables. The completion manifest carries the older `retention_archive`
counts and time bounds, when present, separately from the detailed
retention entries. Only recognized producer rotations, including date-based
gzip files and explicit cutover names, qualify for import and removal.
`unknown_files` counts excluded archive entries. Review them separately.
The importer skips confirmed overlaps and keeps uncertain data. It cannot
recover previously pruned records absent from every source. The job writes
a small completion manifest after every part has been acknowledged. It
persists the acknowledgement before clearing any original and resumes
interrupted cleanup from that receipt. It requires the same closed files,
identities, sizes and timestamps. A missing source before transfer, a changed
file or an active writer blocks completion. Inspect status before retrying.

On completion the original 3.x traffic database, its WAL and SHM and the
exported legacy archives are removed. The job reports cleared bytes and files.
It retains small checkpoints and the collector lock. It never removes serving
data, active log paths, credentials or independently managed backups.
In particular, keep earlier recovery snapshots in
`/var/backups/getbible/telemetry` separately. They may contain pruned rows
that are no longer in the primary database and are outside this import.

## Object and retry contract

Keys begin with `<prefix>/<source-id>/`. Live parts use
`live/date=YYYY-MM-DD/hour=HH/`. The shipper groups small files across
domains within one UTC rotation hour, recording membership before
sending it. Older and newer files share bounded selection windows,
with a turn for large files even when every PUT takes several seconds. It splits
large files into parts with domain, source and byte offsets. Each event
retains its own originating domain. Historical parts live under
`backfill/<job>/`. A completion object starts with `_complete-`.
Both jobs write the same Zstandard-compressed Parquet event schema directly
to RustFS. Only probes and completion manifests are JSON. Typed columns
include `event_time` (UTC), source, domain, request ID, client IP, user agent,
operation and status where present. The UTF-8 `envelope` preserves the
complete redacted record with file and offset. Missing timestamps remain
null. Partition time reflects rotation in UTC. Use event time for reports.
Restrict access to the data. The writer runs only in the delivery services.

The writer sends `If-None-Match: *` on each PUT. Require conditional create
support on the destination. Before each live or historical data PUT and
the historical completion PUT, the worker saves the exact compressed part
or manifest and a durable receipt in its private state directory. It
removes that temporary body once the acknowledgement is durable. Allow
disk space for unconfirmed bodies as well as the original unsent logs.
A lost acknowledgement reuses the saved bytes and key, even across an
encoder update. A duplicate response must be an S3 precondition failure for that
content-addressed key. Ordinary errors retain local data. There is no
download or metadata fetch after PUT. A fresh probe needs a successful
write. Transport retries and matching different records for the same
request are separate concerns. See the [off-host DuckDB example](../tools/README.md)
for reading event objects directly across both prefixes without conversion.
