"""Small operational snapshots and alerts. Traffic and metric records flow to the shipper."""
from __future__ import annotations

import base64
import hashlib
import json
import os
from pathlib import Path
import select
import subprocess
import sys
import time
from typing import Any
import uuid

from .capacity import GIB, CapacityTracker, finite, fresh, incident_update
from .health import HealthInspector
from .metrics import MetricsSampler
from .producer import emit_event
from .redaction import redact
from .service_alerts import ServiceIncidents, boot_id, recovery_message
from .settings import numeric_setting
from .shipper import _snapshot, _sync_dir
from .spools import MAX_RECORD_BYTES


class JournalGap(ValueError):
    """A saved position is no longer present. Never silently reset it."""


def _journal_lines(record):
    """Redact before splitting so a credential cannot straddle two parts."""
    def serialize(value):
        return json.dumps(value, ensure_ascii=False, separators=(",", ":")).encode("utf8", "backslashreplace")

    clean = redact(record)
    body = serialize(clean)
    if len(body) + 1 <= MAX_RECORD_BYTES:
        yield body + b"\n"
        return

    # Leave half the limit for framing. Only the last chunk can need padding.
    # Unpadded base64url avoids credential syntax on a second redaction pass.
    step = 3 * (MAX_RECORD_BYTES // 8)
    header = dict(time=clean["time"], event="service_journal_fragment", cursor=clean["cursor"],
                  sha256=hashlib.sha256(body).hexdigest(), parts=(len(body) + step - 1) // step)
    for index, start in enumerate(range(0, len(body), step), 1):
        data = base64.urlsafe_b64encode(body[start:start + step]).rstrip(b"=").decode("ascii")
        line = serialize(dict(header, part=index, data=data)) + b"\n"
        if len(line) > MAX_RECORD_BYTES:
            raise ValueError("Oversize journal fragment metadata")
        yield line


class Monitor:
    def __init__(self, root, logs, env=None, notify="/usr/local/lib/getbible/getbible-notify"):
        self.root = Path(root)
        self.app = Path(logs) / "management/app"
        self.notify = notify
        self._alert_processes = []
        self.batch_size, self.max_line_bytes = 250, 2**23
        self.journal_budget = 4 * 2**20
        self._service_incidents = ServiceIncidents(self.root / "service-alerts")
        self.inspector = HealthInspector(incident_directory=self._service_incidents.directory,
                                         storage_directory=self.root.parent / "storage")
        self.capacity = CapacityTracker(self.root)
        self.metrics = MetricsSampler(disks=[str(logs), str(self.root)])
        self.instance = uuid.uuid4().hex
        self.next_sample = 0
        self.journal_state = {"healthy": False, "error": "no_sample"}
        defaults = dict(ALERT_COOLDOWN_SECONDS=900, ALERT_REMINDER_SECONDS=86400,
                        ALERT_HOLD_SECONDS=60, ALERT_SYNC_GRACE_SECONDS=3600,
                        ALERT_CPU_PERCENT=95, ALERT_MEMORY_PERCENT=90,
                        ALERT_MEMORY_PRESSURE_PERCENT=10, ALERT_DISK_PERCENT=90, RUSTFS_SPOOL_ALERT_GIB=1)
        self.alert_settings = {k: numeric_setting(k, (env or {}).get("GETBIBLE_" + k, v))
                               for k, v in defaults.items()}
        self.spool_max_bytes = self.alert_settings["RUSTFS_SPOOL_ALERT_GIB"] * GIB

    def _load(self, name):
        try:
            return json.loads((self.root / (name+".json")).read_text())
        except FileNotFoundError:
            return {}

    def __call__(self, status):
        sample_due = time.monotonic() >= self.next_sample
        if sample_due:
            self.next_sample = time.monotonic() + 5
            self.collect_journal()
        status["journal"] = self.journal_state
        status["delivery_healthy"] = status["healthy"]
        problems = {"delivery": status["errors"]} if status["errors"] else {}
        if not self.journal_state["healthy"]:
            problems["journal"] = self.journal_state["error"]
            status["errors"] = [*status["errors"], self.journal_state["error"]]
            status["healthy"] = False
        if not sample_due:
            return
        try:
            sample = self.metrics.sample()
            sample["services"] = self.inspector.current(grace_seconds=self.alert_settings["ALERT_SYNC_GRACE_SECONDS"])
            pending = status["pending_bytes"]
            usage = pending + status["active_bytes"] if "spool_scan_failed" not in status["errors"] else None
            spool = dict(status, unread_bytes=pending, unread_files=status["pending_files"],
                         rotated_spool_bytes=pending, budgeted_spool_bytes=usage,
                         retained_archive_bytes=status["legacy_bytes"], consumed_rotated_bytes=0,
                         spool_max_bytes=self.spool_max_bytes, collector_instance=self.instance,
                         committed_bytes=status["uploaded_bytes"], compressed_pending_bytes=0,
                         committed_records=status["uploaded_files"], problems=problems)
            self.health(sample, spool)
            self.capacity.observe(sample, spool)
            self.app.mkdir(mode=0o750, parents=True, exist_ok=True)
            emit_event("metrics", dict(sample, delivery=status), path=str(self.app / "metrics.log"))
        except (OSError, ValueError, TypeError, subprocess.SubprocessError) as exc:
            print("Operational sampling failed:", type(exc).__name__, file=sys.stderr, flush=True)

    def collect_journal(self, executable="/usr/bin/journalctl"):
        try:
            self.app.mkdir(mode=0o750, parents=True, exist_ok=True)
            records = self.journal(executable)
        except (OSError, ValueError, TypeError, subprocess.SubprocessError) as exc:
            error = "journal_cursor_gap" if isinstance(exc, JournalGap) else "journal_collection_failed"
            self.journal_state = dict(healthy=False, error=error, sampled_at=time.time(),
                                      failures=self.journal_state.get("failures", 0) + 1)
        else:
            self.journal_state = dict(healthy=True, records=records, failures=0, sampled_at=time.time())

    def journal(self, executable: str = "/usr/bin/journalctl") -> int:
        """Commit a bounded batch only after a clean exit or a deliberate read limit."""
        previous = self._load("journal")
        cursor = previous.get("cursor")
        args = [executable, "--no-pager", "--output=json", "--all", "--unit=getbible-*",
                "--output-fields=MESSAGE,_SYSTEMD_UNIT,PRIORITY,_BOOT_ID,_PID"]
        if cursor:
            # --after-cursor may seek past a vacuumed position without a warning.
            # Read the checkpoint itself first and require an exact match.
            args += ["--cursor", cursor]
        elif previous.get("stamp"):
            args += ["--since", "@" + str(int(previous["stamp"]))]
        proc = subprocess.Popen(args, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
        entries = []
        size = 0
        pending = bytearray()
        deadline = time.monotonic() + 2
        try:
            assert proc.stdout is not None
            while len(entries) < self.batch_size and size < self.journal_budget:
                ready, _, _ = select.select([proc.stdout], [], [], max(0, deadline - time.monotonic()))
                if not ready or time.monotonic() >= deadline:
                    if entries:
                        break
                    raise subprocess.TimeoutExpired(executable, 2)
                data = os.read(proc.stdout.fileno(), 65536)
                if not data:
                    # poll() can still return None after EOF. Wait for the actual exit.
                    if proc.wait(timeout=2) or pending:
                        raise OSError("Journal read failed")
                    if cursor:
                        raise JournalGap("Journal checkpoint unavailable")
                    break
                pending.extend(data)
                while b"\n" in pending and len(entries) < self.batch_size and size < self.journal_budget:
                    line, _, pending = pending.partition(b"\n")
                    if len(line) > self.max_line_bytes:
                        raise ValueError("Oversize service journal entry")
                    entry = json.loads(line)
                    if not isinstance(entry, dict) or not entry.get("__CURSOR"):
                        raise ValueError("Journal entry missing cursor")
                    if cursor:
                        if entry["__CURSOR"] != cursor:
                            raise JournalGap("Journal checkpoint unavailable")
                        cursor = None
                        continue
                    size += len(line)
                    entries.append(entry)
                if len(pending) > self.max_line_bytes:
                    raise ValueError("Oversize service journal entry")
        finally:
            if proc.poll() is None:
                proc.terminate()
            try:
                proc.wait(timeout=2)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait()
            if proc.stdout:
                proc.stdout.close()
        # Persist the cursor only after the buffered entries have reached disk.
        if entries:
            with (self.app / "journal.log").open("a+b") as stream:
                # Separate any partial tail after an interrupted write from
                # the replay. The cursor still points before the failed batch.
                if stream.tell():
                    stream.seek(-1, os.SEEK_END)
                    if stream.read(1) != b"\n":
                        stream.write(b"\n")
                for entry in entries:
                    stamp = int(entry.get("__REALTIME_TIMESTAMP", 0)) / 1_000_000
                    message = entry.get("MESSAGE", "")
                    if isinstance(message, list):
                        message = bytes(message).decode("utf-8", "replace")
                    record = {"time": stamp, "event": "service_journal", "unit": entry.get("_SYSTEMD_UNIT", ""),
                              "message": message, "priority": entry.get("PRIORITY"), "cursor": entry["__CURSOR"],
                              "boot_id": entry.get("_BOOT_ID"), "pid": entry.get("_PID")}
                    stream.writelines(_journal_lines(record))
                stream.flush()
                os.fsync(stream.fileno())
            _sync_dir(self.app)
            _snapshot(self.root / "journal.json", {"cursor": entries[-1]["__CURSOR"], "stamp": stamp}, durable=True)
        return len(entries)

    def _notify(self, level: str, title: str, body: str) -> None:
        self._alert_processes = [proc for proc in self._alert_processes if proc.poll() is None]
        if not os.access(self.notify, os.X_OK) or len(self._alert_processes) >= 4:
            return
        try:
            self._alert_processes.append(subprocess.Popen([self.notify, level, title, body],
                                         stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                                         stderr=subprocess.DEVNULL, close_fds=True))
        except OSError:
            pass

    def health(self, sample: dict[str, Any], state: dict[str, Any], *, now: float | None = None) -> None:
        now = time.time() if now is None else now
        alerts = self._load("alerts")
        memory = sample.get("memory", {}).get("used_fraction")
        cpu = sample.get("cpu", {}).get("used_fraction")
        pressure = (sample.get("pressure", {}).get("memory") or {}).get("full") or {}
        disks = [finite(d.get("used_fraction")) for d in sample.get("disks", [])]
        disk = max(disks) if disks and None not in disks else None
        usage = finite(state.get("budgeted_spool_bytes", state.get("spool_bytes")))
        allowance = finite(state.get("spool_max_bytes", self.spool_max_bytes))
        heartbeat = finite(state.get("heartbeat"))
        previous_heartbeat = alerts.get("telemetry_spool", {}).get("heartbeat")
        if not fresh(heartbeat, now) or heartbeat == previous_heartbeat or not allowance:
            usage = None
        details = ""
        if usage is not None:
            def count(field: str) -> str:
                value = finite(state.get(field))
                return f"{value:,.0f}" if value is not None else "unknown"

            details = (f"RustFS queue {usage/GIB:.2f} GiB of {allowance/GIB:.2f} GiB alert threshold. "
                       f"Pending files {count('unread_files')}. Inspect getbible logs status and disk space.")
        conditions = {
            "memory": (memory, self.alert_settings["ALERT_MEMORY_PERCENT"] / 100, "Memory exceeds its configured threshold."),
            "cpu": (cpu, self.alert_settings["ALERT_CPU_PERCENT"] / 100, "CPU demand exceeds its configured threshold."),
            "memory_pressure": (pressure.get("avg10"), self.alert_settings["ALERT_MEMORY_PRESSURE_PERCENT"], "Memory pressure is stalling work; inspect caches and concurrency."),
            "disk": (disk, self.alert_settings["ALERT_DISK_PERCENT"] / 100, "The data filesystem exceeds its usage threshold."),
            "telemetry_spool": (usage, allowance, details),
            "rustfs_delivery": (int(bool(state["problems"].get("delivery"))) if "problems" in state else None, 1,
                                "Log uploads are impaired. Inspect getbible logs status and free space."),
            "journal_collection": (int("journal" in state["problems"]) if "problems" in state else None, 1,
                                   "Service journal collection failed. Inspect getbible logs status and the saved cursor."),
            "rustfs_oldest": (state.get("oldest_pending_age_seconds") or 0 if usage is not None else None, 300,
                              "A log segment has been pending for five minutes. Inspect the oldest queued file."),
        }
        services = sample.get("services", {})
        fresh_services = services.get("available") and 0 <= now - services.get("sampled_at", now) <= 90
        if fresh_services:
            for key, condition in services.get("conditions", {}).items():
                if key.startswith("sync:"):
                    conditions[key] = (int(condition["unhealthy"]), 1, condition["message"])
        # Share OnFailure's durable incident instead of sending a second alert
        # through the generic capacity path. Absence from list-units --failed
        # means retrying or unknown, never proof of a successful execution.
        try:
            incidents = self._service_incidents.snapshot()
            service_keys = {key for key in alerts if key.startswith("service:")}
            service_keys.update("service:" + unit for unit in incidents)
            if fresh_services:
                service_keys.update(key for key in services.get("conditions", {}) if key.startswith("service:"))
            for key in sorted(service_keys):
                unit = key.removeprefix("service:")
                condition = services.get("conditions", {}).get(key, {}) if fresh_services else {}
                values = condition.get("unit_state")
                current, event = self._service_incidents.observe(
                    unit, values, failed=bool(condition.get("unhealthy")), now=now,
                    monotonic=services.get("monotonic", time.monotonic()), boot=services.get("boot_id") or boot_id(),
                    hold=self.alert_settings["ALERT_HOLD_SECONDS"], cooldown=self.alert_settings["ALERT_COOLDOWN_SECONDS"],
                    reminder=self.alert_settings["ALERT_REMINDER_SECONDS"], legacy=alerts.get(key))
                alerts[key] = current
                if event == "recovered":
                    self._notify("info", "getBible recovered: " + key, recovery_message(current))
                elif event:
                    self._notify("fail", "Service failed: " + unit, current["message"]
                                 + (" Persistent incident reminder." if event == "reminder" else ""))
        except (OSError, ValueError, TypeError):
            print("Cannot update service incident state", file=sys.stderr, flush=True)
        for key, (value, threshold, message) in conditions.items():
            if finite(value) is None:
                if key in alerts:
                    alerts[key]["clear_since"] = None
                continue  # Missing sensors are not evidence of recovery.
            previous = alerts.setdefault(key, {})
            if key == "telemetry_spool":
                previous["heartbeat"] = heartbeat
            event = incident_update(previous, value, threshold, now=now,
                                    hold=self.alert_settings["ALERT_HOLD_SECONDS"],
                                    cooldown=self.alert_settings["ALERT_COOLDOWN_SECONDS"],
                                    reminder=self.alert_settings["ALERT_REMINDER_SECONDS"])
            if event:
                if event == "recovered":
                    self._notify("info", "getBible recovered: " + key, "The previously reported condition has cleared.")
                else:
                    self._notify("warn", "getBible capacity: " + key,
                                 message + (" Persistent incident reminder." if event == "reminder" else ""))
        _snapshot(self.root / "alerts.json", alerts)
