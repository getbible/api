"""Opt-in open-loop load against the disposable Compose origin only."""

from collections import Counter, defaultdict
from concurrent.futures import ThreadPoolExecutor
import json
import math
import os
from pathlib import Path
from random import Random
import re
import subprocess
import sys
import time
import traceback
from urllib.parse import quote

sys.path.insert(0, str(Path(__file__).resolve().parent))
from rustfs_traffic import Origin


PHASES = ("baseline", "live", "offline", "recovery")
SECONDS = 120
MIX = ("static",) * 5 + ("query",) * 2 + ("denied", "mcp") + ("warm",) * 3 + ("cold", "post") * 2


def schedule():
    """Fixed arrival times, independent of response speed. No automatic retries."""
    random = Random(122)
    for second in range(SECONDS):
        count = 64 if second % 15 == 5 else 16
        routes = list(MIX) * (count // len(MIX))
        random.shuffle(routes)
        arrivals = []
        for i, route in enumerate(routes):
            # Half the traffic from one address, 30% from ten, 20% long tail.
            group = random.randrange(10)
            client = 1 if group < 5 else random.randint(2, 11) if group < 8 else random.randint(12, 240)
            arrivals.append((i / count, route, f"192.0.2.{client}"))
        if second in (10, 85):
            arrivals.extend((i / 96, "limiter", "198.51.100.1") for i in range(96))
        for offset, route, client in sorted(arrivals):
            yield second + offset, route, client, random.choice(("v2", "v3"))


def fixture(directory, sample, version):
    folder = directory / "corpus" / version / sample["translation"]
    chapter = (folder / str(sample["book"]) / "1.json").read_bytes()
    first = json.loads(chapter)["verses"][0]
    words = re.findall(r"(?<![\w'’-])[^\W\d_]{3,40}(?![\w'’-])", first["text"])
    book = json.loads((folder / f"{sample['book']}.json").read_bytes())
    verses = {(c["chapter"], v["verse"]): v for c in book["chapters"] for v in c["verses"]}
    assert verses[1, 1] == first
    return chapter, verses, max(words, key=len)


def check_search(data, sample, verses, term, offset):
    query = data["query"]
    assert query["kind"] == "search" and query["text"] == term
    assert query["offset"] == offset and query["limit"] == 3 and query["total"] > 0
    count = min(3, max(0, query["total"] - offset))
    assert query["returned"] == len(data["matches"]) == count
    assert query["has_more"] == (offset + count < query["total"])
    expected = {}
    for match in data["matches"]:
        assert match["book_nr"] == sample["book"]
        key = f"{sample['translation']}_{sample['book']}_{match['chapter']}"
        expected.setdefault(key, []).append(verses[match["chapter"], match["verse"]])
    assert {key: chapter["verses"] for key, chapter in data["results"].items()} == expected
    if not offset:
        assert expected[f"{sample['translation']}_{sample['book']}_1"][0] == verses[1, 1]


def request(port, route, ip, version, sample, corpus, offset, scheduled):
    chapter, verses, term = corpus
    record = f"{sample['translation']}_{sample['book']}_1"
    name = {"limiter": "static", "denied": "query", "warm": "search", "cold": "search", "post": "search"}.get(route, route)
    host = name + ".example.test"
    headers = {"Host": host, "X-Forwarded-For": ip, "Accept-Encoding": "identity", "Connection": "close"}
    path = f"/{version}/{sample['translation']}"
    payload = None
    if name == "static":
        path += f"/{sample['book']}/1.json"
    elif name == "query":
        path += "/" + quote(sample["reference"], safe=":")
        if route == "query":
            headers["Authorization"] = "Bearer " + os.environ["GB_TEST_TOKEN"]
    elif name == "mcp":
        path = "/"
        headers["Accept"] = "application/json, text/event-stream"
        args = dict(translation=sample["translation"], search=sample["reference"], api_version=version, limit=1)
        payload = dict(jsonrpc="2.0", id=1, method="tools/call", params=dict(name="search_verses", arguments=args))
    elif route == "post":
        payload = dict(q=term, limit=3)
    else:
        # The separate functional smoke already warmed limit=3 on each version.
        path += "/" + quote(term) + "?limit=3"
        if route == "cold":
            path += f"&offset={offset}"
    if payload:
        headers["Content-Type"] = "application/json"
        payload = json.dumps(payload)

    client = Origin("127.0.0.1", port, timeout=10)
    start = time.monotonic()
    try:
        client.request("POST" if payload else "GET", path, body=payload, headers=headers)
        response = client.getresponse()
        body = response.read()
        elapsed = (time.monotonic() - start) * 1000
    finally:
        client.close()
    identity = response.getheader("X-Request-ID", "")
    status = response.status
    assert re.fullmatch("[0-9a-f]{32}", identity)
    assert not response.chunked and not response.getheader("Content-Encoding")
    row = dict(request_id=identity, endpoint=host, status=status, bytes=len(body), time=int(time.time()))
    cache = response.getheader("Cache-Control", "")
    upstream = response.getheader("X-Cache-Status")
    if status == 429 and route == "limiter":
        assert response.getheader("Retry-After") == "60" and "no-store" in cache
        assert json.loads(body)["code"] == "rate_limited"
    elif route == "denied":
        assert status == 401 and "no-store" in cache and json.loads(body)["code"] == "unauthorized"
    else:
        assert status == 200
        if name == "static":
            assert "public" in cache and body == chapter
        elif name == "query":
            assert upstream == "BYPASS" and "private" in cache and "no-store" in cache
            result = json.loads(body)
            assert list(result) == [record] and result[record]["verses"] == [verses[1, 1]]
        elif name == "mcp":
            message = json.loads(body)
            assert message["jsonrpc"] == "2.0" and message["id"] == 1
            result = message["result"]
            assert not result["isError"] and "no-store" in cache
            content = result["structuredContent"]
            assert content["source"]["url"].startswith(f"https://search.example.test/{version}/{sample['translation']}/")
            assert content["data"]["query"]["kind"] == "reference"
            results = content["data"]["results"]
            assert list(results) == [record] and results[record]["verses"] == [verses[1, 1]]
            row.update(mcp_method="tools/call", mcp_tool="search_verses", mcp_outcome="success")
        else:
            check_search(json.loads(body), sample, verses, term, offset if route == "cold" else 0)
            if route == "post":
                assert upstream != "HIT" and "no-store" in cache
            else:
                assert "public" in cache and upstream == ("HIT" if route == "warm" else "MISS")
                row["cache"] = upstream
    return row, elapsed, (start - scheduled) * 1000


# One process in the origin's private cgroup. No repeated manager invocations,
# per-request sampling or file walks. EOF ends sampling after the final reply.
SAMPLER = """
from pathlib import Path
import json, re, select, sys, time
root = Path('/sys/fs/cgroup')
status = Path('/var/lib/getbible/shipper/status.json')
history = Path('/var/lib/getbible/shipper-backfill/status.json')
prior = None
progress_at = None
failed = False
if sys.argv[1] == 'recovery':
    prior = json.loads(history.read_bytes())
    assert prior['state'] == 'incomplete' and prior['error'] == 'DeliveryError'
def counters():
    cpu = dict(line.split() for line in (root / 'cpu.stat').read_text().splitlines())
    io = root / 'io.stat'
    text = io.read_text() if io.is_file() else ''
    return [time.monotonic(), int(cpu['usage_usec']), *(
        sum(map(int, re.findall(key + r'=(\\d+)', text))) if io.is_file() else None
        for key in ('rbytes', 'wbytes'))]
start, cpu, read, written = counters()
memory = pending = 0
age = None
print('ready', flush=True)
done = False
while True:
    memory = max(memory, int((root / 'memory.current').read_text()))
    if status.is_file():
        state = json.loads(status.read_bytes())
        pending = max(pending, state['pending_bytes'])
        age = max(age or 0, state.get('oldest_pending_age_seconds') or 0)
    if prior:
        job = json.loads(history.read_bytes())
        if job['heartbeat'] > prior['heartbeat']:
            assert job['job'] == prior['job']
            if job['state'] not in ('running', 'cleaning', 'complete'):
                failed = True
            elif job['parts'] > prior['parts'] and job['rows'] > prior['rows']:
                progress_at = progress_at or job['heartbeat']
    if done:
        break
    done = bool(select.select([sys.stdin], [], [], 2)[0])
end, used, rd, wr = counters()
print(json.dumps(dict(cpu_cores=round((used-cpu)/1e6/(end-start), 3),
    peak_memory_mib=round(memory/2**20, 1), read_bytes=None if rd is None else rd-read,
    written_bytes=None if wr is None else wr-written, peak_pending_bytes=pending if age is not None else None,
    oldest_pending_s=None if age is None else round(age, 1),
    progress_at=progress_at, backfill_failed=failed)))
"""


def percentiles(values, prefix=""):
    values.sort()
    return {f"{prefix}p{p}_ms": round(values[math.ceil(len(values) * p / 100) - 1], 3) for p in (95, 99)}


def main(port, phase, directory, container):
    assert os.environ["GB_CI_DISPOSABLE_HOST"] == os.environ["GETBIBLE_TEST_LOAD"] == "1"
    assert os.environ["GB_TEST_TOKEN"] and phase in PHASES and re.fullmatch("[0-9a-f]{12,64}", container)
    sample = json.loads((directory / "selection.json").read_bytes())
    corpus = {version: fixture(directory, sample, version) for version in ("v2", "v3")}
    receipts = directory / f"{phase}.json"
    rows = json.loads(receipts.read_bytes())
    jobs = []
    print("Starting sustained HTTP", phase, SECONDS, "seconds", flush=True)
    cmd = ["docker", "exec", "-i", "--user", "root", container, "python3", "-IBu", "-c", SAMPLER, phase]
    with subprocess.Popen(cmd, stdin=subprocess.PIPE, stdout=subprocess.PIPE) as sampler:
        assert sampler.stdout.readline() == b"ready\n"
        start = time.monotonic()
        with ThreadPoolExecutor(max_workers=16) as pool:
            for i, (at, route, client, version) in enumerate(schedule(), 1):
                time.sleep(max(0, start + at - time.monotonic()))
                if phase == "recovery" and i == 17:
                    jobs[0][1].result()
                    recovery_start = time.time()
                    (directory / "recovery.measuring").touch()
                # Separate cold keys even if a previous phase's cache survives.
                offset = i * len(PHASES) + PHASES.index(phase)
                assert offset <= 10000
                job = pool.submit(request, port, route, client, version, sample, corpus[version], offset, start + at)
                jobs.append((f"{version}/{route}", job))
            last_submission = time.time()
        duration = time.monotonic() - start
        metrics = json.loads(sampler.communicate(timeout=10)[0])
        assert sampler.returncode == 0

    progress_at = metrics.pop("progress_at")
    failed = metrics.pop("backfill_failed")
    if phase == "recovery":
        metrics["backfill_failed"] = failed
        metrics["backfill_during_load"] = progress_at is not None and recovery_start <= progress_at <= last_submission
    times, dispatch = defaultdict(list), defaultdict(list)
    codes, errors = Counter(), Counter()
    for route, job in jobs:
        try:
            row, elapsed, delay = job.result()
        except Exception as exc:
            # Aggregate by our own check location. Never print exception
            # messages, response bodies, headers or a fixture-derived URL.
            frames = traceback.extract_tb(exc.__traceback__)
            line = next((f.lineno for f in reversed(frames) if f.filename == __file__), 0)
            errors[f"{route}/{type(exc).__name__}/line-{line}"] += 1
            continue
        codes[row["status"]] += 1
        times[route].append(elapsed)
        dispatch[route].append(delay)
        rows.append(row)
    rates = dict(achieved_rps=round(sum(codes.values()) / duration, 2), http_200_rps=round(codes[200] / duration, 2))
    print("Sustained HTTP", phase, json.dumps(dict(
        seconds=round(duration, 2), sent=len(jobs), status=codes, unexpected=sum(errors.values()),
        errors=errors, **rates, **metrics)))
    baseline = directory / "load-reference.json"
    reference = {} if phase == "baseline" else json.loads(baseline.read_bytes())
    if reference:
        print("Published baseline", json.dumps(reference["summary"]))
    timings = {}
    for name, values in sorted(times.items()):
        stats = {**percentiles(values), **percentiles(dispatch[name], "dispatch_")}
        timings[name] = stats
        previous = {"baseline": reference["routes"][name]} if reference else {}
        print("Sustained route", phase, name, json.dumps(dict(count=len(values), **stats, **previous)))
    assert not errors and codes[401] and codes[429]
    assert codes[200] / duration >= 11.6
    if phase == "baseline":
        baseline.write_text(json.dumps(dict(routes=timings, summary=dict(**rates, **metrics))))
    if phase == "recovery":
        assert metrics["backfill_during_load"] and not failed
    assert len({r["request_id"] for r in rows}) == len(rows)
    receipts.write_text(json.dumps(rows))


if __name__ == "__main__":
    if not __debug__:
        raise SystemExit("Load acceptance requires assertions")
    main(int(sys.argv[1]), sys.argv[2], Path(sys.argv[3]), sys.argv[4])
