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


def request(port, route, ip, version, sample, terms, offset):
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
        payload = dict(q=terms[version], limit=3)
    else:
        # The separate functional smoke already warmed limit=3 on each version.
        path += "/" + quote(terms[version]) + "?limit=3"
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
            assert "public" in cache and body
        elif name == "query":
            assert upstream == "BYPASS" and "private" in cache and "no-store" in cache
        elif name == "mcp":
            result = json.loads(body)["result"]
            assert not result["isError"] and "no-store" in cache
            row.update(mcp_method="tools/call", mcp_tool="search_verses", mcp_outcome="success")
        elif route == "post":
            assert upstream != "HIT" and "no-store" in cache and json.loads(body)["results"]
        else:
            assert "public" in cache and upstream == ("HIT" if route == "warm" else "MISS")
            row["cache"] = upstream
    return row, elapsed


# One process in the origin's private cgroup. No repeated manager invocations,
# per-request sampling or file walks. EOF ends sampling after the final reply.
SAMPLER = """
from pathlib import Path
import json, re, select, sys, time
root = Path('/sys/fs/cgroup')
status = Path('/var/lib/getbible/shipper/status.json')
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
    if done:
        break
    done = bool(select.select([sys.stdin], [], [], 2)[0])
end, used, rd, wr = counters()
print(json.dumps(dict(cpu_cores=round((used-cpu)/1e6/(end-start), 3),
    peak_memory_mib=round(memory/2**20, 1), read_bytes=None if rd is None else rd-read,
    written_bytes=None if wr is None else wr-written, peak_pending_bytes=pending if age is not None else None,
    oldest_pending_s=None if age is None else round(age, 1))))
"""


def main(port, phase, directory, container):
    assert os.environ["GB_CI_DISPOSABLE_HOST"] == os.environ["GETBIBLE_TEST_LOAD"] == "1"
    assert os.environ["GB_TEST_TOKEN"] and phase in PHASES and re.fullmatch("[0-9a-f]{12,64}", container)
    sample = json.loads((directory / "selection.json").read_bytes())
    terms = {}
    for version in ("v2", "v3"):
        path = directory / "corpus" / version / sample["translation"] / str(sample["book"]) / "1.json"
        text = json.loads(path.read_bytes())["verses"][0]["text"]
        terms[version] = max(re.findall(r"(?<![\w'’-])[^\W\d_]{3,40}(?![\w'’-])", text), key=len)
    receipts = directory / f"{phase}.json"
    rows = json.loads(receipts.read_bytes())
    jobs = []
    print("Starting sustained HTTP", phase, SECONDS, "seconds", flush=True)
    cmd = ["docker", "exec", "-i", "--user", "root", container, "python3", "-IBu", "-c", SAMPLER]
    with subprocess.Popen(cmd, stdin=subprocess.PIPE, stdout=subprocess.PIPE) as sampler:
        assert sampler.stdout.readline() == b"ready\n"
        start = time.monotonic()
        with ThreadPoolExecutor(max_workers=16) as pool:
            for i, (at, route, client, version) in enumerate(schedule(), 1):
                time.sleep(max(0, start + at - time.monotonic()))
                if phase == "recovery" and i == 17:
                    jobs[0][1].result()
                    (directory / "recovery.measuring").touch()
                # Separate cold keys even if a previous phase's cache survives.
                offset = i * len(PHASES) + PHASES.index(phase)
                assert offset <= 10000
                jobs.append((f"{version}/{route}", pool.submit(request, port, route, client, version, sample, terms, offset)))
        duration = time.monotonic() - start
        metrics = json.loads(sampler.communicate(timeout=10)[0])
        assert sampler.returncode == 0

    times = defaultdict(list)
    codes, errors = Counter(), Counter()
    for route, job in jobs:
        try:
            row, elapsed = job.result()
        except Exception as exc:
            errors[f"{route}/{type(exc).__name__}"] += 1
            continue
        codes[row["status"]] += 1
        times[route].append(elapsed)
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
        values.sort()
        stats = {f"p{p}_ms": round(values[math.ceil(len(values) * p / 100) - 1], 3) for p in (95, 99)}
        timings[name] = stats
        previous = {"baseline": reference["routes"][name]} if reference else {}
        print("Sustained route", phase, name, json.dumps(dict(count=len(values), **stats, **previous)))
    assert not errors and codes[401] and codes[429]
    assert codes[200] / duration >= 11.6
    if phase == "baseline":
        baseline.write_text(json.dumps(dict(routes=timings, summary=dict(**rates, **metrics))))
    assert phase != "recovery" or (directory / "recovery.importing").exists()
    assert len({r["request_id"] for r in rows}) == len(rows)
    receipts.write_text(json.dumps(rows))


if __name__ == "__main__":
    if not __debug__:
        raise SystemExit("Load acceptance requires assertions")
    main(int(sys.argv[1]), sys.argv[2], Path(sys.argv[3]), sys.argv[4])
