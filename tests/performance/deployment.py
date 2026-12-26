"""Measure the existing disposable acceptance workload. Keep CLI stdout intact.

The acceptance harness supplies the command and owns the disposable installation.
Never read request logs, environment variables or command lines for reporting.
"""
import json
from pathlib import Path
import shutil
import subprocess
import sys
import time


def number(path):
    try:
        return int(path.read_text())
    except (OSError, ValueError):
        return None


def counters(path):
    try:
        return {k: int(v) for k, v in (line.split() for line in path.read_text().splitlines())}
    except (OSError, ValueError):
        return {}


def pressure(path):
    try:
        for line in path.read_text().splitlines():
            if line.startswith("full "):
                return int(line.rsplit("total=", 1)[1])
    except (OSError, ValueError, IndexError):
        pass
    return None


def snapshot(group):
    cpu = counters(group / "cpu.stat")
    events = counters(group / "memory.events")
    return {"memory_bytes": number(group / "memory.current"),
            "cpu_usec": cpu.get("usage_usec"), "throttled_usec": cpu.get("throttled_usec"),
            "oom_kill": events.get("oom_kill"), "oom": events.get("oom"),
            "memory_full_usec": pressure(group / "memory.pressure")}


def service_kind(name):
    if not name.endswith(".service"):
        return None
    for kind in ("query", "search", "mcp", "dashboard", "admin", "telemetry", "storage"):
        if name.startswith(("getbible-" + kind + "-", "getbible-" + kind + ".")):
            return kind
    return "nginx" if name == "nginx.service" else None


def workers(group):
    # Count direct children of gunicorn masters inside this service only.
    try:
        pids = (group / "cgroup.procs").read_text().split()
        parents = {}
        for pid in pids:
            proc = Path("/proc") / pid
            if "gunicorn" in (proc / "comm").read_text():
                parents[pid] = (proc / "stat").read_text().rsplit(")", 1)[1].split()[1]
        return sum(parent in parents for parent in parents.values())
    except (OSError, IndexError):
        return None


def allocated(path):
    if not path.is_dir():
        return None
    try:
        return int(subprocess.check_output(["du", "-s", "-B1", str(path)], timeout=30,
                                           stderr=subprocess.DEVNULL).split()[0])
    except (OSError, subprocess.SubprocessError, ValueError, IndexError):
        return None


def disk():
    paths = {"interpreters": "/usr/share/getbible/runtime/python", "wheels": "/usr/share/getbible/runtime/wheels",
             "runtime_including_retained": "/opt/getbible", "cache": "/var/cache/getbible",
             "nginx_cache": "/var/cache/nginx/getbible", "telemetry": "/var/lib/getbible/telemetry",
             "logs_including_spools": "/var/log/getbible", "backups": "/var/backups/getbible",
             "published_and_sources": "/srv/getbible"}
    sizes = {k: allocated(Path(v)) for k, v in paths.items()}
    logs = Path(paths["logs_including_spools"])
    try:
        sizes["spools_subset"] = (sum(p.lstat().st_blocks * 512 for p in logs.glob("*/archive/*.spool"))
                                  if logs.is_dir() else None)
    except OSError:
        sizes["spools_subset"] = None
    root = Path(paths["backups"])
    sizes["backup_filesystem_free"] = shutil.disk_usage(root).free if root.is_dir() else None
    return sizes


class Sampler:
    def __init__(self, base):
        self.base = base
        self.first, self.last, self.peaks = {}, {}, {}
        self.samples = 0

    def sample(self):
        self.samples += 1
        current = {"aggregate": snapshot(self.base)}
        groups = self.base / "system.slice"
        for group in groups.glob("*.service"):
            kind = service_kind(group.name)
            if not kind:
                continue
            sample = snapshot(group)
            if sample["memory_bytes"] is None:
                continue
            entry = current.setdefault(kind, {"services": 0})
            entry["services"] += 1
            if kind in {"query", "search", "mcp"}:
                sample["workers"] = workers(group)
            for key, value in sample.items():
                if value is not None:
                    entry[key] = entry.get(key, 0) + value
        for name, metrics in current.items():
            self.first.setdefault(name, metrics)
            self.last[name] = metrics
            for key in ("memory_bytes", "workers", "services"):
                value = metrics.get(key)
                if value is not None:
                    peak = self.peaks.setdefault(name, {})
                    peak[key] = max(value, peak.get(key, 0))


def main():
    stage = sys.argv[1]
    sampler = Sampler(Path("/sys/fs/cgroup"))
    start = time.monotonic()
    sampler.sample()
    if len(sys.argv) > 2:
        # The existing manager invocation, exactly once. Wait through its exit.
        with subprocess.Popen(sys.argv[2:], stdin=subprocess.DEVNULL) as child:
            while True:
                try:
                    result = child.wait(timeout=.25)
                    break
                except subprocess.TimeoutExpired:
                    sampler.sample()
    else:
        result = 0
    for _ in range(4):
        time.sleep(.25)
        sampler.sample()
    print("disposable-resource-sample " + json.dumps({
        "stage": stage, "seconds": round(time.monotonic() - start, 3), "samples": sampler.samples,
        "first": sampler.first, "last_observed": sampler.last, "sampled_peaks": sampler.peaks,
        "allocated_bytes": disk(),
    }, sort_keys=True), file=sys.stderr, flush=True)
    return result


if __name__ == "__main__":
    sys.exit(main())
