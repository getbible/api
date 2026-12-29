#!/usr/bin/env python3
"""Disposable loopback RustFS experiment. No existing server, bucket or credentials."""
from __future__ import annotations

import argparse
from collections import Counter
from concurrent.futures import ProcessPoolExecutor
from contextlib import contextmanager
import json
import multiprocessing
import os
from pathlib import Path
import random
import secrets
import socket
import subprocess
import sys
import tempfile
import time
import urllib.request

import boto3
from botocore.config import Config

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src/apps/telemetry"))
from getbible_telemetry.parquet import encode
from getbible_telemetry.redaction import event_line
from getbible_telemetry.rustfs import RustFS

DAY = 86400
START = 1735689600  # 2025-01-01 UTC
INTERVALS = (15, 120)
BUCKET = "rotation-test"
DOMAINS = ("static", "static", "static", "static", "static", "static", "query", "query", "search", "mcp")
IPS = [f"2001:db8::{i:x}".encode() for i in range(2500)]
ORIGINS = 1_000_000


def report(**metrics):
    print(json.dumps(metrics, sort_keys=True), flush=True)


@contextmanager
def server(binary, directory):
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        address = f"127.0.0.1:{sock.getsockname()[1]}"
    endpoint = "http://" + address
    access, secret = secrets.token_hex(8), secrets.token_hex(20)
    data = directory / "store"
    data.mkdir()
    env = dict(HOME=str(directory), PATH=os.defpath, RUSTFS_ADDRESS=address,
               RUSTFS_ACCESS_KEY=access, RUSTFS_SECRET_KEY=secret,
               RUSTFS_CONSOLE_ENABLE="false", RUSTFS_OBS_LOG_DIRECTORY=str(directory / "logs"))
    with (directory / "server.log").open("wb") as log:
        process = subprocess.Popen([binary, "server", data], cwd=directory, env=env, stdout=log, stderr=log)
        try:
            for _ in range(120):
                if process.poll() is not None:
                    raise RuntimeError("Disposable RustFS failed to start")
                try:
                    with urllib.request.urlopen(endpoint + "/health/ready", timeout=1):
                        break
                except OSError:
                    time.sleep(.5)
            else:
                raise TimeoutError("RustFS readiness")
            client = boto3.client("s3", endpoint_url=endpoint, region_name="us-east-1",
                                  aws_access_key_id=access, aws_secret_access_key=secret,
                                  config=Config(s3={"addressing_style": "path"}))
            client.create_bucket(Bucket=BUCKET)
            yield endpoint, access, secret
        finally:
            process.terminate()
            try:
                process.wait(15)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait()


def writer(connection, prefix):
    endpoint, access, secret = connection
    return RustFS.from_env({"GETBIBLE_RUSTFS_" + key: value for key, value in dict(
        ENDPOINT=endpoint, ACCESS_KEY=access, SECRET_KEY=secret, PREFIX=prefix, BUCKET=BUCKET,
        SOURCE_ID="origin", ALLOW_HTTP="true").items()})


def templates():
    # Pre-redact the fixed, synthetic record shapes once. Only numbers,
    # generated IPv6 addresses and hex IDs vary between generated records.
    result = {}
    for kind in set(DOMAINS):
        domain = f"{kind}.example.test"
        path = {"static": "/v2/test/1/1.json", "query": "/v2/test/Ge1:1",
                "search": "/v2/test/example", "mcp": "/"}[kind]
        edge = dict(time=1234567890, request_id="ID_VALUE", remote_addr="IP_VALUE",
                    status=200, bytes=1792, method="POST" if kind == "mcp" else "GET",
                    uri=path, request_time=.004, cache="MISS", resolved_endpoint_kind=kind,
                    auth_state="anonymous", user_agent="synthetic/1.0")
        runtime = dict(time=1234567890, request_id="ID_VALUE", event="request",
                       endpoint_kind=kind, duration_ms=3.5, status=200, operation=kind)
        if kind == "mcp":
            runtime.update(mcp_method="tools/call", mcp_tool="search_verses", mcp_outcome="success")
        for source, filename, record in (("edge", "access.log", edge),
                                         ("runtime", "mcp.log" if kind == "mcp" else "v2.log", runtime)):
            encoded = event_line(domain, source, filename, 0, json.dumps(record).encode())
            result[kind, source] = encoded.replace(b"1234567890", b"%d").replace(
                b"ID_VALUE", b"%b").replace(b"IP_VALUE", b"%b")
    return result


TEMPLATES = templates()


def interval_rows(begin, end):
    # Map the exact same stream to each schedule, including the 429s that
    # never reached an application worker.
    rng = random.Random(begin)
    result = bytearray()
    for i in range(begin, end):
        day, within_day = divmod(i, ORIGINS)
        stamp = START + day * DAY + within_day * DAY // ORIGINS
        kind = DOMAINS[i % len(DOMAINS)]
        identity = f"{rng.getrandbits(128):032x}".encode()
        line = TEMPLATES[kind, "edge"] % (stamp, identity, IPS[rng.randrange(len(IPS))])
        limited = within_day % 67 == 0
        if limited:
            line = line.replace(b'"status":200', b'"status":429')
        result.extend(line)
        if kind != "static" and not limited:
            result.extend(TEMPLATES[kind, "runtime"] % (stamp, identity))
    return result


def setup_worker(connection):
    global writers
    writers = {s: writer(connection, f"test{s}") for s in INTERVALS}


def generate(hour):
    start = hour * 3600
    partition = time.strftime("date=%Y-%m-%d/hour=%H", time.gmtime(START + start))
    counts = {s: Counter() for s in INTERVALS}
    pool = bytearray()
    for sec in range(start, start + 3600, 15):
        first = (sec * ORIGINS + DAY - 1) // DAY
        last = ((sec + 15) * ORIGINS + DAY - 1) // DAY
        data = interval_rows(first, last)
        pool.extend(data)
        for seconds in INTERVALS:
            if (sec + 15) % seconds:
                continue
            payload = data if seconds == 15 else pool
            if len(payload) > 2 * 1024**2:
                raise ValueError("Fixture exceeds the shipper's small-batch limit")
            key = f"live/{partition}/{sec:08d}.parquet"
            body = encode(bytes(payload), "origin", key)
            writers[seconds].put_once(key, body)
            counts[seconds].update(objects=1, size=len(body), footer=int.from_bytes(body[-8:-4], "little") + 8)
        if (sec + 15) % 120 == 0:
            pool.clear()
    return counts


def populate(connection, workers, days):
    total = {s: Counter() for s in INTERVALS}
    began = time.monotonic()
    with ProcessPoolExecutor(max_workers=workers, mp_context=multiprocessing.get_context("spawn"),
                             initializer=setup_worker, initargs=(connection,)) as executor:
        for n, counts in enumerate(executor.map(generate, range(days * 24)), 1):
            for s in INTERVALS:
                total[s].update(counts[s])
            if n % 12 == 0 or n == 1:
                report(hours=n, elapsed=round(time.monotonic() - began, 2), totals=total)
    for seconds in INTERVALS:
        if total[seconds]["objects"] != days * DAY // seconds:
            raise RuntimeError("Unexpected number of encoded intervals")


def read_archive(connection, extension, directory, days, seconds):
    import duckdb

    endpoint, access, secret = connection
    with duckdb.connect(config={"threads": 4, "memory_limit": "1800MB",
                                "temp_directory": str(directory / "spill")}) as db:
        db.execute("LOAD '" + str(extension).replace("'", "''") + "'")
        try:
            db.execute(f"""CREATE TEMPORARY SECRET rotation (
                TYPE S3, KEY_ID '{access}', SECRET '{secret}', REGION 'us-east-1',
                ENDPOINT '{endpoint.removeprefix("http://")}', USE_SSL false, URL_STYLE 'path')""")
        except duckdb.Error:
            raise RuntimeError("Could not configure the disposable DuckDB reader") from None
        db.execute("SET TimeZone='UTC'")
        glob = "date=2025-01-01" if days == 1 else "date=*"
        path = f"s3://{BUCKET}/test{seconds}/origin/live/{glob}/hour=*/*.parquet"
        start = time.monotonic()
        result = db.execute("""
            SELECT count(*), count(DISTINCT request_id), count(DISTINCT remote_addr),
                   countif(status=429), min(epoch(event_time)), max(epoch(event_time))
            FROM read_parquet(?, hive_partitioning=false)
            WHERE origin_candidate AND event_time >= to_timestamp(?) AND event_time < to_timestamp(?)
        """, [path, START, START + days * DAY]).fetchone()
        elapsed = time.monotonic() - start
        expected = (ORIGINS * days, ORIGINS * days, len(IPS), ((ORIGINS + 66)//67) * days,
                    START, START + days * DAY - 1)
        if result != expected:
            raise ValueError(f"Readback differs: {result} vs {expected}")
        report(days=days, rotation=seconds, query_s=round(elapsed, 3), results=result)


def main():
    import duckdb

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--rustfs", required=True, type=Path)
    parser.add_argument("--httpfs", required=True, type=Path)
    parser.add_argument("--workers", type=int, default=5)
    parser.add_argument("--days", type=int, choices=(1, 7), default=7)
    parser.add_argument("--workdir", type=Path, default=Path.cwd())
    args = parser.parse_args()
    with duckdb.connect() as db:
        db.execute("LOAD '" + str(args.httpfs.resolve()).replace("'", "''") + "'")
    with tempfile.TemporaryDirectory(dir=args.workdir.resolve()) as tmp:
        directory = Path(tmp)
        with server(args.rustfs.resolve(), directory) as connection:
            populate(connection, args.workers, args.days)
            for days in sorted({1, args.days}):
                for seconds in (INTERVALS if days == 1 else reversed(INTERVALS)):
                    read_archive(connection, args.httpfs.resolve(), directory, days, seconds)


if __name__ == "__main__":
    main()
