#!/usr/bin/env python3
"""Measure real wall-clock rotation and closed-queue drain against a temporary RustFS."""
from __future__ import annotations

import argparse
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor
import json
import os
from pathlib import Path
import random
import statistics
from tempfile import TemporaryDirectory
import time

from benchmark_rustfs import DAY, DOMAINS, INTERVALS, IPS, ORIGINS, START, report, server, writer
from getbible_telemetry.shipper import Shipper


class TimedDestination:
    """Record the time immediately after each real conditional PUT returns."""

    def __init__(self, connection, prefix):
        self.remote = writer(connection, prefix)
        self.prefix = self.remote.prefix
        self.times = []

    def put_once(self, key, data):
        result = self.remote.put_once(key, data)
        self.times.append(time.monotonic())
        return result


def lag(connection, root, seconds):
    destination = TimedDestination(connection, f"lag{seconds}")
    logs = root / f"lag{seconds}"
    app = logs / "query.example.test/app"
    app.mkdir(parents=True)
    worker = Shipper(destination, logs, root / f"lag-state{seconds}", rotate_seconds=seconds,
                     nginx_pid=root / "unused.pid")
    worker.tick()
    emitted = []
    while not destination.times:
        emitted.append(time.monotonic())
        with (app / "v2.log").open("a") as log:
            print(json.dumps(dict(time=time.time(), event="request", status=200,
                                  request_id=f"{len(emitted):032x}", endpoint_kind="query")), file=log)
        status = worker.tick()
        if status["errors"] or time.monotonic() - emitted[0] > seconds + 30:
            raise RuntimeError(f"Failed lag trial: {status['errors']}")
        if not destination.times:
            time.sleep(1)
    delays = [destination.times[0] - stamp for stamp in emitted]
    report(rotation=seconds, lag_samples=len(delays), median_s=round(statistics.median(delays), 3),
           oldest_s=round(max(delays), 3))


def backlog(logs, seconds):
    # Re-create the raw sealed segments left by a ten-minute storage outage.
    # No active nginx or API workers are needed for this recovery-only trial.
    rng = random.Random(1)
    origins = files = size = 0
    for start in range(0, 600, seconds):
        begin = (start * ORIGINS + DAY - 1) // DAY
        end = ((start + seconds) * ORIGINS + DAY - 1) // DAY
        segments = defaultdict(bytearray)
        for i in range(begin, end):
            kind = DOMAINS[i % len(DOMAINS)]
            req = f"{rng.getrandbits(128):032x}"
            at = START + i * DAY / ORIGINS
            limited = i % 67 == 0
            edge = dict(time=at, request_id=req, status=429 if limited else 200,
                        remote_addr=rng.choice(IPS).decode(), method="POST" if kind == "mcp" else "GET",
                        request_time=.003, bytes=1438, resolved_endpoint_kind=kind,
                        uri="/v2/test/1/1.json" if kind == "static" else "/",
                        auth_state="anonymous", user_agent="synthetic/1.0")
            segments[kind, "access.log"].extend((json.dumps(edge) + "\n").encode())
            origins += 1
            if kind != "static" and not limited:
                filename = "mcp.log" if kind == "mcp" else "v2.log"
                app = dict(time=at, request_id=req, status=200, endpoint_kind=kind, event="request")
                if kind == "mcp":
                    app.update(mcp_method="tools/call", mcp_tool="search_verses", mcp_outcome="success")
                segments[kind, filename].extend((json.dumps(app) + "\n").encode())
        closed = START + start + seconds
        stamp = time.strftime("%Y%m%dT%H%M%SZ", time.gmtime(closed))
        for (kind, name), data in segments.items():
            archive = logs / f"{kind}.example.test/archive"
            archive.mkdir(parents=True, exist_ok=True)
            path = archive / f"{name}-rustfs-{stamp}-{files:032x}.spool"
            path.write_bytes(data)
            os.utime(path, (closed, closed))
            files += 1
            size += len(data)
    return origins, files, size


def recover(connection, root, seconds):
    destination = TimedDestination(connection, f"drain{seconds}")
    logs = root / f"drain{seconds}"
    origins, files, size = backlog(logs, seconds)
    worker = Shipper(destination, logs, root / f"drain-state{seconds}", rotate_seconds=seconds,
                     nginx_pid=root / "unused.pid")
    began = time.monotonic()
    while True:
        status = worker.tick()
        if status["errors"] or time.monotonic() - began > 240:
            raise RuntimeError(f"Failed backlog trial: {status['errors']}")
        if not status["pending_files"]:
            break
        time.sleep(1)  # Same pause as Shipper.run()
    elapsed = time.monotonic() - began
    if (files, size) != (status["uploaded_files"], status["uploaded_bytes"]) or any(logs.rglob("*.spool")):
        raise RuntimeError("Not all synthetic files reached the destination")
    report(rotation=seconds, drain_s=round(elapsed, 3), origins=origins, sealed_files=files,
           raw_bytes=size, objects=len(destination.times), origins_s=round(origins / elapsed, 1))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--rustfs", required=True, type=Path)
    args = parser.parse_args()
    with TemporaryDirectory() as tmp:
        root = Path(tmp)
        with server(args.rustfs.resolve(), root) as connection:
            with ThreadPoolExecutor(max_workers=2) as executor:
                trials = [executor.submit(lag, connection, root, s) for s in INTERVALS]
                for s in INTERVALS:
                    recover(connection, root, s)
                for trial in trials:
                    trial.result()


if __name__ == "__main__":
    main()
