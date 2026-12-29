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
import subprocess
import sys
import threading
import time

LOGS = "/var/log/getbible"
ROUTES = (("query.example.test", "/v2/test/Ge1:1"),
          ("search.example.test", "/v2/test/beginning"),
          ("static.example.test", "/v2/test/1/1.json"))
READINESS = tuple((host, "/readyz") for host, _ in ROUTES[:2])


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


def verify_spools(sent):
    # The disposable profile has no remote credentials. Check that each origin
    # request reached one of the retained raw files, even during rotation.
    deadline = time.monotonic() + 15
    while True:
        seen = set()
        for host, _ in ROUTES:
            folder = Path(LOGS) / host
            for path in (folder / "access.log", *(folder / "archive").glob("access.log-*.spool")):
                try:
                    with path.open() as stream:
                        for line in stream:
                            if line.endswith("\n"):
                                seen.add((host, json.loads(line)["request_id"]))
                except FileNotFoundError:
                    pass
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
    sent, errors, http = set(), [], []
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

    # Warm all fixture access logs before worker replacement.
    for _ in range(4):
        for host, path in ROUTES:
            sent.add(request(host, path))
    with ThreadPoolExecutor(max_workers=1) as pool:
        requests = pool.submit(traffic)
        try:
            result = subprocess.run(sys.argv[1:], stdin=subprocess.DEVNULL).returncode
        finally:
            stopped.set()
        requests.result()

    missing = verify_spools(sent)
    print("disposable-overlap " + json.dumps({
        "http": timings(http), "uncached_readiness": timings(readiness), "http_errors": len(errors),
        "sent_unique": len(sent), "missing_from_spools": missing,
        "log_free_bytes_before": free, "log_free_bytes_after": shutil.disk_usage(LOGS).free,
    }, sort_keys=True), file=sys.stderr, flush=True)
    if errors or missing or not http:
        raise SystemExit("Concurrent request or producer logging check failed")
    return result


if __name__ == "__main__":
    sys.exit(main())
