#!/usr/bin/env python3
"""Compare base and candidate workers on a local synthetic corpus.

Run on Linux with the project's locked query, search and MCP requirements:
    python tests/compatibility/runtime_contract.py [--base REF] [--candidate COMMIT] [--corpus DIR]

The default base is the local origin/main ref. CI supplies the event's base.
The default candidate is a private Git snapshot of the current working tree's
runtime files. No branch, checkout or real index changes. The measured round
trip is through the in-process WSGI/ASGI clients, excluding nginx and the
network. Timings are descriptive observations, never an acceptance threshold.

Optional --corpus reads v2/kjv/books.json, v2/kjv/1/1.json and query-v2.json
and their v3 equivalents. The query files must contain the literal public
response bodies for /v2/kjv/Ge1:1 and /v3/kjv/Ge1:1. No network calls are made.
"""
from __future__ import annotations

import argparse
import asyncio
from contextlib import contextmanager, nullcontext, redirect_stderr
from datetime import datetime, timezone
from importlib.metadata import version
import hashlib
import io
import json
import os
from pathlib import Path
import resource
import shutil
import signal
import statistics
import subprocess
import sys
import tempfile
import time
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[2]
APPS = ["src/apps/" + kind for kind in ("common", "query", "search", "mcp")]
FIXTURES = "tests/python/fixtures/repository"
FILES = ["VERSION", *APPS, FIXTURES]


def git(*args, env=None):
    return subprocess.check_output(["git", *args], cwd=ROOT, env=env)


def archives(tmp, base, candidate, corpus):
    base = git("rev-parse", "--verify", "--end-of-options", base + "^{commit}").strip().decode()
    env = dict(os.environ)
    if candidate is None:
        objects = tmp / "objects"
        objects.mkdir()
        repo_objects = ROOT / os.fsdecode(git("rev-parse", "--git-path", "objects").strip())
        env.update(GIT_INDEX_FILE=str(tmp / "index"), GIT_OBJECT_DIRECTORY=str(objects),
                   GIT_ALTERNATE_OBJECT_DIRECTORIES=str(repo_objects.resolve()))
        git("read-tree", base, env=env)
        git("add", "-A", "--", *FILES, env=env)
        candidate = git("write-tree", env=env).strip().decode()
    for label, revision in (("base", base), ("candidate", candidate)):
        root = tmp / label
        root.mkdir()
        snapshot = git("archive", "--format=tar", revision, "--", *FILES, env=env)
        subprocess.run(["tar", "-xf", "-", "-C", str(root)], input=snapshot, check=True)
        print(label, revision, (root / "VERSION").read_text().strip(), flush=True)
    for api in ("v2", "v3"):
        repository = tmp / "repository"
        shutil.copytree(tmp / "base" / FIXTURES / "v2", repository / api)
        if corpus is not None:
            for leaf in (f"{api}/kjv/books.json", f"{api}/kjv/1/1.json", f"query-{api}.json"):
                (repository / leaf).parent.mkdir(exist_ok=True, parents=True)
                shutil.copyfile(corpus / leaf, repository / leaf)


@contextmanager
def fail_appends(log):
    # Real EFBIG from the kernel, confined to this worker after warming all paths.
    # The run has no production descriptors and no other processes inherit this.
    limit = resource.getrlimit(resource.RLIMIT_FSIZE)
    previous = signal.signal(signal.SIGXFSZ, signal.SIG_IGN)
    before = log.stat().st_size
    assert before > 0, "No application events were written"
    try:
        resource.setrlimit(resource.RLIMIT_FSIZE, (0, limit[1]))
        yield
        assert log.stat().st_size == before, "Expected appends to fail"
    finally:
        resource.setrlimit(resource.RLIMIT_FSIZE, limit)
        signal.signal(signal.SIGXFSZ, previous)


def capture(response):
    if hasattr(response, "get_data"):
        headers, body = response.headers.to_wsgi_list(), response.get_data()
    else:
        headers, body = response.headers.multi_items(), response.content
    return [response.status_code, headers, body.hex()]


def flask_contract(client, kind, api, headers, repository):
    prefix = f"/{api}/test"
    path = prefix + ("/Ge1:1" if kind == "query" else "/beginning")
    first = client.get(path, headers=headers)
    assert first.status_code == 200 and first.headers["Cache-Control"].startswith("public")
    etag = first.headers["ETag"]
    cases = [
        ("head", "HEAD", path, 200, {}),
        ("revalidate", "GET", path, 304, {"If-None-Match": etag}),
        ("miss", "GET", path, 200, {"If-None-Match": '"other"'}),
        ("health", "GET", "/healthz", 200, {}),
        ("ready", "GET", "/readyz", 200, {}),
        ("wrong-version", "GET", "/v1/test/Ge1:1", 404, {}),
        ("unknown-translation", "GET", path.replace("/test/", "/nope/"), 404, {}),
        ("parameters", "GET", path + "?unknown=1", 400, {}),
    ]
    if kind == "query":
        cases += [
            ("alias", "GET", "/Ge1:1", 301, {}),
            ("multiple", "GET", prefix + "/Ge1:1;Ge1:2", 200, {}),
            ("invalid", "GET", prefix + "/nonsense", 404, {}),
        ]
    else:
        cases += [
            ("alias", "GET", "/beginning", 301, {}),
            ("reference", "GET", prefix + "/Ge1:1", 200, {}),
            ("filtered", "GET", prefix + "?q=beginning&words=any&limit=1", 200, {}),
            ("post", "POST", prefix, 200, {"json": {"q": "beginning"}}),
            ("post-alias", "POST", "/test", 308, {"json": {"q": "beginning"}}),
            ("invalid", "POST", prefix, 400, {"json": [1]}),
            ("unsupported", "POST", prefix, 415, {"data": {"q": "beginning"}}),
        ]
    records = {"canonical": capture(first)}
    for name, method, url, expected, extra in cases:
        params = dict(extra)
        special = {k: params.pop(k) for k in list(params) if k == "If-None-Match"}
        response = client.open(url, method=method, headers=headers | special, **params)
        assert response.status_code == expected, (kind, api, name, response.status_code)
        if name in ("head", "revalidate"):
            assert not response.data and response.headers["ETag"] == etag
        if expected >= 400:
            assert response.mimetype == "application/problem+json"
        records[name] = capture(response)
    public = Path(repository) / f"query-{api}.json" if kind == "query" else None
    if public is not None and public.is_file():
        body = public.read_bytes()
        public_etag = '"' + hashlib.sha256(body).hexdigest() + '"'
        for name, method, status, special in [
            ("public", "GET", 200, {}), ("public-head", "HEAD", 200, {}),
            ("public-revalidation", "GET", 304, {"If-None-Match": public_etag}),
        ]:
            response = client.open(f"/{api}/kjv/Ge1:1", method=method, headers=headers | special)
            assert response.status_code == status and response.headers["ETag"] == public_etag
            assert response.data == (body if name == "public" else b""), (api, name)
            records[name] = capture(response)
    return records, path


async def exercise(name, log, sample_count, contract, hit):
    # Hold the wall clock constant only for exact Date, cache.checked_at,
    # serialized response bytes, Content-Length and ETag comparisons.
    with patch("time.time", lambda: 1800000000.125):
        expected = await contract()
    for _ in range(15):
        await hit()
    timings = {}
    for mode in ("normal", "failed"):
        samples = []
        with fail_appends(log) if mode == "failed" else nullcontext():
            if mode == "failed":
                with patch("time.time", lambda: 1800000000.125):
                    compare(expected, await contract(), name + " append failure")
            for _ in range(sample_count):
                begin = time.perf_counter_ns()
                response = await hit()
                samples.append(time.perf_counter_ns() - begin)
                assert response.status_code == 200, name
        timings[mode] = samples
    return {"contract": expected, "timings": timings}


async def flask(kind, api, create_app, samples):
    name = f"{kind}-{api}"
    log = Path.cwd() / (name + ".log")
    environment = {
        "GETBIBLE_REPOSITORY": str(Path.cwd().parent.parent / "repository"),
        "GETBIBLE_VERSION": api, "GETBIBLE_CACHE_DIR": str(Path.cwd() / name),
        "GETBIBLE_APP_LOG": str(log), "QUERY_DEFAULT_TRANSLATION": "test",
        "SEARCH_DEFAULT_TRANSLATION": "test", "QUERY_DEFAULT_REFERENCE": "Ge1:1",
    }
    headers = {"X-Request-ID": "fixture-" + name, "Origin": "https://example.test"}
    with patch.dict(os.environ, environment):
        app = create_app()
    app.testing = True
    client = app.test_client()

    async def contract():
        nonlocal path
        records, path = flask_contract(client, kind, api, headers, environment["GETBIBLE_REPOSITORY"])
        return records

    async def hit():
        return client.get(path, headers=headers)

    path = ""
    try:
        return await exercise(name, log, samples, contract, hit)
    finally:
        app.extensions["getbible"].close()


async def mcp(samples):
    import httpx
    from getbible_mcp_api.app import create_app

    log = Path.cwd() / "mcp.log"
    transport = httpx.MockTransport(lambda _: httpx.Response(200, json={"chapter": {"verses": []}}))
    with patch.dict(os.environ, GETBIBLE_LOG_FILE=str(log)):
        app = create_app(transport=transport)
    headers = {"X-Request-ID": "fixture-mcp", "Accept": "application/json, text/event-stream"}
    async with (app.router.lifespan_context(app),
                httpx.AsyncClient(transport=httpx.ASGITransport(app), base_url="http://127.0.0.1",
                                  headers=headers, trust_env=False) as client):
        async def post(method, params):
            return await client.post("/", json={"jsonrpc": "2.0", "id": 1, "method": method, "params": params})

        async def contract():
            cases = {
                "initialize": ("initialize", {"protocolVersion": "2025-11-25", "capabilities": {},
                                              "clientInfo": {"name": "fixture", "version": "1"}}),
                "list": ("tools/list", {}),
                "tool": ("tools/call", {"name": "query_verses", "arguments": {"references": "John 3:16"}}),
                "tool-error": ("tools/call", {"name": "missing", "arguments": {}}),
                "protocol-error": ("missing", {}),
                "ping": ("ping", {}),
            }
            records = {"ready": capture(await client.get("/readyz"))}
            for case, (method, params) in cases.items():
                response = await post(method, params)
                assert response.status_code == 200
                if case == "tool":
                    assert not response.json()["result"].get("isError"), response.json()
                if case == "tool-error":
                    assert response.json()["result"]["isError"]
                if case == "protocol-error":
                    assert response.json()["error"]["code"] == -32601
                records[case] = capture(response)
            return records

        # The SDK stamps upstream tool results independently of time.time().
        with patch("getbible_mcp.client._now", lambda: datetime.fromtimestamp(1800000000.125, timezone.utc)):
            return await exercise("mcp", log, samples, contract, lambda: post("ping", {}))


def compare(expected, actual, label):
    assert expected.keys() == actual.keys(), label
    for case, reference in expected.items():
        for index, field in enumerate(("status", "headers", "body")):
            if reference[index] != actual[case][index]:
                raise AssertionError((label, case, field, str(reference[index])[:400], str(actual[case][index])[:400]))


async def worker(samples):
    from getbible_query_api.app import create_app as query
    from getbible_search_api.app import create_app as search

    results = {}
    for kind, factory in (("query", query), ("search", search)):
        for api in ("v2", "v3"):
            results[kind + "-" + api] = await flask(kind, api, factory, samples)
    results["mcp"] = await mcp(samples)
    assert not {"boto3", "pyarrow", "getbible_telemetry.shipper"} & sys.modules.keys()
    return results


def run(args):
    with tempfile.TemporaryDirectory(prefix="getbible-ab-") as directory:
        tmp = Path(directory)
        archives(tmp, args.base, args.candidate, args.corpus)
        # Both archived workers use the same candidate dependencies so this
        # comparison isolates changes to the repository's runtime code.
        requirements = (tmp / "candidate/src/apps/mcp/requirements.txt").read_text().splitlines()
        for package in ("getbible", "getbible-mcp"):
            assert f"{package}=={version(package)}" in requirements, f"Install the candidate's {package} pin"
        reports = {"base": [], "candidate": []}
        for index, label in enumerate(("base", "candidate", "candidate", "base")):
            root = tmp / label
            work = root / str(index)
            work.mkdir()
            env = dict(PATH=os.defpath, HOME=str(work), TZ="UTC", PYTHONHASHSEED="0", PYTHONNOUSERSITE="1",
                       PYTHONPATH=os.pathsep.join(str(root / item) for item in APPS))
            command = [sys.executable, "-B", str(Path(__file__).resolve()), "--worker", "--samples", str(args.samples)]
            reports[label].append(json.loads(subprocess.check_output(command, cwd=work, env=env)))
        for name, result in reports["base"][0].items():
            for label, runs in reports.items():
                for report in runs:
                    compare(result["contract"], report[name]["contract"], label + " " + name)
            print(f"{name}: {len(result['contract'])} byte-exact responses")
            if "public" in result["contract"]:
                public = bytes.fromhex(result["contract"]["public"][2])
                print(f"  Matched {len(public)} captured bytes, ETag {hashlib.sha256(public).hexdigest()}")
            for mode in ("normal", "failed"):
                for label, runs in reports.items():
                    values = sorted(v / 1e6 for r in runs for v in r[name]["timings"][mode])
                    print(f"  {mode} {label} n={len(values)} median={statistics.median(values):.3f} ms "
                          f"p95={values[(len(values)*95-1)//100]:.3f} ms")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--base", default="origin/main", help="Base Git commit or ref (default: origin/main)")
    parser.add_argument("--candidate", help="Git tree or commit to compare with the base")
    parser.add_argument("--corpus", type=Path, help="Optional local KJV chapters and captured query responses")
    parser.add_argument("--samples", type=int, default=200, help="warm requests per mode and worker per pass")
    parser.add_argument("--worker", action="store_true", help=argparse.SUPPRESS)
    options = parser.parse_args()
    if not __debug__ or options.samples < 1:
        parser.error("Run with assertions enabled and a positive sample count.")
    if options.worker:
        with redirect_stderr(io.StringIO()):
            print(json.dumps(asyncio.run(worker(options.samples))))
    else:
        run(options)
