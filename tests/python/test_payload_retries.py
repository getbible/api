"""An ambiguous PUT must survive a change in the worker or Parquet encoder."""

import hashlib
import json
from pathlib import Path
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

import pyarrow as pa
import pyarrow.parquet as pq

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "src/apps/telemetry"))
from getbible_telemetry import shipper
from getbible_telemetry.rustfs import RustFS


MIXED = (b'{"time":1700000000,"request_id":"A","status":200,"user_agent":"ok"}\n'
         b'{"time":1700000001,"request_id":"B","status":429,"user_agent":"client/\xff"}\n')


BOUNDARY = (b'{"time":"2026-01-01T01:59:59.999999+02:00","request_id":"a","status":200}\n'
            b'{"time":"2026-01-01T00:00:00Z","request_id":"b","status":200}\n'
            b'{"stamp":1767225599,"request_id":"c","status":200}\n'
            b'{"time":"invalid","request_id":"d","status":200}\n')


class LostReply:
    """In-memory conditional store behind the real RustFS key and header logic."""

    def __init__(self, fail_at=1):
        self.fail_at = fail_at
        self.objects = {}
        self.calls = []
        self.forbidden = []
        self.handlers = {}
        self.meta = SimpleNamespace(endpoint_url="https://objects.example.test",
                                    events=SimpleNamespace(register=self.handlers.__setitem__))

    def __getattr__(self, name):
        self.forbidden.append(name)
        raise AssertionError(f"Unexpected S3 operation: {name}")

    def client(self):
        return RustFS(self, "archive", "logs/test")

    def put_object(self, *, Key, Body, Bucket, Metadata, ContentType):
        request = SimpleNamespace(method="PUT", headers={})
        self.handlers["before-sign.s3.PutObject"](request)
        self.handlers["before-send.s3"](request)
        digest = hashlib.sha256(Body).hexdigest()
        suffix = ".json" if ContentType == "application/json" else ".parquet"
        if (Bucket != "archive" or request.headers.get("If-None-Match") != "*"
                or not Key.endswith("-" + digest + suffix) or Metadata["sha256"] != digest):
            raise AssertionError("Expected a create-only PUT with its content digest")
        self.calls.append((Key, Body))
        if Key in self.objects:
            duplicate = RuntimeError("duplicate")
            duplicate.response = {"ResponseMetadata": {"HTTPStatusCode": 412},
                                  "Error": {"Code": "PreconditionFailed"}}
            raise duplicate
        self.objects[Key] = Body
        if len(self.calls) == self.fail_at:
            raise TimeoutError("stored successfully but response lost")
        return {"ResponseMetadata": {"HTTPStatusCode": 200}}

    def origins(self):
        rows = []
        for key, body in self.objects.items():
            if key.endswith(".parquet"):
                table = pq.ParquetFile(pa.BufferReader(body)).read(
                    columns=["request_id", "status", "user_agent", "origin_candidate"])
                rows.extend(table.to_pylist())
        return rows


class PayloadRetryTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.state = Path(temp.name) / "state"
        self.logs = Path(temp.name) / "logs"
        self.spool = (self.logs / "static.example.test/archive" /
                      ("access.log-rustfs-20260101T020304Z-" + "1" * 32 + ".spool"))
        self.spool.parent.mkdir(parents=True)
        self.spool.write_bytes(MIXED)
        self.store = LostReply()

    def restart(self):
        return shipper.Shipper(self.store.client(), self.logs, self.state).tick()

    def lose_reply(self):
        first = self.restart()
        self.assertIn("put_failed", first["errors"])
        self.assertEqual(first["pending_files"], 1)
        self.assertEqual(self.spool.read_bytes(), MIXED)
        (key, uploaded), = self.store.calls
        self.assertEqual(self.store.objects, {key: uploaded})
        self.assertEqual(self.store.origins(), [
            dict(request_id="A", status=200, user_agent="ok", origin_candidate=True),
            dict(request_id="B", status=429, user_agent="client/\ufffd", origin_candidate=True)])
        return uploaded

    def corrupt_checkpoint(self, field):
        self.spool.write_bytes(BOUNDARY)
        self.assertEqual(self.restart()["pending_files"], 1)
        checkpoint = self.state / "batch.json"
        saved = json.loads(checkpoint.read_bytes())
        if field == "ack":
            saved["ack"] = True
        elif field == "sent":
            saved["sent"] = 2
        else:
            saved["parts"][0][1] += 1
        checkpoint.write_text(json.dumps(saved))
        self.assertFalse(self.restart()["healthy"])
        self.assertEqual(self.spool.read_bytes(), BOUNDARY)
        self.assertEqual(len(self.store.calls), 1)

    def test_corrupt_acknowledgement_cannot_authorize_cleanup(self):
        self.corrupt_checkpoint("ack")

    def test_corrupt_partition_cursor_cannot_skip_an_hour(self):
        self.corrupt_checkpoint("sent")

    def test_corrupt_partition_boundary_cannot_publish_malformed_parquet(self):
        self.corrupt_checkpoint("parts")

    def test_midnight_lost_second_reply_replays_only_unconfirmed_utc_partitions(self):
        self.spool.write_bytes(BOUNDARY)
        self.store.fail_at = 2
        self.assertEqual(self.restart()["pending_files"], 1)
        self.assertEqual(self.spool.read_bytes(), BOUNDARY)
        first, lost = self.store.calls
        self.assertTrue(first[0].startswith("logs/test/date=2025-12-31/hour=23/"))
        self.assertTrue(lost[0].startswith("logs/test/date=2026-01-01/hour=00/"))
        with patch.object(shipper, "stage_parts", side_effect=AssertionError("re-encoded")):
            self.assertEqual(self.restart()["pending_files"], 0)
        self.assertFalse(self.spool.exists())
        self.assertEqual(self.store.calls[:3], [first, lost, lost])
        self.assertEqual(len(self.store.calls), 4)
        self.assertTrue(self.store.calls[3][0].startswith("logs/test/date=unknown/hour=unknown/"))
        self.assertEqual([r["request_id"] for r in self.store.origins()], ["a", "c", "b", "d"])
        for key, body in self.store.objects.items():
            file = pq.ParquetFile(pa.BufferReader(body))
            self.assertEqual(file.metadata.row_group(0).column(0).compression, "ZSTD")
            for row in file.read().to_pylist():
                when = row["event_time"]
                folder = when.strftime("date=%Y-%m-%d/hour=%H") if when else "date=unknown/hour=unknown"
                self.assertTrue(row["object_key"].startswith(folder + "/"))
                self.assertTrue(key.startswith("logs/test/" + row["object_key"][:-8] + "-"))
        self.assertFalse(self.store.forbidden)

    def test_restart_replays_exact_bytes_without_reencoding_or_remote_reads(self):
        uploaded = self.lose_reply()
        original = shipper.event_line

        def changed_parser(endpoint, source, filename, offset, raw):
            return original(endpoint, source, filename, offset, raw.replace(b"\xff", b"?"))

        with patch.object(shipper, "event_line", side_effect=changed_parser) as parser, \
                patch.object(shipper, "stage_parts", wraps=shipper.stage_parts) as encoder:
            result = self.restart()
        self.assertEqual(self.store.calls, [self.store.calls[0]] * 2)
        self.assertEqual(list(self.store.objects.values()), [uploaded])
        self.assertEqual(self.store.forbidden, [])
        parser.assert_not_called()
        encoder.assert_not_called()
        self.assertTrue(result["healthy"])
        self.assertEqual(result["pending_files"], 0)
        self.assertEqual(result["uploaded_bytes"], len(MIXED))
        self.assertFalse(self.spool.exists())
        self.assertFalse(list((self.state / "payloads").glob("*.parquet")))
        self.assertFalse(list(self.state.glob("batch*")))
        self.restart()
        self.assertEqual(len(self.store.calls), 2)

    def test_replay_survives_crash_during_payload_publication(self):
        replace = shipper.os.replace

        def interrupt(source, target):
            if Path(source).name == "preparing":
                raise InterruptedError
            return replace(source, target)

        with patch.object(shipper.os, "replace", side_effect=interrupt):
            self.assertEqual(self.restart()["pending_files"], 1)
        self.assertFalse(self.store.calls)
        self.store.fail_at = 0
        with patch.object(shipper, "stage_parts", side_effect=AssertionError("lost prepared bytes")):
            self.assertEqual(self.restart()["pending_files"], 0)
        self.assertEqual(len(self.store.objects), 1)
        self.assertFalse(list((self.state / "payloads").iterdir()))

    def test_damaged_interrupted_preparation_does_not_block_unrelated_logs(self):
        replace = shipper.os.replace

        def interrupt(source, target):
            if Path(source).name == "preparing":
                raise InterruptedError
            replace(source, target)

        with patch.object(shipper.os, "replace", side_effect=interrupt):
            self.assertEqual(self.restart()["pending_files"], 1)
        (self.state / "payloads" / "preparing").write_bytes(b"damaged")
        other = self.logs / "other.example.test/archive" / self.spool.name
        other.parent.mkdir(parents=True)
        other.write_bytes(b'{"request_id":"C","status":200}\n')
        self.store.fail_at = 0
        result = self.restart()
        self.assertIn("batch_held", result["errors"])
        self.assertEqual(result["pending_files"], 1)
        self.assertEqual(self.spool.read_bytes(), MIXED)
        self.assertEqual([row["request_id"] for row in self.store.origins()], ["C"])
        self.assertFalse(other.exists())

    def test_redirected_destination_does_not_replay_or_clear_source(self):
        self.lose_reply()
        self.store.meta.endpoint_url = "https://another.example.test"
        self.assertFalse(self.restart()["healthy"])
        self.assertEqual(len(self.store.calls), 1)
        self.assertEqual(self.spool.read_bytes(), MIXED)

    def test_segmented_upload_survives_a_new_encoder_and_part_boundaries(self):
        self.store.fail_at = 2
        data = b"".join(MIXED.replace(b'"A"', f'"A{i}"'.encode()).replace(b'"B"', f'"B{i}"'.encode())
                        for i in range(4))
        self.spool.write_bytes(data)
        # Use very small parts to force multiple ranges without a large fixture.
        with patch.object(shipper, "_LIMIT", 260):
            self.assertIn("put_failed", self.restart()["errors"])
        self.assertEqual(len(self.store.objects), 2)
        original = self.store.calls[1]
        # The spool now fits in a small batch. The saved part must win.
        with patch.object(shipper, "_LIMIT", 20000):
            self.assertEqual(self.restart()["pending_files"], 0)
        self.assertEqual(self.store.calls[2], original)
        self.assertEqual(len(self.store.calls), 4)
        self.assertEqual(len(self.store.objects), 3)
        self.assertCountEqual([r["request_id"] for r in self.store.origins()],
                              [f"{name}{i}" for name in ("A", "B") for i in range(4)])
        self.assertFalse(list((self.state / "parts").iterdir()))
        self.assertFalse(self.store.forbidden)

    def test_corrupt_pending_part_cannot_redirect_a_retry_or_advance_the_cursor(self):
        with patch.object(shipper, "_LIMIT", 100):
            self.assertIn("put_failed", self.restart()["errors"])
        checkpoint, = (self.state / "parts").glob("*.json")
        saved = json.loads(checkpoint.read_bytes())
        self.assertLess(saved["pending"]["end"], len(MIXED))
        saved["pending"]["end"] = len(MIXED)
        checkpoint.write_text(json.dumps(saved))
        self.assertIn("part_changed", self.restart()["errors"])
        self.assertEqual(len(self.store.calls), 1)
        self.assertEqual(self.spool.read_bytes(), MIXED)

    def test_completed_segmented_upload_retries_unlink_only_after_restart(self):
        self.store.fail_at = 0
        with patch.object(shipper, "_LIMIT", 200), patch.object(shipper.Shipper, "_cleanup", return_value=False):
            self.assertEqual(self.restart()["pending_files"], 1)
        self.assertTrue(self.spool.exists())
        total = len(self.store.calls)
        self.assertGreater(total, 0)
        self.assertEqual(self.restart()["pending_files"], 0)
        self.assertEqual(len(self.store.calls), total)
        self.assertFalse(list((self.state / "parts").iterdir()))

    def test_damaged_local_payload_cannot_create_a_second_object_or_clear_input(self):
        uploaded = self.lose_reply()
        staged, = (self.state / "payloads").glob("*.parquet")
        self.assertEqual(staged.read_bytes(), uploaded)
        staged.write_bytes(uploaded[:-1] + b"!")
        with patch.object(shipper, "stage_parts", side_effect=AssertionError("regenerated ambiguous PUT")):
            result = self.restart()
        self.assertFalse(result["healthy"])
        self.assertEqual(self.spool.read_bytes(), MIXED)
        self.assertEqual(len(self.store.calls), 1)
        self.assertEqual(self.store.forbidden, [])


if __name__ == "__main__":
    unittest.main()
