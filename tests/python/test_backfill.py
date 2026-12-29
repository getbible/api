"""Exercise the independent, replay-safe historical import with real SQLite WALs."""
from __future__ import annotations

from contextlib import closing
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch
import fcntl
import gzip
import hashlib
import json
import os
import signal
import sqlite3
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / 'src/apps/telemetry'))
from getbible_telemetry.backfill import Backfill
from getbible_telemetry.rustfs import DeliveryError
from getbible_telemetry.shipper import Shipper


# The original 1.x tables. Later versions added endpoint context fields and
# reporting projections. The latter are derived state and must not be replayed.
SCHEMA = """
CREATE TABLE IF NOT EXISTS metadata (key TEXT PRIMARY KEY, value TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS sources (
    identity TEXT PRIMARY KEY, path TEXT NOT NULL, offset INTEGER NOT NULL DEFAULT 0,
    fingerprint TEXT NOT NULL DEFAULT '', fingerprint_bytes INTEGER NOT NULL DEFAULT 0,
    generation INTEGER NOT NULL DEFAULT 0, updated REAL NOT NULL, closed INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS requests (
    id INTEGER PRIMARY KEY, endpoint TEXT NOT NULL, request_id TEXT NOT NULL, stamp REAL NOT NULL,
    method TEXT NOT NULL, path TEXT NOT NULL, query TEXT NOT NULL, version TEXT NOT NULL,
    status INTEGER NOT NULL, duration_ms REAL NOT NULL, bytes INTEGER NOT NULL,
    remote_addr TEXT NOT NULL, token_id TEXT NOT NULL, auth TEXT NOT NULL,
    cache TEXT NOT NULL, translation TEXT NOT NULL, book TEXT NOT NULL,
    reference TEXT NOT NULL, search TEXT NOT NULL, operation TEXT NOT NULL, user_agent TEXT NOT NULL,
    edge_json TEXT, runtime_json TEXT, UNIQUE(endpoint, request_id)
);
CREATE INDEX IF NOT EXISTS requests_time ON requests(stamp, id);
CREATE INDEX IF NOT EXISTS requests_endpoint_time ON requests(endpoint, stamp);
CREATE INDEX IF NOT EXISTS requests_translation_time ON requests(translation, stamp);
CREATE TABLE IF NOT EXISTS events (
    id INTEGER PRIMARY KEY, stamp REAL NOT NULL, endpoint TEXT NOT NULL,
    source TEXT NOT NULL, level TEXT NOT NULL, event TEXT NOT NULL, payload TEXT NOT NULL,
    record_key TEXT NOT NULL UNIQUE
);
CREATE INDEX IF NOT EXISTS events_time ON events(stamp, id);
CREATE TABLE IF NOT EXISTS metrics (
    id INTEGER PRIMARY KEY, stamp REAL NOT NULL, payload TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS metrics_time ON metrics(stamp, id);
CREATE TABLE IF NOT EXISTS retention (
    id INTEGER PRIMARY KEY, stamp REAL NOT NULL, reason TEXT NOT NULL,
    first_stamp REAL, last_stamp REAL, request_rows INTEGER NOT NULL,
    event_rows INTEGER NOT NULL, metric_rows INTEGER NOT NULL, detail TEXT NOT NULL
);
"""
STAMP = 1669925388.125
DOMAIN = "api.example.test"
ACCESS = "access.log-20240906-120102-1725624062000000000.spool"
ERROR = "error.log-legacy-20260101T000000Z-" + "1" * 32 + ".spool"


class Archive:
    """A write-once object store, with an optional lost acknowledgement."""

    def __init__(self, bucket="archive"):
        self.bucket = bucket
        self.prefix = "logs/test"
        self.s3 = SimpleNamespace(meta=SimpleNamespace(endpoint_url="https://objects.example.test"))
        self.objects = {}
        self.calls = []
        self.fail = 0

    def put_once(self, key, data):
        self.calls.append(key)
        if self.objects.setdefault(key, data) != data:
            raise DeliveryError("changed bytes for an existing key")
        if self.fail == len(self.calls):
            raise DeliveryError("acknowledgement_lost")
        return self.prefix + "/" + key

    def records(self):
        import pyarrow as pa
        import pyarrow.parquet as pq
        return [json.loads(line) for key, data in self.objects.items()
                if not key.endswith('/_complete.json')
                for line in pq.ParquetFile(pa.BufferReader(data)).read(columns=["envelope"])["envelope"].to_pylist()]

    def completed(self):
        return any(k.endswith('/_complete.json') for k in self.objects)


class BackfillTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        base = Path(self.tmp.name)
        self.live = base / "state/shipper"
        self.db = base / "state/telemetry/traffic.sqlite3"
        self.logs = base / "logs"
        self.archive = self.logs / DOMAIN / "archive"
        self.archived = Archive()
        self.live.mkdir(parents=True)
        self.db.parent.mkdir()
        self.archive.mkdir(parents=True)
        self.lock = self.db.with_suffix(".collector.lock")
        self.lock.touch()
        self.cutover = self.live / "cutover.json"
        self.cutover.write_text(json.dumps({"time": 1798498659.1, "legacy": True,
                                            "files": 0, "pending": {}}))
        self.status = base / "state/shipper-backfill/status.json"

    def history(self, version=1):
        conn = sqlite3.connect(self.db)
        conn.executescript(SCHEMA)
        if version >= 2:
            conn.execute("ALTER TABLE requests ADD COLUMN endpoint_kind TEXT NOT NULL DEFAULT ''")
            conn.execute("ALTER TABLE requests ADD COLUMN referrer TEXT NOT NULL DEFAULT ''")
            conn.execute("ALTER TABLE requests ADD COLUMN book_names TEXT NOT NULL DEFAULT '{}'")
        if version >= 3:
            conn.execute("CREATE TABLE reporting_hours (hour INTEGER PRIMARY KEY)")
            conn.execute("INSERT INTO reporting_hours VALUES (1000)")
        conn.execute(f"PRAGMA user_version={version}")
        conn.commit()
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA wal_autocheckpoint=0")
        with conn:
            for number in (1, 6, 8):
                conn.execute("""INSERT INTO requests
                    (id,endpoint,request_id,stamp,method,path,query,version,status,duration_ms,bytes,
                    remote_addr,token_id,auth,cache,translation,book,reference,search,operation,
                    user_agent,edge_json,runtime_json)
                    VALUES(?,?,?,?,'GET','/v2','q=word&token=secret-value','v2',200,2.2,149,
                    '192.0.2.123','public-id','valid','MISS','kjv','43','3:16','word','query',
                    'client/1','{"authorization":"Bearer secret-value"}','{"criteria":["word"]}')""",
                    (number, DOMAIN, f"original-{number}", STAMP + number))
            if version >= 2:
                conn.execute("""UPDATE requests SET endpoint_kind='query',book_names='{"43":"John"}'""")
            conn.execute("""INSERT INTO events VALUES
                (2,?,?,'runtime','WARN','denied','{"status":403,"password":"secret-value"}','key')""",
                (STAMP, DOMAIN))
            conn.execute("""INSERT INTO metrics VALUES (4,?, '{"cpu":0.1}')""", (STAMP,))
            conn.execute("""INSERT INTO retention VALUES (1,?,'size',1,2,5000,0,0,'prior removal')""", (STAMP,))
        return conn

    def run_job(self, store=None):
        Backfill(store or self.archived, self.logs, self.live, 128, batch=1).run()
        return json.loads(self.status.read_text())

    def assert_incomplete(self):
        with self.assertRaisesRegex(RuntimeError, "Historical import incomplete"):
            self.run_job()
        self.assertEqual(json.loads(self.status.read_text())["state"], "incomplete")
        self.assertFalse(self.archived.completed())

    def sealed_wal(self, version=1):
        paths = [self.db, Path(str(self.db) + "-wal"), Path(str(self.db) + "-shm")]
        with closing(self.history(version)):
            original = {p:p.read_bytes() for p in paths}
        for path, data in original.items():
            path.write_bytes(data)
        return original

    def test_sealed_database_with_committed_wal_moves_only_after_ack(self):
        before = self.sealed_wal()
        self.assertNotIn(b"original-1", before[self.db])
        self.assertIn(b"original-1", before[Path(str(self.db) + "-wal")])
        send = self.archived.put_once

        def check_before_ack(key, data):
            self.assertEqual(before[self.db], self.db.read_bytes())
            self.assertEqual(before[Path(str(self.db) + "-wal")], Path(str(self.db) + "-wal").read_bytes())
            return send(key, data)

        with patch.object(self.archived, 'put_once', side_effect=check_before_ack):
            status = self.run_job()
        self.assertEqual(status["state"], "complete")
        self.assertTrue(status["database"])
        self.assertEqual(status["cleared_files"], 3)
        self.assertFalse(any(p.exists() for p in before))
        rows = self.archived.records()
        requests = [r["record"] for r in rows if r["source"] == "legacy_request"]
        self.assertEqual([r["id"] for r in requests], [1, 6, 8])
        self.assertEqual(requests[1]["stamp"], STAMP + 6)
        self.assertEqual(requests[1]["request_id"], "original-6")
        self.assertEqual(requests[1]["remote_addr"], "192.0.2.123")
        self.assertEqual(requests[1]["token_id"], "public-id")
        self.assertEqual(requests[1]["runtime_json"]["criteria"], ["word"])
        self.assertNotIn("secret-value", json.dumps(rows))
        other = {r["source"]:r["record"] for r in rows}
        self.assertEqual(other["legacy_event"]["payload"]["status"], 403)
        self.assertEqual(other["legacy_metric"]["payload"]["cpu"], .1)
        self.assertEqual(other["legacy_retention"]["request_rows"], 5000)

    def test_closed_schema_2_is_read_without_creating_sidecars(self):
        self.history(2).close()
        self.run_job()
        self.assertFalse(self.db.exists())
        self.assertFalse(Path(str(self.db) + "-wal").exists())
        self.assertFalse(Path(str(self.db) + "-shm").exists())
        row = next(r["record"] for r in self.archived.records() if r["source"] == "legacy_request")
        self.assertEqual(row["endpoint_kind"], "query")
        self.assertEqual(row["book_names"], {"43": "John"})

    def test_damaged_committed_wal_never_opens_sqlite_or_discards_history(self):
        files = self.sealed_wal(3)
        wal, shm = (Path(str(self.db) + suffix) for suffix in ("-wal", "-shm"))
        data = files[wal]
        frame = 24 + int.from_bytes(data[8:12], "big")
        damaged = bytearray(data)
        damaged[32 + 24] ^= 1
        index = bytearray(files[shm])
        index[16] ^= 1
        for name, wal_bytes, shm_bytes in (
                ("last complete frame missing", data[:-frame], files[shm]),
                ("first frame payload changed", damaged, files[shm]),
                ("WAL truncated to zero", b"", files[shm]),
                ("conflicting index headers", data, index)):
            with self.subTest(name=name):
                wal.write_bytes(wal_bytes)
                shm.write_bytes(shm_bytes)
                self.start_live()
                before = {p: p.read_bytes() for p in files}
                with patch.object(sqlite3, "connect", side_effect=AssertionError("premature recovery")) as connect:
                    self.assert_incomplete()
                    connect.assert_not_called()
                self.assertEqual(before, {p: p.read_bytes() for p in files})
                self.assertFalse(self.archived.calls)
                self.assertFalse(list(self.status.parent.rglob("delivery.json")))
                self.assertFalse(list(self.status.parent.rglob("inputs.json")))
        # The undamaged snapshot still contains the six committed records.
        wal.write_bytes(data)
        shm.write_bytes(files[shm])
        self.start_live()
        self.assertEqual(self.run_job()["rows"], 6)

    def test_reused_wal_ignores_unused_tail_after_indexed_commit(self):
        paths = [self.db, Path(str(self.db) + "-wal"), Path(str(self.db) + "-shm")]
        with closing(self.history(3)) as db:
            self.assertEqual(db.execute("PRAGMA wal_checkpoint(RESTART)").fetchone()[0], 0)
            with db:
                db.execute("UPDATE requests SET status=304 WHERE id=1")
            original = {p: p.read_bytes() for p in paths}
        for path, data in original.items():
            path.write_bytes(data)
        wal, shm = original[paths[1]], original[paths[2]]
        committed = int.from_bytes(shm[16:20], sys.byteorder)
        self.assertGreater(len(wal), 32 + committed * (24 + int.from_bytes(wal[8:12], "big")))
        self.start_live()
        self.assertEqual(self.run_job()["rows"], 6)
        self.assertEqual(self.archived.records()[0]["record"]["status"], 304)

    def test_retention_summary_survives_manifest_retry_without_other_metadata(self):
        summary = dict(events=1, requests=302, diagnostics=3, metrics=5,
                       first_stamp=STAMP - 100, last_stamp=STAMP - 1)
        with closing(self.history(3)) as db, db:
            db.execute("DELETE FROM retention")
            db.executemany("INSERT INTO retention VALUES (?,?,'size',?,?,302,3,5,'removed')",
                           ((n, STAMP+n, STAMP+n, STAMP+n) for n in range(1, 1001)))
            db.execute("INSERT INTO metadata VALUES ('retention_archive',?)",
                       (json.dumps(dict(summary, other="never export")),))
            db.execute("INSERT INTO metadata VALUES ('collector','never export')")
        self.archived.fail = 5  # one batch per populated table, then a lost manifest reply
        with self.assertRaises(RuntimeError):
            Backfill(self.archived, self.logs, self.live, 128).run()
        self.assertTrue(self.db.exists())
        key = self.archived.calls[-1]
        self.assertTrue(key.endswith("_complete.json"))
        Backfill(self.archived, self.logs, self.live, 128).run()
        self.assertEqual(self.archived.calls[-2:], [key, key])
        self.assertFalse(self.db.exists())
        manifest = json.loads(self.archived.objects[key])
        self.assertEqual(manifest["retention_archive"], summary)
        self.assertNotIn("never export", json.dumps(manifest))
        reports = [r["record"] for r in self.archived.records() if r["source"] == "legacy_retention"]
        self.assertEqual(len(reports), 1000)
        for key, field, expected in (("requests", "request_rows", 302302),
                                     ("diagnostics", "event_rows", 3003), ("metrics", "metric_rows", 5005)):
            self.assertEqual(manifest["retention_archive"][key] + sum(r[field] for r in reports), expected)

    def test_invalid_retention_summary_is_not_silently_discarded(self):
        with closing(self.history(3)) as db, db:
            db.execute("INSERT INTO metadata VALUES ('retention_archive', ?)", ('{"requests":"lost"}',))
        self.assert_incomplete()
        self.assertTrue(self.db.is_file())
        self.assertFalse(self.archived.calls)

    def test_lost_ack_replays_identical_part_and_resumes_after_acknowledged_prefix(self):
        self.history(3).close()
        self.archived.fail = 2
        self.assert_incomplete()
        first, unacknowledged = self.archived.calls
        state = self.run_job()
        self.assertEqual(state["state"], "complete")
        self.assertEqual(self.archived.calls[2], unacknowledged)
        self.assertEqual(self.archived.calls.count(first), 1)
        self.assertTrue(self.archived.completed())
        rows = self.archived.records()
        self.assertEqual([r["offset"] for r in rows if r["source"] == "legacy_request"], [1, 6, 8])
        self.assertFalse(any("reporting_" in k for k in self.archived.objects))
        complete = dict(self.archived.objects)
        self.run_job()
        self.assertEqual(complete, self.archived.objects)
        other = Archive(bucket="other-archive")
        with self.assertRaises(RuntimeError):
            self.run_job(other)
        self.assertFalse(other.objects)  # Cannot reuse an ACK from a different bucket.

    def test_multiple_archives_clear_only_exported_files_after_ack(self):
        payload = b'{"time":1234.125,"request_id":"old","uri":"/?token=secret-value"}\n'
        legacy = self.archive / "access.log-20230420-131014-124.spool"
        legacy.write_bytes(payload + b'{"request_id":"old2"}\n')
        runtime = self.archive / "query.log-20230420.gz"
        runtime.write_bytes(gzip.compress(b'{"request_id":"old","operation":"Reference"}\n'))
        error = self.archive / ERROR
        error.write_bytes(b"timeout during request\n")
        live = self.archive / ("access.log-rustfs-20261225T010101Z-" + "a" * 32 + ".spool")
        live.write_bytes(b'{"request_id":"ignored-live"}\n')
        (self.archive.parent / 'access.log').write_bytes(b'{"request_id":"ignored-active"}\n')
        other = self.archive / "user-backup.gz"
        other.write_bytes(b"not a getBible log")
        original = {p:p.read_bytes() for p in (live, other)}
        status = self.run_job()
        self.assertEqual((status["database"],status["archives"],status["rows"]), (False,3,4))
        rows = self.archived.records()
        self.assertEqual({r["endpoint"] for r in rows}, {DOMAIN})
        self.assertEqual({r["source"] for r in rows}, {"edge","runtime","diagnostic"})
        edge = [r for r in rows if r["source"] == "edge"]
        self.assertEqual(edge[0]["record"]["time"], 1234.125)
        self.assertEqual(edge[1]["offset"], len(payload))
        self.assertNotIn("secret-value", json.dumps(rows))
        self.assertNotIn("ignored-", json.dumps(rows))
        self.assertFalse(self.db.exists())
        self.assertEqual(original, {p:p.read_bytes() for p in self.archive.iterdir()})

    def test_only_known_rotations_enter_the_export_and_deletion_receipt(self):
        from getbible_telemetry.spools import inspect_spool
        allowed = [ACCESS, ERROR, "v2.log-20240806-121120.gz", "mcp.log-20240806-101230",
                   "admin.log-20240806-101230-1725624062000000000.spool", "dashboard.log-20240806.gz"]
        for name in allowed:
            data = b'{"time":1234}\n'
            (self.archive / name).write_bytes(gzip.compress(data) if name.endswith(".gz") else data)
        unknown = ["manual.log-backup.txt", "access.log-old.spool", "query.log-20240806.gz.bak",
                   "manual.log-20240906-120102-1725624062000000000.spool",
                   "access.log-legacy-20260101T000000Z-123.spool"]
        for name in unknown:
            (self.archive / name).write_bytes(b"operator backup\n")
        self.start_live()
        status = self.run_job()
        self.assertEqual((status["unknown_files"], status["rows"]), (len(unknown), len(allowed)))
        receipt, = self.status.parent.rglob("delivery.json")
        self.assertEqual(set(json.loads(receipt.read_text())["files"]),
                         {f"{DOMAIN}/archive/{name}" for name in allowed})
        self.assertEqual(self.run_job()["unknown_files"], len(unknown))
        self.assertNotIn("operator backup", json.dumps(self.archived.records()))
        self.assertEqual({p.name for p in self.archive.iterdir()}, set(unknown))
        for name in unknown:
            path = self.archive / name
            self.assertEqual(inspect_spool(path, path.stat(), remove=True, historical=True),
                             "not_a_transport_spool")
            self.assertEqual(path.read_bytes(), b"operator backup\n")

    def test_completion_ack_is_required_before_any_cleanup(self):
        path = self.archive / ACCESS
        path.write_text('{"time":1}\n')
        self.archived.fail = 2  # data PUT succeeded, completion PUT reply was lost
        with self.assertRaises(RuntimeError):
            self.run_job()
        self.assertTrue(path.exists())
        self.assertFalse(list(self.status.parent.rglob("delivery.json")))
        self.assertEqual(self.run_job()["cleared_files"], 1)
        self.assertEqual(self.archived.calls[1], self.archived.calls[2])
        self.assertFalse(path.exists())

    def test_cleanup_replays_receipt_without_reupload_after_partial_unlink(self):
        from getbible_telemetry.spools import inspect_spool
        self.history(3).close()
        path = self.archive / ACCESS
        path.write_text('{"time":1}\n')

        def interrupt(candidate, info, **kwargs):
            if candidate == self.db and kwargs.get("remove"):
                raise OSError("interrupted")
            return inspect_spool(candidate, info, **kwargs)

        with patch('getbible_telemetry.backfill.inspect_spool', side_effect=interrupt):
            with self.assertRaises(RuntimeError):
                self.run_job()
        self.assertTrue(self.db.exists())
        self.assertFalse(path.exists())
        self.assertTrue(self.archived.completed())
        calls = list(self.archived.calls)
        self.assertEqual(self.run_job()["cleared_files"], 2)
        self.assertFalse(self.db.exists())
        self.assertEqual(calls, self.archived.calls)
        self.assertTrue(self.lock.exists())

    def test_new_wal_during_archive_cleanup_blocks_database_removal(self):
        from getbible_telemetry.spools import inspect_spool
        self.history(3).close()
        log = self.archive / ACCESS
        log.write_text('{"time":1}\n')
        wal = Path(str(self.db) + "-wal")

        def new_writer(path, info, **kwargs):
            result = inspect_spool(path, info, **kwargs)
            if path == log and kwargs.get("remove"):
                wal.write_bytes(b"new data")
            return result

        with patch('getbible_telemetry.backfill.inspect_spool', side_effect=new_writer):
            with self.assertRaises(RuntimeError):
                self.run_job()
        self.assertTrue(self.db.exists())
        self.assertEqual(wal.read_bytes(), b"new data")
        self.assertNotEqual("complete", json.loads(self.status.read_text())["state"])

    def test_in_place_change_with_restored_mtime_blocks_move(self):
        path = self.archive / ACCESS
        path.write_text('{"time":1}\n')
        info = path.lstat()
        send = self.archived.put_once

        def rewrite(key, data):
            path.write_text('{"time":2}\n')
            os.utime(path, ns=(info.st_atime_ns, info.st_mtime_ns))
            return send(key, data)

        with patch.object(self.archived, 'put_once', side_effect=rewrite):
            self.assert_incomplete()
        self.assertEqual(path.read_text(), '{"time":2}\n')

    def test_malformed_wal_or_unexpected_ids_prevent_source_removal(self):
        self.sealed_wal(3)
        wal = Path(str(self.db) + "-wal")
        data = wal.read_bytes()
        for damaged in (data[:-1], b"XXXX" + data[4:]):
            wal.write_bytes(damaged)
            self.assert_incomplete()
            self.assertTrue(self.db.exists())
        wal.write_bytes(data)
        with closing(sqlite3.connect(self.db)) as db, db:
            db.execute('UPDATE requests SET id=0 WHERE id=1')
        self.assert_incomplete()
        self.assertTrue(self.db.exists())
        self.assertFalse(self.archived.calls)

    def test_replaced_source_after_completion_is_never_deleted(self):
        path = self.archive / ACCESS
        path.write_text('{"time":1}\n')
        send = self.archived.put_once

        def replace_before_cleanup(key, data):
            result = send(key, data)
            if key.endswith('_complete.json'):
                path.rename(self.logs / 'exported')
                path.write_text('{"time":2}\n')
            return result

        with patch.object(self.archived, 'put_once', side_effect=replace_before_cleanup):
            with self.assertRaises(RuntimeError):
                self.run_job()
        with self.assertRaises(RuntimeError):
            self.run_job()
        self.assertEqual(path.read_text(), '{"time":2}\n')

    def test_open_database_prevents_completion_and_deletion(self):
        with closing(self.history(3)):
            self.assert_incomplete()
            self.assertTrue(self.db.exists())
            self.assertFalse(self.archived.completed())

    def test_pending_live_cutover_or_active_collector_blocks_import(self):
        self.history().close()
        before = self.db.read_bytes()
        cutover = self.cutover.read_bytes()
        self.cutover.write_text('{"time":10,"pending":{"live":[1,2]}}')
        self.assert_incomplete()
        self.cutover.write_bytes(cutover)
        with self.lock.open('rb') as handle:
            fcntl.flock(handle, fcntl.LOCK_EX)
            with patch.object(Backfill, "_inventory") as inspect:
                self.assert_incomplete()
                inspect.assert_not_called()
        self.assertFalse(list(self.status.parent.rglob("inputs.json")))
        self.assertFalse(self.archived.calls)
        self.assertEqual(before, self.db.read_bytes())

    def test_missing_collector_lock_never_invents_a_sealed_database(self):
        self.history().close()
        self.lock.unlink()
        self.assert_incomplete()
        self.assertFalse(self.lock.exists())
        self.assertFalse(list(self.status.parent.rglob("inputs.json")))
        self.assertFalse(self.archived.calls)

    def test_inventory_waits_for_last_writer_before_any_table_upload(self):
        self.history(3).close()
        path = self.archive / ACCESS
        path.write_bytes(b'{"request_id":"before"}\n')
        with path.open("ab") as writer:
            self.assert_incomplete()
            self.assertFalse(self.archived.calls)
            self.assertFalse(list(self.status.parent.rglob("inputs.json")))
            writer.write(b'{"request_id":"after"}\n')
        self.assertEqual(self.run_job()["state"], "complete")
        ids = [event["record"]["request_id"] for event in self.archived.records()
               if event["source"] == "edge"]
        self.assertEqual(ids, ["before", "after"])

    def test_inventory_never_seals_a_file_changed_during_closure_check(self):
        path = self.archive / ACCESS
        path.write_bytes(b'{"request_id":"first"}\n')

        def last_flush(filename, _info):
            with filename.open("ab") as writer:
                writer.write(b'{"request_id":"last"}\n')
            return "ok"

        with patch('getbible_telemetry.backfill.inspect_spool', side_effect=last_flush):
            self.assert_incomplete()
        self.assertFalse(self.archived.calls)
        self.assertFalse(list(self.status.parent.rglob("inputs.json")))
        self.assertEqual(self.run_job()["rows"], 2)

    def test_sigterm_finishes_acknowledged_part_and_reports_stopped_until_resume(self):
        self.history(3).close()
        previous = signal.getsignal(signal.SIGTERM)
        send = self.archived.put_once

        def stop_after_write(key, data):
            result = send(key, data)
            self.assertNotEqual(signal.getsignal(signal.SIGTERM), previous)
            signal.raise_signal(signal.SIGTERM)
            return result

        with patch.object(self.archived, 'put_once', side_effect=stop_after_write):
            status = self.run_job()
        self.assertEqual(previous, signal.getsignal(signal.SIGTERM))
        self.assertEqual(status['state'], 'stopped')
        self.assertEqual(status['parts'], 1)
        self.assertFalse(self.archived.completed())
        acknowledged, = self.archived.calls
        self.assertEqual(self.run_job()['state'], 'complete')
        self.assertEqual(self.archived.calls.count(acknowledged), 1)

    def test_sigterm_during_lost_ack_retries_exactly_the_uncommitted_part(self):
        path = self.archive / ACCESS
        path.write_bytes(b'{"request_id":"first"}\n')
        previous = signal.getsignal(signal.SIGTERM)
        send = self.archived.put_once

        def lost_response(key, data):
            send(key, data)
            self.assertNotEqual(signal.getsignal(signal.SIGTERM), previous)
            signal.raise_signal(signal.SIGTERM)
            raise DeliveryError("acknowledgement_lost")

        with patch.object(self.archived, 'put_once', side_effect=lost_response):
            status = self.run_job()
        self.assertEqual(status['state'], 'stopped')
        self.assertEqual(status['parts'], 0)
        self.assertFalse(self.archived.completed())
        self.assertEqual(self.run_job()['state'], 'complete')
        self.assertEqual(self.archived.calls[0], self.archived.calls[1])
        self.assertEqual(len(self.archived.records()), 1)

    def test_unrecognized_schema_never_migrates_or_uploads(self):
        self.history(99).close()
        before = self.db.read_bytes()
        self.assert_incomplete()
        self.assertEqual(before, self.db.read_bytes())
        self.assertFalse(self.archived.calls)

    def test_unsafe_input_never_marks_complete(self):
        path = self.archive / ERROR
        path.write_text("preserve\n")
        with patch("getbible_telemetry.backfill.inspect_spool", return_value="writer_open"):
            self.assert_incomplete()
        self.assertEqual(path.read_text(), "preserve\n")

    def test_corrupt_gzip_never_marks_complete(self):
        broken = self.archive / "query.log-20200807-040000.gz"
        broken.write_bytes(b"invalid gzip")
        self.assert_incomplete()
        self.assertEqual(broken.read_bytes(), b"invalid gzip")

    def test_source_changed_after_interruption_is_not_silently_resumed(self):
        path = self.archive / ACCESS
        path.write_text('{"time":1}\n{"time":2}\n')
        self.archived.fail = 2
        self.assert_incomplete()
        path.write_text('{"time":3}\n')
        self.assert_incomplete()
        self.assertEqual(path.read_text(), '{"time":3}\n')

    def test_missing_source_after_interruption_cannot_mark_complete(self):
        path = self.archive / ACCESS
        path.write_text('{"time":1}\n{"time":2}\n')
        self.archived.fail = 2
        self.assert_incomplete()
        path.rename(self.logs / "not-in-archive")
        self.assert_incomplete()

    def start_live(self):
        self.cutover.unlink()
        Shipper(self.archived, self.logs, self.live).tick()
        self.assertFalse(self.archived.calls)

    def test_disappearing_only_source_before_first_import_cannot_publish_completion(self):
        path = self.archive / ACCESS
        path.write_text('{"time":1}\n')
        self.start_live()
        path.rename(self.logs / "not-mounted")
        self.assert_incomplete()
        self.assertFalse(self.archived.calls)

    def test_cutover_blocks_missing_or_replaced_archive_even_with_database_present(self):
        self.history(3).close()
        path = self.archive / ACCESS
        path.write_text('{"request_id":"one"}\n')
        self.start_live()
        moved = path.rename(self.logs / "not-mounted")
        self.assert_incomplete()
        path.write_text('{"request_id":"two"}\n')
        self.assert_incomplete()
        self.assertFalse(self.archived.calls)
        self.assertFalse(list(self.status.parent.rglob("inputs.json")))
        moved.replace(path)
        self.assertEqual(self.run_job()['state'], 'complete')

    def test_cutover_requires_database_even_when_archives_survive(self):
        self.history(3).close()
        (self.archive / ACCESS).write_text('{"time":1}\n')
        self.start_live()
        self.db.rename(self.db.parent / "missing")
        self.assert_incomplete()
        self.assertFalse(self.archived.calls)

    def test_nonempty_wal_requires_both_sidecars_before_first_import(self):
        self.sealed_wal(3)
        self.start_live()
        for suffix in ("-wal", "-shm"):
            sidecar = Path(str(self.db) + suffix)
            self.assertGreater(sidecar.stat().st_size, 0)
            moved = sidecar.rename(self.db.parent / "missing")
            try:
                self.assert_incomplete()
                self.assertFalse(sidecar.exists())
                self.assertFalse(self.archived.calls)
                self.assertFalse(list(self.status.parent.rglob("inputs.json")))
            finally:
                moved.rename(sidecar)
        self.assertEqual(self.run_job()['state'], 'complete')

    def test_cutover_requires_rotated_original_and_accepts_late_flush(self):
        self.history().close()
        app = self.archive.parent / "app"
        app.mkdir()
        active = app / "v2.log"
        active.write_text('{"request_id":"old"}\n')
        with active.open("a") as writer:
            self.start_live()
            writer.write('{"request_id":"last"}\n')
        rotated, = self.archive.glob("v2.log-legacy-*.spool")
        moved = rotated.rename(self.logs / "missing")
        self.assert_incomplete()
        self.assertFalse(self.archived.calls)
        moved.rename(rotated)
        self.assertEqual(self.run_job()['state'], 'complete')
        self.assertEqual(["old", "last"], [r["record"]["request_id"] for r in self.archived.records()
                                            if r["source"] == "runtime"])

    def test_orphan_wal_is_not_an_empty_database(self):
        wal = Path(str(self.db) + "-wal")
        wal.write_bytes(b"committed data")
        self.assert_incomplete()
        self.assertEqual(wal.read_bytes(), b"committed data")
        self.assertFalse(self.archived.calls)

    def test_consumed_prefix_skips_only_records_present_in_history(self):
        path = self.archive / ACCESS
        known = '{"request_id":"original-1","time":1}'
        consumed = known + '\n{"request_id":"already-pruned","time":2}\n'
        path.write_text(consumed + '{"request_id":"new-record","time":3}\n')
        info = path.stat()
        identity = f"{info.st_dev}:{info.st_ino}"
        with closing(self.history(3)) as db:
            with db:
                db.execute("UPDATE requests SET edge_json=? WHERE id=1", (known,))
                db.execute("INSERT INTO sources(identity,path,offset,updated) VALUES(?,?,?,?)",
                           (identity, str(path), len(consumed), STAMP))
        self.run_job()
        records = self.archived.records()
        self.assertEqual([r["record"]["request_id"] for r in records if r["source"] == "edge"],
                         ["already-pruned", "new-record"])
        self.assertEqual(next(r["record"]["edge_json"] for r in records
                              if r["source"] == "legacy_request"), json.loads(known))

    def test_plain_nginx_errors_require_exact_consumed_key_and_original_payload(self):
        path = self.archive / "error.log-20240906-120102-1725624062000000000.spool"
        raw = b"upstream timed out while reading response header\n"
        path.write_bytes(raw * 4)
        info = path.stat()
        entry = dict(event="unstructured_log", level="ERROR", source="diagnostic",
                     malformed=False, message=raw.decode().rstrip("\n"))
        with closing(self.history(3)) as db, db:
            db.execute("INSERT INTO sources(identity,path,offset,updated) VALUES(?,?,?,?)",
                       (f"{info.st_dev}:{info.st_ino}", str(path), 3 * len(raw), STAMP))
            # First record ingested, second pruned, third has an unrelated
            # payload at its key. The final identical line was never consumed.
            for n, payload in ((0, entry), (2, dict(entry, message="other diagnostic"))):
                key = hashlib.sha256(b"\0".join((DOMAIN.encode(), b"error.log",
                                                  str(n * len(raw)).encode(), raw))).hexdigest()
                db.execute("""INSERT INTO events(stamp,endpoint,source,level,event,payload,record_key)
                              VALUES(?,?,'diagnostic','ERROR','unstructured_log',?,?)""",
                           (STAMP, DOMAIN, json.dumps(payload), key))
        self.run_job()
        rows = self.archived.records()
        self.assertEqual([r["offset"] for r in rows if r["source"] == "diagnostic"],
                         [len(raw), 2 * len(raw), 3 * len(raw)])
        self.assertEqual(sum(r["source"] == "legacy_event" and r["record"]["payload"] == entry
                             for r in rows), 1)

    def test_duplicate_only_prefix_still_paces_local_index_and_table_reads(self):
        path = self.archive / ACCESS
        known = '{"request_id":"original-1","time":1}'
        path.write_text((known + '\n') * 40)
        info = path.stat()
        with closing(self.history(3)) as db:
            page_size = db.execute("PRAGMA page_size").fetchone()[0]
            with db:
                db.execute("UPDATE requests SET edge_json=? WHERE id=1", (known,))
                db.execute("INSERT INTO sources(identity,path,offset,updated) VALUES(?,?,?,?)",
                           (f"{info.st_dev}:{info.st_ino}", str(path), info.st_size, STAMP))
        with patch('getbible_telemetry.backfill.time.monotonic', return_value=10), \
             patch('getbible_telemetry.backfill.time.sleep') as sleep:
            Backfill(self.archived, self.logs, self.live, 1).run()
        self.assertGreaterEqual(sum(call.args[0] for call in sleep.call_args_list), 80 * page_size / 2**20)
        self.assertFalse(any('/spools/' in key for key in self.archived.calls))
        self.assertTrue(self.archived.completed())

    def test_legacy_spool_symlink_is_never_followed(self):
        source = self.logs / "unrelated"
        source.write_text("sensitive")
        (self.archive / ACCESS).symlink_to(source)
        self.assert_incomplete()
        self.assertFalse(self.archived.calls)
        self.assertEqual(source.read_text(), "sensitive")

    def test_live_cutover_separates_old_and_new_before_import(self):
        self.history().close()
        self.cutover.unlink()
        app = self.archive.parent / "app"
        app.mkdir()
        log = app / "v2.log"
        log.write_text('{"request_id":"pre-v4"}\n')
        worker = Shipper(self.archived, self.logs, self.live)
        worker.tick()
        self.assertEqual(log.read_bytes(), b"")
        log.write_text('{"request_id":"new-live"}\n')
        self.run_job()
        rows = self.archived.records()
        self.assertIn("pre-v4", json.dumps(rows))
        self.assertNotIn("new-live", json.dumps(rows))
        self.assertEqual(log.read_text(), '{"request_id":"new-live"}\n')


if __name__ == "__main__":
    unittest.main()
