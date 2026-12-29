# Off-host event compaction

Run this on an analytics machine. The API needs neither DuckDB nor access to
the derived Parquet data. Keep the original RustFS objects as the archive.

## Build an immutable batch

With a read-only bucket identity, mirror a closed set of objects from **one**
`<prefix>/<source-id>/` directory into a private local directory, preserving
the relative paths. Use a fresh directory for each batch and finish the download
before converting. Some clients transparently decompress content encoded as gzip.
The files here must still be compressed. Keep the tree private because it
includes IPs, search strings and user agents. The tool requires no credentials.

The following example uses source ID `origin` and the mirror in `incoming/origin`.
Run from the repository root on a host with Python 3.10 or newer.

```bash
umask 077
python3 -m venv .venv-analysis
.venv-analysis/bin/python -m pip install 'duckdb>=1.4.4,<3'
.venv-analysis/bin/python -m unittest discover -s tools
.venv-analysis/bin/python tools/compact.py --source-id origin incoming/origin curated/batch-001.parquet
```

Both live and historical `.ndjson.gz` objects are accepted. The converter
skips probes and completion markers. It writes one Zstandard Parquet file
outside the input tree, with an input digest covering source ID, relative paths
and compressed contents. An identical rerun reuses the result. A different
batch needs a new output filename. An unrecognized event schema fails the batch.
Keep batches small enough for the analytics machine and reserve temporary disk
space next to the output. Prefer non-overlapping batches. For late arrivals,
create another batch and query it with all previously converted files.

Each row retains the original JSON envelope and typed columns for common
filters. The object directory reflects shipping time. Use `event_time` for
reports, which reads ISO timestamps or epoch seconds, including historical
`stamp` fields. A missing timestamp stays null. Diagnostics, events, metrics
and runtime-only requests remain available.

## Count requests across batches

Read all relevant Parquet files together. Count one origin request per source,
domain and request ID. Prefer the raw edge event over a historical database row
with an edge component. A matching runtime record supplies additional detail.
It does not increase request totals. Events without an ID cannot be matched
reliably and remain separate. With missing IDs, overlapping imports may overcount.

The following example runs from the repository root.

```bash
.venv-analysis/bin/python - <<'PY'
import duckdb
from tools.compact import ORIGINS

with duckdb.connect() as db:
    db.execute("SET TimeZone='UTC'")
    db.read_parquet('curated/*.parquet').create_view('events')
    db.sql(f"""
        SELECT date_trunc('day', event_time) AS day, endpoint,
               count(*) AS requests, count(DISTINCT remote_addr) AS distinct_ips
        FROM ({ORIGINS})
        GROUP BY day, endpoint
        ORDER BY day DESC, endpoint
    """).show()
PY
```

The query deduplicates before grouping. For MCP analysis, inspect the runtime
event's `mcp_outcome` and the historical envelope's `record.runtime_json`.
Protocol failures may occur with HTTP status 200. IP counts represent observed
addresses. Multiple people may share an address.
