"""Failures persist through retries; only real successful work can recover them."""
from __future__ import annotations

import base64
import hashlib
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "src/apps/telemetry"))

from getbible_telemetry.monitor import Monitor
from getbible_telemetry.health import HealthInspector, timestamp
from getbible_telemetry.service_alerts import ServiceIncidents, main, parse_units, successful
from getbible_telemetry.shipper import Shipper
from getbible_telemetry.spools import MAX_RECORD_BYTES


UNIT = "getbible-example.service"


def observation(*, state="failed", result="timeout", code="2", status="15", exit_at=100,
                started_at=0, substate=None):
    return {"Id": UNIT, "LoadState": "loaded", "ActiveState": state,
            "SubState": substate or {"failed": "failed", "inactive": "dead", "activating": "start",
                                     "active": "running"}[state],
            "Type": "oneshot", "Result": result, "ExecMainCode": code, "ExecMainStatus": status,
            "ExecMainExitTimestampMonotonic": str(int(exit_at * 1_000_000)),
            "ActiveEnterTimestampMonotonic": str(int(started_at * 1_000_000))}


class ServiceAlertsTest(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)
        self.incidents = ServiceIncidents(self.root / "service-alerts")

    def observe(self, values=None, now=100, unit=UNIT, **kwargs):
        return self.incidents.observe(unit, values, now=now, monotonic=now, boot="boot-one", **kwargs)

    def test_sync_timestamps_and_invalid_numeric_fallback(self):
        self.assertEqual(timestamp('1766592210'), 1766592210)
        self.assertEqual(timestamp("1970-01-01T00:00:05Z"), 5)
        self.assertEqual(timestamp("inf", 3), 3)

    def test_journal_commit_is_bounded_and_retains_next_cursor(self):
        monitor = Monitor(self.root, self.root / "logs")
        monitor.app.mkdir(parents=True)
        executable = self.root / "journalctl"
        lines = [json.dumps({"__CURSOR": str(n), "MESSAGE": [65] * length})
                 for n, length in enumerate([10, 1000, 1000])]
        executable.write_text("#!/bin/sh\ncat <<'END'\n" + "\n".join(lines) + "\nEND\n")
        executable.chmod(0o700)
        monitor.journal_budget = len(lines[0])
        self.assertEqual(monitor.journal(str(executable)), 1)
        self.assertEqual(monitor._load("journal")["cursor"], "0")
        self.assertEqual(json.loads((monitor.app / "journal.log").read_text())["message"], "A" * 10)

    def test_journal_utf8_and_oversize_keep_both_neighbors_deliverable(self):
        from tests.python.test_backfill import Archive

        monitor = Monitor(self.root, self.root / "logs")
        executable = self.root / "journalctl"
        executable.write_text('#!/bin/sh\ncat "$0.json"\n')
        executable.chmod(0o700)
        cjk = "经" * 370000
        big = "x" * (MAX_RECORD_BYTES + 4096) + " token=test-secret"
        entries = [("before", "one"), ("unicode", cjk), ("large", big), ("after", "last")]
        with executable.with_suffix(".json").open("w", encoding="utf8") as data:
            for cursor, message in entries:
                print(json.dumps({"__CURSOR": cursor, "MESSAGE": message}, ensure_ascii=False), file=data)
        monitor.collect_journal(str(executable))
        self.assertTrue(monitor.journal_state["healthy"])
        self.assertEqual(monitor.journal_state["records"], 4)
        self.assertEqual(monitor._load("journal")["cursor"], "after")
        with (monitor.app / "journal.log").open("rb") as spool:
            self.assertTrue(all(len(line) <= MAX_RECORD_BYTES for line in spool))

        sink = Archive()
        shipper = Shipper(sink, self.root / "logs", self.root, rotate_mib=1)
        for _ in range(10):
            status = shipper.tick()
            if not status["pending_files"]:
                break
        self.assertTrue(status["healthy"], status)
        self.assertEqual(status["active_bytes"] + status["pending_bytes"], 0)
        records = [entry["record"] for entry in sink.records()]
        regular = [r for r in records if r["event"] == "service_journal"]
        self.assertEqual([r["cursor"] for r in regular], ["before", "unicode", "after"])
        self.assertEqual(regular[1]["message"], cjk)
        parts = [r for r in records if r["event"] == "service_journal_fragment"]
        self.assertGreater(len(parts), 1)
        self.assertEqual([r["part"] for r in parts], list(range(1, len(parts) + 1)))
        body = base64.urlsafe_b64decode("".join(r["data"] for r in parts) + "===")
        self.assertTrue(all(r["parts"] == len(parts) and r["sha256"] == hashlib.sha256(body).hexdigest()
                            for r in parts))
        self.assertNotIn(b"test-secret", body)
        self.assertEqual(json.loads(body)["message"], big.replace("test-secret", "[REDACTED]"))

    def test_journal_interruption_keeps_old_cursor_and_separates_replay(self):
        monitor = Monitor(self.root, self.root / "logs")
        monitor.app.mkdir(parents=True)
        spool = monitor.app / "journal.log"
        spool.write_bytes(b'{"event":"partial')
        executable = self.root / "journalctl"
        executable.write_text('#!/bin/sh\necho \'{"__CURSOR":"new","MESSAGE":"next"}\'\n')
        executable.chmod(0o700)
        with patch("getbible_telemetry.monitor._sync_dir", side_effect=OSError):
            monitor.collect_journal(str(executable))
        self.assertFalse(monitor.journal_state["healthy"])
        self.assertFalse((self.root / "journal.json").exists())
        monitor.collect_journal(str(executable))
        self.assertEqual(monitor._load("journal")["cursor"], "new")
        replay = spool.read_text().splitlines()[1:]
        self.assertEqual([json.loads(line)["cursor"] for line in replay], ["new", "new"])

    def test_failed_journal_keeps_position_and_reports_collection_separately(self):
        monitor = Monitor(self.root, self.root / "logs")
        executable = self.root / "journalctl"
        executable.write_text("#!/bin/sh\nexit 1\n")
        executable.chmod(0o700)
        for n in range(1, 4):
            monitor.collect_journal(str(executable))
            monitor.next_sample = float("inf")
            status = {"healthy": True, "errors": []}
            monitor(status)
            self.assertTrue(status["delivery_healthy"])
            self.assertFalse(status["healthy"])
            self.assertEqual(status["errors"], ["journal_collection_failed"])
            self.assertEqual(status["journal"]["failures"], n)
            self.assertFalse((self.root / "journal.json").exists())

        previous = dict(cursor="saved", stamp=1)
        (self.root / "journal.json").write_text(json.dumps(previous))
        monitor.collect_journal(str(executable))
        self.assertEqual(monitor._load("journal"), previous)

        def script(cursors, code):
            lines = [json.dumps({"__CURSOR": c, "MESSAGE": c}) for c in cursors]
            executable.write_text("#!/bin/sh\ncat <<'END'\n" + "\n".join(lines) + "\nEND\nexit " + str(code) + "\n")
            monitor.collect_journal(str(executable))

        script(["saved", "next"], 1)
        self.assertFalse(monitor.journal_state["healthy"])
        self.assertEqual(monitor._load("journal"), previous)
        script(["next"], 0)
        self.assertEqual(monitor.journal_state["error"], "journal_cursor_gap")
        self.assertEqual(monitor._load("journal"), previous)
        script(["saved", "next"], 0)
        self.assertTrue(monitor.journal_state["healthy"])
        self.assertEqual(monitor.journal_state["records"], 1)
        self.assertEqual(monitor._load("journal")["cursor"], "next")
        self.assertEqual(json.loads((monitor.app / "journal.log").read_text())["message"], "next")

    def test_busy_uploader_cannot_hide_overdue_queue_or_journal_failure(self):
        monitor = Monitor(self.root, self.root / "logs")
        state = {"budgeted_spool_bytes": 12, "oldest_pending_age_seconds": 401,
                 "problems": {"journal": "journal_collection_failed"}}
        with patch.object(monitor, "_notify") as notify:
            for now in (500, 561):
                monitor.health({}, dict(state, heartbeat=now, last_success=now), now=now)
        self.assertEqual({c.args[1] for c in notify.call_args_list}, {
            "getBible capacity: rustfs_oldest", "getBible capacity: journal_collection"})

    def image_fixture(self):
        root = self.root / "var"
        self.incidents = ServiceIncidents(root / "shipper/service-alerts")
        state = root / "state/image-update.conf"
        state.parent.mkdir(parents=True)
        unit = "getbible-image-update.service"
        values = {**observation(result="exit-code", code="1", status="1"), "Id": unit,
                  "InvocationID": "failure-one", "ExecMainExitTimestamp": "Sat 2026-01-31 08:15:00 UTC"}
        state.write_text("DESIRED_VERSION=2.0.0\nAPPLIED_VERSION=1.0.0\nSTATUS=failed\n"
                         "PENDING_TARGET=runtime/query.example.test/v3\n")
        return state, unit, values

    def test_manual_repair_resolves_only_the_confirmed_failed_image_execution(self):
        path, unit, values = self.image_fixture()
        state, event = self.observe(values, unit=unit)
        self.assertEqual(event, "onset")
        self.assertIn("runtime/query.example.test/v3", state["message"])
        self.assertIn("2026-01-31 08:15:00", state["message"])
        self.assertIn("getbible update --plan", state["message"])
        path.write_text("DESIRED_VERSION=2.0.0\nAPPLIED_VERSION=2.0.0\nSTATUS=current\n"
                        "MANUAL_REPAIR=boot-one:100000000\nLAST_ERROR=\n")
        collector = Monitor(self.incidents.directory.parent, self.root)
        with patch.object(collector, "_notify") as notify:
            for now in (151, 206, 87000):
                sample = {"available": True, "sampled_at": now, "boot_id": "boot-one",
                          "monotonic": now, "conditions": {"service:" + unit: {
                              "unhealthy": True, "unit_state": values}}}
                collector.health({"services": sample}, {}, now=now)
            notify.assert_called_once()
            self.assertIn("manual", notify.call_args.args[2].lower())
            self.assertIn("systemd", notify.call_args.args[2])
        self.assertFalse(self.incidents.snapshot()[unit]["active"])
        path.write_text("STATUS=updating\n")
        self.assertIsNone(self.observe(values, now=87050, unit=unit)[1])
        newer = {**values, "ExecMainExitTimestampMonotonic": "87100000000", "InvocationID": "failure-two"}
        self.assertEqual(self.observe(newer, now=87101, unit=unit)[1], "onset")
        self.assertTrue(self.observe(values, now=87102, unit=unit)[0]["active"])

    def test_missing_or_incompatible_image_evidence_keeps_failure_visible(self):
        path, unit, values = self.image_fixture()
        self.observe(values, unit=unit)
        confirmed = "DESIRED_VERSION=2.0.0\nAPPLIED_VERSION=2.0.0\nSTATUS=current\nMANUAL_REPAIR=boot-one:100000000\nLAST_ERROR=\n"
        for key, replacement in (("current", "updating"), ("current", "partial"), ("current", "failed"),
                                 ("APPLIED_VERSION=2", "APPLIED_VERSION=1"), ("LAST_ERROR=", "LAST_ERROR=failed"),
                                 ("boot-one", "different-boot"), ("100000000", "0"), ("100000000", "99999999"),
                                 ("MANUAL_REPAIR", "MISSING")):
            with self.subTest(key=key, replacement=replacement):
                path.write_text(confirmed.replace(key, replacement))
                self.assertTrue(self.observe(values, now=151, unit=unit)[0]["active"])
        path.write_text(confirmed)
        for changes in ({"LoadState": "not-found"}, {"ExecMainExitTimestampMonotonic": "0"},
                        {"Result": "start-limit-hit"}, {"InvocationID": "later-invocation"},
                        {"ExecMainStatus": "0"}, {"Type": "exec"}):
            self.assertTrue(self.observe({**values, **changes}, now=155, unit=unit)[0]["active"])
        path.unlink()
        self.assertEqual(self.observe(values, now=90000, unit=unit)[1], "reminder")

    def test_immediate_failure_and_reminders_survive_new_process_state(self):
        state, event = self.observe(observation())
        self.assertEqual(event, "onset")
        self.assertIn("result=timeout", state["message"])
        self.incidents = ServiceIncidents(self.root / "service-alerts")
        for now in (205, 310, 415, 1000, 8000):
            self.assertIsNone(self.observe(observation(exit_at=now), now=now)[1])
        self.assertEqual(self.observe(observation(exit_at=86501), now=86501)[1], "reminder")
        self.assertIsNone(self.observe(observation(exit_at=86606), now=86606)[1])

    def test_activating_success_default_is_not_recovery(self):
        self.observe(observation())
        for now in (130, 195, 1000):
            state, event = self.observe(observation(state="activating", result="success", code="0", status="0", exit_at=0), now=now)
            self.assertTrue(state["active"])
            self.assertIsNone(event)

    def test_reset_failed_is_not_successful_execution(self):
        self.observe(observation())
        for now in (130, 195):
            state, event = self.observe(observation(state="inactive", result="success", code="0", status="0"), now=now)
            self.assertTrue(state["active"])
            self.assertIsNone(event)

    def test_completed_oneshot_recovers_once_without_waiting_past_next_timer(self):
        self.observe(observation())
        success = observation(state="inactive", result="success", code="1", status="0", exit_at=160)
        state, event = self.observe(success, now=170)
        self.assertEqual(event, "recovered")
        self.assertFalse(state["active"])
        self.assertIsNone(self.observe(success, now=300)[1])

    def test_missing_sample_breaks_recovery_hold(self):
        self.observe(observation())
        success = observation(state="active", result="success", started_at=150)
        self.observe(success, now=160)
        self.observe(None, now=200)
        self.assertIsNone(self.observe(success, now=230)[1])
        self.assertEqual(self.observe(success, now=291)[1], "recovered")

    def test_new_boot_running_service_can_recover(self):
        self.observe(observation(exit_at=10000), now=10000)
        success = observation(state="active", result="success", started_at=10)
        self.incidents.observe(UNIT, success, now=11000, monotonic=20, boot="boot-two")
        self.assertEqual(self.incidents.observe(UNIT, success, now=11061, monotonic=81, boot="boot-two")[1], "recovered")

    def test_storage_partial_success_does_not_clear_incident(self):
        unit = "getbible-storage.service"
        self.observe(observation(), unit=unit)
        success = observation(state="inactive", result="success", code="1", status="0", exit_at=160)
        success["storage_usage"] = {"generated_at": 50, "completed_at": 90, "max_age_seconds": 900}
        for now in (170, 231):
            self.assertTrue(self.observe(success, unit=unit, now=now)[0]["active"])
        success["storage_usage"] = {"generated_at": 110, "completed_at": 220, "max_age_seconds": 900}
        self.assertEqual(self.observe(success, unit=unit, now=240)[1], "recovered")

    def test_old_or_missing_storage_snapshot_is_not_recovery(self):
        unit = "getbible-storage.service"
        self.observe(observation(), unit=unit)
        success = observation(state="inactive", result="success", code="1", status="0", exit_at=160)
        for now in (170, 231):
            self.assertIsNone(self.observe(success, unit=unit, now=now)[1])
        success["storage_usage"] = {"generated_at": 110, "completed_at": 160, "max_age_seconds": 120}
        for now in (300, 361):
            self.assertIsNone(self.observe(success, unit=unit, now=now)[1])

    def test_inspector_explicitly_checks_tracked_retry_and_completed_units(self):
        self.observe(observation())
        inspector = HealthInspector(incident_directory=self.incidents.directory)
        current = observation(state="activating", result="success", code="0", status="0", exit_at=0)
        def command(*args):
            if args[0] == "show":
                self.assertIn(UNIT, args)
                return "\n".join(f"{key}={value}" for key, value in current.items())
            return ""
        with patch.object(inspector, "_run", side_effect=command):
            sample = inspector.sample(now=200)
        values = sample["conditions"]["service:" + UNIT]["unit_state"]
        self.assertEqual(successful(values), 0)
        self.assertEqual(parse_units("Id=nginx.service\nResult=success\n\nId=not-managed.service\nResult=success"),
                         {"nginx.service": {"Id": "nginx.service", "Result": "success"}})

    def test_collector_deduplicates_onfailure_and_preserves_missing_unit(self):
        self.observe(observation())  # OnFailure already sent the immediate alert.
        collector = Monitor(self.root, self.root)
        with patch.object(collector, "_notify") as notify:
            for now in (110, 180, 250):
                collector.health({"services": {"available": True, "conditions": {}, "sampled_at": now,
                                               "boot_id": "boot-one", "monotonic": now}}, {}, now=now)
            self.assertEqual(notify.call_count, 0)
            alerts = collector._load("alerts")
            self.assertTrue(alerts["service:" + UNIT]["active"])

    def test_alert_template_uses_literal_unit_and_shared_incident_journal(self):
        template = ROOT / "src/systemd/getbible-alert@.service.tmpl"
        result = subprocess.run([sys.executable, str(ROOT / "src/bin/getbible-render"), str(template),
            "PYTHON=/usr/bin/python3", "MANAGEMENT_RELEASE=/opt/getbible/management/current",
            "VAR=/var/lib/getbible", "SYSTEMCTL=/usr/bin/systemctl"], capture_output=True, text=True, check=True)
        self.assertIn("service_alerts.py %i --directory /var/lib/getbible/shipper/service-alerts", result.stdout)
        self.assertNotIn('"Service failed: %I"', result.stdout)


    def test_onfailure_entry_point_reports_reason_once_without_database(self):
        details = "\n".join(f"{key}={value}" for key, value in observation().items())
        result = subprocess.CompletedProcess([], 0, stdout=details)
        with patch("sys.argv", ["service_alerts.py", UNIT, "--directory", str(self.incidents.directory)]), \
                patch("getbible_telemetry.service_alerts.subprocess.run", return_value=result) as run:
            main()
            self.assertEqual(run.call_count, 2)
            command = run.call_args.args[0]
            self.assertEqual(command[1:3], ["fail", "Service failed: " + UNIT])
            self.assertIn("result=timeout", command[3])
            main()
            self.assertEqual(run.call_count, 3)

    def test_stale_services_sample_cannot_clear_incident(self):
        self.observe(observation())
        collector = Monitor(self.root, self.root)
        sample = {"services": {"available": True, "sampled_at": 150, "boot_id": "boot-one",
            "conditions": {"service:" + UNIT: {"unhealthy": False,
                "unit_state": observation(state="inactive", result="success", code="1", status="0", exit_at=140)}}}}
        with patch.object(collector, "_notify") as notify:
            collector.health(sample, {}, now=300)
            self.assertEqual(notify.call_count, 0)
        self.assertTrue(self.incidents.snapshot()[UNIT]["active"])

    def test_cached_previous_invocation_cannot_clear_a_later_failure(self):
        self.observe({**observation(), "InvocationID": "failed-run"})
        old = {**observation(state="inactive", result="success", code="1", status="0", exit_at=50),
               "InvocationID": "previous-success"}
        state, event = self.incidents.observe(UNIT, old, now=120, monotonic=90, boot="boot-one")
        self.assertTrue(state["active"])
        self.assertIsNone(event)

    def test_failure_during_later_health_queries_cannot_be_cleared_by_earlier_success(self):
        self.observe({**observation(exit_at=30), "InvocationID": "first-failure"}, now=30)
        inspector = HealthInspector(incident_directory=self.incidents.directory)
        old = {**observation(state="inactive", result="success", code="1", status="0", exit_at=50),
               "InvocationID": "previous-success"}
        clock = 90

        def command(*args):
            nonlocal clock
            if args[0] == "show":
                return "\n".join(f"{key}={value}" for key, value in old.items())
            if args[0] == "list-timers":
                # OnFailure sees a new failed invocation after the inspector
                # has already read the previous successful execution.
                self.observe({**observation(), "InvocationID": "new-failure"}, now=100)
                clock = 110
            return ""

        with patch.object(inspector, "_run", side_effect=command), \
                patch("getbible_telemetry.health.time.monotonic", side_effect=lambda: clock), \
                patch("getbible_telemetry.health.boot_id", return_value="boot-one"):
            sample = inspector.sample(now=90)
        values = sample["conditions"]["service:" + UNIT]["unit_state"]
        state, event = self.incidents.observe(UNIT, values, now=120, monotonic=sample["monotonic"],
                                              boot=sample["boot_id"])
        self.assertTrue(state["active"])
        self.assertEqual(state["failure_invocation"], "new-failure")
        self.assertIsNone(event)

    def test_legacy_incident_requires_execution_after_import(self):
        old = observation(state="inactive", result="success", code="1", status="0", exit_at=50)
        state, event = self.observe(old, now=100, legacy={"active": True, "last_sent": 40})
        self.assertTrue(state["active"])
        self.assertIsNone(event)
        current = observation(state="inactive", result="success", code="1", status="0", exit_at=110)
        self.assertEqual(self.observe(current, now=120)[1], "recovered")

    def test_fast_restart_after_monitored_failure_is_recognized(self):
        self.observe({**observation(state="active", result="timeout", started_at=99, exit_at=0),
                      "InvocationID": "restarted", "failure_invocation": "failed-run"}, failed=True)
        current = {**observation(state="active", result="success", started_at=99), "InvocationID": "restarted"}
        self.assertIsNone(self.observe(current, now=110)[1])
        self.assertEqual(self.observe(current, now=171)[1], "recovered")


if __name__ == "__main__":
    unittest.main()
