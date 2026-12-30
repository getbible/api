"""Encode redacted producer events for direct queries on the immutable archive."""

from __future__ import annotations

from datetime import datetime, timezone
import io
import json
import math
from urllib.parse import unquote

# Input is already bounded by the shipper. Limit Python/Arrow conversion buffers
# independently and never split an individual event across row groups.
_GROUP_ROWS = 4096
_GROUP_BYTES = 4 * 1024**2
_SOURCES = {"edge", "runtime", "diagnostic", "legacy_request", "legacy_event", "legacy_metric", "legacy_retention"}
_RESOLVED = ("endpoint_kind", "version", "operation", "translation")
_MCP = ("mcp_outcome", "mcp_method", "mcp_tool", "mcp_client_name", "mcp_client_version")
_DICTIONARY = ("source_id", "object_key", "source", "endpoint", "producer_file", "event",
               "method", "auth_state", "cache", *_RESOLVED, *_MCP)


def _text(value):
    # A producer can supply escaped, unpaired JSON surrogates. Retain them in
    # the envelope without turning a bad optional field into a blocked queue.
    if isinstance(value, str) and value and value != "-":
        if not value.isascii():
            try:
                value.encode("utf-8")
            except UnicodeError:
                return None
        return value
    return None


def _number(value):
    if type(value) not in (int, float, str):
        return None
    try:
        number = float(value)
        return number if math.isfinite(number) else None
    except (ValueError, OverflowError):
        return None


def _integer(value, maximum):
    if type(value) not in (int, str):
        return None
    try:
        number = int(value)
        return number if 0 <= number <= maximum else None
    except ValueError:
        return None


def _timestamp(value):
    if isinstance(value, str) and len(value) >= 10 and value[4] == "-":
        try:
            when = datetime.fromisoformat(value.replace("Z", "+00:00"))
            return when.astimezone(timezone.utc) if when.tzinfo else when.replace(tzinfo=timezone.utc)
        except (ValueError, OverflowError):
            return None
    epoch = _number(value)
    if epoch is not None:
        try:
            return datetime.fromtimestamp(epoch, timezone.utc)
        except (ValueError, OSError, OverflowError):
            pass
    return None


def _event_time(record):
    # Use the same instant for the partition and the Parquet column. A legacy
    # row can carry both a SQLite stamp and its original producer envelope.
    for item in (record, record.get("edge_json"), record.get("runtime_json"), record.get("payload")):
        if isinstance(item, dict):
            when = _timestamp(item.get("time")) or _timestamp(item.get("stamp"))
            if when is not None:
                return when
    return None


class EventBatch:
    """Bound both input bytes and the number of Parquet footers for sparse history."""

    MAX_HOURS = 32

    def __init__(self):
        self.groups = {}
        self.size = 0

    def full(self, limit):
        return self.size >= limit or len(self.groups) >= self.MAX_HOURS

    def append(self, line):
        when = _event_time(json.loads(line)["record"])
        folder = (f"date={when.date().isoformat()}/hour={when.hour:02d}" if when is not None
                  else "date=unknown/hour=unknown")
        self.groups.setdefault(folder, bytearray()).extend(line)
        self.size += len(line)

    def include(self, other, limit):
        """A small producer must fit in full or keep its own independent cursor."""
        if self.size and (self.size + other.size > limit
                          or len(self.groups.keys() | other.groups.keys()) > self.MAX_HOURS):
            return False
        for folder, lines in other.groups.items():
            self.groups.setdefault(folder, bytearray()).extend(lines)
        self.size += other.size
        return True


def _resolved(record, runtime, name):
    # Only nginx's upstream headers are percent-encoded. They are also
    # available for cache hits for which there was no application invocation.
    header = _text(record.get("resolved_" + name))
    if header:
        try:
            return unquote(header, errors="strict")
        except UnicodeError:
            pass
    return _text(record.get(name)) or _text(runtime.get(name))


def _row(line, source_id, object_key):
    event = json.loads(line)
    if (not isinstance(event, dict) or event.get("schema") != 1
            or not isinstance(event.get("source"), str) or event["source"] not in _SOURCES
            or not isinstance(event.get("endpoint"), str) or not _text(event.get("file"))
            or type(event.get("offset")) is not int or not 0 <= event["offset"] < 2**63
            or not isinstance(event.get("record"), dict)):
        raise ValueError("Unexpected getBible event envelope")
    source, record = event["source"], event["record"]
    edge = record.get("edge_json")
    runtime = record.get("runtime_json")
    if not isinstance(runtime, dict):
        runtime = {}
    when = _event_time(record)
    status = _integer(record.get("status"), 999)
    duration = _number(record.get("request_time"))
    duration = _number(duration * 1000) if duration is not None else _number(record.get("duration_ms"))
    origin = status is not None and (
        (source == "edge" and record.get("event") != "unstructured_log")
        or (source == "legacy_request" and isinstance(edge, dict))
    )
    return (
        source_id, object_key, line, source, event["endpoint"], event["file"], event["offset"], when,
        _text(record.get("event")), _text(record.get("request_id")), _text(record.get("remote_addr")),
        status, _text(record.get("method")), _text(record.get("user_agent")),
        _text(record.get("uri")) or _text(record.get("path")),
        _integer(record.get("bytes", record.get("response_bytes")), 2**63 - 1), duration,
        _text(record.get("auth_state")) or _text(record.get("auth")), _text(record.get("cache")),
        *(_resolved(record, runtime, key) for key in _RESOLVED),
        *(_text(record.get(key)) or _text(runtime.get(key)) for key in _MCP), origin,
    )


def encode(data: bytes, source_id: str, object_key: str) -> bytes:
    """Write one deterministic Zstd Parquet object, entirely in the worker.

    The complete redacted input line stays in the UTF-8 envelope column. A
    missing occurrence timestamp stays null, never the time of a retry.
    """
    # Do not initialize Arrow for CLI status, redaction or unconfigured queues.
    import pyarrow as pa
    import pyarrow.parquet as pq

    if not data or not source_id or not object_key:
        raise ValueError("Expected events, a source ID and a logical object key")
    text = pa.string()
    schema = pa.schema([
        ("source_id", text), ("object_key", text), ("envelope", text), ("source", text),
        ("endpoint", text), ("producer_file", text), ("record_offset", pa.int64()),
        ("event_time", pa.timestamp("us", tz="UTC")), ("event", text), ("request_id", text),
        ("remote_addr", text), ("status", pa.int32()), ("method", text), ("user_agent", text),
        ("uri", text), ("response_bytes", pa.int64()), ("duration_ms", pa.float64()),
        ("auth_state", text), ("cache", text), *((key, text) for key in (*_RESOLVED, *_MCP)),
        ("origin_candidate", pa.bool_()),
    ], metadata={b"getbible.events.schema": b"1"})
    out = pa.BufferOutputStream()
    with pq.ParquetWriter(
        out, schema, version="2.6", compression="zstd", compression_level=3,
        use_dictionary=_DICTIONARY, dictionary_pagesize_limit=65536, data_page_size=65536,
        write_batch_size=128, write_page_checksum=True,
        write_statistics=["event_time", "endpoint", "source", "status", "version", "origin_candidate"],
    ) as writer:
        columns = [[] for _ in schema]
        size = 0
        for raw in io.BytesIO(data):
            row = _row(raw.rstrip(b"\r\n"), source_id, object_key)
            for column, value in zip(columns, row, strict=True):
                column.append(value)
            size += len(raw)
            if len(columns[0]) >= _GROUP_ROWS or size >= _GROUP_BYTES:
                writer.write_batch(pa.record_batch(columns, schema=schema))
                columns = [[] for _ in schema]
                size = 0
        if columns[0]:
            writer.write_batch(pa.record_batch(columns, schema=schema))
    return out.getvalue().to_pybytes()
