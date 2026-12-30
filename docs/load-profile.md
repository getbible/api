# Sustained HTTP comparison

In **Actions → Upgrade acceptance → Run workflow**, select the candidate branch
and enable **Compare sustained HTTP load through RustFS outage and recovery**.
A same-repository PR can also opt in by including `[sustained-http]` in the
head commit subject. Ordinary PRs keep the short checks. The workflow uses
the [existing disposable origin, private inputs and cleanup](DOCKER_ACCEPTANCE.md).
It publishes no images and sends no traffic to a production hostname.

For a repeatable local run with the generated fixture, use a disposable
Linux amd64 host with cgroup v2, rootful Docker Compose, HAProxy, Python
with venv, jq, curl, unzip, OpenSSL and registry read access. Start from
the repository root with the locally built candidate tagged
`getbible-api-test:ci`. The generated sample exercises the harness. The
hosted comparison uses the selected private book on both images.

```bash
(
    set -Eeuo pipefail
    export RUNNER_TEMP GB_CI_DISPOSABLE_HOST=1 GETBIBLE_TEST_RUSTFS=1 GETBIBLE_TEST_LOAD=1
    RUNNER_TEMP="$(mktemp -d)"
    trap 'rm -rf -- "${RUNNER_TEMP:?}"' EXIT
    export GETBIBLE_TEST_PREVIOUS_IMAGE
    GETBIBLE_TEST_PREVIOUS_IMAGE="$(bash tests/integration/previous-image.sh 3.8.0)"
    bash tests/integration/rustfs-generated.sh
    bash tests/integration/docker.sh
)
```

## Workload

The [driver](../tests/integration/rustfs_load.py) runs for two minutes per
phase after separate contract checks and cache warm-up. Each phase spans
multiple 15-second adaptive samples and, on the configured candidate,
three-second log rotation intervals.

| Phase | What the runner measures |
| --- | --- |
| Baseline | Published image with the same API configuration and corpus |
| Live | Candidate with the independent RustFS container accepting uploads |
| Offline | Candidate while RustFS is stopped and unacknowledged files accumulate |
| Recovery | Traffic starts first, then RustFS restarts, the queue drains and the CLI starts historical import during the load |

The fixed seed schedules 2,496 requests per phase at 20.8 requests/s on
average. Sixteen workers issue independent HTTP requests through loopback.
Normal traffic is 16 requests/s with one second at 64 requests/s every
15 seconds. Half the ordinary requests target one synthetic client address,
30% come from ten more and the rest use a longer tail. Two additional
one-second bursts of 96 static reads come from a separate address 75 seconds
apart. The test CLI sets static access to 10 requests/s with a burst of 72
to exercise HTTP 429 and `Retry-After: 60`. Search and MCP use the normal
metered policy. Query stays token-only, with valid and unauthorized calls.

Both versions serve static chapters, private reference queries, warm search
GETs, cold search GETs with unique pagination keys, uncached POST searches
and MCP `search_verses` calls. Cold refers to nginx cache misses. The
driver leaves the runtime corpus cache and filesystem page cache intact.
The short route checks and their warm-up stay outside load timings.
Each successful measured response is checked against the selected corpus.
Static chapter bytes must match. Query and MCP must return the requested
verse. Search checks pagination, match counts and the verses on each page,
including empty pages beyond the last match.

## Reading the results

Compare each phase with the published baseline in the Actions output.
The driver reports completed and successful requests/s, HTTP status counts,
unexpected errors and per-version, per-operation p95 and p99 milliseconds.
The HTTP timings run from the start of the request through the last response
byte. Separate `dispatch_p95_ms` and `dispatch_p99_ms` measure delay from
the scheduled arrival until a worker starts that request. Rising dispatch
delay indicates the load generator fell behind its intended schedule.
It also reports mean CPU cores, sampled peak memory including file cache,
block I/O byte deltas and peak pending bytes and oldest pending age. A single
process samples origin memory every two seconds, reads the latest shipper
snapshot twice a second, and reports CPU throttling and pressure deltas.
For each half-second interval the sampler checks for application log inode
changes, service process changes, CPU throttling per service and on the
origin, and at least 5 ms of CPU, I/O or memory pressure on the origin. The reported
`overlap_counts` arrays count dynamic requests, those exceeding 20 ms
and those exceeding 50 ms, in that order. The `all` entry covers the full
phase. Rotation and process changes only count for the corresponding API
and version. A request may overlap several conditions. A sampled change
shows timing proximity and cannot establish a cause. `worker_groups`
counts observed service groups at the end, with four expected. A null
counter means the corresponding controller or shipper is unavailable.

Recovery starts from the failed offline import. The sampler must observe
the same job acknowledge additional parts and rows before the last scheduled
request is submitted. A fresh failure during recovery fails the test.
The final check still requires the import and local cleanup to finish.

The optional test requires at least 11.6 successful HTTP 200 responses/s,
expected rejections and zero unexpected failures. The independent DuckDB
reader reconciles all measured
smoke and load IDs, status codes and response byte counts exactly once
after drain. A failed import must preserve its sources. No scripture,
request bodies, credentials or receipts are uploaded as job artifacts.

## Diagnosing dynamic request latency

Only the sustained job attaches a timing observer to the disposable
query and search units on both images before warm-up. It times the Python
logging handler and records garbage collections of at least 1 ms in the
serving process. The observer and trace files live under `/run` in the
test containers. The reader uses temporary response IDs to correlate
measurements. A missing handler trace for a measured dynamic request
fails the comparison. Only aggregate results reach Actions.

After recovery, four 12-second blocks compare the same warm API processes
with shipping active, paused, paused and active. Each block sends 576
dynamic requests with the same schedule and distinct cold cache keys.
The worker drains the paused backlog before the last block. These 2,304
requests bring the total to 12,864 measured requests plus the archive
fixture when upgrading a 3.x baseline. The ordinary smoke job is unchanged.

For each version and route, the reader orders observations by client time
and prints the same request at each layer for p50, p95, p99 and the maximum.
The columns are elapsed time, dispatch delay, time through response headers,
Nginx time, upstream time, app time before logging, time from the log stamp
to the last byte, handler duration and overlapping GC time. Measurements
overlap and must not be added. The log timestamp has millisecond precision.
Missing values are null. A slow upstream with fast app and handler times
can include queuing and scheduling before the application starts.

The sustained job flags a p99 that exceeds both twice the reference and
the reference plus 20 ms. It fails for the same dynamic route in at least
two of live, offline and recovery against baseline, or an active versus
paused regression in the controlled comparison. This catches the previously
observed v2 and v3 cold search spikes without treating one noisy sample
as proof of a production slowdown. It is a regression check, not a
production service level.

## What counts as origin traffic

The managed nginx access log covers requests reaching the serving vhost
with access logging enabled. The separate native HTTP-to-HTTPS redirect
server has no managed per-domain access log. The hidden-path rejection
location explicitly disables access logging. CDN cache hits served before
the origin never reach nginx. These exclusions are unchanged. Deployment
probes and internal MCP calls can produce additional observations outside
the measured client receipts.
