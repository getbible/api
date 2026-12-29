# Query the RustFS archive with DuckDB

Run these queries on an analytics machine. The origin writes Zstandard-compressed
Parquet event objects directly. DuckDB can read them in place, using an independent
read-only RustFS identity, or from a private local mirror. Keep access restricted
because the records contain IP addresses, search strings and user agents.

## Read the objects

Run from the repository root with Python 3.10 or newer.

```bash
umask 077
python3 -m venv .venv-analysis
.venv-analysis/bin/python -m pip install 'duckdb>=1.4.4,<3'
```

The following example assumes DuckDB on the analytics host already has an S3
secret scoped to the archive's RustFS endpoint and prefix with permission to
list and read event objects. Keep the origin's write-only identity separate.
Set the bucket name and source ID to their deployment values. The prefix
defaults to `getbible`.

```bash
archive="s3://${GETBIBLE_RUSTFS_BUCKET:?}/${GETBIBLE_RUSTFS_PREFIX:-getbible}/${GETBIBLE_RUSTFS_SOURCE_ID:?}"
.venv-analysis/bin/python tools/query.py "$archive/live/**/*.parquet"
```

To include imported history, pass the table and spool locations as well.
Only include patterns with matching files. For a local mirror, use the
corresponding source directory, for example `archive=incoming/origin`.
Pass `--mcp` to group by MCP method, tool, outcome and HTTP status.

```bash
.venv-analysis/bin/python tools/query.py \
  "$archive/live/**/*.parquet" \
  "$archive/backfill/*/tables/**/*.parquet" \
  "$archive/backfill/*/spools/**/*.parquet"
```

For a small reporting interval, narrow the input to relevant delivery
partitions plus any delayed uploads or imports. Filter on `event_time` for
the actual occurrence. File paths reflect delivery batches and can span
multiple producers. The reader disables DuckDB's automatic Hive partition
inference to preserve each row's domain and source.

## Count requests

`register` creates three views in a fresh DuckDB connection. `events` includes
all records, including diagnostics, service metrics, historical retention
entries and application requests without nginx observations. Each row carries
the complete redacted envelope in a UTF-8 column, its logical object key before
the content digest, the producer filename and original offset or historical
row ID. Timestamps use UTC microseconds. A missing occurrence time stays null.

`journal_events` keeps one service journal message per `source_id` and
cursor. It takes `record.cursor` from live messages and strips `journal:`
from legacy record keys. When both contain the same message the legacy
entry takes precedence. Query `events` to inspect the original rows.
Messages without a cursor stay in `events` only.

For a journal record larger than the live line limit, the writer redacts
the entire message before splitting it into `service_journal_fragment` rows.
Each carries the cursor, a one-based `part`, total `parts`, the original
redacted record's SHA-256 and an unpadded base64url slice in `data`.
`journal_events` accepts repeated identical parts, reassembles them in
order and checks the digest, cursor and event type. The reconstructed
envelope uses the first part's object and offset for provenance.
Missing, conflicting or damaged pieces stay in `events` for inspection.
Include all delivery partitions for the message when querying its parts.

`origins` counts one request per source ID, domain and request ID across the
selected files. Its `endpoint` column contains the domain name. Use `version`
to group versioned endpoints. An absent version can mean a root request, an MCP
request or an unresolved route. Requests without a usable ID remain separate,
so overlapping imports of those records can overcount.

Nginx supplies status, bytes, duration and IP. Historical rows with an edge
component provide a fallback. Matching runtime events add details, including
MCP failures returned with HTTP 200. A local nginx cache hit can retain the
resolved operation without invoking a worker. Recorded preflights, rejections
and HTTP errors count. Unstructured entries and entries without a numeric
status stay out of request totals. Requests served entirely by a CDN never
reach nginx.

This example uses the same archive path and reports the last 24 hours.
Use `INTERVAL '7 days'` to widen the window.

```bash
.venv-analysis/bin/python - "$archive/live/**/*.parquet" <<'PY'
import sys
import duckdb
from tools.query import register

with duckdb.connect() as db:
    register(db, *sys.argv[1:])
    db.sql("""
        SELECT endpoint AS domain, version, count(*) AS requests,
               count(DISTINCT remote_addr) AS distinct_ips,
               countif(status = 429) AS rate_limited,
               countif(mcp_outcome IN ('protocol_error', 'tool_error')) AS mcp_errors
        FROM origins
        WHERE event_time >= now() - INTERVAL '24 hours' AND event_time < now()
        GROUP BY endpoint, version
        ORDER BY requests DESC
    """).show()
PY
```

Missing or unknown MCP outcomes do not establish success. Requests rejected
before reaching the MCP service may lack `endpoint_kind`. Filter by the
domain to include them. Distinct IPs count observed addresses and multiple
people may share an address.

## Test the writer and reader together

Queries only require DuckDB. The fixture tests also use the production
PyArrow encoder and run entirely on local synthetic data. Use a supported
Linux wheel from the encoder lock with CPython 3.11 through 3.15.

```bash
.venv-analysis/bin/python -m pip install --only-binary=:all: --no-deps --require-hashes -r src/apps/telemetry/requirements.txt
.venv-analysis/bin/python -m unittest discover -s tools
```
