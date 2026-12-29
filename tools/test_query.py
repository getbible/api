"""Exercise the production writer and off-host queries together on private fixtures."""

import io
import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import Mock, patch

import duckdb
import pyarrow.parquet as pq

from query import DAILY, MCP, register

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src/apps/telemetry"))
from getbible_telemetry.monitor import _journal_lines
from getbible_telemetry.parquet import encode
from getbible_telemetry.redaction import event_line


class ArchiveTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)

    def write(self, key, records, source_id="origin"):
        path = self.root / source_id / key
        path.parent.mkdir(exist_ok=True, parents=True)
        data = b"".join(json.dumps(e, ensure_ascii=False).encode() + b"\n" for e in records)
        path.write_bytes(encode(data, source_id, key))
        return str(path)

    @staticmethod
    def event(source="edge", *, domain="example.test", filename="access.log", offset=1, **fields):
        return dict(schema=1, source=source, endpoint=domain, file=filename, offset=offset, record=fields)

    def test_one_source_root_unifies_history_and_live_by_utc_hour(self):
        root = self.root / "origin"
        partition = "date=2026-02-03/hour=23"
        self.write(f"{partition}/a.parquet", [
            self.event(time="2026-02-04T01:05:00+02:00", request_id="a", status=200)])
        self.write(f"{partition}/b.parquet", [
            self.event("legacy_request", stamp=1770159780, edge_json={"status": 200}, status=200, request_id="b")])
        self.write("date=unknown/hour=unknown/c.parquet", [self.event(status=200, request_id="c")])
        self.write(f"{partition}/other.parquet", [self.event(status=200)], "another-origin")
        control = root / "_control/backfill/job"
        control.mkdir(parents=True)
        (control / "_complete-abc.json").write_text("{}")
        (control / "unexpected.parquet").write_bytes(b"must not be opened")
        with duckdb.connect() as db:
            register(db, str(root))
            rows = db.execute(f"SELECT day::VARCHAR, requests FROM ({DAILY}) ORDER BY day").fetchall()
            self.assertEqual([("2026-02-03", 2), (None, 1)], rows)
        with duckdb.connect() as db:
            register(db, str(root / "date=2026-02-03/hour=*/*.parquet"))
            self.assertEqual([("a",), ("b",)], db.execute("SELECT request_id FROM origins ORDER BY 1").fetchall())

    def test_s3_source_root_expands_without_altering_explicit_paths(self):
        db = Mock()
        root = "s3://bucket/getbible/origin"
        file = "s3://bucket/other/date=2026-02-03/hour=10/events.parquet"
        pattern = "s3://bucket/third/date=2026-02-03/hour=*/*.parquet"
        register(db, root + "/", file, pattern)
        db.read_parquet.assert_called_once_with([root + "/date=*/hour=*/*.parquet", file, pattern],
                                                hive_partitioning=False)

    def test_deterministic_zstd_row_groups_and_preserved_envelopes(self):
        key = "date=2026-02-03/hour=10/events.parquet"
        data = b"".join(event_line("example.test", "edge", "access.log", n,
                                   b'{"time":"2026-02-03T12:00:00+02:00","status":200,"unknown":{"a":[1]}}')
                        for n in range(4097))
        result = encode(data, "origin", key)
        self.assertEqual(result, encode(data, "origin", key))
        reader = pq.ParquetFile(io.BytesIO(result), page_checksum_verification=True)
        self.assertEqual(2, reader.num_row_groups)
        self.assertEqual("UTC", reader.schema_arrow.field("event_time").type.tz)
        for index in range(reader.num_row_groups):
            group = reader.metadata.row_group(index)
            self.assertLessEqual(group.num_rows, 4096)
            self.assertEqual({"ZSTD"}, {group.column(i).compression for i in range(group.num_columns)})
        last = reader.read_row_group(1, use_threads=False).to_pylist()[0]
        self.assertEqual("origin", last["source_id"])
        self.assertEqual(key, last["object_key"])
        self.assertEqual("access.log", last["producer_file"])
        self.assertEqual(4096, last["record_offset"])
        self.assertEqual(data.splitlines()[-1], last["envelope"].encode())

    def test_preserve_all_count_each_origin_once_across_batches(self):
        live = self.event(time="2026-02-03T12:00:00+02:00", request_id="abc", status=404, request_time=0.25,
                          remote_addr="192.0.2.1", arbitrary=["extra", "דָּבָר"])
        # Explicit files may sit below unrelated Hive keys in a local mirror.
        first = self.write("endpoint=other/source=other/date=2026-02-03/hour=10/events.parquet",
                           [live, self.event("runtime", time=1770112800, event="request", request_id="abc")])
        second = self.write("date=1970-01-01/hour=00/a.parquet", [
            self.event("legacy_request", stamp=1.25, status=404, edge_json=live["record"], request_id="abc"),
            self.event("legacy_request", stamp=2.25, status=200, edge_json={"status": 200}, request_id="def"),
            self.event("legacy_request", stamp=3.25, status=200, edge_json=None, request_id="ghi")])
        with duckdb.connect() as db:
            register(db, first, second)
            self.assertEqual((5,), db.execute("SELECT count(*) FROM events").fetchone())
            result = db.execute("SELECT source,request_id,epoch(event_time),status,duration_ms,envelope "
                                "FROM origins ORDER BY request_id").fetchall()
            self.assertEqual(2, len(result))
            self.assertEqual(("edge", "abc", 1770112800.0, 404, 250.0), result[0][:5])
            self.assertEqual(live, json.loads(result[0][5]))
            self.assertEqual(("legacy_request", "def", 2.25), result[1][:3])
            self.assertEqual(("origin", "example.test", None, 1, 1, 0), db.execute(DAILY).fetchone()[1:])

    def test_same_journal_cursor_deduplicates_per_origin_without_hiding_raw_history(self):
        live = self.event("runtime", event="service_journal", cursor="s=abc;i=42")
        legacy = self.event("legacy_event", event="service_journal", record_key="journal:s=abc;i=42")
        old = self.write("legacy.parquet", [legacy, self.event("legacy_event", record_key="other")])
        new = self.write("a.parquet", [live, live])
        other = self.write("a.parquet", [live], "second")
        with duckdb.connect() as db:
            register(db, old, new, other)
            self.assertEqual((5,), db.execute("SELECT count(*) FROM events").fetchone())
            self.assertEqual([("origin", "legacy_event"), ("second", "runtime")],
                             db.execute("SELECT source_id, source FROM journal_events ORDER BY 1").fetchall())

    def test_journal_fragments_require_a_complete_consistent_redacted_message(self):
        original = dict(time=5432, event="service_journal", cursor="s=abc;i=43", unit="getbible-sync",
                        message="測試" * 500 + " token=test-secret", priority=None)
        with patch("getbible_telemetry.monitor.MAX_RECORD_BYTES", 1024):
            fragments = [json.loads(event_line("management", "runtime", "journal.log", i, data))
                         for i, data in enumerate(_journal_lines(original))]
        self.assertGreater(len(fragments), 2)
        first = fragments[0]

        def changed(**fields):
            return dict(first, record=dict(first["record"], **fields))

        # Parts can arrive out of order, be duplicated on replay, or span files.
        damaged = changed(data="AAAA" + first["record"]["data"][4:])
        paths = [
            self.write("a.parquet", fragments[::2] + [first]),
            self.write("b.parquet", fragments[1::2][::-1]),
            self.write("a.parquet", fragments[1:], "missing"),
            self.write("a.parquet", [damaged, *fragments[1:]], "damaged"),
            self.write("a.parquet", [damaged, *fragments], "conflicting"),
            self.write("a.parquet", [changed(parts=7), *fragments[1:]], "wrong-count"),
            self.write("a.parquet", [changed(data="!"), *fragments[1:]], "invalid"),
        ]
        with duckdb.connect() as db:
            register(db, *paths)
            rows = db.execute("SELECT source_id, event, journal_cursor, envelope FROM journal_events").fetchall()
            self.assertEqual(1, len(rows))
            self.assertEqual(("origin", "service_journal", original["cursor"]), rows[0][:3])
            self.assertEqual(dict(original, message=original["message"].replace("test-secret", "[REDACTED]")),
                             json.loads(rows[0][3])["record"])

    def test_malformed_fields_and_fallback_timestamps_keep_complete_records(self):
        records = [
            self.event(event="unstructured_log", message="nginx diagnostic", status=504),
            self.event("runtime", time=1234.56789, event="service_journal", status={"detail": 1}),
            self.event("legacy_metric", stamp=0.0),
            self.event("legacy_event", stamp="bad", payload={"time": "2026-02-03T10:00:00.123Z"}),
            self.event("legacy_request", stamp="bad", edge_json={"time": "2026-02-03T12:00:00+02:00"}),
            self.event("legacy_retention", stamp=-0.25),
            self.event("diagnostic", status="not numeric", time="bad", bytes=2**70,
                       request_time="NaN", method={"invalid": 3}, resolved_operation="bad%FF"),
        ]
        path = self.write("part.parquet", records)
        with duckdb.connect() as db:
            register(db, path)
            self.assertEqual((0,), db.execute("SELECT count(*) FROM origins").fetchone())
            result = db.execute("SELECT epoch(event_time),envelope FROM events").fetchall()
            self.assertEqual([None, 1234.56789, 0, 1770112800.123, 1770112800, -0.25, None], [r[0] for r in result])
            self.assertEqual(records, [json.loads(r[1]) for r in result])
            self.assertEqual((None,) * 5, db.execute("SELECT status, response_bytes, duration_ms, method, operation "
                                                    "FROM events WHERE source='diagnostic'").fetchone())

    def test_static_does_not_infer_operations_or_collapse_missing_ids(self):
        path = self.write("static.parquet", [
            self.event(version="v2", method="GET", uri="/v2/kjv/1/1.json", request_id="a", status=200,
                       resolved_version="-", resolved_operation="-", cache="-", bytes=3816),
            self.event(offset=100, method="GET", status=403, auth_state="rejected", request_id="-"),
            self.event(offset=220, method="OPTIONS", status=204, request_id=""),
            self.event(offset=350, method="GET", status=429),
            self.event(offset=380),
            self.event("diagnostic", status=500, event="warning"),
            self.event("runtime", event="metrics", status=200),
            self.event("legacy_metric", stamp=25.0),
        ])
        with duckdb.connect() as db:
            register(db, path)
            rows = db.execute("SELECT status, request_id, version, operation, cache, response_bytes "
                              "FROM origins ORDER BY record_offset").fetchall()
            self.assertEqual((200, "a", "v2", None, None, 3816), rows[0])
            self.assertEqual([(403, None), (204, None), (429, None)], [row[:2] for row in rows[1:]])

    def test_query_cache_hit_and_search_runtime_preserve_edge_response(self):
        path = self.write("mixed.parquet", [
            self.event(domain="query.example.test", uri="/kjv/John3", version="", cache="HIT", status=200,
                       request_id="shared", resolved_version="v3", resolved_endpoint_kind="query",
                       resolved_operation="scripture", resolved_translation="kjv"),
            self.event(domain="search.example.test", uri="/v2/", version="v2", cache="MISS", status=502,
                       request_id="shared", resolved_operation="-", request_time=1.02, bytes=720),
            self.event("runtime", domain="search.example.test", filename="v2.log", event="request",
                       request_id="shared", endpoint_kind="search", operation="search", translation="asv",
                       status=200, response_bytes=1234, duration_ms=300),
            self.event("runtime", domain="search.example.test", filename="v2.log", event="request",
                       request_id="orphan", status=200),
            self.event("runtime", domain="query.example.test", event="warning",
                       request_id="shared", mcp_outcome="unknown"),
        ])
        with duckdb.connect() as db:
            register(db, path)
            rows = db.execute("SELECT endpoint_kind, version, operation, translation, cache, status, "
                              "duration_ms, response_bytes, mcp_outcome FROM origins ORDER BY endpoint").fetchall()
            self.assertEqual([
                ("query", "v3", "scripture", "kjv", "HIT", 200, None, None, None),
                ("search", "v2", "search", "asv", "MISS", 502, 1020.0, 720, None),
            ], rows)

    def test_mcp_joins_late_protocol_errors_by_source_domain_and_id(self):
        domain = "mcp.example.test"
        edge = self.event(domain=domain, method="POST", uri="/", request_id="x", status=200,
                          resolved_endpoint_kind="mcp", resolved_operation="tools%2Flist", version="")
        for source in ["first", "second"]:
            self.write("date=unknown/hour=unknown/access.parquet", [
                edge, self.event(domain=domain, request_id="y", method="POST", status=400)], source)
            self.write("date=1970-01-01/hour=00/01.parquet", [
                self.event("legacy_request", domain=domain, filename="traffic.sqlite3",
                           request_id="z", status=200, stamp=42.5, endpoint_kind="mcp", edge_json={"status": 200},
                           runtime_json={"mcp_method": "tools/call", "mcp_tool": "lookup", "mcp_outcome": "tool_error"}),
            ], source)
        self.write("date=unknown/hour=unknown/mcp.parquet", [
            self.event("runtime", domain=domain, filename="mcp.log", event="request", request_id="x",
                       endpoint_kind="mcp", mcp_method="tools/list", mcp_outcome="protocol_error",
                       mcp_client_name="Example client", mcp_client_version="1.0"),
        ], "first")
        with duckdb.connect() as db:
            register(db, str(self.root / "first"), str(self.root / "second"))
            rows = db.execute("SELECT source_id, request_id, status, operation, mcp_method, mcp_tool, "
                              "mcp_outcome, mcp_client_name, mcp_client_version FROM origins "
                              "ORDER BY source_id, request_id").fetchall()
            self.assertEqual(6, len(rows))
            self.assertEqual(("first", "x", 200, "tools/list", "tools/list", None, "protocol_error",
                              "Example client", "1.0"), rows[0])
            self.assertEqual(("first", "y", 400), rows[1][:3])
            self.assertEqual(("tools/call", "lookup", "tool_error"), rows[2][4:7])
            self.assertEqual(("second", "x", 200, "tools/list", None, None, None, None, None), rows[3])
            self.assertEqual(4, sum(row[-1] for row in db.execute(MCP).fetchall()))

    def test_reject_unknown_envelopes_without_returning_partial_object(self):
        for invalid in ({"schema": 2}, self.event("other"), dict(self.event(), record=[])):
            with self.subTest(invalid=invalid), self.assertRaises(ValueError):
                self.write("events.parquet", [self.event(), invalid])
            self.assertFalse((self.root / "origin/events.parquet").exists())
        with self.assertRaises(ValueError):
            encode(b"", "origin", "events.parquet")
