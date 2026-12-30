# RustFS rotation and direct DuckDB reads

The 4.0.1 default is `GETBIBLE_RUSTFS_ROTATE_SECONDS=120`. The original
trial below compared 15 and 120 seconds. Two-minute rotation reduced object
count eightfold and cut Parquet bytes by about 38%. Allow about two minutes
plus upload time before quiet traffic appears. The 8 MiB size trigger can
rotate busy files sooner. Actual delivery also depends on queue health.
These results predate event-hour partitioning. A batch spanning multiple
hours can now produce more than one object.

## Workload

The benchmark starts a fresh RustFS process bound to loopback, generates
temporary credentials and removes the working directory on exit. It uses no
production data, API servers or existing buckets. The recorded run used Linux
x86-64, Python 3.12.16, RustFS 1.1.0, PyArrow 27.0.0, boto3 1.45.9 and
DuckDB 2.0.1 with its matching httpfs extension.

The archive trial replays seven synthetic UTC days at 1,000,000 origins per
day and 2,500 distinct IPv6 addresses. Static, query, search and MCP requests
make up 60%, 20%, 10% and 10% of the stream respectively. Each accepted
dynamic request adds an application record. Every 67th request receives 429
before it reaches the application. Fixed synthetic shapes pass through
`event_line` once. Both schedules then use the same generated timestamps,
IDs and addresses. The production encoder and conditional PUT client write
one small batch per interval without waiting for seven days to elapse.
These compact record shapes do not predict the size of actual operator logs.

Each query opens a fresh DuckDB connection and reads the selected Parquet
objects directly over S3 with four threads and a 1,800 MB memory limit.
The timer includes discovery, HTTP reads and aggregation. The query filters
by event time and `origin_candidate`, then checks total and distinct
origin IDs, distinct IPs, 429s, and first and last timestamps. This fixture
has one edge row per request and no historical overlap. A dashboard query
that also joins application metadata or resolves duplicate history will cost
more. The object server and reader run on the same machine. Caches were
not explicitly cleared. Timings are individual observations.

## Direct DuckDB reads

| Range | Rotation | Objects | Parquet bytes | Footer bytes | Query time |
|---|---:|---:|---:|---:|---:|
| 24 h | 15 s | 5,760 | 100,506,330 | 29,370,240 | 4.032 s |
| 24 h | 120 s | 720 | 61,867,008 | 3,695,040 | 0.804 s |
| 7 d | 15 s | 40,320 | 703,551,043 | 205,591,680 | 26.658 s |
| 7 d | 120 s | 5,040 | 433,109,233 | 25,865,280 | 5.430 s |

The 120-second schedule cut query time by about 80% for both ranges. Footer
bytes include the trailing length and magic marker and are part of the
Parquet totals. Both schedules returned 1,000,000 unique origins and 14,926
rate-limited requests over 24 hours, then 7,000,000 and 104,482 over seven
days. Every query confirmed exactly 2,500 distinct IPs and the first and
last seconds of its range. This replay groups objects by interval start,
so the 24-hour query scans one UTC date. In operation, partition time
reflects rotation. Include any later partitions that might contain delayed
events when filtering by event time.

## Delivery and recovery

| Rotation | Events sampled | Median lag | Oldest event | Sealed files | ACKed objects | Drain time | Origins/s |
|---|---:|---:|---:|---:|---:|---:|---:|
| 15 s | 16 | 7.605 s | 15.129 s | 280 | 40 | 49.118 s | 141.4 |
| 120 s | 121 | 60.269 s | 120.398 s | 35 | 5 | 5.711 s | 1,216.2 |

For each interval, a real shipper took one fresh runtime event roughly every
second until its first acknowledged PUT. Lag measures each append through that
acknowledgement. Nginx buffering and network latency between hosts would add
time to the deployed path.

The replay trial starts with a closed queue representing ten minutes of
mixed traffic. It contains 6,945 origins and 2,464,625 raw bytes per schedule.
The shipper checks leases, encodes, uploads, records acknowledgements and
removes the sealed files. It pauses one second between passes. Both queues
drained completely. The trial excludes incoming traffic, systemd limits and
the historical database importer. It ran concurrently with the lag trial.
These results do not establish production recovery capacity.

## Reproduce on a disposable Linux x86-64 host

Run from the repository root with Bash, Python 3.12 with venv, curl, jq, unzip,
gzip and sha256sum available. The full trial writes 45,360 temporary objects.
The installation steps download public dependencies. The benchmark processes
use temporary local storage and communicate with their own RustFS on loopback.

```bash
(
set -Eeuo pipefail
umask 077
ROOT="$PWD"
TEST_ROOT="$(mktemp -d)"
trap 'rm -rf -- "$TEST_ROOT"' EXIT
exec 3>&1
source tests/integration/rustfs-acceptance.sh
rustfs_download rustfs '^rustfs-linux-x86_64-musl-v[0-9.]+[.]zip$' rustfs.zip
unzip -p "$TEST_ROOT/rustfs.zip" rustfs > "$TEST_ROOT/rustfs"
chmod 700 "$TEST_ROOT/rustfs"
python3 -m venv "$TEST_ROOT/venv"
py="$TEST_ROOT/venv/bin/python"
"$py" -m pip install --only-binary=:all: --no-deps --require-hashes -r src/apps/telemetry/requirements.txt
"$py" -m pip install --only-binary=:all: 'duckdb>=1.4.4,<3' 'boto3>=1.34,<2'
version=$("$py" -c 'import duckdb; print(duckdb.__version__)')
curl -fsSL --retry 3 "https://extensions.duckdb.org/v$version/linux_amd64/httpfs.duckdb_extension.gz" |
    gzip -dc > "$TEST_ROOT/httpfs.duckdb_extension"
export no_proxy=127.0.0.1 NO_PROXY=127.0.0.1
"$py" -B tools/benchmark_rustfs.py --rustfs "$TEST_ROOT/rustfs" \
    --httpfs "$TEST_ROOT/httpfs.duckdb_extension" --workers 6
"$py" -B tools/benchmark_delivery.py --rustfs "$TEST_ROOT/rustfs"
)
```

For a shorter archive run use `--days 1`. The commands run sequentially for
easier interpretation. Newer releases, CPU contention, storage latency,
network distance and log contents will affect the results.
