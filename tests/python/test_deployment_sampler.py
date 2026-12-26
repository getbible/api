"""Sampling test fixtures never access an operator deployment."""
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from tests.performance.deployment import Sampler, service_kind


class DeploymentMeasurements(unittest.TestCase):
    def test_overlapping_workers_and_missing_counters(self):
        with tempfile.TemporaryDirectory() as temp, patch("tests.performance.deployment.workers", return_value=2):
            root = Path(temp)
            sampler = Sampler(root)
            sampler.sample()
            self.assertIsNone(sampler.first["aggregate"]["memory_bytes"])
            for name in ("old", "new"):
                unit = root / "system.slice" / f"getbible-query-v3-{name}.service"
                unit.mkdir(parents=True)
                (unit / "memory.current").write_text("1024")
                (unit / "memory.events").write_text("oom 1\noom_kill 0\n")
                (unit / "cpu.stat").write_text("throttled_usec 34\n")
                (unit / "memory.pressure").write_text("full avg10=0.00 total=7\n")
                sampler.sample()
            (unit / "memory.current").unlink()
            sampler.sample()
            self.assertEqual(sampler.peaks["query"], {"services": 2, "workers": 4, "memory_bytes": 2048})
            self.assertEqual(sampler.last["query"]["services"], 1)
            self.assertEqual(sampler.last["query"]["memory_full_usec"], 7)
            self.assertEqual(sampler.last["query"]["throttled_usec"], 34)
            self.assertEqual(sampler.last["query"]["oom_kill"], 0)
            self.assertEqual(sampler.last["query"]["oom"], 1)
            self.assertIsNone(service_kind("unrelated.service"))
