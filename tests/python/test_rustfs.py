"""Loopback S3 contract, local Linux writer leases, cutover and retry tests."""
from __future__ import annotations

import fcntl
import hashlib
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from importlib.util import find_spec
import json
import logging
from io import StringIO
import multiprocessing
import os
from pathlib import Path
import sys
import tempfile
from threading import Event, Thread
import time
import unittest
from unittest.mock import Mock, patch

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "src/apps/telemetry"))
sys.path.insert(0, str(ROOT / "src/apps/common"))
from getbible_api_common.logging import configure_logging
from getbible_telemetry.redaction import event_line, redact
from getbible_telemetry.rustfs import RustFS, DeliveryError
from getbible_telemetry.shipper import Shipper
from getbible_telemetry.spools import inspect_spool, inspect_spools, LIVE


class Bucket(BaseHTTPRequestHandler):
    """Accept only immutable PUT. No credentials or external endpoint needed."""
    protocol_version = "HTTP/1.1"

    def log_message(self, *args):
        pass

    def reply(self, status, body=b""):
        self.send_response(status)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_PUT(self):
        data = self.rfile.read(int(self.headers["Content-Length"]))
        self.server.headers.append(self.headers)
        if self.headers.get("If-None-Match") != "*":
            return self.reply(403)
        if self.path in self.server.objects:
            return self.reply(412, b"<Error><Code>PreconditionFailed</Code></Error>")
        self.server.objects[self.path] = data
        return self.reply(200)

    def do_GET(self):
        self.server.forbidden.append(self.command)
        return self.reply(403)

    do_HEAD = do_DELETE = do_POST = do_GET


class RustFSTest(unittest.TestCase):
    def config(self, **settings):
        values = dict(ENDPOINT="https://s3.example.test", BUCKET="archive", REGION="us-east-1",
                      PREFIX="api/logs", SOURCE_ID="test", ACCESS_KEY="sample-id", SECRET_KEY="sample-key")
        values.update(settings)
        return {"GETBIBLE_RUSTFS_" + k: v for k,v in values.items()}

    def test_invalid_config_never_falls_back_to_ambient_credentials(self):
        for options in (dict(ACCESS_KEY=""), dict(SECRET_KEY=""), dict(PREFIX="../escape"), dict(SOURCE_ID=""),
                        dict(ENDPOINT="http://objects.test"), dict(ENDPOINT="https://name:password@host"),
                        dict(ENDPOINT="https://host/path"), dict(ALLOW_HTTP="maybe"), dict(CA_FILE="/missing/file"),
                        dict(SECRET_KEY_FILE="also-a-secret"), dict(ACCESS_KEY="", ACCESS_KEY_FILE="relative")):
            with self.subTest(options=options), self.assertRaises(ValueError):
                RustFS.from_env(self.config(**options))

    @unittest.skipUnless(find_spec("boto3"), "install boto3 to run the signed S3 transport contract")
    def test_boto3_signed_conditional_put_only(self):
        server = ThreadingHTTPServer(("127.0.0.1", 0), Bucket)
        server.objects = {}
        server.forbidden = []
        server.headers = []
        thread = Thread(target=server.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        with tempfile.TemporaryDirectory() as tmp, patch.dict(os.environ, {"NO_PROXY": "127.0.0.1"}):
            secret = Path(tmp)/"secret"
            secret.write_text("example-key\n")
            client = RustFS.from_env(self.config(ENDPOINT=f"http://127.0.0.1:{server.server_port}",
                                                  ALLOW_HTTP="true", SECRET_KEY_FILE=str(secret), SECRET_KEY=""))
            self.assertNotEqual(client.probe(), client.probe())
            data = b"PAR1samplePAR1"
            key = client.put_once("live/test.parquet", data)
            self.assertEqual(key, client.put_once("live/test.parquet", data))
            self.assertNotEqual(key, client.put_once("live/test.parquet", b"PAR1changedPAR1"))
            self.assertEqual(4, len(server.objects))
            self.assertEqual(5, len(server.headers))
            self.assertFalse(server.forbidden)
            self.assertEqual(f"api/logs/test/live/test-{hashlib.sha256(data).hexdigest()}.parquet", key)
            self.assertEqual(data, server.objects["/archive/" + key])
            self.assertEqual(server.headers[-1]["Content-Type"], "application/vnd.apache.parquet")
            self.assertFalse(server.headers[-1].get("Content-Encoding"))
            for request in server.headers:
                signature = request["Authorization"]
                self.assertIn("AWS4-HMAC-SHA256 Credential=sample-id", signature)
                self.assertIn("if-none-match", signature)

    def test_redaction_retains_analytics(self):
        original = {"time":"2025-11-07T16:17:18Z", "remote_addr":"192.0.2.1", "request_id":"abc",
                    "mcp_method":"tools/call", "mcp_client_name":"client", "operation":"search",
                    "user_agent":"Client/1", "token":"internal-id", "query":"search=hello&%74oken=badone",
                    "uri":"/foo?X-Amz-Signature=badtwo&name=abc", "message":"Authorization: Bearer badthree",
                    "referer":"https://test:badfour@example.test/?access-token=badfive",
                    "headers":[{"Cookie":"badsix", "Authorization":"badseven", "session_id":"badeight"}]}
        safe = redact(original)
        self.assertNotIn("bad", json.dumps(safe))
        self.assertIn("search=hello", safe["query"])
        for name in ("time", "remote_addr", "request_id", "mcp_method", "mcp_client_name", "operation",
                     "user_agent", "token"):
            self.assertEqual(original[name], safe[name])
        event = event_line("host","diagnostic","error.log",12,b'warning: GET /?token=bad Bearer bad\n')
        self.assertNotIn(b"bad", event)
        self.assertEqual(12, json.loads(event)["offset"])
        self.assertEqual("diagnostic", json.loads(event)["source"])

    def test_diagnostics_nested_tokens_and_encoded_assignments(self):
        event = {"request_id": "id", "auth_state": "valid", "token": "known-id",
                 "credentials": [{"token": "badone", "api%5Fkey": "badtwo"}],
                 "error": "GET /test?%74oken=badthree%20bad%26bad&path=John+3 HTTP/1.1",
                 "exception": "https://origin.test/?api%5Fkey=badfour",
                 "message": "Authorization=Basic badfive",
                 "referrer": "https://origin.test/?return=%2574oken%253Dbadsix",
                 "nested": {"request_id": "id", "remote_addr": "x", "token": "badseven"},
                 "query": "name=one%20two&secret=badsecret&term=John+3"}
        safe = redact(event)
        self.assertNotIn("bad", json.dumps(safe))
        self.assertEqual("known-id", safe["token"])
        self.assertIn("&path=John+3 HTTP/1.1", safe["error"])
        self.assertEqual("name=one%20two&secret=[REDACTED]&term=John+3", safe["query"])
        self.assertEqual("[REDACTED]", redact({"token":"secret"})["token"])
        self.assertEqual("known-id", redact({"runtime_json":event})["runtime_json"]["token"])
        line = event_line("api", "diagnostic", "error.log", 0, b"warning GET /?%74oken=bad HTTP/1.1")
        self.assertNotIn(b"bad", line)

    def test_nonfinite_numbers_preserve_fields_as_valid_json(self):
        raw = b'{"request_id":"id","x":NaN,"y":1e10000,"z":[-Infinity],"duration":1.25}'
        safe = json.loads(event_line("api", "runtime", "v2.log", 0, raw))["record"]
        self.assertEqual({"request_id":"id", "x":"NaN", "y":"1e10000", "z":["-Infinity"],
                          "duration":1.25}, safe)
        json.dumps(redact({"legacy":[float("inf"), float("nan")]}), allow_nan=False)

    def test_ambiguous_response_and_conflict_require_retries_at_identical_key(self):
        s3 = Mock()
        client = RustFS(s3, "archive", "api/logs/test")
        conflict = RuntimeError("private error")
        conflict.response = {"ResponseMetadata": {"HTTPStatusCode": 409}}
        duplicate = RuntimeError("private error")
        duplicate.response = {"ResponseMetadata": {"HTTPStatusCode": 412}, "Error": {"Code": "PreconditionFailed"}}
        s3.put_object.side_effect = [TimeoutError("private error"), conflict, {}, duplicate]
        data = b"PAR1retryPAR1"
        for error in ("put_failed", "put_failed_409", "put_unacknowledged"):
            with self.assertRaisesRegex(DeliveryError, "^" + error + "$"):
                client.put_once("live/retry.parquet", data)
        key = client.put_once("live/retry.parquet", data)
        self.assertEqual([key] * 4, [call.kwargs["Key"] for call in s3.put_object.call_args_list])
        forbidden = (s3.get_object, s3.list_objects, s3.list_objects_v2, s3.head_bucket, s3.head_object)
        for method in forbidden:
            method.assert_not_called()

    def test_generic_412_never_acknowledges_and_a_probe_requires_success(self):
        s3 = Mock()
        client = RustFS(s3, "archive", "api/logs/test")
        error = RuntimeError("private details")
        error.response = {"ResponseMetadata": {"HTTPStatusCode": 412}}
        s3.put_object.side_effect = error
        with self.assertRaisesRegex(DeliveryError, "^put_failed_412$"):
            client.put_once("live/test.parquet", b"body")
        error.response["Error"] = {"Code": "PreconditionFailed"}
        with self.assertRaisesRegex(DeliveryError, "^put_failed_412$"):
            client.probe()
        self.assertEqual(2, s3.put_object.call_count)


def record(index):
    return (json.dumps({"request_id":str(index), "time":"2026-01-02T03:04:05Z", "search":"test"})+"\n").encode()


class Sink:
    prefix = "logs/test"

    def __init__(self):
        self.objects = {}
        self.failure = False

    def put_once(self, key, data):
        if data != self.objects.setdefault(key, data):
            raise DeliveryError("checksum_mismatch")
        if self.failure:
            raise DeliveryError("put_failed")
        return key


def _blocked_put(logs, state, entered, release):
    class Stalled:
        prefix = "logs/test"

        def put_once(self, key, data):
            entered.set()
            if not release.wait(15):
                raise TimeoutError("Stalled test did not release the PUT")

    Shipper(Stalled(), logs, state, rotate_seconds=5).tick()


class ShippingTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.logs = self.root/"logs"
        self.state = self.root/"shipper"
        self.domain = self.logs/"api.example.test"
        self.archive = self.domain/"archive"
        self.archive.mkdir(parents=True)
        self.app = self.domain/"app/v2.log"
        self.app.parent.mkdir()
        self.sink = Sink()

    def make(self):
        return Shipper(self.sink, self.logs, self.state, rotate_seconds=5, rotate_mib=1)

    def create(self, path=None, data=record(1)):
        path = path or self.app
        path.write_bytes(data)
        os.utime(path, (time.time()-10, time.time()-10))
        return path

    def records(self):
        import pyarrow as pa
        import pyarrow.parquet as pq
        return [json.loads(line) for data in self.sink.objects.values()
                for line in pq.ParquetFile(pa.BufferReader(data)).read(columns=["envelope"])["envelope"].to_pylist()]

    def test_fresh_rotation_retains_metadata_and_ownership(self):
        self.create().chmod(0o640)
        before = self.app.stat()
        ship = self.make()
        observations = []
        ship.on_status = observations.append
        status = ship.tick()
        self.assertEqual([status], observations)
        self.assertTrue(status["healthy"],status)
        self.assertEqual(1,status["uploaded_files"])
        self.assertFalse(any(self.archive.iterdir()))
        self.assertEqual(b"",self.app.read_bytes())
        self.assertEqual(before.st_mode, self.app.stat().st_mode)
        self.assertEqual([{"schema":1, "endpoint":"api.example.test", "source":"runtime", "file":"v2.log",
                           "offset":0, "record":json.loads(record(1))}], self.records())
        self.assertEqual(status,json.loads((self.state/"status.json").read_text()))

    def test_cutover_is_one_off_and_backfill_never_blocks_live_uploads(self):
        previous = self.create(self.archive/"v2.log-20240906-120102-1725624062000000000.spool",record(0))
        self.create()
        status = self.make().tick()
        self.assertEqual(2,status["legacy_files"])
        self.assertEqual(0,status["pending_files"])
        self.assertEqual({},self.sink.objects)
        sealed, = self.archive.glob("*.log-legacy-*")
        self.assertEqual("not_a_transport_spool", inspect_spool(sealed,sealed.stat(),remove=True))
        self.create(data=record(2))
        self.make().tick()
        self.assertEqual(record(0),previous.read_bytes())
        self.assertEqual(record(1),sealed.read_bytes())
        self.assertEqual(["2"],[row["record"]["request_id"] for row in self.records()])

    def test_known_database_marks_cutover_even_without_archives(self):
        db = self.root/"telemetry/traffic.sqlite3"
        db.parent.mkdir()
        db.write_bytes(b"original")
        self.create()
        self.make().tick()
        self.assertEqual(b"original",db.read_bytes())
        self.assertEqual({},self.sink.objects)
        self.assertEqual(record(1),next(self.archive.iterdir()).read_bytes())

    def test_cutover_retries_initial_snapshot_before_rotating_any_source(self):
        path = self.create(self.archive / "access.log-20240906-120102-1725624062000000000.spool", record(0))
        self.create()
        ship = self.make()
        with patch("getbible_telemetry.shipper._snapshot", side_effect=OSError("disk full")):
            with self.assertRaises(OSError):
                ship.tick()
        self.assertEqual(record(1), self.app.read_bytes())
        ship.tick()
        marker = json.loads((self.state / "cutover.json").read_text())
        self.assertEqual({}, marker["pending"])
        self.assertIn(str(path.relative_to(self.logs)), marker["inventory"])
        original, = self.archive.glob("v2.log-legacy-*.spool")
        self.assertEqual(original.stat().st_ino, marker["originals"][0][-1])
        self.assertFalse(self.sink.objects)

    def test_outage_keeps_bytes_then_replays_only_acknowledged_key(self):
        self.create()
        self.sink.failure = True
        ship = self.make()
        status = ship.tick()
        self.assertIn("put_failed",status["errors"])
        self.assertEqual(1,status["pending_files"])
        self.assertEqual(record(1),next(self.archive.iterdir()).read_bytes())
        self.sink.failure = False
        self.assertEqual(1,ship.tick()["pending_files"])  # backoff
        self.assertEqual(0,self.make().tick()["pending_files"])  # process restart
        self.assertEqual(1,len(self.sink.objects))
        self.assertFalse(any(self.archive.iterdir()))

    def test_default_rotation_reaches_two_minutes_before_shipping_quiet_sources(self):
        self.create()
        worker = Shipper(self.sink, self.logs, self.state)
        first = self.app.stat().st_mtime
        with patch("getbible_telemetry.shipper.time.time", return_value=first + 119):
            self.assertEqual(worker.tick()["rotated"], 0)
        with patch("getbible_telemetry.shipper.time.time", return_value=first + 120):
            self.assertEqual(worker.tick()["rotated"], 1)
        self.assertEqual(len(self.sink.objects), 1)

    def test_small_sources_share_parquet_and_replay_original_group_only(self):
        self.create()
        other = self.logs/"search.example.test"/"app"/"v3.log"
        other.parent.mkdir(parents=True)
        self.create(other, record(2))
        self.sink.failure = True
        result = self.make().tick()
        self.assertEqual(2, result["pending_files"])
        self.assertEqual(1, len(self.sink.objects))
        self.assertEqual({"api.example.test", "search.example.test"}, {e["endpoint"] for e in self.records()})
        self.sink.failure = False
        self.create(data=record(3))
        self.assertEqual(1, self.make().tick()["pending_files"])
        self.assertEqual(1, len(self.sink.objects))
        self.assertEqual(0, self.make().tick()["pending_files"])
        self.assertEqual(["1", "2", "3"], sorted(e["record"]["request_id"] for e in self.records()))
        self.assertTrue(all(k.endswith(".parquet") for k in self.sink.objects))

    def test_acknowledged_group_resumes_cleanup_without_another_upload(self):
        self.create()
        self.create(self.app.parent / "v3.log", record(2))
        def interrupt(members, *, remove=False):
            if remove:
                # The helper removed the first member but did not return a reply.
                self.assertEqual(inspect_spools(members[:1], remove=True)[0].reason, "ok")
                raise OSError("interrupted")
            return inspect_spools(members)

        with patch("getbible_telemetry.shipper.inspect_spools", side_effect=interrupt):
            self.assertIn("spool_check_failed", self.make().tick()["errors"])
        self.assertEqual(1, len(list(self.archive.iterdir())))
        with patch.object(self.sink, "put_once") as put:
            self.assertEqual(0, self.make().tick()["pending_files"])
            put.assert_not_called()
        self.assertEqual(2, len(self.records()))

    def test_failed_scan_does_not_forget_an_acknowledged_batch(self):
        self.create()
        def interrupt(members, *, remove=False):
            if remove:
                raise OSError("interrupted")
            return inspect_spools(members)

        with patch("getbible_telemetry.shipper.inspect_spools", side_effect=interrupt):
            self.assertEqual(1, self.make().tick()["pending_files"])
        ship = self.make()
        with patch.object(ship, "_scan", side_effect=OSError("read failed")):
            self.assertIn("spool_scan_failed", ship.tick()["errors"])
        self.assertEqual(len(list(self.state.glob("batch-*.cleanup"))), 1)
        with patch.object(self.sink, "put_once") as put:
            self.assertEqual(0, self.make().tick()["pending_files"])
            put.assert_not_called()

    def test_altered_batch_is_held_without_blocking_other_files(self):
        self.create()
        self.sink.failure = True
        self.make().tick()
        original = next(self.archive.iterdir())
        original.write_bytes(record(9))
        self.sink.failure = False
        self.create(data=record(2))
        ship = self.make()
        self.assertIn("batch_held", ship.tick()["errors"])
        status = ship.tick()
        self.assertEqual(1, status["pending_files"])
        self.assertEqual(1, status["uploaded_files"])
        self.assertEqual(record(9), original.read_bytes())
        self.assertEqual(["1", "2"], [r["record"]["request_id"] for r in self.records()])

    def test_busy_source_still_delivers_oldest_segment(self):
        ship = self.make()
        self.create(data=record(0))
        Shipper(None, self.logs, self.state, rotate_seconds=5).tick()
        for n in (1, 2, 3):
            self.create(data=record(n))
            ship.tick()
        self.assertIn("0", {r["record"]["request_id"] for r in self.records()})

    def test_no_configuration_never_discards_or_requires_database(self):
        self.create()
        ship = Shipper(None,self.logs,self.state,rotate_seconds=5)
        self.assertEqual(1,ship.run(once=True))
        self.assertEqual(record(1),next(self.archive.iterdir()).read_bytes())
        self.assertEqual(0,self.make().run(once=True))
        self.assertFalse(list(self.root.rglob("*.sqlite3")))

    def test_writer_held_across_rotation_is_not_missed(self):
        with self.create().open("ab") as writer:
            status = self.make().tick()
            self.assertEqual(1,status["pending_files"])
            self.assertFalse(self.sink.objects)
            writer.write(record(2))
        self.make().tick()
        self.assertEqual(["1","2"],[row["record"]["request_id"] for row in self.records()])
        self.assertEqual(len(record(1)),self.records()[1]["offset"])

    def test_stalled_delivery_does_not_enter_runtime_logging_path(self):
        self.create()
        ctx = multiprocessing.get_context("spawn")
        entered, release = ctx.Event(), ctx.Event()
        child = ctx.Process(target=_blocked_put, args=(self.logs, self.state, entered, release))
        child.start()
        try:
            self.assertTrue(entered.wait(10))
            logger = configure_logging("test.rustfs", "INFO", str(self.app))
            logger.info("request", extra={"request_id": "sent-during-put", "status": 200})
            self.assertEqual("sent-during-put", json.loads(self.app.read_text())["request_id"])
            self.assertTrue(child.is_alive())
            self.assertEqual(record(1), next(self.archive.iterdir()).read_bytes())
        finally:
            release.set()
            child.join(10)
        self.assertEqual(0, child.exitcode)

    def test_append_handler_honors_rejections_and_replacement_records(self):
        logger = configure_logging("test.filters", "INFO", str(self.app))
        handler = logger.handlers[0]

        def reject(record):
            return False

        handler.addFilter(reject)
        logger.info("blocked")
        self.assertFalse(self.app.exists())
        handler.removeFilter(reject)
        if sys.version_info >= (3, 12):
            handler.addFilter(lambda record: logging.makeLogRecord(dict(vars(record), msg="replacement")))
            logger.info("original")
            self.assertEqual(json.loads(self.app.read_bytes())["message"], "replacement")

    def test_stalled_local_append_does_not_block_another_request_in_the_same_worker(self):
        logger = configure_logging("test.siblings", "INFO", str(self.app))
        started, release, finished = Event(), Event(), Event()
        write = os.write

        def hold_first(fd, data):
            if b'"request_id":"first"' in data:
                started.set()
                if not release.wait(10):
                    raise TimeoutError("first write was never released")
            return write(fd, data)

        def log(identity):
            logger.info("request", extra={"request_id": identity})
            if identity == "second":
                finished.set()

        first = Thread(target=log, args=("first",))
        second = Thread(target=log, args=("second",))
        with patch("os.write", new=hold_first):
            first.start()
            try:
                self.assertTrue(started.wait(5))
                second.start()
                self.assertTrue(finished.wait(3), "unrelated request waited on the first append")
                self.assertEqual(json.loads(self.app.read_bytes())["request_id"], "second")
            finally:
                release.set()
                first.join(5)
                if second.ident is not None:
                    second.join(5)
        self.assertEqual([json.loads(line)["request_id"] for line in self.app.read_bytes().splitlines()],
                         ["second", "first"])

    def test_append_errors_cannot_escape_api_hooks_or_echo_request_details(self):
        for call in ("open", "write", "close"):
            # A real late-close error releases the descriptor before raising.
            close = os.close
            def fail(*args):
                if call == "close":
                    close(*args)
                raise OSError("sensitive filesystem detail")

            with self.subTest(call=call), patch("sys.stderr", new_callable=StringIO) as stderr:
                logger = configure_logging("test.io-" + call, "INFO", str(self.app))
                with patch("os." + call, side_effect=fail):
                    logger.warning("secret-message", extra={"query":"secret-value"})
                    logger.info("secret-message")
                self.assertEqual(1, stderr.getvalue().count("log append failed"))
                self.assertNotIn("secret", stderr.getvalue())
                self.assertNotIn("sensitive", stderr.getvalue())
                logger.info("resumed")
                self.assertEqual("resumed", json.loads(self.app.read_text().splitlines()[-1])["message"])

    def reader(self):
        import duckdb
        from tools.query import register

        db = duckdb.connect()
        self.addCleanup(db.close)
        paths = []
        for key, data in self.sink.objects.items():
            if key.endswith(".parquet"):
                path = self.root / key
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_bytes(data)
                paths.append(str(path))
        register(db, *paths)
        return db

    def test_invalid_utf8_live_and_archived_access_count_one_rate_limited_origin(self):
        from getbible_telemetry.backfill import Backfill

        raw = (b'{"request_id":"limited","time":1700000000,"status":429,"user_agent":"Joz\xe9/0.1",'
               b'"query":"q=search&%74oken=private-value"}\n')
        self.create(self.archive / "access.log-20240906-120102-1725624062000000000.spool", raw)
        self.create(self.archive / ("access.log-rustfs-20240906T120102Z-" + "a"*32 + ".spool"), raw)
        self.sink.s3 = Mock()
        self.sink.s3.meta.endpoint_url = "https://store.example.test"
        self.sink.bucket = "archive"
        self.make().tick()
        Backfill(self.sink, self.logs, self.state, 128).run()
        db = self.reader()
        events = db.execute("SELECT object_key, envelope FROM events WHERE origin_candidate").fetchall()
        self.assertEqual(2, len({key for key, _ in events}))
        self.assertTrue(all(key.startswith("date=2023-11-14/hour=22/") for key, _ in events))
        for _, text in events:
            self.assertNotIn("private-value", text)
            event = json.loads(text)
            self.assertEqual("invalid_utf8", event["encoding_error"])
            self.assertEqual("q=search&token=[REDACTED]", event["record"]["query"])
        self.assertEqual([("limited", 1700000000, "Joz\ufffd/0.1")], db.execute(
            "SELECT request_id, epoch(event_time), user_agent FROM origins WHERE status=429").fetchall())

    def test_short_append_is_accounted_for_and_rotation_never_pins_descriptor(self):
        logger = configure_logging("test.short", "INFO", str(self.app))
        write = os.write
        def short(fd, data):
            return write(fd, data[:-3])

        with patch("os.write", side_effect=short) as append, patch("sys.stderr", new_callable=StringIO) as stderr:
            logger.info("private-fragment", extra={"request_id":"one"})
        self.assertEqual(1, append.call_count)
        self.assertIn("log append failed (ShortWriteError)", stderr.getvalue())
        self.assertNotIn("private-fragment", stderr.getvalue())
        os.utime(self.app, (time.time()-10, time.time()-10))
        self.assertEqual(1, self.make().tick()["uploaded_files"])
        torn, = self.records()
        self.assertEqual({"event": "incomplete_append"}, torn["record"])
        self.assertEqual(1, torn["incomplete_appends"])
        with patch("os.write", wraps=write) as append:
            logger.info("complete", extra={"request_id":"two"})
        self.assertEqual(1, append.call_count)
        self.assertEqual("two", json.loads(self.app.read_text())["request_id"])

    def test_short_write_does_not_corrupt_another_worker(self):
        a = configure_logging("test.a", "INFO", str(self.app))
        b = configure_logging("test.b", "INFO", str(self.app))
        write = os.write

        def interleave(fd, data):
            if append.call_count == 1:
                size = write(fd, data[:12])
                b.info("request", extra={"event": "request", "request_id": "B", "operation": "query"})
                return size
            return write(fd, data)

        with patch("os.write", side_effect=interleave) as append, patch("sys.stderr", new_callable=StringIO) as stderr:
            a.info("request", extra={"event": "request", "request_id": "A"})
        self.assertEqual(2, append.call_count)
        self.assertEqual(1, stderr.getvalue().count("log append failed"))
        os.utime(self.app, (time.time()-10, time.time()-10))
        self.create(self.archive / ("access.log-rustfs-20240906T120102Z-" + "b"*32 + ".spool"),
                    b'{"request_id":"B","status":200}\n')
        ship = self.make()
        ship.tick()
        self.assertEqual(0, ship.tick()["pending_files"])
        db = self.reader()
        self.assertEqual([("B", "query")], db.execute("SELECT request_id, operation FROM origins").fetchall())
        recovered, = db.execute("SELECT envelope FROM events WHERE source='runtime'").fetchall()
        event = json.loads(recovered[0])
        self.assertEqual((12, 1), (event["offset"], event["incomplete_appends"]))

    def test_last_complete_record_survives_multiple_torn_prefixes(self):
        fragments = b'\t{"time":"t","query":"private-fragment\t{"t'
        # Simulate a cut in the final newline only. The JSON is still intact.
        final = b'\t{"time":"t","request_id":"last","query":"token=private-value"}'
        data = event_line("api", "runtime", "v2.log", 8, fragments + final)
        self.assertNotIn(b"private", data)
        event = json.loads(data)
        self.assertEqual("last", event["record"]["request_id"])
        self.assertEqual((8 + len(fragments), 2), (event["offset"], event["incomplete_appends"]))

    def test_tabs_in_older_records_and_diagnostic_text_are_not_framing(self):
        raw = b'\t{"time":"old","nested":\t{"time":"child"}}\n'
        self.assertEqual(json.loads(raw), json.loads(event_line("api", "runtime", "v2.log", 0, raw))["record"])
        for source in ("runtime", "diagnostic", "edge"):
            text = b'\twarning\t{"time":"example"}'
            event = json.loads(event_line("api", source, "error.log", 0, text))
            self.assertNotIn("incomplete_appends", event)
            self.assertEqual({"event":"unstructured_log", "message": text.decode()}, event["record"])

    def test_size_rotation_multiple_acknowledged_parts_and_no_prefix_loss(self):
        text = (json.dumps({"record":"a"*5000})+"\n").encode()*530
        self.app.write_bytes(text)
        self.make().tick()
        self.make().tick()
        self.assertGreater(len(self.sink.objects),1)
        self.assertEqual(530,len(self.records()))
        self.assertFalse(any(self.archive.iterdir()))

    def test_changed_file_before_ack_preserves_spool(self):
        self.create()
        def deliver(key, data):
            spool = next(self.archive.iterdir())
            self.assertTrue(LIVE.fullmatch(spool.name))
            with spool.open("ab") as writer:
                writer.write(record(2))
        with patch.object(self.sink,"put_once",side_effect=deliver):
            status=self.make().tick()
        self.assertIn("source_changed",status["errors"])
        self.assertEqual(record(1)+record(2),next(self.archive.iterdir()).read_bytes())

    def test_stale_nginx_pid_never_signals_unrelated_process(self):
        self.create(self.domain/"access.log")
        ship = self.make()
        ship.nginx_pid = self.root/"pid"
        ship.nginx_pid.write_text(str(os.getpid()))
        with patch("os.kill") as kill:
            status = ship.tick()
            kill.assert_not_called()
            self.assertIn("nginx_reopen_failed",status["errors"])
            self.assertTrue((self.state/"reopen.requested").exists())

    def test_bad_paths_do_not_block_another_domain_or_follow_symlinks(self):
        other = self.logs / "other.test"
        other.mkdir()
        private = self.root / "unrelated"
        private.write_bytes(b"private")
        (other / "access.log").symlink_to(private)
        (other / "archive").symlink_to(self.root)
        self.create()
        status = self.make().tick()
        self.assertIn("unsafe_producer", status["errors"])
        self.assertIn("unsafe_archive", status["errors"])
        self.assertEqual(1, status["uploaded_files"])
        self.assertEqual(b"private", private.read_bytes())
        self.assertNotIn("private", json.dumps(self.records()))

    def test_singleton_no_parallel_workers(self):
        ship = self.make()
        with (self.state/"shipper.lock").open("a") as handle:
            fcntl.flock(handle,fcntl.LOCK_EX | fcntl.LOCK_NB)
            with self.assertRaises(BlockingIOError):
                ship.run(once=True)
