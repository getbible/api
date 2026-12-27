"""Exercise the disposable Compose fixture during real worker replacement.

The outer deployment sampler measures the whole cgroup. Keep stdout exclusively
for the manager's JSON. No credentials, request bodies or IDs enter the log.
"""
from concurrent.futures import ThreadPoolExecutor
from http.client import HTTPConnection
import json
import math
import os
from pathlib import Path
import re
import shutil
import sqlite3
import subprocess
import sys
import threading
import time

APPS = Path("/opt/getbible/management/current/apps")
DB = "/var/lib/getbible/telemetry/traffic.sqlite3"
LOGS = "/var/log/getbible"
ROUTES = (("query.example.test", "/v2/test/Ge1:1"),
          ("search.example.test", "/v2/test/beginning"),
          ("static.example.test", "/v2/test/1/1.json"))
READINESS = tuple((host, "/readyz") for host, _ in ROUTES[:2])
READER = """
import sys
sys.path[:0] = sys.argv[1:3]
from getbible_dashboard.analytics import Analytics
report = Analytics(sys.argv[3]).report("overview", {})
if report["calls"] < 1 or report["unique_ips"] < 1:
    raise RuntimeError("missing pre-existing fixture traffic")
"""


def request(host, path):
    connection = HTTPConnection("127.0.0.1", 80, timeout=8)
    try:
        connection.request("GET", path, headers={"Host": host})
        response = connection.getresponse()
        identifier = response.getheader("X-Request-ID", "")
        body = response.read()
        if path == "/readyz":
            # Health checks bypass proxy_cache and are excluded from access logs.
            if response.status != 200 or json.loads(body).get("status") != "ready":
                raise RuntimeError(f"Unexpected {host} readiness (HTTP {response.status})")
            return None
        if response.status != 200 or not body or not re.fullmatch("[0-9a-f]{32}", identifier):
            raise RuntimeError(f"Unexpected {host} response (HTTP {response.status})")
        return host, identifier
    finally:
        connection.close()


def report():
    subprocess.run(["runuser", "-u", "getbible-dashboard", "--", "/usr/bin/python3", "-IB", "-c",
                    READER, str(APPS / "dashboard"), str(APPS / "telemetry"), DB],
                   check=True, timeout=20, stdin=subprocess.DEVNULL)


def rotate():
    # Use the installed rotator with a low threshold only in this process.
    sys.path.insert(0, str(APPS / "telemetry"))
    from getbible_telemetry import TelemetryStore
    from getbible_telemetry.collector import Collector, read_settings
    # PR images run the previous signed package. Match the running systemd
    # service, which receives the resolved snapshot rather than Compose's
    # empty optional environment entries from exec.
    settings = read_settings("/run/getbible/telemetry.env")
    for key, value in settings.items():
        os.environ["GETBIBLE_" + key] = str(value)
    access = [Path(LOGS) / host / "access.log" for host, _ in ROUTES]
    previous = {path: path.stat().st_ino for path in access}
    with TelemetryStore(DB) as store:
        count = Collector(store, LOGS, rotate_bytes=1024).rotate()
        if store.db.execute("SELECT 1 FROM metadata WHERE key='nginx_reopen_failed'").fetchone():
            raise RuntimeError("nginx log reopen failed")
    if any(path.stat().st_ino == inode for path, inode in previous.items()):
        raise RuntimeError("an active access log did not rotate")
    return count


def verify_ingestion(sent):
    # Allow the normal collector to finish the reopened files and old spools.
    deadline = time.monotonic() + 45
    with sqlite3.connect(f"file:{DB}?mode=ro", uri=True) as db:
        while True:
            seen = set(db.execute("SELECT endpoint,request_id FROM requests WHERE edge_json IS NOT NULL"))
            missing = sent - seen
            if not missing or time.monotonic() >= deadline:
                return len(missing)
            time.sleep(.5)


def timings(samples):
    return {"count": len(samples), "p95_ms": round(sorted(samples)[math.ceil(.95 * len(samples)) - 1] * 1000, 2)
            if samples else None}


def main():
    if (os.getenv("GB_CI_DISPOSABLE_HOST") != "1" or sys.argv[1:4] != ["getbible", "resources", "realign"]
            or not all((Path(LOGS) / host).is_dir() for host, _ in ROUTES)):
        raise SystemExit("Requires the disposable Docker alignment fixture")
    os.umask(0o027)
    stopped = threading.Event()
    sent, errors, http, reports = set(), [], [], []
    readiness = []
    free = shutil.disk_usage(LOGS).free

    def traffic():
        while not stopped.is_set():
            for host, path in ROUTES + READINESS:
                tick = time.monotonic()
                try:
                    identity = request(host, path)
                    if identity:
                        sent.add(identity)
                except Exception as exc:
                    errors.append(f"{host} {type(exc).__name__}")
                    print(f"Fixture request failed for {host}: {exc}", file=sys.stderr)
                samples = readiness if path == "/readyz" else http
                samples.append(time.monotonic() - tick)
            stopped.wait(.5)

    def dashboards():
        while not stopped.is_set():
            tick = time.monotonic()
            report()
            reports.append(time.monotonic() - tick)
            stopped.wait(.75)

    # Verify permissions and warm each log before changing any workers.
    report()
    for _ in range(4):
        for host, path in ROUTES:
            sent.add(request(host, path))
    # Buffered logs flush every second. Begin the transaction only once
    # every vhost has enough real traffic to exercise rotation.
    deadline = time.monotonic() + 8
    while not all((Path(LOGS) / host / "access.log").stat().st_size >= 1024 for host, _ in ROUTES):
        if time.monotonic() > deadline:
            raise RuntimeError("fixture access logs did not flush")
        time.sleep(.25)
    with ThreadPoolExecutor(max_workers=2) as pool:
        requests = pool.submit(traffic)
        dashboard = pool.submit(dashboards)
        try:
            with subprocess.Popen(sys.argv[1:], stdin=subprocess.DEVNULL) as manager:
                time.sleep(.75)
                rotated = rotate()
                if manager.poll() is not None:
                    raise RuntimeError("manager exited before concurrent rotation")
                result = manager.wait()
        finally:
            stopped.set()
        requests.result()
        dashboard.result()

    report()
    missing = verify_ingestion(sent)
    if not all((Path(LOGS) / host / "access.log").stat().st_size for host, _ in ROUTES):
        raise RuntimeError("nginx did not write all replacement logs")
    print("disposable-overlap " + json.dumps({
        "http": timings(http), "uncached_readiness": timings(readiness), "http_errors": len(errors),
        "dashboard_including_startup": timings(reports),
        "rotated": rotated, "sent_unique": len(sent), "missing_after_collection": missing,
        "log_free_bytes_before": free, "log_free_bytes_after": shutil.disk_usage(LOGS).free,
    }, sort_keys=True), file=sys.stderr, flush=True)
    if errors or missing or not reports or not http:
        raise SystemExit("Concurrent request, reporting or ingestion check failed")
    return result


if __name__ == "__main__":
    sys.exit(main())
