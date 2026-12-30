"""Private receipt indexing, interrupted cleanup, and nginx's last buffered write."""

import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

from tests.python.test_shipper_queue import Destination, ROOT, record, segment
from getbible_telemetry.delivery import checkpoint_checksum
from getbible_telemetry.shipper import Shipper, _signature
from getbible_telemetry.spools import MAX_SPOOLS


def parked_trial(count=11520):
    """Model 12 successful unlinks and one survivor per 13-producer batch."""
    import pyarrow as pa
    import pyarrow.parquet as pq

    pq.write_table(pa.table({"warm": [1]}), pa.BufferOutputStream(), compression="zstd")
    with tempfile.TemporaryDirectory() as temp:
        logs, state = Path(temp) / "logs", Path(temp) / "state"
        archive = logs / "old.example.test/archive"
        archive.mkdir(parents=True)
        sink = Destination()
        old = Shipper(sink, logs, state)
        old._reservations.mkdir()
        for i in range(count):
            # Construct the compact durable state directly. The partial ACK
            # test below also exercises its creation using the lease helper.
            path = archive / f"access.log-rustfs-20261201T120000Z-{i:032x}.spool"
            path.write_bytes(record("already_uploaded"))
            member = str(path.relative_to(logs))
            old._marker(member).touch()
            receipt = state / f"batch-p{i:020d}-{i:032x}.cleanup"
            saved = dict(ack=True, files={member: _signature(path.stat())})
            saved["checksum"] = checkpoint_checksum(saved)
            receipt.write_text(json.dumps(saved))
        del old
        segment(logs, 1, "20261203T120000Z", 200, record("new"))
        reads = set()
        read = Path.read_bytes

        def observe(path):
            if path.suffix in (".cleanup", ".held", ".retry"):
                reads.add(path.name)
            return read(path)

        worker = Shipper(sink, logs, state)
        with patch.object(Path, "read_bytes", observe):
            worker._deadline = float("inf")
            assert worker.tick()["pending_files"] == count + 1 and not reads
            worker._deadline = 0
            started = time.monotonic()
            status = worker.tick()
            elapsed = time.monotonic() - started
        assert status["pending_files"] == count - 1
        assert len(reads) == len(sink.calls) == 1 and sink.ids() == ["new"]
        assert not (archive / ("access.log-rustfs-20261201T120000Z-" + "0" * 32 + ".spool")).exists()
        peak = next(int(line.split()[1]) for line in Path("/proc/self/status").read_text().splitlines()
                    if line.startswith("VmHWM:"))
        print(json.dumps(dict(receipts=count, read=len(reads), peak_kib=peak, elapsed_s=elapsed)))


class ParkedBatchesTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.logs, self.state = Path(temp.name) / "logs", Path(temp.name) / "state"
        self.sink = Destination()

    def worker(self):
        return Shipper(self.sink, self.logs, self.state)

    def test_restarted_queue_only_reads_one_cleanup_receipt(self):
        result = json.loads(subprocess.check_output(
            [sys.executable, "-B", "-c", "from tests.python.test_parked_batches import parked_trial; parked_trial()"],
            cwd=ROOT, env=dict(os.environ, OMP_NUM_THREADS="1", OPENBLAS_NUM_THREADS="1"), timeout=240))
        self.assertEqual(result["receipts"], 11520)
        self.assertEqual(result["read"], 1)
        self.assertLess(result["peak_kib"], 384 * 1024)

    def test_interrupted_partial_cleanup_reserves_just_the_survivor(self):
        files = [segment(self.logs, i, "20261201T120000Z", i + 1, record(str(i))) for i in range(13)]
        worker = self.worker()
        put, replace = self.sink.put_once, os.replace
        writers = []

        def hold_one(key, data):
            put(key, data)
            writers.append(files[0].open("ab"))

        def interrupt(source, target):
            if Path(target).suffix == ".cleanup":
                raise InterruptedError("crash after fsync of marker")
            replace(source, target)

        try:
            with patch.object(self.sink, "put_once", side_effect=hold_one), patch("os.replace", side_effect=interrupt):
                self.assertEqual(worker.tick()["pending_files"], 1)
            self.assertEqual([p for p in files if p.exists()], files[:1])
            saved = json.loads((self.state / "batch.json").read_bytes())
            name = str(files[0].relative_to(self.logs))
            self.assertTrue(saved["ack"])
            self.assertEqual(list(saved["files"]), [name])
            self.assertEqual(list(worker._reservations.iterdir()), [worker._marker(name)])
            segment(self.logs, 14, "20261201T120100Z", 20, record("fresh"))
            self.assertEqual(self.worker().tick()["pending_files"], 1)
            self.assertCountEqual(self.sink.ids(), [*map(str, range(13)), "fresh"])
        finally:
            for stream in writers:
                stream.close()
        self.assertEqual(self.worker().tick()["pending_files"], 0)
        self.assertFalse(list(worker._reservations.iterdir()))
        self.assertEqual(len(self.sink.calls), 2)

    def test_unindexed_receipts_are_migrated_in_bounded_pages_before_regrouping(self):
        worker = self.worker()
        for i in range(MAX_SPOOLS + 1):
            path = segment(self.logs, i, "20261201T120000Z", i + 1, record("already_uploaded"))
            member = str(path.relative_to(self.logs))
            receipt = self.state / f"batch-{i:032x}.cleanup"
            saved = dict(ack=True, files={member: _signature(path.stat())})
            saved["checksum"] = checkpoint_checksum(saved)
            receipt.write_text(json.dumps(saved))
        segment(self.logs, 99, "20261203T120000Z", 200, record("fresh"))
        self.assertIn("indexing_receipts", worker.tick()["errors"])
        self.assertFalse(self.sink.calls)
        self.assertEqual(len(list(worker._reservations.iterdir())), MAX_SPOOLS - 1)
        status = self.worker().tick()
        self.assertEqual(status["pending_files"], MAX_SPOOLS - 1)
        self.assertEqual(self.sink.ids(), ["fresh"])

    def test_changed_retry_stays_held_and_excluded_across_restart(self):
        changed = segment(self.logs, 0, "20261201T120000Z", 1, record("old"))
        self.sink.lost_reply = True
        self.worker().tick()
        self.sink.lost_reply = False
        with changed.open("ab") as stream:
            stream.write(record("changed"))
        for i in range(1, 3):
            segment(self.logs, i, "20261201T120000Z", i, record(str(i)))
            status = self.worker().tick()
            self.assertIn("batch_held", status["errors"])
            self.assertEqual(status["pending_files"], 1)
            self.assertTrue(changed.exists())
        self.assertEqual(len(list(self.state.glob("batch-*.held"))), 1)
        self.assertCountEqual(self.sink.ids(), ["old", "1", "2"])

    def test_nginx_final_flush_defers_only_to_the_next_preflight(self):
        active = self.logs / "static.example.test/access.log"
        active.parent.mkdir(parents=True)
        worker = self.worker()
        with active.open("ab") as writer:
            writer.write(record("first"))
            writer.flush()
            os.utime(active, (1, 1))

            def reopen(errors):
                writer.write(record("last"))
                writer.close()
                worker._reopen.unlink()

            with patch.object(worker, "_signal_nginx", side_effect=reopen):
                status = worker.tick()
        self.assertTrue(status["healthy"], status)
        self.assertEqual(status["pending_files"], 1)
        self.assertFalse(self.sink.calls)
        self.assertEqual(worker.tick()["pending_files"], 0)
        self.assertEqual(len(self.sink.calls), 1)
        self.assertCountEqual(self.sink.ids(), ["first", "last"])


if __name__ == "__main__":
    unittest.main()
