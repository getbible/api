"""End-to-end timing attribution uses the same request at each layer."""

from contextlib import redirect_stdout
from io import StringIO
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

import duckdb

from tests.integration.rustfs_reader import attach_timings, check_latency, latency_layers
from tests.integration.rustfs_load import SAMPLER, overlap_counts, probe_schedule, schedule


class LatencyLayersTest(unittest.TestCase):
    def setUp(self):
        self.db = duckdb.connect()
        self.addCleanup(self.db.close)
        self.db.execute("""CREATE TABLE events(request_id VARCHAR, endpoint VARCHAR, source VARCHAR,
                           event VARCHAR, duration_ms DOUBLE, envelope VARCHAR, event_time TIMESTAMPTZ)""")

    def event(self, identity, source, duration, payload, endpoint="search.example.test", event="request"):
        self.db.execute("INSERT INTO events VALUES (?, ?, ?, ?, ?, ?, ?)",
                        [identity, endpoint, source, event, duration, json.dumps({"record": payload}), payload.get("time")])

    @staticmethod
    def receipt(phase, elapsed):
        return dict(phase=phase, route="v2/cold", endpoint="search.example.test",
                    elapsed_ms=elapsed, dispatch_ms=0.1, ttfb_ms=elapsed - 0.2, started_at=1700000000.0)

    def test_client_rank_preserves_same_request_through_all_layers(self):
        expected = {f"id{i}": self.receipt("live", 3) for i in range(142)}
        expected["slow"] = self.receipt("live", 106)
        expected["worst"] = self.receipt("live", 110)
        self.event("worst", "runtime", 99, {})
        self.event("slow", "edge", 104, {"upstream_time": "0.101", "uri": "private"})
        self.event("slow", "runtime", 1.5, {"time": "2023-11-14T22:13:20.003Z"})
        self.event("worst", "edge", 109, {"upstream_time": "0.108"})
        self.event("slow", "runtime", 999, {}, event="error")
        self.event("slow", "runtime", 999, {}, endpoint="other.example.test")
        report = latency_layers(self.db, expected)["live", "v2/cold"]
        self.assertEqual(report["n"], 144)
        self.assertEqual(report["coverage"], [144, 144, 144, 2, 2, 2, 1, 0, 0])
        self.assertEqual(report["over20_in_slow_requests"], [2, 0, 2, 2, 2, 1, 1, 0, 0])
        self.assertEqual(report["p99"], [106, 0.1, 105.8, 104, 101, 1.5, 103, None, None])
        self.assertEqual(report["worst"], [110, 0.1, 109.8, 109, 108, 99, None, None, None])
        self.assertEqual(report["p95"][3:], [None] * 6)
        self.assertNotIn("private", json.dumps(report))

    def test_legacy_timings_come_from_nested_producer_values(self):
        expected = {"legacy": self.receipt("baseline", 12)}
        self.event("legacy", "legacy_request", 42,
                   {"edge_json": {"request_time": 0.006, "upstream_time": "0.005"},
                    "runtime_json": {"duration_ms": 1.234, "time": "2023-11-14T22:13:20.010Z"}})
        report = latency_layers(self.db, expected)["baseline", "v2/cold"]
        self.assertEqual(report["p50"][3:7], [6, 5, 1.234, 2])

    def test_unknown_timings_are_not_reported_as_zero(self):
        expected = {"one": self.receipt("recovery", 4)}
        self.event("one", "edge", 3, {"upstream_time": "0.002, 0.005"})
        report = latency_layers(self.db, expected)["recovery", "v2/cold"]
        self.assertEqual(report["p99"][3:], [3, None, None, None, None, None])
        self.assertEqual(report["over20_in_slow_requests"], [0] * 9)

    def test_short_smoke_skips_extra_read(self):
        self.assertEqual(latency_layers(None, {"smoke": {"phase": "live"}}), {})

    def test_worker_probes_are_separate_and_clock_skew_stays_visible(self):
        expected = {name: dict(self.receipt("live", 4), probe=name) for name in ("paused", "active")}
        expected["normal"] = self.receipt("live", 3)
        self.event("paused", "runtime", 3, {"time": "2023-11-14T22:13:20.005Z"})
        reports = latency_layers(self.db, expected)
        self.assertEqual({phase for phase, _ in reports}, {"live", "paused", "active"})
        self.assertEqual(reports["paused", "v2/cold"]["worst"][6], -1)
        self.assertIsNone(reports["active", "v2/cold"]["worst"][6])

    def test_runtime_timing_joins_only_this_worker_and_request_interval(self):
        record = self.receipt("live", 106)
        attach_timings({"test": record}, [
            "23 test 1700000000000000000 1700000000000080000",
            "24 gc2 1700000000000000000 1700000000100000000",
            "23 gc2 1700000000030000000 1700000000110000000",
        ])
        self.assertEqual(record["logger_ms"], 0.08)
        self.assertEqual(record["gc_ms"], 76)

    def test_identical_workload_without_reusing_cold_search_keys(self):
        used = {4 * i + phase for i, (_, route, _, _) in enumerate(schedule(), 1)
                if route == "cold" for phase in range(4)}
        mix = None
        for block in range(4):
            cases = list(probe_schedule(block))
            self.assertEqual(len(cases), 576)
            offsets = {row[-1] for row in cases if row[1] == "cold"}
            self.assertEqual(len(offsets), 192)
            self.assertFalse(used & offsets)
            used.update(offsets)
            self.assertLessEqual(max(offsets), 10000)
            now = [row[:-1] for row in cases]
            if mix:
                self.assertEqual(mix, now)
            mix = now

    def test_sampler_tracks_real_inode_and_worker_changes_in_the_right_service(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source = SAMPLER
            for path in ("/sys/fs/cgroup", "/var/log/getbible", "/var/lib/getbible"):
                source = source.replace(path, directory)
            log = root / "query.example.test/app/v2.log"
            log.parent.mkdir(parents=True)
            log.touch()
            procs = root / "system.slice/getbible-search-v3-fixture.service/cgroup.procs"
            procs.parent.mkdir(parents=True)
            procs.write_text("14\n15\n")
            (procs.parent / "cpu.stat").write_text("nr_throttled 8\n")
            (root / "cpu.stat").write_text("nr_throttled 0\n")
            (root / "io.pressure").write_text("some avg10=0.01 total=0\n")
            with subprocess.Popen([sys.executable, "-IBu", "-c", source, "live"],
                                  stdin=subprocess.PIPE, stdout=subprocess.PIPE) as sampler:
                self.assertEqual(sampler.stdout.readline(), b"ready\n")
                replacement = log.with_suffix(".new")
                replacement.touch()
                replacement.replace(log)
                procs.write_text("14\n16\n")
                (procs.parent / "cpu.stat").write_text("nr_throttled 9\n")
                (root / "cpu.stat").write_text("nr_throttled 2\n")
                (root / "io.pressure").write_text("some avg10=0.01 total=5500\n")
                metrics = json.loads(sampler.communicate(timeout=10)[0])
            self.assertEqual(metrics["worker_groups"], 1)
            events = {k: v for _, _, flags in metrics["samples"] for k, v in flags.items()}
            self.assertEqual(events, {"rotation": ["query-v2"], "workers": ["search-v3"],
                                      "nr_throttled": ["all"], "service_throttled": ["search-v3"],
                                      "io_pressure_usec": ["all"]})

    def test_unrelated_rows_are_excluded_from_rotation_comparison(self):
        rows = [dict(route="v2/query", started_at=t, elapsed_ms=ms) for t, ms in [(1, 3), (4.8, 30)]]
        events = [[4.5, 5, {"rotation": ["query-v2"], "workers": ["search-v2"]}],
                  [4.825, 5.3, {"nr_throttled": ["all"], "rotation": ["query-v2"]}]]
        self.assertEqual(overlap_counts(events, rows + [{}]),
                         {"all": [2, 1, 0], "rotation": [1, 1, 0], "nr_throttled": [1, 1, 0]})

    def test_previous_sustained_regression_fails_even_with_correct_http(self):
        self.enterContext(redirect_stdout(StringIO()))
        reports = {(name, "v2/cold"): {"p99": [ms]} for name, ms in
                   zip(("baseline", "live", "offline", "recovery", "active", "paused"),
                       (4.272, 106.114, 5.579, 59.749, 4, 4))}
        with self.assertRaises(AssertionError):
            check_latency(reports)
        reports["live", "v2/cold"]["p99"] = [3.793]
        reports["recovery", "v2/cold"]["p99"] = [3.496]
        check_latency(reports)
        reports["active", "v2/cold"]["p99"] = [104]
        with self.assertRaises(AssertionError):
            check_latency(reports)
