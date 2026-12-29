"""Off-host analytical example. Run with python -m unittest discover -s tools."""
import gzip
import json
from pathlib import Path
import tempfile
import unittest

import duckdb

from compact import compact, ORIGINS


class CompactTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.inputs = self.root / "incoming"
        self.target = self.root / "batch.parquet"

    def write(self, path, events):
        file = self.inputs / (path + ".ndjson.gz")
        file.parent.mkdir(exist_ok=True, parents=True)
        file.write_bytes(gzip.compress(b''.join(json.dumps(row).encode() + b'\n' for row in events)))
        return file

    @staticmethod
    def event(source="edge", **fields):
        return dict(schema=1, source=source, endpoint="example.test", file="access.log", offset=1, record=fields)

    def test_preserve_all_count_each_origin_once_across_batches(self):
        self.write("_probe/v1", [{"schema": 1}])
        self.write("backfill/x/_complete-abc", [{"rows": 3}])
        live = self.event(time="2026-02-03T12:00:00+02:00", request_id="abc", status=404, request_time=0.25,
                          remote_addr="192.0.2.1", arbitrary=["extra", "data"])
        self.write("live/date=2026-02-03/hour=10/events", [live, self.event("runtime", request_id="abc")])
        self.assertEqual(2, compact("origin",self.inputs,self.target))
        original = self.target.stat()
        self.assertEqual(2, compact("origin",self.inputs,self.target))
        self.assertEqual(original.st_ino, self.target.stat().st_ino)
        self.write("backfill/x/tables/requests/a", [
            self.event("legacy_request", stamp=1.25, edge_json={}, request_id="abc"),
            self.event("legacy_request", stamp=2.25, edge_json={}, request_id="def"),
            self.event("legacy_request", stamp=3.25, edge_json=None, request_id="ghi"),
            self.event("edge", event="unstructured_log")])
        with self.assertRaises(ValueError):
            compact("origin", self.inputs, self.target)
        second = self.root / "second.parquet"
        self.assertEqual(6, compact("origin",self.inputs,second))
        with duckdb.connect() as db:
            db.execute("SET TimeZone='UTC'")
            db.read_parquet([str(self.target), str(second)]).create_view("events")
            self.assertEqual((8,), db.execute("SELECT count(*) FROM events").fetchone())
            result = db.execute(f"SELECT source,request_id,epoch(event_time),status,duration_ms,envelope "
                                f"FROM ({ORIGINS}) ORDER BY request_id").fetchall()
            self.assertEqual(2, len(result))
            self.assertEqual(("edge","abc",1770112800.0,404,250.0),result[0][:5])
            self.assertEqual(live,json.loads(result[0][5]))
            self.assertEqual(("legacy_request","def",2.25),result[1][:3])

    def test_reject_unknown_envelopes_without_publishing_partial_output(self):
        source = self.write("live/events",[self.event(),{"schema": 2}])
        with self.assertRaises(duckdb.Error):
            compact("origin",self.inputs,self.target)
        self.assertFalse(self.target.exists())
        self.assertTrue(source.is_file())
