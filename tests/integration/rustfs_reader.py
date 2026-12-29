"""Read the disposable RustFS archive independently of the API container."""

import argparse
from collections import Counter, defaultdict
import json
import math
import os
from pathlib import Path
import re
import sys
import time

import boto3
from botocore.config import Config
import duckdb

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from tools.query import register


class Pending(Exception):
    """The last rotation or upload may still be in flight."""


def expected_requests(directory, live_only):
    expected = {}
    phases = ("live",) if live_only else ("baseline", "live", "offline", "recovery")
    for phase in phases:
        records = json.loads((directory / f"{phase}.json").read_text())
        assert records and any("mcp_method" in r for r in records), f"No MCP requests for {phase}"
        for record in records:
            identity = record["request_id"]
            assert identity not in expected, "Duplicate response ID in HTTP traffic"
            expected[identity] = dict(record, phase=phase)
    if not live_only:
        # The second archive time crosses a year boundary on conversion to UTC.
        for name, stamp in (("deadbeef", 1700000000), ("feedface", 1704061800)):
            expected[name * 4] = dict(phase="archive", endpoint="static.example.test", status=200, time=stamp)
    if not live_only and (directory / "load-reference.json").exists():
        for name in ("baseline", "candidate"):
            attach_timings(expected, (directory / f"{name}.timings").read_text().splitlines())
    return expected


def attach_timings(expected, lines):
    """Join by response ID, then intersect only pauses in the serving process."""
    collections = defaultdict(list)
    requests = {}
    for line in lines:
        pid, label, start, end = line.split()
        if label in ("gc0", "gc1", "gc2"):
            collections[pid].append((int(start), int(end)))
        elif label in expected and "started_at" in expected[label]:
            requests[label] = (pid, (int(end) - int(start)) / 1e6)
    for identity, (pid, log_ms) in requests.items():
        row = expected[identity]
        start = round(row["started_at"] * 1e9)
        end = start + round(row["elapsed_ms"] * 1e6)
        row["logger_ms"] = log_ms
        row["gc_ms"] = sum(max(0, min(end, b) - max(start, a))
                           for a, b in collections[pid]) / 1e6


def reconcile(db, expected, job):
    # The 3.x table and archived logs can overlap. A 4.x request must have
    # exactly one raw nginx observation, even if its upload was retried.
    edges = Counter()
    imported = set()
    for identity, source, key in db.execute(
            "SELECT request_id, source, object_key FROM events WHERE origin_candidate").fetchall():
        if identity not in expected:
            continue  # Deployment and readiness checks also exercise these fixtures.
        phase = expected[identity]["phase"]
        historical = phase in {"baseline", "archive"}
        if job:
            assert Path(key).name.startswith(job + "-") == historical, f"Wrong import attribution in {phase}"
        if source == "legacy_request":
            assert identity not in imported, "Duplicate imported SQLite request"
            imported.add(identity)
        else:
            edges[identity] += 1
            assert edges[identity] == 1, f"Duplicate nginx record in {phase}"
    if any(r["phase"] == "baseline" for r in expected.values()):
        database_ids = {i for i, r in expected.items() if r["phase"] == "baseline"}
        assert imported == database_ids, "Missing or unexpected measured IDs imported from the legacy database"
        assert all(edges[i] == 1 for i, r in expected.items() if r["phase"] == "archive"), "Missing archive record"

    seen = set()
    waiting = 0
    for identity, domain, status, size, stamp, cache, kind, method, outcome, tool in db.execute("""
            SELECT request_id, endpoint, status, response_bytes, epoch(event_time), cache,
                   endpoint_kind, mcp_method, mcp_outcome, mcp_tool FROM origins""").fetchall():
        if identity not in expected:
            continue
        assert identity not in seen, "Duplicate origin in the DuckDB reader"
        seen.add(identity)
        record = expected[identity]
        phase = record["phase"]
        assert (domain, status) == (record["endpoint"], record["status"]), f"HTTP mismatch in {phase}"
        if "bytes" in record:
            assert size == record["bytes"], f"{phase} {domain} HTTP {status} response bytes differ"
        if "cache" in record:
            assert cache == record["cache"], f"{phase} {domain} cache status differs"
        tolerance = 0 if phase == "archive" else 15
        assert stamp is not None and abs(stamp - record["time"]) <= tolerance, f"Wrong {phase} event time"
        if "mcp_method" in record:
            if not outcome:
                waiting += 1  # The MCP worker and nginx can rotate in different batches.
                continue
            assert (kind, method, outcome, tool) == (
                "mcp", record["mcp_method"], record["mcp_outcome"], record.get("mcp_tool")
            ), f"MCP metadata mismatch in {phase}"
    if waiting or len(seen) != len(expected):
        missing = Counter((expected[i]["phase"], expected[i]["endpoint"]) for i in expected.keys() - seen)
        raise Pending(f"Missing origins by phase and test domain {dict(missing)}, awaiting MCP metadata for {waiting}")
    return len(imported)


def latency_layers(db, expected):
    """Match origin timings to the same requests ranked by client latency."""
    groups = defaultdict(list)
    timings = {}
    for identity, row in expected.items():
        route = row.get("route", "")
        phase = row.get("probe", row["phase"])
        if (phase in {"baseline", "live", "offline", "recovery", "paused", "active"}
                and re.fullmatch(r"v[23]/(?:cold|query|post)", route)
                and row.get("elapsed_ms") is not None):
            sample = {key: row.get(key + "_ms") for key in ("elapsed", "dispatch", "ttfb", "logger", "gc")}
            timings[identity] = sample
            groups[phase, route].append(sample)
    if not groups:
        return {}

    # Runtime and nginx writes may rotate independently. Historical requests
    # can instead carry both producer payloads in one SQLite row. Collapse
    # before matching and keep absent or multi-upstream timings unknown.
    for identity, endpoint, edge, upstream, before_log, stamp in db.execute("""
            SELECT request_id, endpoint,
                max(CASE WHEN source = 'edge' THEN duration_ms
                         WHEN source = 'legacy_request' THEN 1000 *
                         try_cast(json_extract_string(envelope, '$.record.edge_json.request_time') AS DOUBLE) END),
                max(1000 * try_cast(json_extract_string(envelope,
                    CASE WHEN source = 'edge' THEN '$.record.upstream_time'
                         ELSE '$.record.edge_json.upstream_time' END) AS DOUBLE)),
                max(CASE WHEN source = 'runtime' THEN duration_ms
                         WHEN source = 'legacy_request' THEN
                         try_cast(json_extract_string(envelope, '$.record.runtime_json.duration_ms') AS DOUBLE) END),
                max(CASE WHEN source = 'runtime' THEN epoch(event_time)
                         WHEN source = 'legacy_request' THEN epoch(
                            try_cast(json_extract_string(envelope, '$.record.runtime_json.time') AS TIMESTAMPTZ)) END)
            FROM events
            WHERE request_id IS NOT NULL AND
                  (source IN ('edge','legacy_request') OR (source = 'runtime' AND event = 'request'))
            GROUP BY request_id, endpoint""").fetchall():
        if identity in timings and endpoint == expected[identity]["endpoint"]:
            sample = timings[identity]
            sample.update(nginx=edge, upstream=upstream, before_log=before_log)
            # Same-host UTC, truncated to milliseconds in JsonFormatter.
            # This interval includes serialization, append and response delivery.
            start = expected[identity].get("started_at")
            if stamp is not None and start is not None:
                sample["after_stamp"] = sample["elapsed"] - (stamp - start) * 1000

    result = {}
    fields = ("elapsed", "dispatch", "ttfb", "nginx", "upstream", "before_log", "after_stamp", "logger", "gc")
    for key, rows in groups.items():
        rows.sort(key=lambda r: r["elapsed"])
        samples = [[round(row[k], 3) if row.get(k) is not None and math.isfinite(row[k])
                    and (k == "after_stamp" or row[k] >= 0) else None for k in fields] for row in rows]
        slow = [s for s in samples if s[0] is not None and s[0] > 20]
        result[key] = {
            "n": len(samples), "ms": fields,
            "coverage": [sum(v is not None for v in col) for col in zip(*samples)],
            "over20_in_slow_requests": [sum(s[i] is not None and s[i] > 20 for s in slow)
                                       for i in range(len(fields))],
            **{name: samples[math.ceil(len(samples) * p / 100) - 1]
               for name, p in (("p50", 50), ("p95", 95), ("p99", 99), ("worst", 100))},
        }
    return result


def check_latency(reports):
    """A repeated large regression fails even when all HTTP responses are correct."""
    failures = []
    for phase, route in sorted(reports):
        if phase != "baseline":
            continue
        def p99(name):
            return reports[name, route]["p99"][0]

        def severe(candidate, reference):
            return candidate > max(reference * 2, reference + 20)

        slow = [name for name in ("live", "offline", "recovery") if severe(p99(name), p99("baseline"))]
        if slow:
            print("Elevated p99", route, *slow)
        if len(slow) >= 2 or severe(p99("active"), p99("paused")):
            failures.append(route)
    if failures:
        print("HTTP latency regression", *failures)
        raise AssertionError("Repeated or worker-associated HTTP latency regression")


def inspect(db, s3, bucket, prefix, keys, expected, live_only):
    def control(key):
        with s3.get_object(Bucket=bucket, Key=prefix + key)["Body"] as body:
            return json.load(body)

    probes = [k for k in keys if k.startswith("_probe/")]
    files = [k for k in keys if re.fullmatch(r"date=[^/]+/hour=[^/]+/[^/]+\.parquet", k)]
    manifests = [k for k in keys if re.fullmatch(r"_control/backfill/[^/]+/_complete-[^/]+\.json", k)]
    assert len(keys) == len(probes) + len(manifests) + len(files), "Unexpected object format"
    assert not live_only or not manifests, "Unexpected early backfill manifest"
    if not probes or not files or (not live_only and not manifests):
        raise Pending(f"Waiting for delivery. Probes {len(probes)}, Parquet files {len(files)}, manifests {len(manifests)}")
    assert control(probes[0]) == {"schema": 1, "event": "getbible_probe"}
    root = f"s3://{bucket}/{prefix}"
    paths = [root + name for name in files]
    codecs = db.execute("SELECT DISTINCT compression FROM parquet_metadata(?)", [paths]).fetchall()
    assert codecs == [("ZSTD",)], "Expected Zstandard compression on every Parquet column"
    # Use one source root for the actual consumer, including live and historical rows.
    db.execute("DROP VIEW IF EXISTS origins")
    db.execute("DROP VIEW IF EXISTS events")
    register(db, root)
    # Check the physical S3 paths independently of the logical object_key column.
    misplaced = db.execute("""
        SELECT count(*) FROM read_parquet(?, hive_partitioning=false, filename=true)
        WHERE NOT starts_with(filename, ? || coalesce(
            strftime(event_time, 'date=%Y-%m-%d/hour=%H/'), 'date=unknown/hour=unknown/'))
        """, [paths, root]).fetchone()[0]
    assert not misplaced, "An object contains events outside its original UTC hour"
    token = os.environ["GB_TEST_TOKEN"]
    assert token and not db.execute("SELECT count(*) FROM events WHERE contains(envelope, ?)",
                                    [token]).fetchone()[0], "Test bearer credential leaked"
    assert db.execute("SELECT DISTINCT source_id FROM events").fetchall() == [(prefix.split("/")[-2],)]
    job = None
    if live_only:
        assert not db.execute("SELECT count(*) FROM events WHERE starts_with(source, 'legacy_') "
                              "OR event = 'fixture_without_timestamp'").fetchone()[0], "Backfill started early"
    else:
        assert len(manifests) == 1, "Expected a single completed historical move"
        manifest = control(manifests[0])
        assert manifest["database"] and manifest["archives"] and manifest["schema"] == 1
        job = manifest["job"]
        assert job and manifests[0].startswith(f"_control/backfill/{job}/")
        history = [k for k in files if Path(k).name.startswith(job + "-")]
        assert manifest["parts"] == len(history), "Backfill manifest part count differs"
        rows = db.execute("SELECT count(*) FROM events WHERE contains(object_key, ?)", [f"/{job}-"]).fetchone()[0]
        assert manifest["rows"] == rows, "Backfill manifest row count differs"
        assert db.execute("SELECT event_time FROM events WHERE event = 'fixture_without_timestamp'").fetchall() == [
            (None,)], "Missing, duplicated or incorrectly timed archive diagnostic"
    imported = reconcile(db, expected, job)
    if not live_only:
        reports = latency_layers(db, expected)
        for (phase, route), report in sorted(reports.items()):
            print("HTTP latency layers", phase, route, json.dumps(report, separators=(",", ":")))
    print(f"DuckDB verified {len(expected)} unique origins ({imported} from SQLite), "
          f"{len(files)} Zstd Parquet objects, {len(manifests)} completion manifests.")
    if not live_only:
        check_latency(reports)
        for (phase, route), report in reports.items():
            assert report["coverage"][report["ms"].index("logger")] == report["n"], (
                f"Incomplete worker timing trace for {phase} {route}")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("directory", type=Path)
    parser.add_argument("phase", choices=["live", "final"], nargs="?", default="final")
    args = parser.parse_args()
    if not __debug__:
        raise SystemExit("Assertions must be enabled for acceptance tests")
    live_only = args.phase == "live"
    expected = expected_requests(args.directory, live_only)
    endpoint = os.environ["AWS_ENDPOINT_URL"]
    assert re.fullmatch(r"http://127\.0\.0\.1:\d+", endpoint), "Use only the local test server"
    bucket = os.environ["S3_BUCKET"]
    prefix = os.environ["S3_PREFIX"].rstrip("/") + "/"
    key = os.environ["AWS_ACCESS_KEY_ID"]
    secret = os.environ["AWS_SECRET_ACCESS_KEY"]
    s3 = boto3.client("s3", endpoint_url=endpoint, region_name="us-east-1",
                      aws_access_key_id=key, aws_secret_access_key=secret,
                      config=Config(s3={"addressing_style": "path"}, signature_version="s3v4"))
    with duckdb.connect() as db:
        db.execute("LOAD httpfs")
        # These are generated exclusively for this reader. No persistent secret.
        try:
            db.execute(f"""CREATE TEMPORARY SECRET reader (
                TYPE S3, KEY_ID '{key.replace("'", "''")}', SECRET '{secret.replace("'", "''")}',
                REGION 'us-east-1', ENDPOINT '{endpoint.removeprefix("http://")}',
                USE_SSL false, URL_STYLE 'path')""")
        except duckdb.Error:
            raise RuntimeError("Cannot configure the isolated DuckDB reader") from None
        previous = None
        deadline = time.monotonic() + 90
        while True:
            pages = s3.get_paginator("list_objects_v2").paginate(Bucket=bucket, Prefix=prefix)
            keys = sorted(item["Key"][len(prefix):] for page in pages for item in page.get("Contents", []))
            if keys != previous:
                try:
                    inspect(db, s3, bucket, prefix, keys, expected, live_only)
                    return
                except Pending as exc:
                    # Pending messages contain counts and test domain names only.
                    reason = str(exc)
                    print(reason, flush=True)
                previous = keys
            if time.monotonic() >= deadline:
                raise SystemExit(reason)
            time.sleep(2)


if __name__ == "__main__":
    main()
