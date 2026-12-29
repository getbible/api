#!/usr/bin/env python3
"""Read getBible Parquet event objects directly with DuckDB on an analytics host."""

import argparse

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


def register(db, *paths: str) -> None:
    """Expose events and deduplicated origins in a fresh analytics connection."""
    db.execute("SET TimeZone='UTC'")
    # Object paths are delivery partitions. A part may cover multiple producers
    # and its path must never override source or endpoint fields in the rows.
    db.read_parquet(list(paths), hive_partitioning=False).create_view("events", replace=False)
    db.execute("CREATE TEMP VIEW origins AS " + ORIGINS)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("paths", nargs="+", help="Parquet paths or quoted DuckDB globs for events")
    parser.add_argument("--mcp", action="store_true", help="group MCP outcomes instead of daily request totals")
    args = parser.parse_args()
    with duckdb.connect() as connection:
        register(connection, *args.paths)
        connection.sql(MCP if args.mcp else DAILY).show()
