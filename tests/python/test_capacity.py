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
from getbible_telemetry.capacity import CapacityTracker, capacity_report, incident_update, GIB
from getbible_telemetry.diagnostics import format_capacity, read_capacity
from getbible_telemetry.monitor import Monitor


class CapacityTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.collector = Monitor(self.root, self.root)

    def test_incidents_survive_restarts_without_cooldown_repeats(self):
        sent = []
        self.collector._notify = lambda *args: sent.append(args)

        def observe(collector, now, usage):
            collector.health({}, {'spool_max_bytes': GIB, 'heartbeat': now, 'budgeted_spool_bytes': usage}, now=now)

        for now in (1000, 1061):
            observe(self.collector, now, 2 * GIB)
        restarted = Monitor(self.root, self.root)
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
        return tracker.observe(self.sample(), spool, now=t)

    def test_recommendations_have_evidence_units_and_survive_restart(self):
        tracker = CapacityTracker(self.root)
        first = self.observe(tracker, 100)
        self.assertEqual(first['limits'][0]['recommendation']['status'], 'insufficient_data')
        for t in range(110, 180, 10):
            result = self.observe(tracker, t)
        spool = result['limits'][0]
        self.assertEqual(spool['recommendation']['value'], 3)
        self.assertEqual(spool['unit'], 'GiB')
        self.assertEqual(spool['episodes'], 1)
        self.assertGreater(spool['saturated_seconds'], 0)
        tracker = CapacityTracker(self.root)
        result = self.observe(tracker, 180, collector_instance='b', committed_bytes=0)
        self.assertEqual(result['limits'][0]['high_water'], 2)
        stale = capacity_report(self.root / "capacity.json", now=1000)
        self.assertTrue(stale['stale'])
        self.assertIsNone(stale['limits'][0]['recommendation']['value'])
        self.assertEqual(stale['collection']['state'], 'stale')
        self.assertEqual(stale['collection']['reclamation']['state'], 'stale')
        self.assertIn('not providing current', stale['collection']['reclamation']['reason'])
        self.assertEqual(stale['collection']['budgeted_spool_bytes'], 2 * GIB)
        self.assertEqual(stale['limits'][0]['high_water'], 2)
        report = read_capacity(self.root / 'capacity.json', '/missing', '/missing', now=181)
        self.assertIn('RustFS', format_capacity(report))

    def test_backlog_stall_is_not_an_instruction_to_raise_the_limit(self):
        tracker = CapacityTracker(self.root)
        for t in range(100, 190, 10):
            result = self.observe(tracker, t, unread_files=1, unread_bytes=2 * GIB, committed_bytes=0)
        self.assertEqual(result['collection']['state'], 'stalled')
        self.assertEqual(result['limits'][0]['recommendation']['status'], 'investigate_collection')
        self.assertIsNone(result['limits'][0]['recommendation']['value'])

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
        self.assertTrue(self.collector._load("alerts")["telemetry_spool"]["active"])

    def test_observation_gaps_and_insufficient_headroom_are_not_filled_in(self):
        tracker = CapacityTracker(self.root)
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
