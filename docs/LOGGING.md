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
for writers using Linux leases. It packages closed segments into gzip NDJSON
parts, signs a conditional PUT and removes a live segment only after all
parts are acknowledged and the same file is still closed. Unavailable
leases, oversized live records (over 2 MiB), unreadable files and delivery
failures preserve the affected segment. Delivery can lag during outages.
New and older files share the queue. The rotation interval is a target.
Local queue alerts never authorize discarding unacknowledged events.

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
| `GETBIBLE_RUSTFS_ROTATE_SECONDS` | Default 15, range 1–3600 |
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
An unconfigured or inaccessible bucket leaves data on disk. Check
`journalctl -u getbible-shipper.service` and available disk space when
the queue grows. Never clean the queue by hand. Keep the log and state
mounts together through upgrades and restores.

## Protect and import 3.x history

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
mount. Missing sidecars or changed inputs require investigation. Never
discard a WAL to force an import. Checkpoints live in
`/var/lib/getbible/shipper-backfill` and are scoped to the source and
destination. Preserve both state directories for retries.

The job exports retained request, event, metric and retention rows and
remaining 3.x archives. It excludes dashboard accounts and derived reporting
tables. It skips confirmed overlaps and keeps uncertain data. It cannot
recover previously pruned records absent from every source. The job writes
a completion object and reports `complete` only after acknowledgement.
**It leaves the database and all historical logs in place.** This protects
the sole remaining copy during migration. Plan any eventual offloading of
those original volumes separately after auditing the archive off-host.

## Object and retry contract

Keys begin with `<prefix>/<source-id>/`. Live parts use
`live/date=YYYY-MM-DD/hour=HH/endpoint=DOMAIN/source=SOURCE/` and a
segment ID, offsets and digest. Historical parts live under
`backfill/<job>/`. A completion object starts with `_complete-`.
Every part is a gzip stream of one JSON object per line. Schema 1 has
`schema`, `endpoint`, `source`, `file`, `offset` and `record`. Source
fields include correlation IDs, timestamps, client IP, user agent,
operation and outcome where recorded. Credentials are redacted. Restrict
access to the remaining sensitive data. Partition time reflects rotation
in UTC. Use event time for reports.

The writer sends `If-None-Match: *` on each PUT. Require conditional create
support on the destination. A lost acknowledgement retries the same bytes
and key. A duplicate response must be an S3 precondition failure for that
content-addressed key. Ordinary errors retain local data. There is no
download or metadata fetch after PUT. A fresh probe needs a successful
write. Transport retries and matching different records for the same
request are separate concerns. Use the [off-host DuckDB example](../tools/README.md)
to count correlated events across batches and compact them into Zstandard
Parquet without loading analytics dependencies onto the API server.
