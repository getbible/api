"""The importer replays only the unacknowledged bytes, including the manifest."""

from contextlib import closing
import json
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest.mock import patch

from tests.python.test_backfill import ACCESS, DOMAIN, SCHEMA
from tests.python.test_payload_retries import BOUNDARY, LostReply, MIXED
from getbible_telemetry import backfill


class BackfillPayloadTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        root = Path(temp.name)
        self.logs = root / "logs"
        self.archive = self.logs / DOMAIN / "archive" / ACCESS
        self.archive.parent.mkdir(parents=True)
        self.live = root / "state/shipper"
        self.live.mkdir(parents=True)
        (self.live / "cutover.json").write_text('{"time":1700000100,"pending":{}}')
        self.state = root / "state/shipper-backfill"
        self.store = LostReply()

    def run_import(self, batch=2 * backfill.MIB):
        backfill.Backfill(self.store.client(), self.logs, self.live, 128, batch=batch).run()
        return json.loads((self.state / "status.json").read_text())

    def incomplete(self, **kwargs):
        with self.assertRaisesRegex(RuntimeError, "Historical import incomplete"):
            self.run_import(**kwargs)
        self.assertEqual(json.loads((self.state / "status.json").read_text())["state"], "incomplete")
        self.assertFalse(list(self.state.rglob("delivery.json")))

    def assert_cleared(self):
        self.assertEqual(self.store.forbidden, [])
        self.assertFalse(self.archive.exists())
        for name in ("*.parquet", "manifest.pending", "manifest.payload"):
            self.assertFalse(list(self.state.rglob(name)))
        receipt, = self.state.rglob("delivery.json")
        self.assertTrue(json.loads(receipt.read_text())["cleared"])

    def test_sparse_history_bounds_partition_count_and_keeps_every_hour(self):
        self.store.fail_at = 0
        count = backfill.EventBatch.MAX_HOURS + 1
        self.archive.write_bytes(b"".join(
            (json.dumps(dict(time=i * 3600, status=200, request_id=str(i))) + "\n").encode()
            for i in range(count)))
        with patch.object(backfill, "stage_parts", wraps=backfill.stage_parts) as stage:
            status = self.run_import()
        self.assertEqual([len(call.args[1].groups) for call in stage.call_args_list], [count - 1, 1])
        self.assertEqual((status["parts"], status["rows"]), (count, count))
        self.assertEqual([row["request_id"] for row in self.store.origins()], list(map(str, range(count))))
        self.assert_cleared()

    def test_one_historical_chunk_may_span_hours_and_missing_times(self):
        self.archive.write_bytes(BOUNDARY)
        self.store.fail_at = 2
        self.incomplete()
        self.assertEqual(self.archive.read_bytes(), BOUNDARY)
        first, lost = self.store.calls
        with patch.object(backfill, "stage_parts", side_effect=AssertionError("re-encoded")):
            result = self.run_import()
        self.assertEqual(self.store.calls[:3], [first, lost, lost])
        self.assertEqual((result["parts"], result["rows"]), (3, 4))
        self.assertEqual(len(self.store.objects), 4)
        folders = ["date=2025-12-31/hour=23", "date=2026-01-01/hour=00", "date=unknown/hour=unknown"]
        for folder, key in zip(folders, list(self.store.objects)[:-1], strict=True):
            self.assertTrue(key.startswith(f"logs/test/{folder}/{result['job']}-"))
        self.assertIn("/_control/backfill/" + result["job"] + "/_complete-", self.store.calls[-1][0])
        self.assert_cleared()

    def test_lost_middle_spool_part_survives_new_batch_size_and_new_parser(self):
        tail = b'{"time":1700000002,"request_id":"C","status":200}\n'
        self.archive.write_bytes(MIXED + tail)
        self.store.fail_at = 2
        self.incomplete(batch=1)
        self.assertEqual(self.archive.read_bytes(), MIXED + tail)
        first, lost = self.store.calls
        staged, = self.state.rglob("*.parquet")
        self.assertEqual(staged.read_bytes(), lost[1])
        original = backfill.event_line

        def changed_parser(endpoint, source, filename, offset, raw):
            self.assertEqual((offset, raw), (len(MIXED), tail))
            return original(endpoint, source, filename, offset, raw.replace(b"200", b"201"))

        with patch.object(backfill, "event_line", side_effect=changed_parser) as parser, \
                patch.object(backfill, "stage_parts", wraps=backfill.stage_parts) as encoder:
            status = self.run_import()
        parser.assert_called_once()
        encoder.assert_called_once()
        self.assertEqual(self.store.calls[:3], [first, lost, lost])
        self.assertEqual(len(self.store.objects), 4)  # A, B, C and completion.
        self.assertEqual([(r["request_id"], r["status"]) for r in self.store.origins()],
                         [("A", 200), ("B", 429), ("C", 201)])
        self.assertEqual((status["rows"], status["parts"], status["archives"]), (3, 3, 1))
        self.assert_cleared()

    def test_lost_sqlite_part_skips_original_rows_on_restart(self):
        db = self.live.parent / "telemetry/traffic.sqlite3"
        db.parent.mkdir()
        db.with_suffix(".collector.lock").touch()
        with closing(sqlite3.connect(db)) as conn, conn:
            conn.executescript(SCHEMA)
            conn.execute("PRAGMA user_version=1")
            conn.executemany("INSERT INTO metrics VALUES (?,1700000000,'{}')", [(1,), (42,)])
        before = db.read_bytes()
        self.incomplete()
        self.assertEqual(db.read_bytes(), before)
        with patch.object(backfill, "_history_line", side_effect=AssertionError("re-read rows")), \
                patch.object(backfill, "stage_parts", side_effect=AssertionError("re-encoded part")):
            status = self.run_import(batch=1)
        self.assertEqual(self.store.calls[0], self.store.calls[1])
        self.assertEqual(len(self.store.objects), 2)
        self.assertEqual((status["rows"], status["parts"]), (2, 1))
        self.assertFalse(db.exists())
        self.assert_cleared()

    def test_lost_manifest_survives_changed_json_serialization(self):
        self.archive.write_bytes(MIXED)
        self.store.fail_at = 2
        self.incomplete()
        self.assertEqual(self.archive.read_bytes(), MIXED)
        part, manifest = self.store.calls
        self.assertTrue(manifest[0].endswith(".json"))
        staged, = self.state.rglob("manifest.payload")
        self.assertEqual(staged.read_bytes(), manifest[1])
        original = json.dumps

        def changed_serializer(value, **kwargs):
            if isinstance(value, dict) and "inventory" in value and "job" in value:
                raise AssertionError("Regenerated the pending completion marker")
            return original(value, **kwargs)

        with patch.object(backfill.json, "dumps", side_effect=changed_serializer):
            status = self.run_import()
        self.assertEqual(self.store.calls, [part, manifest, manifest])
        self.assertEqual(len(self.store.objects), 2)
        self.assertEqual((status["rows"], status["parts"], status["archives"]), (2, 1, 1))
        self.assert_cleared()

    def test_missing_part_blocks_cleanup_and_regeneration(self):
        self.archive.write_bytes(MIXED)
        self.incomplete()
        staged, = self.state.rglob("*.parquet")
        staged.unlink()
        self.incomplete()
        self.assertEqual(self.archive.read_bytes(), MIXED)
        self.assertEqual(len(self.store.calls), 1)

    def test_corrupt_manifest_blocks_cleanup_and_regeneration(self):
        self.archive.write_bytes(MIXED)
        self.store.fail_at = 2
        self.incomplete()
        staged, = self.state.rglob("manifest.payload")
        staged.write_bytes(staged.read_bytes() + b" ")  # Still valid JSON, different digest.
        self.incomplete()
        self.assertEqual(self.archive.read_bytes(), MIXED)
        self.assertEqual(len(self.store.calls), 2)

    def test_crash_after_acknowledged_cursor_reclaims_payload_without_resending(self):
        self.archive.write_bytes(MIXED)
        self.store.fail_at = 0
        discard = backfill.discard

        def interrupt(path):
            if path.suffix == ".parquet" and path.exists():
                raise OSError("crash before removal")
            discard(path)

        with patch.object(backfill, "discard", side_effect=interrupt):
            self.incomplete()
        self.assertEqual(self.archive.read_bytes(), MIXED)
        self.assertEqual(len(self.store.calls), 1)
        self.assertEqual(self.run_import()["state"], "complete")
        self.assertEqual(len(self.store.calls), 2)  # Only the manifest remained.
        self.assert_cleared()


if __name__ == "__main__":
    unittest.main()
