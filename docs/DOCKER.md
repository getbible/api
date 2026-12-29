# Docker deployment

The production deployment pulls a GHCR image built with `getbible-api`
installed directly from the signed VDM APT repository.
The image adds its boot environment, OS dependencies and offline runtime
bundle. The Docker host only needs the image and deployment files. A single
container runs systemd, nginx, the existing menu, static synchronization,
query/search and MCP runtimes, maintenance services and a RustFS log shipper. OPNsense HAProxy remains
external and terminates HTTPS. See [deployment decisions](DEPLOYMENT_DECISIONS.md)
for the design objectives and [OPNSENSE_HAPROXY.md](OPNSENSE_HAPROXY.md) for
the complete OPNsense setup order, backend-pool field values, automatic
Cloudflare client-IP recognition, direct HTTPS access and certificate routing.

## 1. Host requirements

Use a Linux host with rootful Docker Engine, the Docker Compose plugin and
cgroup v2. The image uses Debian 13 (`debian:trixie-slim`) to reduce the base
footprint. The complete image includes systemd and all supported offline Python
runtimes. Identical wheels in their bundles share storage through hard links.
Native installation supports Ubuntu 24.04 and 26.04. Use the image variant for the host's CPU
architecture. Production should run natively on AMD64 or ARM64, not through
CPU emulation. Rootless Docker, Docker Desktop and cgroup-v1 hosts are not the
supported system-container profile.

Inspect the host before deployment:

```sh
uname -m
docker version
docker compose version
docker info --format 'cgroup={{.CgroupVersion}} driver={{.CgroupDriver}} security={{json .SecurityOptions}}'
```

The supplied Compose file intentionally retains systemd. It uses a private
cgroup namespace, `SYS_ADMIN` for nested service mount namespaces and
`apparmor:unconfined` because Docker's default AppArmor profile prevents those
mounts. Docker's default seccomp filter remains in use. It does not request
`privileged`, bind the host cgroup hierarchy, mount the Docker socket or share
host account databases. This is broader container authority than an ordinary
single-process web container; the image is managed as trusted system software.
Individual endpoint units still drop capabilities and enforce their existing
users, read-only paths and sandbox settings.

The entrypoint checks for cgroup v2 and a private cgroup namespace before
making its own cgroup tree writable. A host that cannot support the required
isolation reports an initialization error; do not remove service protections
to conceal that error. Commissioning requires a real systemd/container boot
and service test on the actual host, not only a successful image build.

## 2. Obtain deployment files and authenticate

Already running 3.8.0? Keep your deployment files and use the
[Docker migration](#from-380-to-401) below.

Download [compose.yaml](../compose.yaml) and [.env.example](../.env.example)
from the repository on your workstation, then copy them
into the deployment directory on the Docker host, such as
`/srv/getbible-deployment`. Name the settings file `.env`. Use the files from
the same release as the image; the server needs no Git checkout or build tools.

The image is `ghcr.io/getbible/api`. For a private package, authenticate Docker
once with a dedicated account's read-only package token, using the same host
user that runs Compose. Docker retains that login for subsequent pulls; selecting
`GETBIBLE_IMAGE_TAG=latest` does not require authenticating again for each image.
See [private registry access](REGISTRY_ACCESS.md) for account/package access,
token permissions, credential storage and the complete login/update commands.
Registry credentials stay on the host and are not application environment
variables or endpoint SSH deploy keys.

## 3. Set the installation settings

Set the actual LAN/proxy and WAN addresses in `.env` before startup:

```dotenv
GETBIBLE_IMAGE_TAG=4.0.1
GETBIBLE_DATA_ROOT=/srv/getbible-data
GETBIBLE_BIND_ADDRESS=10.0.0.20
GETBIBLE_HTTP_PORT=8080
GETBIBLE_MEMORY_LIMIT=4g
GETBIBLE_CPU_LIMIT=2.0
GETBIBLE_TLS_MODE=external
GETBIBLE_TRUSTED_PROXY_CIDRS=10.0.0.1/32
GETBIBLE_PUBLIC_SCHEME=https
GETBIBLE_ORIGIN_HTTP_PORT=80
GETBIBLE_DEFAULT_DEPLOY_MODE=staged
GETBIBLE_CLOUDFLARE_ENABLED=true
GETBIBLE_DEFAULT_CLOUDFLARE_MODE=proxied
GETBIBLE_DEFAULT_CLOUDFLARE_CACHE=respect
GETBIBLE_DEFAULT_CLOUDFLARE_FEATURES=free
GETBIBLE_SERVER_PUBLIC_IPV4=203.0.113.20
GETBIBLE_SERVER_PUBLIC_IPV6=none
```

The addresses above are examples. Public addresses must identify the firewall
origin reachable by Cloudflare, not a Docker address or an unrelated local
IPv6 interface. Set unused IPv6 to `none`; an empty setting preserves existing
AAAA records, so it does not disable IPv6. The example publishes
one HTTP port for all domains; open that LAN route from HAProxy. The template
defaults to `0.0.0.0`, so select the intended LAN address for production.

Cloudflare can still advertise IPv6 edge addresses for a proxied hostname
whose origin uses IPv4 only. This does not require an origin AAAA record or
an IPv6 listener on HAProxy. Follow the [IPv4-only origin explanation](OPNSENSE_HAPROXY.md#ipv4-only-origins-and-ipv6-visitors)
and [backend-pool form settings](OPNSENSE_HAPROXY.md#5-create-the-backend-pool).

Configure the Cloudflare API token through the menu or a supported environment
setting, with permissions described in [CLOUDFLARE.md](CLOUDFLARE.md). Starting
an empty container does not create domains or take over DNS. Staged domains
can be prepared before the explicit public go-live.

### RustFS log delivery

The image build installs and verifies the PyArrow encoder in a separate
directory for the two log workers. Both write Zstandard-compressed Parquet.
Container startup and the public API workers never download log dependencies.
Use the [DuckDB reader](../tools/README.md) on a separate analysis host.

Add the following settings to the existing protected `.env`. Keep the
project name and data root. The new Compose file ignores the retired
dashboard, telemetry and logrotate settings. This example assumes a private
bucket and an HTTPS endpoint with a trusted certificate.

```dotenv
GETBIBLE_RUSTFS_ENDPOINT=https://rustfs.example.org
GETBIBLE_RUSTFS_BUCKET=api-logs
GETBIBLE_RUSTFS_SOURCE_ID=origin-01
GETBIBLE_RUSTFS_REGION=us-east-1
GETBIBLE_RUSTFS_PREFIX=getbible
GETBIBLE_RUSTFS_ROTATE_SECONDS=120
GETBIBLE_RUSTFS_ACCESS_KEY_FILE=/etc/getbible/secrets/rustfs-key
GETBIBLE_RUSTFS_SECRET_KEY_FILE=/etc/getbible/secrets/rustfs-secret
```

Assign each installation a stable, unique source ID. Place each credential
in its own root-only file (mode `0600`) under `config/secrets` in the host
data root. The variables above contain the **container paths**. For a private
CA, put its PEM file in the same directory and set `GETBIBLE_RUSTFS_CA_FILE`
to its container path. Leave
`GETBIBLE_RUSTFS_ALLOW_HTTP=false`. Grant the shipper `s3:PutObject` on
its destination keys and disable bucket expiry. Plan separate storage-side
backups and integrity checks.

Live and imported events share one path. For this example, read
`s3://api-logs/getbible/origin-01/date=*/hour=*/*.parquet`. Each event
uses its original UTC hour, including late arrivals. Undated events use
`date=unknown/hour=unknown/`. Rotation defaults to 120 seconds or 8 MiB.

Until RustFS accepts writes, new records accumulate on the local filesystem.
Reserve space for outages. See [log delivery](LOGGING.md) for the rotation,
alert and historic import settings.

### Environment precedence

Nonempty supported `GETBIBLE_*` application settings override saved global
configuration. Saved configuration overrides built-in defaults. Empty optional
values leave the menu/saved setting in control. The manager reports when a
setting is environment-controlled and refuses a conflicting saved edit. Change
the deployment environment and recreate the container to change that override.

Compose's `.env` is used for interpolation; it is not automatically copied
wholesale into the container. [compose.yaml](../compose.yaml) explicitly passes
the supported application variables. Container initialization also makes the
effective settings available to the installed systemd jobs. Per-domain access,
tokens, repository identities and runtime choices remain in the existing
registry and are managed with the existing menu/CLI.

Saved per-domain choices remain authoritative unless a supported environment
override applies. A new image release refreshes enabled endpoints automatically.
For changes made while staying on the same image, use `getbible update` or the
runtime/resource commands to apply the effective configuration.
The full settings inventory follows.

### Container settings

| Variable | Default | Meaning |
| --- | --- | --- |
| `GETBIBLE_IMAGE_REPOSITORY` | `ghcr.io/getbible/api` | Registry/repository without a tag |
| `GETBIBLE_IMAGE_TAG` | `4.0.1` | Numbered stable release; `latest` is optional |
| `GETBIBLE_DATA_ROOT` | `/srv/getbible-data` | Absolute host parent for persistent subdirectory mounts |
| `GETBIBLE_HOSTNAME` | `getbible` | Container hostname |
| `TZ` | `UTC` | Installed IANA time zone |
| `GETBIBLE_BIND_ADDRESS` | `0.0.0.0` | Host interface for published HTTP; choose the LAN address |
| `GETBIBLE_HTTP_PORT` | `8080` | Published host TCP port |
| `GETBIBLE_MEMORY_LIMIT` | `4g` | Container hard RAM limit; memory+swap is set equal, disabling swap |
| `GETBIBLE_CPU_LIMIT` | `2.0` | Docker CPU quota, in CPU units |
| `GETBIBLE_PIDS_LIMIT` | `4096` | Aggregate process/thread ceiling |
| `GETBIBLE_SHM_SIZE` | `64m` | `/dev/shm` capacity |
| `GETBIBLE_STOP_GRACE_PERIOD` | `120s` | Time for systemd to stop services after `SIGRTMIN+3` |

The Compose service fixes `GB_EXECUTION_MODE=docker` and `container=docker`.
Do not select native mode inside this image. Docker owns port publication,
container resource ceilings and process lifecycle; changing these settings
requires container recreation.

### Application defaults and proxy settings

An empty optional variable in `.env` uses the saved setting or the default
shown below. `DEFAULT_*` settings seed newly deployed endpoints/domains;
existing domain-specific choices stay in their registry.

| Variable | Fresh installation default | Accepted value/purpose |
| --- | --- | --- |
| `GETBIBLE_TLS_MODE` | `external` in Compose | `external` or `managed`; external is the OPNsense profile |
| `GETBIBLE_TRUSTED_PROXY_CIDRS` | empty; set for external proxy use | Comma-separated actual HAProxy source IPs/CIDRs |
| `GETBIBLE_PUBLIC_SCHEME` | `https` | Public URL scheme; currently accepts `https` |
| `GETBIBLE_ORIGIN_HTTP_PORT` | `80` | nginx's serving HTTP port; Compose maps the same target |
| `GETBIBLE_DEFAULT_DEPLOY_MODE` | `staged` | `staged` or `live` |
| `GETBIBLE_DEFAULT_ACCESS_MODE` | `metered` | `open`, `metered`, `token` |
| `GETBIBLE_DEFAULT_RATE_PER_SECOND` | `50` | Public origin requests per second |
| `GETBIBLE_DEFAULT_RATE_BURST` | `250` | Public origin burst allowance |
| `GETBIBLE_DEFAULT_QUOTA_HOUR` | `10000` | Existing public hourly token-bucket setting |
| `GETBIBLE_DEFAULT_QUOTA_DAY` | `100000` | Existing public daily token-bucket setting |
| `GETBIBLE_DEFAULT_CONN_LIMIT` | `100` | Concurrent public origin connections |
| `GETBIBLE_DEFAULT_CACHE_TTL` | `2592000` | Public static JSON/text freshness, including `checksum.json`; 30 days |
| `GETBIBLE_DEFAULT_SHA_CACHE_TTL` | `300` | Static `.sha` change-token freshness, seconds |
| `GETBIBLE_DEFAULT_QUERY_CACHE_TTL` | `2592000` | Query GET/HEAD freshness, seconds; 30 days |
| `GETBIBLE_DEFAULT_SEARCH_CACHE_TTL` | `2592000` | Search GET/HEAD freshness, seconds; 30 days |
| `GETBIBLE_DEFAULT_QUERY_WORKERS` | `4` | Desired query worker count before resource allocation |
| `GETBIBLE_DEFAULT_QUERY_THREADS` | `4` | Desired query threads per worker |
| `GETBIBLE_DEFAULT_SEARCH_WORKERS` | `2` | Desired search worker count before resource allocation |
| `GETBIBLE_DEFAULT_SEARCH_THREADS` | `4` | Desired search threads per worker |
| `GETBIBLE_DEFAULT_SYNC_SCHEDULE` | `weekly` | `daily`, `weekly`, `monthly` |
| `GETBIBLE_DEFAULT_EXTENSIONS` | `json,sha,txt` | Allowed static file extensions, comma-separated |
| `GETBIBLE_RUSTFS_ROTATE_MIB` | `8` | Live file rotation size |
| `GETBIBLE_RUSTFS_ROTATE_SECONDS` | `120` | Live rotation interval |
| `GETBIBLE_RUSTFS_SPOOL_ALERT_GIB` | `1` | Local queue alert threshold |
| `GETBIBLE_RUSTFS_BACKFILL_MIB_PER_SECOND` | `4` | Historical import rate setting |
| `GETBIBLE_HSTS_INCLUDE_SUBDOMAINS` | `false` | `true` only when all affected subdomains use HTTPS |
| `GETBIBLE_MEMORY_BUDGET` | `auto` | Automatic Docker cgroup budget or positive bytes/size such as `3G` for a lower application budget |

The supplied Compose profile publishes HTTP only. Selecting local managed TLS
also requires publishing its HTTPS listener and configuring direct certificate
validation; do not change only `TLS_MODE` while retaining an external-TLS
network layout. Native managed-TLS instructions are in [INSTALL.md](INSTALL.md).

### Cloudflare and notifications

| Variable | Fresh installation default | Meaning |
| --- | --- | --- |
| `GETBIBLE_CLOUDFLARE_ENABLED` | `true` in Compose | Enable configured Cloudflare integration |
| `GETBIBLE_DEFAULT_CLOUDFLARE_MODE` | `proxied` | Default domain mode: `off`, `dns`, `proxied` |
| `GETBIBLE_DEFAULT_CLOUDFLARE_CACHE` | `respect` | Public origin cache policy: `respect` or `bypass` |
| `GETBIBLE_DEFAULT_CLOUDFLARE_FEATURES` | `free` | `free` or `paid`; paid also needs verified entitlement |
| `GETBIBLE_CLOUDFLARE_API_TOKEN` | empty | Token used for owned DNS/rule/cache operations |
| `GETBIBLE_CLOUDFLARE_API_TOKEN_FILE` | empty | Container path to a file holding that token |
| `GETBIBLE_SERVER_PUBLIC_IPV4` | empty | Explicit firewall WAN IPv4 |
| `GETBIBLE_SERVER_PUBLIC_IPV6` | empty | Explicit firewall WAN IPv6, or `none` |
| `GETBIBLE_TELEGRAM_ENABLED` | `false` | Enable configured change notifications |
| `GETBIBLE_TELEGRAM_BOT_TOKEN` | empty | Telegram bot credential |
| `GETBIBLE_TELEGRAM_BOT_TOKEN_FILE` | empty | Container path to a file holding that token |
| `GETBIBLE_TELEGRAM_CHAT_ID` | empty | Destination chat for configured notifications |
| `GETBIBLE_TELEGRAM_HOSTNAME` | `getbible` | Stable installation label in notifications |
| `GETBIBLE_CERTBOT_EMAIL` | empty | Contact email; used with local managed TLS only |
| `GETBIBLE_CERT_METHOD` | `auto` | Local managed TLS: `auto`, `http`, `dns-cloudflare` |

For example, store the Cloudflare token as a root-only file at
`/srv/getbible-data/config/cloudflare-token`, then set:

```dotenv
GETBIBLE_CLOUDFLARE_API_TOKEN_FILE=/etc/getbible/cloudflare-token
```

Leave the direct token variable empty when using the file. The token file is
inside the existing configuration mount. Alternatively add a Compose secret
and point the `_FILE` variable at its container path. Do not commit credentials
to the repository. Protect `.env`, the token files and their backups from
other host users.

## 4. Start and operate

From the deployment directory:

```sh
docker compose config --quiet
docker compose pull
docker compose up -d
docker compose ps
docker compose exec --user root getbible getbible doctor
docker compose exec --user root getbible getbible settings environment
docker exec -it --user root <container-name> getbible
```

From the Docker host, use the container's name to open the management menu:

```sh
docker exec -it --user root <container-name> getbible
```

To open a command shell instead:

```sh
docker exec -it --user root <container-name> /bin/bash
```

Replace `<container-name>` with the name shown by `docker ps`. Inside this root
shell, run commands directly, such as `getbible logs status --json`,
`getbible capacity`, or `getbible update`; do not add `sudo`.
The menu is not a command shell: close it and use the `/bin/bash` command above
to enter shell commands.
Run `exit` to return to the Docker host before using `docker compose pull`,
`docker compose up -d`, or other Docker image commands.

`getbible` is a symlink to the manager entry point on the image's executable
path, not a shell alias. It passes all arguments unchanged. No endpoint data
or public domains are preconfigured. Use the existing menu to deploy static
domains, register their per-endpoint SSH public keys, synchronize scripture,
then deploy query and search against that local data. The image bundles all
offered runtime dependencies; those steps do not download Python, contact
PyPI or compile packages.

One query domain and one search domain retain their existing per-kind layout;
each can contain multiple supported version endpoints. Multiple static domains
also share nginx's one published HTTP port. Container paths shown by the menu
are the paths to use for local runtime data, such as `/srv/getbible/...`, not
the host's `/srv/getbible-data/...` paths.

Common commands:

```sh
# Interactive management menu and full command reference
docker exec -it --user root <container-name> getbible
docker compose exec --user root getbible getbible --help

# Domains, endpoint data access and explicit synchronization
docker compose exec --user root getbible getbible list
docker compose exec --user root getbible getbible status
docker compose exec --user root getbible getbible deploy-key api.example.org v2
docker compose exec --user root getbible getbible repo-access api.example.org v2
docker compose exec --user root getbible getbible sync api.example.org v2

# Explicit public launch and route verification
docker compose exec --user root getbible getbible go-live api.example.org
docker compose exec --user root getbible getbible verify api.example.org

# Logs, allocated resources and an administrative shell
docker compose exec --user root getbible getbible logs api.example.org access --lines 50
docker compose exec --user root getbible getbible resources show
docker compose logs --tail 100 getbible
docker exec -it --user root <container-name> /bin/bash

# Noninteractive use, suitable for a host-side automation job
docker compose exec -T --user root getbible getbible list
```

The manager, sync jobs and runtime services use their established users and
permissions inside the container. Operators enter as root to administer them;
the application workers do not run as root. systemd timers remain inside the
container. Do not duplicate synchronization or log rotation with extra host
cron jobs.

Health checks inspect initialization, nginx and selected active runtime
generations. Empty installations can be healthy before endpoints exist. Docker
marks a failing health check unhealthy; the restart policy restarts exited
containers and does not itself restart an unhealthy but still-running one.
Inspect logs and `getbible status` to identify the failing service.

## 5. Memory and CPU allocation

`GETBIBLE_MEMORY_LIMIT` is the aggregate Docker ceiling. Swap is disabled by
setting the memory-plus-swap ceiling to the same value. The application uses
the effective cgroup limit, not the host's total RAM, and may be given a lower
`GETBIBLE_MEMORY_BUDGET`. CPU worker targets also account for visible CPU quota.
The Docker daemon itself is outside the container's memory limit.

Allocation reserves the greater of 256 MiB or 25 percent for system services,
file cache, synchronization and other work. Enabled runtime endpoints receive
minimum shares (query 192 MiB, search 512 MiB), with spare capacity weighted
toward search. It also reserves the largest domain's candidate generations
because the versions of a domain are prepared together during an update.
These are allocation parameters, not measured promises about a complete Bible
corpus. Four GiB is the example budget for a basic query/search installation,
not a guarantee that every translation stays warm.

Effective workers, threads, search concurrency, warm sets and public librarian
cache-entry limits adapt to allocation. Desired configuration is retained;
translation access and response semantics are not removed to fit memory.
Cache entry counts are not byte guarantees. Runtime readiness is still the
test that a candidate can serve its configured data. The kernel may kill a
process that reaches a hard ceiling.

```sh
docker compose exec --user root getbible getbible resources show
docker compose exec -T --user root getbible getbible resources show --json
docker compose exec --user root getbible getbible resources apply
docker compose exec --user root getbible getbible resources realign
docker compose exec --user root getbible getbible resources realign --apply
```

`resources realign` adds a read-only hardware review, selected-versus-proposed
settings and current storage and log delivery diagnostics. Its explicit `--apply`
rechecks and applies changed runtime allocations. Environment-owned settings
and outer container limits remain controlled by Compose; the report identifies
these instead of silently replacing them. See [hardware alignment](RUNTIME_RESOURCES.md#review-and-realign-hardware-allocation).

The report distinguishes calculated targets from running generations.
Configuration changes recalculate targets; `resources apply` activates them
through the normal candidate/readiness/reload workflow. Deploying an additional
runtime first gives other affected domains healthy replacements with smaller
allocations, then drains their old generations before consuming the released
capacity. Removing an endpoint reallocates the remaining domains. Existing
workers do not change in place. Before activation, preflight accounts for active
and still-retiring generations; insufficient update headroom leaves the
serving generation in place and reports the capacity problem. Boot restoration
applies its calculated runtime settings before starting saved services.

Native `MEMORY_BUDGET=auto` preserves the established manifest limits; a
native operator can select an explicit aggregate budget. Do not lower a
container limit below the running installation's requirements without checking
the new allocation and planning the restart.

Containers share the Linux kernel and add no request-time compilation. Measure
native and Docker responses from the firewall under equal resource limits,
data, concurrency and warm/cold cache conditions if a performance comparison
is needed. No universal overhead percentage is assumed.

## 6. Persistent data and container replacement

All managed persistent data uses one host parent, normally
`/srv/getbible-data`. Do not run two containers against the same installation.

| Host subdirectory | Container path | Contents |
| --- | --- | --- |
| `config` | `/etc/getbible` | Global/domain settings, bearer tokens, notification/Cloudflare credentials |
| `state` | `/var/lib/getbible` | Ledger, sync homes and endpoint SSH keys, identities, machine ID, shipping checkpoints, receipts and any 3.x history awaiting transfer |
| `backups` | `/var/backups/getbible` | Manager configuration backups and any legacy history backups |
| `data` | `/srv/getbible` | Published static trees and all release targets |
| `runtime` | `/opt/getbible` | Managed Python, application releases, active/previous generations |
| `pages` | `/var/www/getbible` | Generated and operator-maintained pages/icons/OpenAPI |
| `cache` | `/var/cache/getbible` | Runtime/librarian/nginx cache files |
| `nginx` | `/etc/nginx` | nginx configuration, snippets and token maps |
| `nginx-logs` | `/var/log/nginx` | nginx's global diagnostics outside per-domain logs |
| `nginx-cache` | `/var/cache/nginx/getbible` | nginx's shared runtime proxy cache |
| `systemd` | `/etc/systemd/system` | Managed units, drop-ins and enable links |
| `certificates` | `/etc/letsencrypt` | Local managed-TLS certificates when that mode is used |
| `logs` | `/var/log/getbible` | Temporary access/application/error buffers and legacy archives awaiting transfer |
| `journal` | `/var/log/journal` | Persistent systemd journal |

`/run` and temporary sockets/PIDs are ephemeral. The image's management code
under `/usr/share/getbible/api` is not hidden by the `/opt/getbible` mount.
Static publication depends on relative symlinks, hard links and atomic rename:
mount the complete data tree, not only a resolved current-release directory.

`state/identities.json` records the managed user/group names, numeric IDs and
memberships; `state/identities.log` records identity operations. On replacement,
the entrypoint restores the recorded accounts before starting services. A
numeric/name collision stops initialization for correction. It does not
recursively chown the dataset. Preserve these files alongside the data.

Bootstrap seeds missing nginx/systemd distribution files, restores local
identities and selected services, and validates nginx before launch. After
those services are restored, `getbible-image-update.service` applies a new or
previously unapplied image release to management services and enabled endpoints.
An already applied image skips that work on restart. Image application does not
fetch Bible data, scan its contents, change DNS or request certificates; normal
sync timers retain their existing schedules.

## 7. Updates, backup and recovery

### From 3.8.0 to 4.0.1

In your existing Compose directory, set the [RustFS variables and key
files](#rustfs-log-delivery) first. Keep 3.8.0 running. Once the new image is
published, use Bash on the Docker host with Python 3 and Docker Compose v2.

```bash
(
  set -eo pipefail
  image=ghcr.io/getbible/api:4.0.1
  docker run --rm --pull always --network none --entrypoint cat "$image" /usr/lib/getbible-api/docker/upgrade.sh |
    bash -s -- "$image"
)
```

The image contains the helper and matching Compose file. The helper checks
the running project, bind mounts, origin port and settings, then sends a
conditional write probe while the old origin continues serving. If RustFS
rejects that write, the deployment stays as it was. No Git checkout, Docker
socket in a container or copy of the historical database is needed.

After acknowledgement the helper stops the legacy collector and rotation,
updates only the image selection in `.env`, installs the matching
`compose.yaml` and replaces the single service. Allow a short interruption
during replacement. It checks the applied release, serving health, live
shipper, RustFS acknowledgement and separation of historical files. If a
post-replacement check fails, inspect `docker compose ps`, `getbible status`
and `getbible logs status`. Keep the same volumes. Booting 3.x again can
resume pruning.

The upgrade leaves the historical importer stopped. Check that live uploads
advance under traffic, allowing for the configured rotation interval.

```sh
docker compose exec -T --user root getbible getbible logs status --json
```

**Starting the importer authorizes automatic local cleanup after delivery.**
Run this once when ready to move retained history.

```sh
docker compose exec -T --user root getbible getbible logs backfill start
```

Monitor it using the same status command. The importer requires RustFS
acknowledgement for all parts and the completion manifest before recording
a durable receipt under `state/shipper-backfill`. It removes only unchanged,
inventoried legacy sources, including the traffic database, its SQLite
companions and closed legacy logs. Keep the receipt so interrupted cleanup
can resume. Active logs, backups, CLI settings and serving data remain
outside this cleanup. See [log delivery](LOGGING.md).

### Subsequent image updates

Choose a numbered `GETBIBLE_IMAGE_TAG` in `.env` or select `latest` to follow
the current accepted release on each pull. Use the release's Compose file.

```sh
docker compose pull
docker compose up -d
docker compose exec --user root getbible getbible doctor
docker compose exec --user root getbible getbible status
```

`latest` follows accepted pull-request merges into `main` and changes locally
when pulled and recreated. Numbered tags remain fixed. Image replacement
restarts the system, then automatically refreshes the CLI management services, log shipper and
enabled endpoints. Runtime updates use the newest bundled patch of the selected
Python family, with readiness, graceful nginx reload, drain and retained
generations for rollback. No additional update command is required after a
successful image refresh.

`getbible status` shows the image release, last applied release and update state.
The durable record is `/var/lib/getbible/state/image-update.conf`; `APPLIED_VERSION`
advances only after successful application. Container health can become ready before the image-update service finishes.
Confirm the applied version matches the selected image and the state is `current`.
A failed update preserves serving
runtime generations and reports the cause. Resolve it and run `getbible update`
inside the root container shell to retry. `getbible doctor` is diagnostic.
See [UPDATING.md](UPDATING.md).

### Optional backup and recovery

For a consistent simple backup during a planned maintenance window, stop the container cleanly and archive the
whole persistent parent with numeric ownership, ACLs, extended attributes,
hard links and symlinks preserved. For the default path, choose a new backup
filename and run as an authorized host operator:

```sh
docker compose stop
sudo tar --numeric-owner --acls --xattrs -C /srv -cpf /srv/getbible-backup.tar getbible-data
sudo chmod 0600 /srv/getbible-backup.tar
docker compose up -d
```

Store a copy outside the Docker host, together with the matching Compose file,
protected `.env` and selected image version/digest. The archive includes
credentials. On a replacement host, restore into an empty target location
while the container is stopped, preserving numeric ownership, then authenticate
Docker, restore the deployment files and start the selected image. Do not
overwrite a running installation with archive extraction.

Verify after replacement: domain discovery, access/token behavior, unchanged
endpoint public keys, published symlinks, service owners, active runtime
versions, scheduled timers, custom pages and logs. Use `getbible runtime DOMAIN
ENDPOINT rollback` for an application generation rollback. Image rollback
selects the prior image tag and may also require the matching configuration
backup if newer persisted settings are incompatible.

## 8. Build and acceptance for maintainers

The [release workflow](../.github/workflows/docker.yml) verifies the merged
`main` commit, builds one `Architecture: all` manager DEB, tests native
installation and upgrades, then publishes the package to VDM. Once it is
published, the AMD64 and ARM64 image builds run APT against VDM's signed
`resolute main` feed. Both install the exact release version, verify the
package's source revision and build the architecture-specific offline runtime
bundles. Debian supplies the operating-system dependencies. Container startup
and replacement use the installed files offline.

Before merge, pull requests test the candidate source, native package and
CLI services. Disposable Docker checks use that same candidate package so
the 4.x entrypoint runs with the matching log shipper. After publication, release acceptance boots
both images with the newly published manager and exercises offline runtimes,
services, proxying and persistence. The workflow also verifies the attested
package through each supported native APT suite and architecture before
promoting the tested images to GHCR.

The tracked [VERSION](../VERSION) file controls the release number. Every
accepted main merge publishes that immutable number and `latest` from the same
tested images. Operators can pin a numbered tag indefinitely or follow `latest`.
Numbered images began with `2.0.0`. Each subsequent main merge
requires a greater version; unchanged or lower versions stop before the image
build. No Git tag or version in a commit message is needed.

| Change | Image publication after merge and acceptance |
| --- | --- |
| Add `VERSION` containing `2.0.0` | `2.0.0`, `latest` and commit-SHA tags, all from the same tested images |
| Merge with unchanged or lower `VERSION` | Validation fails; no image build or publication |
| Increase `VERSION` to a reviewed number | Publish that immutable number, `latest` and commit-SHA tags |
| Open or update a pull request | Source checks and disposable Docker upgrade acceptance; no image publication |

The main build/publication pipeline is serialized and an active run is not
cancelled by a newer merge. Up to 100 pending runs are queued, so a newer merge
does not replace a waiting version-release build. Before moving `latest`, the
workflow verifies that its commit is still the main head. An older run or rerun cannot replace a
newer main image; the previous `latest` remains available until a current main
image passes acceptance. Registry/API errors stop publication, and an existing
numbered image is never overwritten. Retrying publication may reuse that
number only when its complete manifest exactly matches the accepted image;
a conflicting manifest stops the job. Use a new version for a changed numbered
release rather than deleting or recreating an existing one.

GHCR publication requires the organization to permit package publishing and
the package to grant the intended pull access. Manage repository and package
visibility in GitHub settings; the workflow does not check or change either.
Native ARM64 runners must also be available under the organization's GitHub
Actions policy. Wait for the
merged commit's publication jobs to succeed before pulling its new images.
Endpoint `v2`/`v3` names are independent API contracts, not image versions.

### Choose the release version

The pull-request template asks **Which version should this merge release?**
Answer with one plain-text line in the PR description, for example:

```text
Release-Version: 2.0.1
```

The **Release version** check shows the current main version, proposed version
and the next patch, minor and major choices in its Actions summary. It fails
if the answer is missing, repeated, invalid or different from the committed
`VERSION`. It also checks that the number is greater than current main and that
the Compose and environment defaults agree. Editing the PR
description or pushing a commit reruns this check without building an image.
GitHub's native PR templates are Markdown prompts, rather than interactive
issue forms; the workflow supplies the validation and current version details.

Use semantic versioning: patch for compatible fixes, minor for compatible new
features and major for breaking changes. A helper updates `VERSION`, the Compose
image tag and the example environment together:

```sh
# Choose one, run it in the source checkout, then commit the changed files:
python3 scripts/release-version.py set patch
python3 scripts/release-version.py set minor
python3 scripts/release-version.py set major
python3 scripts/release-version.py set 2.1.0
```

Increment commands use the version in the checkout; the explicit form accepts
your chosen number. Copy the resulting `Release-Version:` line into the PR
description and review the version change with the code. Published numbered
images remain available when a newer number becomes `latest`. Documentation
examples show sample releases; the tracked deployment defaults carry the
current release number.

The workflow reports a failing check for an unanswered version question. To
make GitHub itself disable merging until it passes, a maintainer must select
the **Release version** job as a required status check in the repository's
existing merge rules. This source change does not alter repository rules.
The main image workflow independently repeats version validation against the
actual previous main commit, so a stale PR or bypassed review check cannot
reuse a release number. If another release merged first, update the branch
and choose a higher number before merging.

See [GitHub's PR template documentation](https://docs.github.com/en/communities/using-templates-to-encourage-useful-issues-and-pull-requests/creating-a-pull-request-template-for-your-repository)
and [semantic versioning](https://semver.org/) for the underlying conventions.

### Build the manager package and Docker image locally

From the repository root on an amd64 or arm64 Docker host, build with the
latest version of `getbible-api` available from VDM. BuildKit uses the signed
`InRelease` index as a cache input, so a changed index reruns the package
installation. For a full refresh of the base and OS packages, use:

```sh
docker build --pull --no-cache -t getbible-api-test:ci .
```

Use a published 4.x package with this entrypoint. Once 4.0.1 is published,
pin its exact version through APT with the following build.

```sh
docker build --pull --build-arg GETBIBLE_VERSION=4.0.1 -t getbible-api-test:ci .
```

For a native test installation from the checkout, run these commands on a
supported Ubuntu host with Git, Bash, GNU tar and dpkg installed.

```sh
scripts/build-deb.sh dist
sudo apt install "./dist/getbible-api_$(cat VERSION)_all.deb"
```

To exercise a locally built image, use a disposable Docker host with HAProxy.

```sh
tests/integration/docker.sh
```

To test replacement of a populated previous release, first
[authenticate to GHCR](REGISTRY_ACCESS.md) if required, then run:

```sh
previous="$(bash tests/integration/previous-image.sh)" &&
GETBIBLE_TEST_PREVIOUS_IMAGE="$previous" tests/integration/docker.sh
```

The test uses its own fixture data and Compose project, boots systemd, exercises
offline query/search deployment and HAProxy, then recreates the container and
checks persistent identities, keys and behavior. It makes no Cloudflare or
certificate requests.

Acceptance must establish actual systemd startup, runtime readiness, resource
controls, graceful stop and recreation with preserved accounts/data. The
external route also needs the version-specific OPNsense/Cloudflare checks in
[OPNSENSE_HAPROXY.md](OPNSENSE_HAPROXY.md). Automated local tests do not claim
that a private registry package has been published or a customer's firewall
has been changed; confirm the corresponding workflow and deployment results.

## Primary references

- [GitHub private container registry and authentication](https://docs.github.com/en/packages/working-with-a-github-packages-registry/working-with-the-container-registry)
- [Publishing images with GitHub Actions](https://docs.github.com/en/actions/tutorials/publish-packages/publish-docker-images)
- [Docker Compose service configuration](https://docs.docker.com/reference/compose-file/services/)
- [Docker container resource constraints](https://docs.docker.com/engine/containers/resource_constraints/)
- [systemd container interface](https://systemd.io/CONTAINER_INTERFACE/)
- [Linux cgroup-v2 memory accounting](https://www.kernel.org/doc/html/latest/admin-guide/cgroup-v2.html)

### Selective application and serving health

`getbible update --plan` shows management, runtime-version, MCP and static software
targets. `getbible update --select` opens the checklist; `--target ID` and
`--targets ID,ID` provide exact noninteractive subsets. An empty `--targets ''`
changes nothing. Automatic image application uses the same planner with changed
targets, leaving unchanged workers alone. `APPLIED_VERSION` advances only when
all required targets are current; `partial` means required changes were skipped,
and failed/interrupted targets remain retryable. See [UPDATING.md](UPDATING.md).

The container health check verifies nginx, selected query/search generations
and MCP. Missing selected releases fail readiness. A retained serving generation
can keep the container available during a failed upgrade. Monitor RustFS delivery
independently with `getbible logs status`. Whole-container replacement still
involves graceful shutdown and startup, with a service interruption.
