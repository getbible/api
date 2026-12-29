# Deployment objectives and decisions

This records the reasons for the native and Docker deployment design. Use it
with [DOCKER.md](DOCKER.md), [OPNSENSE_HAPROXY.md](OPNSENSE_HAPROXY.md), and
[CLOUDFLARE.md](CLOUDFLARE.md) when changing implementation or operator flows.

## 1. Availability and legitimate consumption

getBible should be consumed heavily. Fast access and high availability are
product objectives. Origin rate limits protect finite server capacity; they
are not a contractual count of every public request. An anonymous caller on
an open or metered domain may receive many responses from Cloudflare without
reaching an origin limit or appearing in origin logs. This is intended:
the CDN should absorb repeated public reads.

Bearer-token holders retain unlimited access under the existing access model.
Token-only data stays private and must pass authentication even if an earlier
public version of that URL was cached. Authentication failures, rate-limit
responses and private data must never become shared public cache entries.
Documentation, discovery, preflights and health remain public as specified by
the endpoint contracts.

Trusted source repositories and sanctioned operators remain trusted. Builders
own corpus correctness; this manager publishes their committed files
faithfully and atomically. Docker support does not introduce downstream corpus
validation, checksums sweeps, repository approval gates, extra user quotas or
mandatory production corpus load tests.

## 2. One system container, same management model

Keep native installation and add Docker as an execution mode in the same
codebase. Execution mode and TLS ownership are separate settings: a native
host can also use external TLS. Test fixture path redirection (`GB_PREFIX`)
is not Docker detection.

The Docker deployment is one Linux system container with systemd as PID 1.
It contains nginx, all configured domains, static synchronization, query and
search services, timers, journals, RustFS shipping and the CLI manager.
Systemd continues to provide service users, sandboxes, resource controls,
socket activation, readiness, scheduling and generation retirement.

Each static domain keeps its own sync identity. Runtime kinds retain the
existing one-domain-per-kind layout: one query domain and one search domain
can each contain supported version endpoints. This change does not introduce
arbitrary duplicate query/search installations under conflicting paths.

`getbible` is an executable command in the image, linked to the existing
manager. It is not a shell alias and works in both interactive terminals and
noninteractive `docker compose exec` commands. Operators need only the
deployment files on the host; no manager checkout or host wrapper is needed.

## 3. Domain routing and TLS responsibilities

Cloudflare proxies public HTTPS traffic to OPNsense HAProxy over HTTPS.
HAProxy owns the origin certificates and their renewal, then sends HTTP to
one published Docker port on the LAN. Container nginx dispatches by the
preserved HTTP `Host`, so domains do not need separate published ports.

Cloudflare uses Full (strict): its TLS peer is HAProxy. The plaintext LAN leg
does not justify Flexible SSL mode. External TLS mode serves complete nginx
virtual hosts over HTTP and retains public HTTPS URLs. Native managed TLS
continues to use Certbot.

HAProxy preserves `Host` and `Authorization`, verifies the source before
accepting Cloudflare's client-address header, and sends one normalized client
address and the public scheme to nginx. nginx trusts only the configured
proxy peers. nginx owns bearer validation and supplies the internal token ID;
raw bearer credentials are stripped before the runtime application.

No launch or restart silently takes over public DNS. Staging and explicit
go-live remain meaningful with either TLS owner. External go-live checks the
local HTTP origin separately from the public HTTPS route and its externally
managed certificate.

## 4. Cloudflare Free is the baseline

Cloudflare management remains optional and off by default for native installs.
The supplied external-proxy Docker profile uses proxied Cloudflare and public
cache respect mode by default. API clients receive JSON data and problem
documents without an intentional browser challenge flow.

Public GET/HEAD responses are eligible for edge caching with their configured
freshness policy, including parameterized requests when the complete query
string is preserved in the cache key. Authorization-bearing requests bypass
the edge cache so the origin's token behavior still executes. Token-only
transitions install bypass rules and purge previously public hostname content.

Use features available to Free zones unless the operator explicitly selects
paid capabilities and the actual zone entitlement supports them. Payment is
not implied by the presence of an API token. Rule capacity is shared with
other subdomains in a zone; update only getBible-owned records and rules.
Document any zone-wide prerequisite instead of silently changing unrelated
sites. Cloudflare-specific plans, limits and known error/challenge limitations
belong in [CLOUDFLARE.md](CLOUDFLARE.md).

## 5. Prepared images and explicit releases

GitHub Actions publishes the tested manager package to VDM before building the
release images. Each image installs the exact `getbible-api` release from the
signed feed and checks its source revision. The server Compose file pulls the
accepted image from GitHub Container Registry. Docker adds OS dependencies, reviewed
Python distributions and the pinned runtime dependency artifacts needed to deploy the offered runtime
implementations without runtime Internet package installation or compilation.
The operator still selects domains, endpoints, data repositories, access modes
and credentials; Bible data is obtained through the existing synchronization
workflow rather than embedded as a production corpus in the image.

Build release images only after a pull request merges into `main` and its
manager package is published, then publish the
accepted image as `latest` and the reviewed number in `VERSION`. Every main
merge must increase that number; PR validation checks the explicit
`Release-Version:` answer and deployment defaults, and the main workflow
rechecks against the previous main commit before building. Default the production
example to a numbered release; operators can select `latest` to follow accepted
main updates. Patch, minor and major numbers describe fixes, compatible features
and breaking changes. These deployment-software versions are independent of
Bible API endpoint versions. A numbered tag must not be overwritten.

Docker manager and OS-package updates arrive in a new image chosen and pulled on the host. After restoring
saved services, `getbible-image-update.service` automatically applies a new or
previously unapplied release to management services and enabled endpoints.
Runtime updates use bundled dependencies, overlapping candidates, readiness,
graceful nginx reload and retained rollback generations. Bible source data is
neither fetched nor scanned by image application; DNS and certificates remain
unchanged. Native installations receive manager files from APT or the upstream Git branch. Operators apply the installed version to domains explicitly.

Record `APPLIED_VERSION` and update status in
`/var/lib/getbible/state/image-update.conf`, advancing the applied release only
after success. An already applied image skips refresh on restart; a failed
candidate preserves its serving generation and reports the cause. `getbible
update` reapplies or retries the installed image; `status` exposes release and
application state, while `doctor` remains diagnostic. Replacing a whole container
still causes an initial service restart before these application transactions.

## 6. Configuration and persistence

Environment settings take precedence over saved global settings; saved settings
take precedence over defaults. The manager must identify environment-controlled
settings and avoid claiming to persist an effective override. Credentials can
be supplied through supported mounted-file settings. Per-domain choices and
tokens remain in the existing registry.

All managed persistent state can live under one host directory. Subdirectory
mounts preserve the native paths used by services. This includes configuration,
data and release trees, runtime interpreters and releases, SSH identities,
custom pages, caches, logs, journals, generated units and backups. Immutable
image code lives outside mounts that could hide a replacement image.

A structured UID/GID registry and readable identity log preserve managed
accounts across container replacement. Restore accounts and groups before
services can read mounted files. Validate name/number conflicts first; do not
resolve them by indiscriminately changing ownership of the entire dataset.
Backups preserve numeric ownership, ACLs, symlinks and hard links.

In 4.0 the CLI and menu own management. Remove the former dashboard route,
broker, collector and log rotation timer before restoring persisted services.
Upgrade alone keeps 3.x history in place. The historical move is an
operator decision. **Starting backfill authorizes automatic local source
removal after delivery.** Once RustFS acknowledges all parts and the
completion manifest, persist a durable receipt before removing only
unchanged inventoried database files, their WAL/SHM sidecars and closed
legacy archives. Resume interrupted cleanup from that receipt. Exclude
active files, independent recovery backups, CLI state and API serving
data. See [log delivery](LOGGING.md) for the cutover procedure.

Keep object storage out of the public request path. Producers write local
buffers. An independent systemd shipper closes batches and sends
Zstandard-compressed Parquet to RustFS using conditional PUTs. Use the
same encoder for historical traffic. Keep PyArrow in a dedicated directory
for the two workers and run analysis off-host. Keep unacknowledged batches on disk, alert on
pressure and monitor free space. RustFS owns long-term retention and recovery.
Use a write-only service identity with credentials in mounted files. This
change leaves runtime caches and storage accounting independent of log delivery.

## 7. Resource budgets and performance

Docker sets an aggregate memory limit. The manager budgets resources across
the active runtime endpoints under the effective cgroup limit, with room for
nginx, systemd, file cache, synchronization, request work and overlapping
deployment generations. Native deployments can opt into an explicit aggregate
application budget while retaining host memory for other services.

Workers, concurrency, warm translations and librarian cache entry limits are
capacity choices; a cache entry is not a fixed number of bytes. A memory cap
does not guarantee that every translation can remain warm or that any workload
will have the same throughput. The kernel can terminate processes at a hard
limit. When a candidate cannot fit, preserve the serving generation and report
the capacity problem. Use the librarian's public controls; extend that project
if more precise cache behavior is needed.

Docker adds no request-time compilation. The native and container paths retain
nginx and Unix-socket runtime dispatch. Performance conclusions must come from
equivalent-resource measurements; warm/cold caches, concurrency and memory
pressure matter more than an invented universal overhead percentage.

## 8. Acceptance and ownership

Repository tests cover rendering and behavior; the system container also needs
real rootful Linux/cgroup-v2 acceptance. Preserve service sandbox protections
and document the container authority necessary for systemd. A Dockerfile alone
does not establish that nested services boot or that resource controls work.

Deployment acceptance verifies two domains through the same backend port,
forwarded identity and public scheme, bearer handling, public cache hits,
private cache bypass, clean shutdown, container recreation with the same
numeric owners and keys, and runtime rollback. Use disposable test fixtures.
An integration guide does not mean a customer's firewall or Cloudflare account
has been changed or validated. Record the actual installed versions and test
results when the deployment is commissioned.

## Updating the log encoder and CI dependencies

Each management release ships its own `src/apps/telemetry/requirements.txt`.
Run `tools/update-encoder.sh` after changing that version, or pass the new
release as its only argument. Review the generated digests for all supported
CPython and Linux architecture pairs. A missing or yanked wheel aborts the
update. Installation checks these hashes and uses an isolated version and
Python ABI directory. Rolling back the management release selects its own
encoder. Request workers never resolve or load PyArrow.

CI follows official action major tags, including the attestation action.
These tags can move between runs, so the project trusts those publishers
to update the code that receives each job's permissions. Review major
upgrades, restrict workflow edits and keep release permissions confined to
the jobs that use them. The comparison image follows `:latest` and is
identified once per run. Package signatures, wheel digests, artifact
checksums, provenance and retry content IDs still protect the data they
identify.
