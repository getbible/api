# Installing on a server

This page describes **native installation** with locally managed TLS. For a
prebuilt image and no host repository clone, follow [DOCKER.md](DOCKER.md).
For externally managed TLS on either execution mode, use
[OPNSENSE_HAPROXY.md](OPNSENSE_HAPROXY.md); local Certbot and port-443 steps
below apply only to managed TLS. Both modes use the same domain and endpoint
management commands and preserve existing service isolation.

For an existing Docker installation, run these from the Docker host, replacing
`<container-name>` with the name shown by `docker ps`:

```sh
# Management menu
docker exec -it --user root <container-name> getbible

# Command shell
docker exec -it --user root <container-name> /bin/bash
```

Inside that root shell, use `getbible` directly without `sudo`, for example
`getbible logs status` or `getbible status`. Close the menu and use the
`/bin/bash` command above for a shell. Run `exit` to return to the Docker host for
image updates with `docker compose pull` and `docker compose up -d`.
The replacement image automatically updates saved management services and enabled
endpoints. Check `getbible status` for the image/applied release and update state;
use `getbible update` to retry. Restarting an already applied image skips the
refresh. `getbible doctor` diagnoses the installation without applying updates.

The remaining steps cover native installation. Start with a fresh Ubuntu
24.04 or 26.04 host and sudo. Each domain can be
deployed staged and checked before public DNS points here, then go live later
(see `NEW_SERVER.md`).
The manager detects `/etc/os-release`, architecture, glibc, nginx capabilities
and available tools. `install-deps` uses `apt` on Debian/Ubuntu; on other Linux
distributions it reports the required packages for manual installation.
Live deployment requires systemd, a compatible nginx configuration layout,
and glibc 2.28 or newer on x86_64 or aarch64. Alpine/musl, other architectures
and non-Linux hosts are not supported runtime targets.

## Install with APT

The [VDM `getbible-api` package](https://get.vastdevelopmentmethod.com/getBible/-/packages/debian/getbible-api/) supports Ubuntu 24.04 and 26.04 on amd64 and arm64.
The manager ships as a single `Architecture: all` DEB. Version 3.6.0 is the
first shared build and supports arm64. On a host already subscribed to the
signed GetBible feed for its Ubuntu suite and architecture, continue with the
installation step. An existing amd64 feed remains valid. On a new host, run
the following block in Bash to check the primary key fingerprint and scope
APT's trust to the feed.

```bash
(
  set -eu
  . /etc/os-release
  arch=$(dpkg --print-architecture)
  case "${ID}/${VERSION_CODENAME}/$arch" in
    ubuntu/noble/amd64|ubuntu/noble/arm64|ubuntu/resolute/amd64|ubuntu/resolute/arm64) ;;
    *) echo 'Expected Ubuntu 24.04 or 26.04 on amd64 or arm64.' >&2; exit 1 ;;
  esac
  feed=https://get.vastdevelopmentmethod.com/api/packages/getBible/debian
  key=$(mktemp)
  trap 'rm -f "$key"' EXIT
  curl -fsSL "$feed/repository.key" -o "$key"
  fingerprint=$(gpg --batch --show-keys --with-colons "$key" |
    awk -F: '$1=="pub" {primary=1} $1=="fpr" && primary {print $10; primary=0}')
  test "$fingerprint" = 588F09B0F298AB9F4C95524905DB97D4B93E1C04
  sudo install -d -m 0755 /etc/apt/keyrings
  sudo install -m 0644 "$key" /etc/apt/keyrings/gitea-getbible.asc
  sudo tee /etc/apt/sources.list.d/getbible.sources >/dev/null <<EOF
Types: deb
URIs: $feed
Suites: $VERSION_CODENAME
Components: main
Architectures: $arch all
Signed-By: /etc/apt/keyrings/gitea-getbible.asc
EOF
)
```

Install the manager and check the domain registry:

```sh
sudo apt update
apt-cache policy getbible-api
sudo apt install getbible-api
sudo getbible-api list
```

APT owns the manager in `/usr/lib/getbible-api`; its command is
`/usr/bin/getbible-api`. Use `sudo getbible-api` to open the management menu.
Continue with [dependencies and first run](#2-dependencies-and-first-run). APT
supplies the manager and its declared dependencies. Existing settings, endpoint
definitions and state live in
`/etc/getbible` and `/var/lib/getbible`. On an existing Git installation,
use `sudo getbible-api list` to confirm the expected domains and
`sudo getbible-api update --plan` to review changes before applying them.
Keep the checkout while any existing service still refers to it.

To inspect the GitHub build provenance for the installed version, download
the matching DEB through the signed feed and verify the release workflow:

```sh
version=$(dpkg-query -W -f='${Version}' getbible-api)
arch=$(dpkg-query -W -f='${Architecture}' getbible-api)
apt-get download "getbible-api=$version"
gh attestation verify "getbible-api_${version}_${arch}.deb" --repo getbible/api \
  --signer-workflow getbible/api/.github/workflows/docker.yml --source-ref refs/heads/main \
  --source-digest "$(cat /usr/lib/getbible-api/DEBIAN_REVISION)"
```

## 1. Clone

For a Git installation, the manager runs as root from a root-owned checkout, and reads this
repository over SSH with a deploy key that only root holds. Set the key up
once; the first clone and every later `self-update` use it.

As root (`sudo su -`), generate the manager repository's key and show its public half:

```sh
ssh-keygen -t ed25519 -f /root/.ssh/id_ed25519
cat /root/.ssh/id_ed25519.pub
```

Add the public key under **getbible/api > Settings > Deploy keys > Add deploy
key**, leaving **Allow write access** unchecked
([GitHub: managing deploy keys](https://docs.github.com/en/authentication/connecting-to-github-with-ssh/managing-deploy-keys)).
A deploy key belongs to one repository. Every static endpoint gets a
separate key for its data repository from the tool, including endpoints
sharing the same domain. Never reuse root's manager key for these endpoints.

Tell SSH to use that key for GitHub by adding this to `/root/.ssh/config`
(create the file if it does not exist, mode `0600`):

```
Host github.com
        Hostname github.com
        IdentityFile=/root/.ssh/id_ed25519
```

Then clone:

```sh
sudo git clone git@github.com:getbible/api.git /opt/getbible/api
cd /opt/getbible/api
```

The first connection shows GitHub's host-key fingerprint; compare it with
[GitHub's published fingerprints](https://docs.github.com/en/authentication/keeping-your-account-and-data-secure/githubs-ssh-key-fingerprints)
before answering yes. Every `sudo git ...` and `sudo ./getbible.sh ...` runs
as root and picks up the same key through `/root/.ssh/config`, so nothing
else needs configuring.

The checkout is owned by root on purpose: code that root executes must not be
writable by a login user. Updating the manager is `sudo ./getbible.sh
self-update` (or **Update manager script** in the menu); applying the checkout
to hosted domains is the separate `update [DOMAIN]` action. See
[UPDATING.md](UPDATING.md).

## 2. Dependencies and first run

Use the following commands on the native host. For a Git installation, run
`sudo ./getbible.sh install-deps` from the manager checkout first, then use
`sudo ./getbible.sh` in place of `sudo getbible-api` in the examples.

```sh
sudo getbible-api doctor
sudo getbible-api runtime versions
sudo getbible-api
```

The first run creates `/etc/getbible` with the global configuration, the
`getbible-readers` and `getbible-notify` groups, the live log shipper and the
helper programs under `/usr/local/lib/getbible`.
For locally managed TLS, check `systemctl status certbot.timer`. If the
recommended Certbot packages were omitted, `sudo getbible-api install-deps`
installs the deployment prerequisites and enables the renewal timer.

Saved configuration, credentials and endpoint settings live in `/etc/getbible`,
outside the manager checkout. Persistent management state, identities and
shipping checkpoints live in `/var/lib/getbible`. Source updates preserve these
directories and their saved values. `/run/getbible` contains only generated
service snapshots, recreated from saved configuration at boot. Local `.env`
files and `getbible-data/` are ignored by Git if used alongside a checkout;
native installation does not require either location.

The rendered configuration adapts to the release. Ubuntu 26.04 ships the Rust
coreutils, whose `install -d` and `mv -T` differ from GNU's, so the tool creates
every directory level explicitly and switches symlinks with `rename(2)`. Ubuntu
24.04 ships nginx 1.24, which could reset connections with threaded file reads
in flight during a reload; `aio threads` is enabled only from nginx 1.25.4.

Runtime Python is separate from the host's management Python. First deployment
downloads a checksum-verified standalone CPython distribution and installs
packages into a new release. `auto` selects the reviewed 3.12 family on Ubuntu
24.04 and 3.14 on Ubuntu 26.04; `--python 3.13`, `--python 3.15` or an exact
catalog patch can override it. The selected exact patch is recorded per endpoint. No timer
upgrades runtime Python or its packages, and host Python upgrades do not
replace either its interpreter or standard library.

Provide network access to GitHub release assets, the Python package index,
your data repositories, and configured certificate/Cloudflare/Telegram
services. Size runtime hosts for the old and candidate workers to coexist
during an update, plus release/interpreter storage. OS libraries, the kernel,
nginx and systemd still follow host maintenance policy.

### Configure the RustFS destination

The two log workers use `/usr/bin/python3` and the operating system's
`python3-boto3` package. On native hosts, `install-deps` or first management
setup installs the pinned PyArrow wheel from PyPI. Allow the download and
about 200 MiB of installed space under `/usr/lib/getbible-logs` per Python
ABI. The installer checks the wheel's SHA-256 and tests Zstandard-compressed
Parquet output before activation. After a distribution Python upgrade, run
`sudo getbible-api install-deps` before resuming shipping. The managed query,
search and MCP environments stay separate. Run the [DuckDB reader](../tools/README.md)
on an analysis host with its own read access.

Before serving traffic, prepare a private bucket without expiry and grant
the shipper conditional writes to its object prefix. Store the access and
secret keys in separate root-only files (mode `0600`). Use your own
endpoint, bucket and stable, unique source ID in these examples.

```sh
sudo getbible-api settings set RUSTFS_ACCESS_KEY_FILE /etc/getbible/secrets/rustfs-key
sudo getbible-api settings set RUSTFS_SECRET_KEY_FILE /etc/getbible/secrets/rustfs-secret
sudo getbible-api settings set RUSTFS_BUCKET api-logs
sudo getbible-api settings set RUSTFS_SOURCE_ID origin-01
sudo getbible-api settings set RUSTFS_ENDPOINT https://rustfs.example.org
sudo getbible-api logs check
sudo getbible-api logs status --json
```

The check writes a probe object. Until delivery succeeds, allow local storage
for pending files. See [LOGGING.md](LOGGING.md) for the write-only policy,
private CA and queue sizing.

A fresh installation needs no historical import. When upgrading from 3.x,
confirm live delivery and an independent recovery backup before the first
start. **`sudo getbible-api logs backfill start` authorizes automatic removal
of the local historical sources on completion.** After the acknowledgement
of every part and the completion manifest, the importer records a durable
receipt and removes only unchanged inventoried traffic database files,
their WAL/SHM sidecars and closed legacy log archives. It leaves active logs,
separate backups, CLI state and API serving files alone. Retain the receipt
for resumable cleanup. Follow the [cutover checklist](UPDATING.md#moving-from-3x-to-40).

## 3. Telegram (recommended first)

Use Settings > Telegram notifications to configure the bot token and chat ID
for operational alerts, releases and token changes.

## 4. Deploy domains

A domain is a host name (one vhost, one certificate); its endpoints are its
version folders (`/v2/`), or the domain root when it has none. Deploy a new
domain > Static or Runtime. Both walk-throughs first say what they will ask
and what happens afterwards, then ask for the domain and **Go live now?**

- **Go live now**: the domain takes over its name at once. A certificate
  is requested from Let's Encrypt as soon as the HTTP vhost is up, and once
  its Cloudflare mode is set to `dns` or `proxied` (Domain > Cloudflare
  settings; new domains start with `off`) its DNS records are pointed at
  this server on every apply.
- **Stage it**: everything is installed and verified (data, services,
  nginx with a self-signed placeholder certificate) but no certificate is
  requested and DNS is not changed, so whatever serves the name today keeps
  serving. Main menu > Go live, or Domain > Go live, switches it later.
  Settings > New domains chooses the default answer; `NEW_SERVER.md`
  walks through setting up a fresh server this way.

The static walk-through then asks for the first endpoint (a version folder
such as `v2`, or nothing for the domain root), the git repository, branch,
source folder, file types, access mode and check schedule, and prints the
endpoint's deploy key to add to that repository as read-only. Adding another
endpoint creates its own key, even when it shares this domain; show it later
with `deploy-key DOMAIN ENDPOINT`. The runtime walk-through asks for the
kind (query or search), the version (from those the kind's implementations
declare: currently `v2` and `v3`), whether it lives under its version folder
or at the domain root, and the local folder that holds the Bible files. It
warns when that folder does not hold
the version yet. When a Cloudflare API token is stored, both ask whether the
domain is a Cloudflare zone this tool should manage (off, dns or proxied).
The menu checks on start that nginx, certbot, rsync, git, ssh-keygen and
openssl are present and offers to install them. Details:
`STATIC_ENDPOINTS.md`, `RUNTIME_ENDPOINTS.md`.

Every domain then has its documentation pages: the domain page at `/`, an
endpoint page at `/vN/` and an OpenAPI document at `/vN/openapi.json`, all
public. Domain > Pages and OpenAPI shows where each comes from and lets you
take one over or point it at the repository. Every domain serves the getBible
icons from the repository's `img/` folder (favicon and page logo); Settings >
Icons replaces them. Details: `PAGES.md`.

Each domain has **one certificate shared by all its endpoints**. The default
is Certbot HTTP-01 through nginx's port-80 challenge directory; it requires
public DNS to reach this server and needs no Cloudflare account or token.
Cloudflare DNS-01 is optional: select it explicitly, or automatic validation
selects it for a domain managed through Cloudflare when its token and the
`certbot-dns-cloudflare` plugin are available. DNS-01 works before DNS points
here, so a staged domain can already hold its real certificate: Domain >
Certificate > Issue. When a live deploy's certificate request fails (DNS not
yet here, port 80 blocked), the domain serves HTTP only: ACME challenges
are answered and normal requests redirect to HTTPS. Fix the cause and use
Domain > Certificate > Issue.

Certbot stores the certificate under `/etc/letsencrypt/live/<domain>/` and
renews it automatically with the method recorded when it was issued. The
installed deploy hook validates nginx and reloads it after a successful
renewal. Adding endpoints reuses the domain certificate; it does not request
another one. Staged domains use a temporary self-signed certificate until a
Let's Encrypt certificate is issued.

## Where things live

| Path | Holds |
| --- | --- |
| `/usr/lib/getbible-api/` | manager files supplied by the APT package |
| `/opt/getbible/api/` | root-owned manager Git checkout, updated with `self-update` |
| `/root/.ssh/id_ed25519`, `/root/.ssh/config` | root's deploy key for this repository and the SSH configuration that selects it |
| `/etc/getbible/getbible.conf` | global defaults (access mode, limits, caching, schedule, log delivery, deploy mode, certificate method and contact email, HSTS, the public addresses used for DNS records, whether the favicon and logo are the repository's or yours) |
| `/etc/getbible/favicon.ico`, `logo.EXT` | a favicon or logo of yours that replaces the repository's for every domain |
| `/etc/getbible/telegram.conf`, `cloudflare.conf` | notification and Cloudflare credentials (root only) |
| `/etc/getbible/certbot-cloudflare.ini` | the Cloudflare token as certbot's DNS-01 plugin reads it (root only, written from `cloudflare.conf`) |
| `/etc/getbible/placeholder-certs/<domain>/` | the self-signed certificate of a staged domain (removed at go-live) |
| `/etc/letsencrypt/live/<domain>/` | the Let's Encrypt certificate and private key shared by every endpoint on the domain |
| `/etc/letsencrypt/renewal-hooks/deploy/getbible-reload-nginx.sh` | validates and reloads nginx after certificate renewal |
| `/etc/getbible/endpoints/<domain>/` | `endpoint.conf` (the domain, including `LIVE=true|false`), `versions/<label>.conf` (its endpoints: repository or service settings, page and OpenAPI sources), `tokens.json`, `runtime-<label>.env` |
| `/var/www/getbible/<domain>/` | the domain page, endpoint pages and OpenAPI documents (generated, or maintained by you), `favicon.ico`, `img/` (the icons the pages show), `versions.json` |
| `/etc/nginx/sites-available/<domain>.conf` | the rendered vhost (`conf.d/getbible-*.conf`, `snippets/getbible/`, `getbible/` hold the shared pieces) |
| `/srv/getbible/<domain>/<label>` | the live tree of a static endpoint (a symlink to a release under `releases/<label>/`) |
| `/opt/getbible/<kind>/<label>/current` | the live release of a runtime endpoint (a symlink under `releases/`) |
| `/opt/getbible/<kind>/<label>/active`, `previous`, `deployments/` | active and previous generations, each with its own environment, service configuration and release reference |
| `/opt/getbible/python/` | managed CPython distributions with verified provenance; never upgraded in place |
| `/var/log/getbible/<domain>/` | `access.log`, `error.log`, `app/<label>.log` (runtime), `archive/` |
| `/var/lib/getbible/` | state, the ledger of installed files, sync users' homes and any `telemetry/` history awaiting transfer |
| `/var/lib/getbible/shipper/`, `/var/lib/getbible/shipper-backfill/` | live queue status, operational snapshots, historical import checkpoints and cleanup receipts |
| `/var/lib/getbible/sync/<user>/.ssh/` | separate deploy keys for each static endpoint and repository URL, plus the domain sync user's pinned repository host keys |
| `/var/backups/getbible/` | backup sets taken before every configuration change |

Every menu action has a command line equivalent (`getbible-api --help`), so
the same steps can be scripted or run from a timer.
