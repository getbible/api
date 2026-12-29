"""Live recovery, bounded queue discovery and event-hour partition tests."""

from collections import Counter
import errno
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "src/apps/telemetry"))
from getbible_telemetry.rustfs import DeliveryError
from getbible_telemetry.shipper import Shipper
from getbible_telemetry.spools import SpoolCheck, inspect_spools


class Destination:
    prefix = "logs/test"

    def __init__(self):
        self.clock = 10.0
        self.delay = 0
        self.lost_reply = False
        self.objects = {}
        self.calls = []

    def put_once(self, key, data):
        self.calls.append(key)
        self.clock += self.delay
        if self.objects.setdefault(key, data) != data:
            raise AssertionError("Changed payload on retry")
        if self.lost_reply:
            raise DeliveryError("put_failed")
        return key

    def ids(self):
        import pyarrow as pa
        import pyarrow.parquet as pq
        return [identity for body in self.objects.values()
                for identity in pq.ParquetFile(pa.BufferReader(body)).read(columns=["request_id"])[0].to_pylist()]


def record(identity):
    return json.dumps({"request_id": identity, "status": 200, "time": 1700000000}).encode() + b"\n"


def segment(logs, index, stamp, modified, data):
    folder = logs / f"domain{index}.example.test" / "archive"
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / f"access.log-rustfs-{stamp}-{index:032x}.spool"
    path.write_bytes(data)
    os.utime(path, (modified, modified))
    return path


def multi_day_trial():
    """Run in a separate process so Linux reports this worker's high-water mark."""
    import pyarrow as pa
    import pyarrow.parquet as pq
    pq.write_table(pa.table({"warm": [1]}), pa.BufferOutputStream(), compression="zstd")
    with tempfile.TemporaryDirectory() as directory:
        root = Path(directory)
        logs, state = root / "logs", root / "state"
        # Two days, 13 producers and a 15-second interval. Empty transport
        # files isolate queue metadata from disk capacity and network speed.
        count = 13 * 2 * 5760
        then = int(time.time()) - 2 * 86400
        for domain in range(13):
            folder = logs / f"domain{domain}.example.test" / "archive"
            folder.mkdir(parents=True)
            for interval in range(2 * 5760):
                epoch = then + interval * 15
                stamp = time.strftime("%Y%m%dT%H%M%SZ", time.gmtime(epoch))
                name = f"access.log-rustfs-{stamp}-{domain * 11520 + interval:032x}.spool"
                path = os.path.join(folder, name)
                with open(path, "xb") as stream:
                    if not domain and not interval:
                        stream.write(record("old"))
                        stream.flush()
                        os.utime(stream.fileno(), (epoch, epoch))

        app = logs / "domain0.example.test/app/v2.log"
        app.parent.mkdir()
        app.write_bytes(record("recent"))
        os.utime(app, (then + 100, then + 100))
        sink = Destination()
        sink.delay = 2.2
        with patch("getbible_telemetry.shipper.time.monotonic", side_effect=lambda: sink.clock):
            initial = Shipper(None, logs, state).tick()
            sink.lost_reply = True
            lost = Shipper(sink, logs, state).tick()
            app.write_bytes(record("during-restart"))
            os.utime(app, (then + 200, then + 200))
            sink.lost_reply = False
            worker = Shipper(sink, logs, state)
            replay = worker.tick()
            for _ in range(2):
                final = worker.tick()
        peak = next(int(line.split()[1]) for line in Path("/proc/self/status").read_text().splitlines()
                    if line.startswith("VmHWM:"))
        print(json.dumps({"peak_kib": peak, "count": count, "initial": initial, "lost": lost,
                          "replay": replay, "final": final, "ids": sink.ids(), "calls": sink.calls}))


class ShipperQueueTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.logs = Path(temp.name) / "logs"
        self.state = Path(temp.name) / "shipper"
        self.sink = Destination()

    def shipper(self):
        return Shipper(self.sink, self.logs, self.state)

    def test_multi_day_real_directory_with_arrow_and_restart(self):
        result = json.loads(subprocess.check_output(
            [sys.executable, "-B", "-c", "from tests.python.test_shipper_queue import multi_day_trial; multi_day_trial()"],
            cwd=ROOT, env=dict(os.environ, OMP_NUM_THREADS="1", OPENBLAS_NUM_THREADS="1"), timeout=240))
        self.assertLess(result["peak_kib"], 384 * 1024)
        self.assertEqual(result["count"], 149760)
        self.assertEqual(result["initial"]["rotated"], 1)
        self.assertEqual(result["initial"]["pending_files"], 149761)
        self.assertEqual(result["initial"]["pending_bytes"], len(record("old")) + len(record("recent")))
        self.assertIn("put_failed", result["lost"]["errors"])
        self.assertEqual(result["replay"]["rotated"], 1)
        self.assertEqual(result["calls"][0], result["calls"][1])
        self.assertCountEqual(result["ids"], ["old", "recent", "during-restart"])
        # Coalescing events from different rotations can also free an extra cleanup pass.
        self.assertLessEqual(result["final"]["pending_files"], 149759)
        self.assertEqual(result["final"]["pending_files"] + result["final"]["uploaded_files"], 149762)
        self.assertEqual(result["final"]["pending_bytes"], 0)

    def test_thirteen_producers_use_one_preflight_and_one_acknowledged_cleanup(self):
        for index in range(13):
            payload = b"".join(record(str(index * 14 + row)) for row in range(14))
            segment(self.logs, index, "20261102T120000Z", 100 + index, payload)
        calls = []
        run = subprocess.run

        def observe(*args, **kwargs):
            items = json.loads(kwargs["input"])
            self.assertEqual(len(items), 13)
            self.assertEqual(kwargs["timeout"], 5)
            cleanup = bool(calls)
            self.assertTrue(all(item["remove"] == cleanup for item in items))
            if cleanup:
                receipt = json.loads((self.state / "batch.json").read_text())
                self.assertTrue(receipt["ack"])
                self.assertEqual(len(receipt["files"]), len(items))
            calls.append(cleanup)
            return run(*args, **kwargs)

        with patch("getbible_telemetry.spools.subprocess.run", side_effect=observe):
            status = self.shipper().tick()
        self.assertEqual(calls, [False, True])
        self.assertEqual(status["pending_files"], 0)
        self.assertEqual(len(self.sink.calls), 1)
        self.assertCountEqual(self.sink.ids(), map(str, range(182)))

    def test_partial_preflight_reports_only_safe_totals_and_retries_failed_files(self):
        for index in range(4):
            path = segment(self.logs, index, "20261102T120000Z", 100 + index, record(str(index)))
            if index == 2:
                path.rename(path.with_name(path.name.replace("access.log", "v2.log")))
        run = subprocess.run

        def deny(*args, **kwargs):
            result = run(*args, **kwargs)
            if not json.loads(kwargs["input"])[0]["remove"]:
                replies = json.loads(result.stdout)
                for answer in replies:
                    path = answer["path"]
                    if "domain3." in path:
                        continue
                    runtime = "v2.log" in path
                    del answer["closed"]
                    answer.update(reason="permission_denied", operation="lease" if runtime else "set_owner",
                                  errno=errno.EACCES if runtime else errno.EPERM, error="private value")
                result.stdout = json.dumps(replies)
            return result

        with patch("getbible_telemetry.spools.subprocess.run", side_effect=deny):
            status = self.shipper().tick()
        self.assertCountEqual(status["spool_failures"], [
            dict(producer="edge", operation="set_owner", errno=errno.EPERM, count=2),
            dict(producer="runtime", operation="lease", errno=errno.EACCES, count=1)])
        self.assertNotIn("private value", str(status))
        self.assertNotIn("example.test", str(status))
        self.assertCountEqual(status["errors"], ["permission_denied_lease", "permission_denied_set_owner"])
        self.assertEqual(self.sink.ids(), ["3"])
        self.assertEqual(self.shipper().tick()["pending_files"], 0)
        self.assertCountEqual(self.sink.ids(), ["0", "1", "2", "3"])

    def test_held_writer_at_cleanup_retains_only_affected_member_without_second_put(self):
        held = segment(self.logs, 0, "20261102T120000Z", 100, record("held"))
        released = segment(self.logs, 1, "20261102T120000Z", 101, record("closed"))
        put = self.sink.put_once
        writers = []

        def reopen(key, payload):
            put(key, payload)
            writers.append(held.open("ab"))

        try:
            with patch.object(self.sink, "put_once", side_effect=reopen):
                status = self.shipper().tick()
            self.assertEqual(status["pending_files"], 1)
            self.assertTrue(held.exists())
            self.assertFalse(released.exists())
            receipt, = self.state.glob("batch-*.cleanup")
            self.assertTrue(json.loads(receipt.read_text())["ack"])
            self.assertEqual(status["spool_failures"][0]["operation"], "lease")
        finally:
            for writer in writers:
                writer.close()
        self.assertEqual(self.shipper().tick()["pending_files"], 0)
        self.assertFalse(held.exists())
        self.assertEqual(len(self.sink.calls), 1)
        self.assertCountEqual(self.sink.ids(), ["held", "closed"])

    def test_read_only_archive_does_not_stall_a_second_domain_across_restart(self):
        first = segment(self.logs, 0, "20261102T120000Z", 100, record("original"))
        first.parent.chmod(0o555)
        self.addCleanup(first.parent.chmod, 0o755)
        if os.access(first.parent, os.W_OK):
            self.skipTest("Requires an unprivileged user to exercise real directory permissions")
        worker = self.shipper()
        self.assertEqual(worker.tick()["errors"], ["permission_denied_unlink"])
        self.assertFalse((self.state / "batch.json").exists())
        for index in range(5):
            if index == 2:
                # Simulate restarting just after the ACK was made durable
                # and before it was moved to the separate cleanup queue.
                receipt, = self.state.glob("batch-*.cleanup")
                receipt.rename(self.state / "batch.json")
                worker = self.shipper()
            second = segment(self.logs, 1, f"20261102T12000{index}Z", 200 + index, record(str(index)))
            status = worker.tick()
            self.assertEqual(status["pending_files"], 1)
            self.assertEqual(status["errors"], ["permission_denied_unlink"])
            self.assertEqual(status["spool_failures"], [
                dict(producer="edge", operation="unlink", errno=errno.EACCES, count=1)])
            self.assertTrue(first.exists())
            self.assertFalse(second.exists())
            self.assertEqual(len(self.sink.calls), index + 2)
        first.parent.chmod(0o755)
        status = worker.tick()
        self.assertTrue(status["healthy"], status)
        self.assertEqual(status["pending_files"], 0)
        self.assertFalse(first.exists())
        self.assertFalse(list(self.state.glob("batch*")))
        self.assertEqual(len(self.sink.calls), 6)
        self.assertCountEqual(self.sink.ids(), ["original", *map(str, range(5))])

    def test_only_one_parked_group_retries_per_tick_and_never_reuploads(self):
        def unavailable(members, *, remove=False):
            if remove:
                return [SpoolCheck("permission_denied_unlink", "unlink", errno.EACCES)] * len(members)
            return inspect_spools(members)

        worker = self.shipper()
        with patch("getbible_telemetry.shipper.inspect_spools", side_effect=unavailable):
            for index in range(4):
                segment(self.logs, index, "20261102T120000Z", 100 + index, record(str(index)))
                self.assertEqual(worker.tick()["pending_files"], index + 1)
        self.assertEqual(len(list(self.state.glob("batch-*.cleanup"))), 4)
        worker = self.shipper()
        for count in (3, 2, 1, 0):
            self.assertEqual(worker.tick()["pending_files"], count)
            self.assertEqual(len(list(self.state.glob("batch-*.cleanup"))), count)
        self.assertEqual(len(self.sink.calls), 4)
        self.assertCountEqual(self.sink.ids(), map(str, range(4)))

    def test_helper_limits_and_untrusted_result_never_admit_a_prefix(self):
        path = segment(self.logs, 0, "20261102T120000Z", 100, record("held"))
        member = (path, path.stat())
        with patch("getbible_telemetry.spools.subprocess.run") as run:
            for items in ([member] * 33, [(Path("x" * 262144), member[1])]):
                with self.assertRaises(ValueError):
                    inspect_spools(items)
            run.assert_not_called()
            ok = dict(path=str(path), identity=f"{member[1].st_dev}:{member[1].st_ino}", closed=True, removed=False)
            for answers in ([ok], [ok, dict(ok, identity="wrong")], [ok, dict(ok, path="other")],
                            [ok, dict(ok, removed=True)], [ok, dict(ok, reason="writer_open")]):
                run.return_value.stdout = json.dumps(answers)
                self.assertEqual([check.reason for check in inspect_spools([member, member])], ["helper_failed"] * 2)

    def test_small_batches_use_one_utc_hour_even_after_lost_reply(self):
        for oldest_first in (True, False):
            with self.subTest(oldest_first=oldest_first):
                self.sink = Destination()
                for index, stamp in enumerate(("20261102T235901Z", "20261102T235959Z",
                                               "20261103T000001Z", "20261103T004259Z")):
                    # The rotation date is unrelated to the event. Group by
                    # the embedded timestamp even when the queue runs backwards.
                    when = 1700000000 if index < 2 else 1700003600
                    segment(self.logs, index, stamp, 100 + index,
                            record(str(index)).replace(b"1700000000", str(when).encode()))
                worker = self.shipper()
                worker._oldest_first = oldest_first
                self.sink.lost_reply = True
                self.assertEqual(worker.tick()["pending_files"], 4)
                expected = ["0", "1"] if oldest_first else ["2", "3"]
                self.assertCountEqual(self.sink.ids(), expected)
                self.sink.lost_reply = False
                worker = self.shipper()
                self.assertEqual(worker.tick()["pending_files"], 0)
                self.assertEqual(self.sink.calls[0], self.sink.calls[1])
                self.assertEqual(worker.tick()["pending_files"], 0)
                self.assertCountEqual(self.sink.ids(), ["0", "1", "2", "3"])
                hours = [key.split("/")[:2] for key in self.sink.objects]
                ordered = [["date=2023-11-14", "hour=22"], ["date=2023-11-14", "hour=23"]]
                self.assertEqual(hours, ordered if oldest_first else ordered[::-1])

    def test_saved_batch_outside_both_windows_retries_first(self):
        segment(self.logs, 0, "20261102T120000Z", 100, record("saved"))
        self.sink.lost_reply = True
        self.shipper().tick()
        for index in range(1, 81):
            segment(self.logs, index, "20261102T120000Z", index + 59, record(str(index)))
        self.sink.lost_reply = False
        status = self.shipper().tick()
        self.assertEqual(self.sink.calls[0], self.sink.calls[1])
        self.assertEqual(self.sink.ids(), ["saved"])
        self.assertEqual(status["pending_files"], 80)
        self.assertEqual(status["oldest_pending"], 60)

    def test_slow_preflight_has_its_own_budget_and_honors_stop(self):
        worker = self.shipper()
        stop = False

        def delayed(members, *, remove=False):
            result = inspect_spools(members, remove=remove)
            if not remove:
                self.sink.clock += 2.2
                if stop:
                    worker.running = False
            return result

        with patch("getbible_telemetry.shipper.inspect_spools", side_effect=delayed), \
                patch("getbible_telemetry.shipper.time.monotonic", side_effect=lambda: self.sink.clock):
            for i in range(32):
                segment(self.logs, i, "20261102T120000Z", 100 + i, record(str(i)))
            self.assertEqual(worker.tick()["pending_files"], 0)
            self.assertEqual(len(self.sink.calls), 1)
            data = record("large")[:-1].ljust(1085435) + b"\n"
            segment(self.logs, 0, "20261102T120000Z", 100, data)
            self.assertEqual(worker.tick()["pending_files"], 0)
            self.assertCountEqual(self.sink.ids(), ["large", *map(str, range(32))])
            stop = True
            segment(self.logs, 1, "20261102T120000Z", 100, record("after-stop"))
            self.assertEqual(worker.tick()["pending_files"], 1)
            self.assertEqual(len(self.sink.calls), 2)

    def test_blocked_lost_reply_allows_independent_files_and_exact_replay(self):
        first = segment(self.logs, 0, "20261102T120000Z", 100, record("held"))
        other = segment(self.logs, 1, "20261102T120000Z", 101, record("same-batch"))
        with patch("getbible_telemetry.shipper.time.monotonic", side_effect=lambda: self.sink.clock):
            self.sink.lost_reply = True
            worker = self.shipper()
            self.assertIn("put_failed", worker.tick()["errors"])
            key = self.sink.calls[0]
            original = self.sink.objects[key]
            large = record("large")[:-1].ljust(1085435) + b"\n"
            segment(self.logs, 2, "20261102T120000Z", 102, large)
            worker.tick()
            self.assertEqual(self.sink.calls, [key])  # Destination backoff covers new work.
            self.sink.lost_reply = False
            with first.open("ab"):
                for i in range(4):
                    if i in (0, 2):
                        worker = self.shipper()
                    segment(self.logs, 3, "20261102T120000Z", 103 + i, record(str(i)))
                    self.sink.clock += 3
                    self.assertEqual(worker.tick()["pending_files"], 2)
                    self.assertTrue(first.exists() and other.exists())
                    self.assertEqual(self.sink.calls.count(key), 1)
                self.assertCountEqual(self.sink.ids(), ["held", "same-batch", "large", *map(str, range(4))])
            self.sink.clock += 3
            self.assertEqual(worker.tick()["pending_files"], 0)
            self.assertEqual(self.sink.calls[-1], key)
            self.assertEqual(self.sink.objects[key], original)
            self.assertEqual(len(self.sink.calls), 7)
            self.assertFalse(list(self.state.glob("batch*")))

    def test_acknowledged_retry_is_only_cleaned_after_interruption(self):
        segment(self.logs, 0, "20261102T120000Z", 100, record("saved"))
        self.sink.lost_reply = True
        self.shipper().tick()
        self.sink.lost_reply = False
        worker = self.shipper()
        with patch.object(worker, "_cleanup_batch", side_effect=InterruptedError):
            self.assertEqual(worker.tick()["pending_files"], 1)
        self.assertEqual(self.shipper().tick()["pending_files"], 0)
        self.assertEqual(len(self.sink.calls), 2)
        self.assertEqual(self.sink.ids(), ["saved"])

    def test_slow_mixed_traffic_serves_both_ends_of_large_backlog(self):
        # Each PUT consumes the full time slice. The large-vs-small turn and
        # the oldest-vs-newest choice must advance independently.
        def large(name):
            return record(name)[:-1].ljust(180) + b"\n"

        for i in range(12):
            segment(self.logs, i, "20261102T120000Z", i + 1, large(f"old-{i}"))
        self.sink.delay = 2.2
        worker = self.shipper()
        with patch("getbible_telemetry.shipper._LIMIT", 256), \
                patch("getbible_telemetry.shipper.time.monotonic", side_effect=lambda: self.sink.clock):
            for i in range(8):
                segment(self.logs, 100 + i, "20261103T120000Z", 100 + i, large(f"fresh-{i}"))
                segment(self.logs, 200 + i, "20261103T120000Z", 100 + i, record(f"small-{i}"))
                status = worker.tick()
                self.assertTrue(status["healthy"], status)
        ids = self.sink.ids()
        self.assertEqual(len(self.sink.calls), 8)
        self.assertEqual(sum(name.startswith("small-") for name in ids), 4)
        self.assertIn("old-0", ids)
        self.assertIn("old-1", ids)
        self.assertEqual(sum(name.startswith("fresh-") for name in ids), 2)
        self.assertTrue(any(f"fresh-{i}" in ids for i in range(4, 8)), ids)

    def test_slow_successful_small_writes_cannot_starve_large_spools_or_old_hours(self):
        then = int(time.time()) - 7200
        line = record("large")
        data = line[:-1].ljust(1085435) + b"\n"
        large = segment(self.logs, 0, "20261102T123456Z", then, data)
        segment(self.logs, 1, "20261102T134500Z", then + 1, record("old-small"))
        self.sink.delay = 2.2
        worker = self.shipper()
        with patch("getbible_telemetry.shipper.time.monotonic", side_effect=lambda: self.sink.clock):
            for index in range(8):
                segment(self.logs, index + 2, "20261103T194201Z", then + 100 + index, record(str(index)))
                status = worker.tick()
                self.assertTrue(status["healthy"], status)
                if index == 0:
                    self.assertGreaterEqual(status["oldest_pending_age_seconds"], 7200)
                if index == 1:
                    self.assertFalse(large.exists())
                if index == 2:
                    self.assertIn("old-small", self.sink.ids())
            for _ in range(2):
                status = worker.tick()
        self.assertEqual(status["pending_files"], 0)
        self.assertIsNone(status["oldest_pending_age_seconds"])
        self.assertCountEqual(self.sink.ids(), ["large", "old-small", *map(str, range(8))])
        self.assertTrue(all(n == 1 for n in Counter(self.sink.calls).values()))


if __name__ == "__main__":
    unittest.main()
