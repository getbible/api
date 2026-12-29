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
    started_at = time.time()
    start = time.monotonic()
    try:
        client.request("POST" if payload else "GET", path, body=payload, headers=headers)
        response = client.getresponse()
        ttfb = (time.monotonic() - start) * 1000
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
    delay = (start - scheduled) * 1000
    row.update(route=f"{version}/{route}", started_at=started_at, elapsed_ms=elapsed,
               ttfb_ms=ttfb, dispatch_ms=delay)
    return row, elapsed, delay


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
def controller(name):
    try:
        return (root / name).read_text()
    except OSError:
        return None
def counters():
    cpu = dict(re.findall(r'^([a-z_]+) ([0-9]+)$', controller('cpu.stat') or '', re.M))
    values = {key: int(cpu[key]) if key in cpu else None
              for key in ('usage_usec', 'nr_throttled', 'throttled_usec')}
    io = controller('io.stat')
    for key, field in (('rbytes', 'read_bytes'), ('wbytes', 'written_bytes')):
        values[field] = None if io is None else sum(map(int, re.findall(key + r'=([0-9]+)', io)))
    for kind in ('cpu', 'io', 'memory'):
        # PSI "some" is time with at least one task waiting, in microseconds.
        match = re.search(r'^some .* total=([0-9]+)$', controller(kind + '.pressure') or '', re.M)
        values[kind + '_pressure_usec'] = int(match[1]) if match else None
    return values
start = time.monotonic()
before = counters()
memory = age = None
pending = 0
samples = []
def workers():
    identities = {}
    for kind in ('query', 'search'):
        for version in ('v2', 'v3'):
            label = kind + '-' + version
            log = Path('/var/log/getbible') / (kind + '.example.test') / 'app' / (version + '.log')
            try:
                inode = log.stat().st_ino
            except FileNotFoundError:
                inode = None
            processes = []
            throttled = 0
            for unit in (root / 'system.slice').glob('getbible-' + label + '-*.service'):
                processes.extend((controller(unit / 'cgroup.procs') or '').split())
                match = re.search(r'^nr_throttled ([0-9]+)$', controller(unit / 'cpu.stat') or '', re.M)
                if match:
                    throttled += int(match[1])
            identities[label] = (inode, sorted(processes), throttled)
    return identities

previous = workers()
previous_cpu = before
previous_time = time.time()
next_check = start
print('ready', flush=True)
done = False
while True:
    if sys.argv[1] not in ("probe1", "probe2") and status.is_file():
        state = json.loads(status.read_bytes())
        pending = max(pending, state['pending_bytes'])
        age = max(age or 0, state.get('oldest_pending_age_seconds') or 0)
    current_cpu = counters()
    current_workers = workers()
    flags = {}
    for label, (inode, pids, throttled) in current_workers.items():
        old_inode, old_pids, old_throttled = previous[label]
        if throttled > old_throttled:
            flags.setdefault('service_throttled', []).append(label)
        if inode and old_inode and old_inode != inode:
            flags.setdefault('rotation', []).append(label)
        if pids != old_pids:
            flags.setdefault('workers', []).append(label)
    for name, limit in [('nr_throttled', 1), ('cpu_pressure_usec', 5000), ('io_pressure_usec', 5000),
                        ('memory_pressure_usec', 5000)]:
        a, b = previous_cpu[name], current_cpu[name]
        if a is not None and b is not None and b - a >= limit:
            flags[name] = ['all']
    stamp = time.time()
    if flags:
        samples.append([previous_time, stamp, flags])
    previous, previous_cpu, previous_time = current_workers, current_cpu, stamp
    now = time.monotonic()
    if done or now >= next_check:
        next_check = now + 2
        current = controller('memory.current')
        if current is not None:
            memory = max(memory or 0, int(current))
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
    # Read the existing one-second shipper snapshot without invoking the manager.
    done = bool(select.select([sys.stdin], [], [], 0.5)[0])
deltas = {key: value - before[key] if value is not None and before[key] is not None and value >= before[key] else None
          for key, value in counters().items()}
used = deltas.pop('usage_usec')
print(json.dumps(dict(**deltas, cpu_cores=None if used is None else round(used/1e6/(time.monotonic()-start), 3),
    peak_memory_mib=None if memory is None else round(memory/2**20, 1),
    worker_groups=sum(bool(pids) for _, pids, _ in previous.values()), samples=samples,
    peak_pending_bytes=pending if age is not None else None,
    oldest_pending_s=None if age is None else round(age, 1),
    progress_at=progress_at, backfill_failed=failed)))
"""


def percentiles(values, prefix=""):
    values.sort()
    return {f"{prefix}p{p}_ms": round(values[math.ceil(len(values) * p / 100) - 1], 3) for p in (95, 99)}


def overlap_counts(windows, rows):
    """Overlapping samples are evidence of timing, not causality."""
    counts = defaultdict(lambda: [0, 0, 0])
    for row in rows:
        if "route" not in row:
            continue
        version, route = row["route"].split("/")
        if route not in ("cold", "query", "post"):
            continue
        unit = ("query-" if route == "query" else "search-") + version
        start = row["started_at"]
        end = start + row["elapsed_ms"] / 1000
        seen = {"all"}
        for a, b, events in windows:
            if start <= b and end >= a:
                seen.update(k for k, targets in events.items() if unit in targets or "all" in targets)
        for name in seen:
            counts[name][0] += 1
            counts[name][1] += row["elapsed_ms"] > 20
            counts[name][2] += row["elapsed_ms"] > 50
    return dict(counts)


def probe_schedule(block):
    """Repeated, equal mixes. Reserve offsets absent from the four main phases."""
    offset = (i * len(PHASES) + block for i, (_, route, _, _) in enumerate(schedule(), 1)
              if route != "cold")
    for i in range(12 * 48):
        route = ("cold", "query", "post")[i % 3]
        yield (i / 48, route, f"192.0.2.{101 + i % 23}", "v2" if i % 2 else "v3",
               next(offset) if route == "cold" else 0)


def workload(phase):
    if phase.startswith("probe"):
        yield from probe_schedule(int(phase[-1]))
    else:
        for i, (at, route, client, version) in enumerate(schedule(), 1):
            # Keep cache-miss pagination keys distinct across all phases.
            yield at, route, client, version, i * len(PHASES) + PHASES.index(phase)


def main(port, phase, directory, container):
    assert os.environ["GB_CI_DISPOSABLE_HOST"] == os.environ["GETBIBLE_TEST_LOAD"] == "1"
    assert os.environ["GB_TEST_TOKEN"] and re.fullmatch("[0-9a-f]{12,64}", container)
    sample = json.loads((directory / "selection.json").read_bytes())
    corpus = {version: fixture(directory, sample, version) for version in ("v2", "v3")}
    probe = bool(re.fullmatch("probe[0-3]", phase))
    assert phase in PHASES or probe
    receipts = directory / ("recovery.json" if probe else f"{phase}.json")
    rows = json.loads(receipts.read_bytes())
    jobs = []
    previous_count = len(rows)
    print("Starting sustained HTTP", phase, flush=True)
    cmd = ["docker", "exec", "-i", "--user", "root", container, "python3", "-IBu", "-c", SAMPLER, phase]
    with subprocess.Popen(cmd, stdin=subprocess.PIPE, stdout=subprocess.PIPE) as sampler:
        assert sampler.stdout.readline() == b"ready\n"
        start = time.monotonic()
        with ThreadPoolExecutor(max_workers=16) as pool:
            for i, (at, route, client, version, offset) in enumerate(workload(phase), 1):
                time.sleep(max(0, start + at - time.monotonic()))
                if phase == "recovery" and i == 17:
                    jobs[0][1].result()
                    recovery_start = time.time()
                    (directory / "recovery.measuring").touch()
                assert offset <= 10000
                job = pool.submit(request, port, route, client, version, sample, corpus[version], offset, start + at)
                jobs.append((f"{version}/{route}", job))
            last_submission = time.time()
        duration = time.monotonic() - start
        metrics = json.loads(sampler.communicate(timeout=10)[0])
        assert sampler.returncode == 0

    samples = metrics.pop("samples")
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
        if probe:
            row["probe"] = ("active", "paused", "paused", "active")[int(phase[-1])]
        rows.append(row)
    metrics["overlap_counts"] = overlap_counts(samples, rows[previous_count:])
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
    assert not errors
    if probe:
        assert codes == {200: 576}
    else:
        assert codes[401] and codes[429]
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
