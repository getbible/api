"""Transport reclamation, fair catch-up and durable capacity diagnostics."""
from __future__ import annotations

import errno
import gzip
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / 'src/apps/telemetry'))
from getbible_telemetry import TelemetryStore
from getbible_telemetry.capacity import CapacityTracker, capacity_report, incident_update, GIB
from getbible_telemetry.diagnostics import format_capacity, read_capacity
from getbible_telemetry.collector import Collector
from getbible_telemetry.spools import reclaim


def record(n):
    return json.dumps({'time': 100 + n, 'request_id': str(n), 'method': 'GET', 'status': 200,
                       'uri': '/v2/kjv/43/3.json', 'request_time': .01}) + '\n'


class CapacityTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.store = TelemetryStore(self.root / 'traffic.sqlite3')
        self.collector = Collector(self.store, str(self.root / 'logs'), batch_size=2)

    def tearDown(self):
        self.collector.close()
        self.store.close()
        self.temp.cleanup()

    def archive(self, name='access.log-old.spool', content=None):
        path = self.root / 'logs/api.example.test/archive' / name
        path.parent.mkdir(parents=True, exist_ok=True)
        data = content or record(1)
        if name.endswith('.gz'):
            with gzip.open(path, 'wt') as stream:
                stream.write(data)
        else:
            path.write_text(data)
        return path

    def test_completed_imports_do_not_consume_transport_allowance_or_reinflate(self):
        for name in ('access.log-old.gz', 'access.log-old'):
            with self.subTest(name=name):
                path = self.archive(name)
                before = self.collector.state()
                self.assertGreater(before['pending_archive_bytes'], 0)
                self.collector.ingest_file(path, 'api.example.test', 'edge', rotated=True)
                after = self.collector.state()
                self.assertEqual(after['pending_archive_bytes'], 0)
                self.assertEqual(after['budgeted_spool_bytes'], 0)
                self.assertGreater(after['retained_archive_bytes'], 0)
                restarted = Collector(self.store, str(self.root / 'logs'))
                with patch('getbible_telemetry.collector.gzip.open', side_effect=AssertionError('completed archive reopened')):
                    self.assertEqual(restarted.ingest_file(path, 'api.example.test', 'edge', rotated=True), 0)
                self.assertTrue(path.exists())

    def test_append_and_replacement_invalidate_completed_observation(self):
        path = self.archive(content=record(1))
        self.collector.ingest_file(path, 'api.example.test', 'edge', rotated=True)
        with path.open('a') as stream:
            stream.write(record(2))
        self.assertEqual(self.collector.ingest_file(path, 'api.example.test', 'edge', rotated=True), 1)
        path.write_text(record(3))
        self.assertEqual(self.collector.ingest_file(path, 'api.example.test', 'edge', rotated=True), 1)
        self.assertEqual(self.store.summary(0, 1000)['calls'], 3)

    def test_kernel_lease_preserves_open_writer_then_reclaims_committed_spool(self):
        path = self.archive()
        self.assertEqual(self.collector.cleanup(), 0)
        self.collector.ingest_file(path, 'api.example.test', 'edge', rotated=True)
        self.collector.cleanup()
        with path.open('ab') as writer, patch('getbible_telemetry.collector.time.monotonic', return_value=10**12):
            self.assertEqual(self.collector.cleanup(), 0)
            writer.write(record(2).encode()); writer.flush()
        self.assertEqual(self.collector.cleanup(), 0)  # newly appended bytes are unread
        self.collector.ingest_file(path, 'api.example.test', 'edge', rotated=True)
        self.collector.cleanup()
        with patch('getbible_telemetry.collector.time.monotonic', return_value=2 * 10**12):
            self.assertEqual(self.collector.cleanup(), 1)
        self.assertFalse(path.exists())
        self.assertEqual(self.store.summary(0, 1000)['calls'], 2)

    @unittest.skipUnless(os.geteuid() == 0, 'ownership transition requires root')
    def test_reclamation_of_other_uid_does_not_require_proc_or_new_capabilities(self):
        path = self.archive()
        alternate_uid = None
        for line in Path('/proc/self/uid_map').read_text().splitlines():
            first, _host, count = map(int, line.split())
            if first <= 65534 < first + count:
                alternate_uid = 65534
                break
            if first + count > max(1, first):
                alternate_uid = max(1, first)
        if alternate_uid is None:
            if os.environ.get("GB_CI_DISPOSABLE_HOST") == "1":
                self.fail("The disposable systemd host must provide a second mapped UID")
            self.skipTest('The execution environment maps only root; cross-owner reclamation requires another mapped UID')
        os.chown(path, alternate_uid, -1)
        info = path.stat()
        payload = [{'path': str(path), 'identity': f'{info.st_dev}:{info.st_ino}',
                    'size': info.st_size, 'mtime_ns': info.st_mtime_ns}]
        def attempt():
            run = subprocess.run([sys.executable, str(ROOT / 'src/apps/telemetry/getbible_telemetry/spools.py')],
                                 input=json.dumps(payload), capture_output=True, text=True, check=True)
            return json.loads(run.stdout)[0]

        with path.open("ab"):
            result = attempt()
            self.assertFalse(result["removed"], result)
            self.assertEqual(result["reason"], "writer_open")
            self.assertTrue(path.exists())
        result = attempt()
        self.assertTrue(result['removed'], result)
        self.assertFalse(path.exists())
        self.assertEqual(os.geteuid(), 0)

    def test_lease_failure_and_source_changes_fail_closed(self):
        path = self.archive()
        info = path.stat()
        item = {'path': str(path), 'identity': f'{info.st_dev}:{info.st_ino}',
                'size': info.st_size, 'mtime_ns': info.st_mtime_ns}
        with patch('getbible_telemetry.spools.fcntl.fcntl', side_effect=PermissionError()):
            self.assertFalse(reclaim(item)['removed'])
        self.assertTrue(path.exists())
        self.assertFalse(reclaim({**item, 'size': info.st_size + 1})['removed'])
        link = path.with_name('access.log-link.spool'); link.symlink_to(path)
        self.assertFalse(reclaim({**item, 'path': str(link)})['removed'])
        redirected = self.root / 'archive'
        redirected.symlink_to(path.parent, target_is_directory=True)
        self.assertFalse(reclaim({**item, 'path': str(redirected / path.name)})['removed'])
        active = path.parent.parent / "access.log"
        active.hardlink_to(path)
        self.assertFalse(reclaim(item)["removed"])
        self.assertEqual(active.read_bytes(), path.read_bytes())
        other = path.with_name('access.log'); other.write_text('retained')
        self.assertFalse(reclaim({**item, 'path': str(other)})['removed'])

    def test_bounded_passes_share_work_between_active_sources_and_archives(self):
        files = [(Path(f'/source/{kind}/{i}'), str(i), 'edge', kind == 'closed')
                 for kind in ('active', 'closed') for i in range(4)]
        clock, calls = [0.0], []
        def ingest(path, *_args, **_kwargs):
            calls.append(str(path)); clock[0] += .2
            self.collector._batch_pending = True
            return 2
        with patch.object(self.collector, 'files', return_value=files), \
             patch.object(self.collector, 'ingest_file', side_effect=ingest), \
             patch('getbible_telemetry.collector.time.monotonic', side_effect=lambda: clock[0]):
            for _ in range(4):
                self.collector.ingest_pass(time_budget=.25)
                self.assertTrue(self.collector._pass_pending)
        self.assertEqual(len(set(calls)), 8)
        self.assertIn('/active/', calls[0]); self.assertIn('/closed/', calls[1])

    def test_incidents_survive_restarts_without_cooldown_repeats(self):
        sent = []
        self.collector._notify = lambda *args: sent.append(args)

        def observe(collector, now, usage):
            collector.health({}, {'spool_max_bytes': GIB, 'heartbeat': now, 'budgeted_spool_bytes': usage}, now=now)

        for now in (1000, 1061):
            observe(self.collector, now, 2 * GIB)
        restarted = Collector(self.store, str(self.root))
        restarted._notify = lambda *args: sent.append(args)
        for now in (2000, 4000, 8000, 16000):
            observe(restarted, now, 2 * GIB)
        self.assertEqual(len(sent), 1)
        observe(restarted, 17000, 4 * GIB)
        self.assertEqual(len(sent), 2)
        observe(restarted, 17000 + 86400, 4 * GIB)
        self.assertEqual(len(sent), 3)
        for now in (110000, 110061, 110090):
            observe(restarted, now, GIB // 2)
        self.assertEqual(len(sent), 4)
        self.assertIn('recovered', sent[-1][1])

    def test_missing_sensor_is_not_a_recovery_and_threshold_noise_does_not_flap(self):
        state = {}
        for t in (0, 61):
            incident_update(state, 100, 90, now=t, hold=60, cooldown=900, reminder=86400)
        self.assertTrue(state['active'])
        self.assertIsNone(incident_update(state, float('nan'), 90, now=100, hold=60, cooldown=900, reminder=86400))
        for t in (100, 200, 300):
            self.assertIsNone(incident_update(state, 89, 90, now=t, hold=60, cooldown=900, reminder=86400))
        self.assertTrue(state['active'])

    def sample(self):
        return {'scope': 'cgroup', 'cpu': {'used_units': 1.9, 'capacity': 2},
                'memory': {'current_bytes': 3.9 * GIB, 'limit_bytes': 4 * GIB, 'host_available_bytes': 32 * GIB},
                'disks': [{'path': '/data', 'total_bytes': 100 * GIB, 'free_bytes': 80 * GIB, 'used_bytes': 20 * GIB}]}

    def observe(self, tracker, t, **extra):
        spool = {'budgeted_spool_bytes': 2 * GIB, 'spool_max_bytes': GIB, 'unread_bytes': 0,
                 'consumed_rotated_bytes': 0, 'compressed_pending_bytes': 0,
                 'unread_files': 0, 'collector_instance': 'a', 'committed_bytes': t * 100,
                 'committed_records': t, 'problems': {}, **extra}
        with self.store.db:
            return tracker.observe(self.sample(), spool, now=t)

    def test_recommendations_have_evidence_units_and_survive_restart(self):
        tracker = CapacityTracker(self.store)
        first = self.observe(tracker, 100)
        self.assertEqual(first['limits'][0]['recommendation']['status'], 'insufficient_data')
        for t in range(110, 180, 10):
            result = self.observe(tracker, t)
        spool = result['limits'][0]
        self.assertEqual(spool['recommendation']['value'], 3)
        self.assertEqual(spool['unit'], 'GiB')
        self.assertEqual(spool['episodes'], 1)
        self.assertGreater(spool['saturated_seconds'], 0)
        tracker = CapacityTracker(self.store)
        result = self.observe(tracker, 180, collector_instance='b', committed_bytes=0)
        self.assertEqual(result['limits'][0]['high_water'], 2)
        with self.store.db:
            stale = capacity_report(self.store, now=1000)
        self.assertTrue(stale['stale'])
        self.assertIsNone(stale['limits'][0]['recommendation']['value'])
        self.assertEqual(stale['collection']['state'], 'stale')
        self.assertEqual(stale['collection']['reclamation']['state'], 'stale')
        self.assertIn('not providing current', stale['collection']['reclamation']['reason'])
        self.assertEqual(stale['collection']['budgeted_spool_bytes'], 2 * GIB)
        self.assertEqual(stale['limits'][0]['high_water'], 2)
        with self.store.db:
            current = capacity_report(self.store, now=181)
        self.assertEqual(current['collection']['state'], result['collection']['state'])
        self.assertEqual(current['collection']['reclamation']['state'], 'caught_up')

    def test_backlog_stall_is_not_an_instruction_to_raise_the_limit(self):
        tracker = CapacityTracker(self.store)
        for t in range(100, 190, 10):
            result = self.observe(tracker, t, unread_files=1, unread_bytes=2 * GIB, committed_bytes=0)
        self.assertEqual(result['collection']['state'], 'stalled')
        self.assertEqual(result['limits'][0]['recommendation']['status'], 'investigate_collection')
        self.assertIsNone(result['limits'][0]['recommendation']['value'])

    def test_committed_transport_pressure_reports_cleanup_separately_from_collection(self):
        tracker = CapacityTracker(self.store)
        cleanup = {'time': 100, 'retained': 4, 'retained_bytes': int(4.25 * GIB),
                   'reason_counts': {'writer_open': 4}, 'failures': [{'reason': 'writer_open', 'errno': 11}]}
        self.observe(tracker, 100, budgeted_spool_bytes=4.25 * GIB,
                     consumed_rotated_bytes=4.25 * GIB, problems={'spool_cleanup': cleanup})
        result = self.observe(tracker, 110, budgeted_spool_bytes=4.25 * GIB,
                              consumed_rotated_bytes=4.25 * GIB, problems={'spool_cleanup': cleanup})
        self.assertEqual(result['collection']['state'], 'caught_up')
        self.assertEqual(result['collection']['reclamation']['state'], 'blocked')
        self.assertEqual(result['collection']['consumed_rotated_bytes'], 4.25 * GIB)
        advice = result['limits'][0]['recommendation']
        self.assertEqual(advice['status'], 'investigate_cleanup')
        self.assertIsNone(advice['value'])
        self.assertIn('nginx log reopening', advice['reason'])
        rendered = format_capacity({'state': 'observed', **result})
        self.assertIn('Rotated transport awaiting cleanup: 4.250 GiB (already ingested)', rendered)
        self.assertIn('Reclamation: blocked', rendered)
        self.assertIn('"errno": 11', rendered)

    def test_spool_alert_distinguishes_partial_record_from_ingested_open_file(self):
        sent = []
        self.collector._notify = lambda *args: sent.append(args)
        state = dict(budgeted_spool_bytes=20 * GIB, spool_max_bytes=GIB, unread_bytes=17,
                     unread_files=1, compressed_pending_bytes=0, consumed_rotated_bytes=20 * GIB - 17,
                     problems={'spool_cleanup': {'time': 160, 'retained': 1,
                         'reason_counts': {'writer_open': 1}, 'failures': [{'path': '/private'}]}})
        for t in (100, 161):
            self.collector.health({}, {**state, 'heartbeat': t}, now=t)
        self.assertEqual(len(sent), 1)
        body = sent[0][2]
        self.assertIn('Unread 17 bytes', body)
        self.assertIn('awaiting safe cleanup', body)
        self.assertIn('still has a committed spool open', body)
        self.assertNotIn('/private', body)
        self.assertNotIn('closed', body)
        for t, sample in [(200, {}), (261, {}), (300, {'heartbeat': 100, 'budgeted_spool_bytes': 0}),
                          (361, {'heartbeat': 100, 'budgeted_spool_bytes': 0}),
                          (400, {'budgeted_spool_bytes': 0}), (461, {'budgeted_spool_bytes': 0}),
                          (500, {'heartbeat': 600, 'budgeted_spool_bytes': 0}),
                          (561, {'heartbeat': 600, 'budgeted_spool_bytes': 0})]:
            self.collector.health({}, sample, now=t)
        self.assertEqual(len(sent), 1)
        for t in (600, 661):
            self.collector.health({}, {'budgeted_spool_bytes': 0, 'heartbeat': t}, now=t)
        self.assertEqual(len(sent), 2)
        self.assertIn('recovered', sent[1][1])

    def test_cleanup_evidence_can_expire_before_collector_sample(self):
        tracker = CapacityTracker(self.store)
        for cleanup in ({}, {'time': 201}):
            result = self.observe(tracker, 200, consumed_rotated_bytes=GIB, problems={'spool_cleanup': cleanup})
            self.assertEqual(result['collection']['reclamation']['state'], 'unknown')
        self.observe(tracker, 210, consumed_rotated_bytes=GIB, problems={'spool_cleanup': {'time': 160}})
        report = capacity_report(self.store, now=222)
        self.assertEqual(report['state'], 'observed')
        self.assertEqual(report['collection']['reclamation']['state'], 'stale')
        self.assertIn('over 60 seconds old', report['limits'][0]['recommendation']['reason'])
        self.assertTrue(capacity_report(self.store, now=209)['stale'])

    def test_missing_freshness_and_missing_backlog_observations_cannot_prove_recovery(self):
        tracker = CapacityTracker(self.store)
        self.observe(tracker, 100)
        result = self.observe(tracker, 110, compressed_pending_bytes=None)
        self.assertEqual(result["collection"]["state"], "unknown")
        del result["sampled_at"]
        self.store.set_metadata("capacity", result)
        response = capacity_report(self.store, now=111)
        self.assertTrue(response["stale"])
        self.assertIsNone(response["age_seconds"])
        self.assertIsNone(response["limits"][0]["recommendation"]["value"])
        self.assertEqual(self.observe(tracker, 300)["collection"]["state"], "unknown")
        self.assertEqual(self.observe(tracker, 310, collector_instance="b")["collection"]["state"], "unknown")

    def test_missing_telemetry_interrupts_recovery_hold(self):
        sent = []
        self.collector._notify = lambda *args: sent.append(args)
        for t, value in ((100, 2 * GIB), (161, 2 * GIB), (200, 0), (250, None), (261, 0)):
            self.collector.health({}, {"heartbeat": t, "budgeted_spool_bytes": value}, now=t)
        self.assertEqual(len(sent), 1)
        self.collector.health({}, {"heartbeat": 322, "budgeted_spool_bytes": 0}, now=322)
        self.assertEqual(len(sent), 2)
        self.assertIn("recovered", sent[-1][1])

    def test_repeated_heartbeat_cannot_clear_a_capacity_incident(self):
        sent = []
        self.collector._notify = lambda *args: sent.append(args)
        for t in (100, 161):
            self.collector.health({}, {"heartbeat": t, "budgeted_spool_bytes": 2 * GIB}, now=t)
        for t in (200, 260):
            self.collector.health({}, {"heartbeat": 200, "budgeted_spool_bytes": 0}, now=t)
        self.assertEqual(len(sent), 1)
        self.assertTrue(self.store.storage()["metadata"]["health_alerts"]["telemetry_spool"]["active"])

    def test_long_unread_prefix_bounds_cursor_reads_and_still_reclaims_later_archives(self):
        # Sparse unread spools cost no payload memory. Advance past an entire
        # inspection slice, then prove that an ingested tail can still drain.
        self.archive()
        directory = self.root / "logs/api.example.test/archive"
        for i in range(512):
            path = directory / f"access.log-{i}.spool"
            path.write_text("partial")
            os.utime(path, (10 + i, 10 + i))
        tail = directory / "access.log-old.spool"
        self.collector.ingest_file(tail, "api.example.test", "edge", rotated=True)
        with patch("getbible_telemetry.collector.time.monotonic", return_value=100):
            self.assertEqual(self.collector.cleanup(), 0)
            self.assertEqual(self.collector._cleanup_cursor, 512)
            self.assertEqual(self.collector.cleanup(), 0)
        with patch("getbible_telemetry.collector.time.monotonic", return_value=106):
            self.assertEqual(self.collector.cleanup(), 1)
        self.assertFalse(tail.exists())
        self.assertEqual(len(list(directory.glob("*.spool"))), 512)

    def test_rotation_and_configuration_failures_are_actionable_bounded_and_redacted(self):
        path = self.root / "logs/private.example.test/app/v2.log"
        path.parent.mkdir(parents=True)
        path.write_text(record(1))
        self.collector.rotate_bytes = 1
        with patch("getbible_telemetry.collector.os.rename", side_effect=OSError(errno.ENOSPC, "private-error")):
            self.assertEqual(self.collector.rotate(), 0)
        self.assertTrue(path.is_file())
        settings = self.root / "private.env"
        settings.write_text("GETBIBLE_TELEMETRY_SPOOL_MAX_GIB=private-value\n")
        with patch("getbible_telemetry.collector.HealthInspector") as inspector, \
                patch.object(self.collector, "rotate"):
            inspector.return_value.current.return_value = {}
            self.collector.run(once=True, journal=False, settings=str(settings))
        report = read_capacity(self.store.path, settings, "/dev/null")
        self.assertIn("settings_error", report["problems"])
        self.assertEqual(report["problems"]["rotation_error"]["count"], 1)
        self.assertEqual(report["problems"]["rotation_error"]["failures"][0]["errno"], errno.ENOSPC)
        self.assertEqual(report["collection"]["active_bytes"], len(record(1)))
        self.assertEqual(report["collection"]["active_files"], 1)
        self.assertEqual(report["limits"][0]["recommendation"]["status"], "investigate_rotation")
        self.assertIn("active_bytes", format_capacity(report))
        self.assertIn("rotation_error", format_capacity(report))
        # The private local storage command can still identify the exact file.
        self.assertIn(str(path), json.dumps(self.store.storage(private=True)))
        self.assertNotIn("private", json.dumps(report))
        self.assertNotIn("private", json.dumps(self.store.storage()))
        self.assertEqual(self.collector.spool_max_bytes, GIB)
        settings.write_text("GETBIBLE_TELEMETRY_SPOOL_MAX_GIB=2\n")
        self.collector.rotate_bytes = 1
        self.assertEqual(self.collector.rotate(), 1)
        self.assertNotIn("rotation_error", self.collector.state()["problems"])
        self.collector.close()
        self.collector = Collector(self.store, str(self.root / "logs"))
        with patch("getbible_telemetry.collector.HealthInspector") as inspector:
            inspector.return_value.current.return_value = {}
            self.collector.run(once=True, journal=False, settings=str(settings))
        self.assertNotIn("settings_error", self.collector.state()["problems"])
        self.assertEqual(self.collector.spool_max_bytes, 2 * GIB)

    def test_old_diagnostic_paths_and_unknown_reason_text_do_not_reach_reports(self):
        with self.store.db:
            for i in range(50):
                self.store.set_metadata(f"rotation_error:/private/{i}", {"time": 100, "error": "private text"})
            self.store.set_metadata("spool_cleanup", {"time": 100, "retained": 1,
                "reason_counts": {"writer_open": 1, "private": 2},
                "failures": [{"operation": "lease", "path": "/private", "error": "private", "errno": 11}]})
        self.archive()
        state = self.collector.state()
        failures = state["problems"]["rotation_error"]
        self.assertEqual(failures["count"], 50)
        self.assertEqual(len(failures["failures"]), 8)
        self.assertNotIn("private", json.dumps(state))
        old = self.store.storage(private=True)["metadata"]
        with self.store.db:
            self.store.set_metadata("capacity", {"sampled_at": 100, "problems": old,
                "collection": {"consumed_rotated_bytes": 1000}})
        report = capacity_report(self.store, now=101)
        self.assertNotIn("private", json.dumps(report))
        self.assertEqual(report["collection"]["reclamation"]["reason_counts"], {"writer_open": 1})
        self.assertEqual(report["problems"]["spool_cleanup"]["failures"][0]["errno"], 11)

    def test_long_single_commits_cannot_starve_other_group_or_repeat_discovery(self):
        files = [(Path("/test/active"), "a", "edge", False), (Path("/test/rotated"), "a", "edge", True)]
        clock = [0.0]
        def ingest(*_args, **_kwargs):
            clock[0] += .3
            return 1
        with patch.object(self.collector, "files", return_value=files) as discover, \
                patch("getbible_telemetry.collector.time.monotonic", side_effect=lambda: clock[0]), \
                patch.object(self.collector, "ingest_file", side_effect=ingest) as reader:
            for _ in range(4):
                self.collector.ingest_pass(time_budget=.25)
            self.assertEqual([row.kwargs["rotated"] for row in reader.call_args_list], [False, True, False, True])
            self.assertEqual(discover.call_count, 1)
            self.collector.ingest_pass(time_budget=.25)
            self.assertEqual(discover.call_count, 2)

    def test_rotation_and_late_append_across_restart_preserve_partial_record(self):
        path = self.root / 'logs/api.example.test/access.log'
        path.parent.mkdir(parents=True)
        self.collector.nginx_pid = self.root / 'nginx.pid'
        self.collector.nginx_pid.touch()
        self.collector.rotate_bytes = 1
        with path.open('a') as writer, patch.object(self.collector, '_nginx_reopen', return_value=True):
            writer.write(record(1))
            writer.flush()
            self.collector.ingest_pass()
            self.assertEqual(self.collector.rotate(), 1)
            archive, = path.parent.glob('archive/*.spool')
            self.collector.cleanup()
            with patch('getbible_telemetry.collector.time.monotonic', return_value=10**12):
                self.assertEqual(self.collector.cleanup(), 0)
            self.assertEqual(self.collector.state()['consumed_rotated_bytes'], archive.stat().st_size)
            writer.write(record(2)[:17])
            writer.flush()
            self.store.close()
            self.store = TelemetryStore(self.root / 'traffic.sqlite3')
            self.collector = Collector(self.store, str(self.root / 'logs'))
            self.collector.ingest_pass()
            self.assertEqual(self.collector.state()['unread_bytes'], 17)
            self.assertEqual(self.collector.state()['consumed_rotated_bytes'], 0)
            self.assertEqual(self.collector.cleanup(), 0)
            writer.write(record(2)[17:])
        path.write_text(record(3))
        self.collector.ingest_pass()
        self.assertEqual(self.collector.cleanup(), 0)
        with patch('getbible_telemetry.collector.time.monotonic', return_value=10**12):
            self.assertEqual(self.collector.cleanup(), 1)
        self.assertFalse(archive.exists())
        self.assertTrue(path.exists())
        self.assertEqual(self.store.summary(0, 200)['calls'], 3)

    def test_old_pressure_peaks_do_not_supply_transport_sizing_evidence(self):
        tracker = CapacityTracker(self.store)
        tracker.history['hours'] = {'0': {'telemetry_spool': {'peak': 10 * GIB, 'samples': 100,
            'seconds': 600, 'saturated_seconds': 600, 'saturated_samples': 100, 'episodes': 1}}}
        first = self.observe(tracker, 1000, budgeted_spool_bytes=GIB / 4)
        self.assertEqual(first['limits'][0]['high_water'], 10)
        self.assertEqual(first['limits'][0]['recommendation']['status'], 'insufficient_data')
        for t in range(1010, 1080, 10):
            result = self.observe(tracker, t, budgeted_spool_bytes=GIB / 4)
        row = result['limits'][0]
        self.assertEqual(row['high_water'], 10)
        self.assertEqual(row['sizing_high_water'], .25)
        self.assertEqual(row['recommendation']['status'], 'adequate')
        self.assertEqual(row['recommendation']['value'], 1)

    def test_committed_transport_is_excluded_from_sizing_after_reclamation(self):
        tracker = CapacityTracker(self.store)
        for t in range(100, 180, 10):
            self.observe(tracker, t, budgeted_spool_bytes=4.25 * GIB, consumed_rotated_bytes=4 * GIB)
        result = self.observe(tracker, 180, budgeted_spool_bytes=GIB / 4)
        row = result['limits'][0]
        self.assertEqual(row['high_water'], 4.25)
        self.assertEqual(row['sizing_high_water'], .25)
        self.assertEqual(row['recommendation']['status'], 'adequate')
        self.assertEqual(row['recommendation']['value'], 1)

    def test_reclamation_diagnostics_distinguish_unsupported_leases_and_stale_attempts(self):
        tracker = CapacityTracker(self.store)
        cleanup = {'time': 100, 'retained': 1, 'reason_counts': {'lease_unsupported': 1}}
        result = self.observe(tracker, 100, consumed_rotated_bytes=GIB,
                              problems={'spool_cleanup': cleanup})
        self.assertEqual(result['collection']['reclamation']['state'], 'blocked')
        self.assertIn('filesystem does not support', result['limits'][0]['recommendation']['reason'])
        result = self.observe(tracker, 200, consumed_rotated_bytes=GIB,
                              problems={'spool_cleanup': cleanup})
        self.assertEqual(result['collection']['reclamation']['state'], 'stale')
        self.assertIn('over 60 seconds old', result['limits'][0]['recommendation']['reason'])

    def test_observation_gaps_and_insufficient_headroom_are_not_filled_in(self):
        tracker = CapacityTracker(self.store)
        for t in range(100, 180, 10):
            self.observe(tracker, t)
        previous = self.observe(tracker, 180)['limits'][0]['observed_seconds']
        result = self.observe(tracker, 10000)
        self.assertEqual(result['limits'][0]['observed_seconds'], previous)
        sample = self.sample(); sample['disks'][0]['free_bytes'] = 1 * GIB
        advice = tracker._recommend(result['limits'][0], sample, {})
        self.assertEqual(advice['status'], 'insufficient_headroom')
        self.assertIsNone(advice['value'])


if __name__ == '__main__':
    unittest.main()
