#!/usr/bin/env python3
"""Read getBible Parquet event objects directly with DuckDB on an analytics host."""

import argparse
from glob import has_magic
from pathlib import Path

import duckdb


_DETAILS = ("endpoint_kind", "version", "operation", "translation",
            "mcp_outcome", "mcp_method", "mcp_tool", "mcp_client_name", "mcp_client_version")

# Join metadata and deduplicate across all batches in one window. Only an edge
# candidate can win. Runtime rows never replace response facts or count alone.
_ENRICH = ", ".join(f"first_value({field} IGNORE NULLS) OVER req AS {field}" for field in _DETAILS)
ORIGINS = f"""
SELECT * REPLACE ({_ENRICH})
FROM events
WHERE origin_candidate OR (request_id IS NOT NULL AND
      ((source = 'runtime' AND event = 'request') OR source = 'legacy_request'))
WINDOW req AS (
    PARTITION BY source_id, endpoint, request_id,
                 CASE WHEN request_id IS NULL THEN object_key END,
                 CASE WHEN request_id IS NULL THEN producer_file END,
                 CASE WHEN request_id IS NULL THEN record_offset END
    ORDER BY origin_candidate DESC, (source = 'edge') DESC, (source = 'runtime') DESC,
             object_key, record_offset
    ROWS BETWEEN UNBOUNDED PRECEDING AND UNBOUNDED FOLLOWING
)
QUALIFY origin_candidate AND (request_id IS NULL OR row_number() OVER req = 1)
"""


# The first live journal read may overlap the history imported from SQLite.
# Prefer the richer legacy payload, without deduplicating across hosts.
# A journal batch can be replayed after fsync but before the cursor advances.
# Accept identical parts once. Conflicting or missing parts cannot form a row.
JOURNAL = """
WITH fragments AS (
    SELECT e AS original, source_id,
           json_extract_string(envelope, '$.record.cursor') AS journal_cursor,
           json_extract_string(envelope, '$.record.sha256') AS digest,
           try_cast(json_extract_string(envelope, '$.record.part') AS INTEGER) AS part,
           try_cast(json_extract_string(envelope, '$.record.parts') AS INTEGER) AS parts,
           json_extract_string(envelope, '$.record.data') AS data
    FROM events e
    WHERE source = 'runtime' AND event = 'service_journal_fragment'
), pieces AS (
    SELECT source_id, journal_cursor, digest, part, parts, data,
           first(original ORDER BY original.object_key, original.record_offset) AS fragment
    FROM fragments
    GROUP BY ALL
), complete AS (
    SELECT source_id, journal_cursor, digest, first(fragment ORDER BY part) AS head,
           string_agg(data, '' ORDER BY part) AS encoded
    FROM pieces
    GROUP BY source_id, journal_cursor, digest
    HAVING min(part) = 1 AND max(part) = count(*) AND count(DISTINCT part) = count(*)
       AND min(parts) = count(*) AND max(parts) = count(*) AND count(parts) = count(*)
       AND count(data) = count(*) AND bool_and(regexp_full_match(data, '[A-Za-z0-9_-]+'))
), decoded AS (
    SELECT head, journal_cursor, digest,
           try(decode(from_base64(translate(encoded, '-_', '+/') ||
               repeat('=', (4 - length(encoded) % 4) % 4)))) AS body
    FROM complete
), entries AS (
    SELECT *, CASE
        WHEN source = 'runtime' AND event = 'service_journal'
            THEN json_extract_string(envelope, '$.record.cursor')
        WHEN source = 'legacy_event' AND starts_with(json_extract_string(envelope, '$.record.record_key'), 'journal:')
            THEN substr(json_extract_string(envelope, '$.record.record_key'), 9)
    END AS journal_cursor
    FROM events
    WHERE source = 'legacy_event' OR (source = 'runtime' AND event = 'service_journal')
    UNION ALL
    SELECT head.* REPLACE (
        'service_journal' AS event,
        json_object('schema', 1, 'source', head.source, 'endpoint', head.endpoint,
                    'file', head.producer_file, 'offset', head.record_offset,
                    'record', try_cast(body AS JSON))::VARCHAR AS envelope
    ), journal_cursor
    FROM decoded
    WHERE sha256(body) = digest
      AND try(json_extract_string(body, '$.cursor')) = journal_cursor
      AND try(json_extract_string(body, '$.event')) = 'service_journal'
)
SELECT * FROM entries
WHERE journal_cursor IS NOT NULL AND journal_cursor <> ''
QUALIFY row_number() OVER (
    PARTITION BY source_id, journal_cursor
    ORDER BY (source = 'legacy_event') DESC, object_key, record_offset
) = 1
"""


DAILY = """
SELECT CAST(event_time AS DATE) AS day, source_id, endpoint AS domain, version,
       count(*) AS requests, count(DISTINCT remote_addr) AS distinct_ips,
       countif(status = 429) AS rate_limited
FROM origins
GROUP BY day, source_id, endpoint, version
ORDER BY day DESC, source_id, domain, version
"""

MCP = """
SELECT source_id, endpoint AS domain, mcp_method, mcp_tool, mcp_outcome, status,
       count(*) AS requests
FROM origins
WHERE endpoint_kind = 'mcp'
GROUP BY source_id, endpoint, mcp_method, mcp_tool, mcp_outcome, status
ORDER BY requests DESC, source_id, domain
"""


def _event_path(path: str) -> str:
    """Expand one source root, leaving explicit files and DuckDB globs intact."""
    if has_magic(path) or path.lower().endswith(".parquet"):
        return path
    if path.startswith("s3://") or Path(path).is_dir():
        return path.rstrip("/") + "/date=*/hour=*/*.parquet"
    return path


def register(db, *paths: str) -> None:
    """Expose events and deduplicated origins in a fresh analytics connection."""
    db.execute("SET TimeZone='UTC'")
    # Use the original UTC timestamp stored in each row, including null times.
    files = [_event_path(str(path)) for path in paths]
    db.read_parquet(files, hive_partitioning=False).create_view("events", replace=False)
    db.execute("CREATE TEMP VIEW origins AS " + ORIGINS)
    db.execute("CREATE OR REPLACE TEMP VIEW journal_events AS " + JOURNAL)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("paths", nargs="+", help="S3 or local source roots, Parquet files or quoted DuckDB globs")
    parser.add_argument("--mcp", action="store_true", help="group MCP outcomes instead of daily request totals")
    args = parser.parse_args()
    with duckdb.connect() as connection:
        register(connection, *args.paths)
        connection.sql(MCP if args.mcp else DAILY).show()
