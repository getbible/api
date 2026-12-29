#!/usr/bin/env python3
"""Transform a sealed, single-origin RustFS mirror into a Zstandard Parquet batch."""

from __future__ import annotations

import argparse
import hashlib
import os
from pathlib import Path
import re
import tempfile

import duckdb


# Dedupe only at query time, across *all* batches. Keep every input envelope on disk.
ORIGINS = """
SELECT * FROM events WHERE origin_candidate
QUALIFY request_id IS NULL OR row_number() OVER (
    PARTITION BY source_id, endpoint, coalesce(request_id, object_key || ':' || record_offset)
    ORDER BY (source = 'edge') DESC, object_key, record_offset
) = 1
"""

_TRANSFORM = """
WITH input AS (
    SELECT $1 AS source_id, substring(filename, $2) AS object_key, json AS envelope,
           json_extract_string(json, [
             '$.schema', '$.source', '$.endpoint', '$.file', '$.offset',
             '$.record.time', '$.record.stamp', '$.record.request_id',
             '$.record.remote_addr', '$.record.status', '$.record.method',
             '$.record.version', '$.record.user_agent', '$.record.uri', '$.record.path',
             '$.record.bytes', '$.record.response_bytes', '$.record.request_time',
             '$.record.duration_ms', '$.record.operation', '$.record.mcp_outcome',
             '$.record.auth_state', '$.record.auth'
           ]) AS v
    FROM read_ndjson_objects($3, filename=true, hive_partitioning=false, maximum_object_size=67108864)
)
SELECT source_id, object_key, envelope,
       CASE WHEN v[1] = '1' AND json_type(envelope,'$.record') = 'OBJECT'
                 AND v[2] IS NOT NULL AND v[3] IS NOT NULL
            THEN v[2] ELSE error('Unexpected getBible envelope or schema') END AS source,
       v[3] AS endpoint, v[4] AS producer_file, CAST(v[5] AS BIGINT) AS record_offset,
       coalesce(try_cast(v[6] AS TIMESTAMPTZ), to_timestamp(try_cast(v[7] AS DOUBLE)), to_timestamp(try_cast(v[6] AS DOUBLE))) AS event_time,
       nullif(v[8], '') AS request_id, v[9] AS remote_addr, try_cast(v[10] AS INTEGER) AS status,
       v[11] AS method, v[12] AS version, v[13] AS user_agent, coalesce(v[14],v[15]) AS uri,
       try_cast(coalesce(v[16],v[17]) AS BIGINT) AS response_bytes,
       coalesce(try_cast(v[18] AS DOUBLE) * 1000, try_cast(v[19] AS DOUBLE)) AS duration_ms,
       v[20] AS operation, v[21] AS mcp_outcome, coalesce(v[22],v[23]) AS auth_state,
       coalesce((v[2]='edge' AND json_extract_string(envelope,'$.record.event') IS DISTINCT FROM 'unstructured_log')
              OR (v[2]='legacy_request' AND json_type(envelope,'$.record.edge_json')='OBJECT'),false)
         AS origin_candidate
FROM input
"""


def _files(folder: Path) -> dict[Path, tuple]:
    result = {}
    for path in sorted(folder.rglob("*.ndjson.gz")):
        rel = path.relative_to(folder)
        if "_probe" in rel.parts or path.name.startswith(("_complete.", "_complete-")):
            continue
        if not path.is_file() or path.is_symlink() or any(c in str(path) for c in "*?["):
            raise ValueError("Expected regular object files without glob characters")
        info = path.stat()
        result[path] = info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns
    if not result:
        raise ValueError("No getBible event objects found")
    return result


def _fingerprint(source_id: str, folder: Path, files: dict) -> str:
    digest = hashlib.sha256(b'getbible-parquet-v1\0' + source_id.encode())
    for path in files:
        part = hashlib.sha256()
        with path.open("rb") as stream:
            while data := stream.read(1024**2):
                part.update(data)
        digest.update(b'\0' + path.relative_to(folder).as_posix().encode() + b'\0' + part.digest())
    return digest.hexdigest()


def compact(source_id: str, folder: Path, output: Path) -> int:
    """Refuse changed inputs or an unrelated output. Never edit or delete raw objects."""
    if not re.fullmatch(r"[a-zA-Z0-9_.=-]{1,128}", source_id) or source_id in (".", ".."):
        raise ValueError("Expected one RustFS source ID")
    folder = folder.resolve(strict=True)
    output = output.absolute()
    if (output.suffix != ".parquet" or output.is_symlink() or output.resolve().is_relative_to(folder)
            or any(c in str(output) for c in "*?[")):
        raise ValueError("Choose a .parquet file outside the source tree without glob characters")
    files = _files(folder)
    fingerprint = _fingerprint(source_id, folder, files)
    output.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=output.parent) as tmp, duckdb.connect() as db:
        db.execute("SET TimeZone='UTC'")
        db.execute("SET threads=2")
        db.execute("SET preserve_insertion_order=false")
        db.execute("SET temp_directory=?", [tmp])
        if output.exists():
            meta = dict(db.execute("SELECT key, value FROM parquet_kv_metadata(?)", [str(output)]).fetchall())
            if meta.get(b"input_sha256") != fingerprint.encode():
                raise ValueError("Existing output belongs to a different input batch")
            result, = db.execute("SELECT count(*) FROM read_parquet(?)", [str(output)]).fetchone()
            return result
        candidate = Path(tmp) / "batch.parquet"
        query = ("COPY (" + _TRANSFORM + ") TO $4 (FORMAT PARQUET, COMPRESSION ZSTD, "
                 f"KV_METADATA {{input_sha256: '{fingerprint}'}})")
        count, = db.execute(query, [source_id, len(folder.as_posix()) + 2,
                                    [str(p) for p in files], str(candidate)]).fetchone()
        if not count or _files(folder) != files:
            raise ValueError("Empty batch or sources changed during conversion")
        with candidate.open("rb") as stream:
            os.fsync(stream.fileno())
        os.link(candidate, output)  # Atomic publication without replacing a concurrent result.
        directory = os.open(output.parent, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(directory)
        finally:
            os.close(directory)
        return count


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--source-id", required=True)
    parser.add_argument("input", type=Path)
    parser.add_argument("output", type=Path)
    args = parser.parse_args()
    print(f"{compact(args.source_id, args.input, args.output)} events in {args.output}")
