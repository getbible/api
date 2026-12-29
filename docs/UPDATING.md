# Updating and recovery

## Moving from 3.x to 4.0

1. Keep the 3.x collector and rotation timer stopped during preservation.
   Closing the dashboard has no effect on either. Confirm the installation
   and mounted paths before working on them. Check free space on the logs
   filesystem while the APIs continue writing.
2. Make a consistent, protected backup of the whole deployment. Preserve
   `/var/lib/getbible/telemetry`, including `traffic.sqlite3` and any journal
   or WAL companions, `/var/log/getbible` and `/var/backups/getbible` together.
   A raw copy of an actively changing database or log tree can be inconsistent.
   Use a consistent snapshot or arrange a planned stop. Keep backups outside
   the installation. Never reset history to prepare an upgrade.
3. Set up the RustFS bucket, write-only identity and root-only credential
   files as described in [LOGGING.md](LOGGING.md). On Docker, merge the 4.x
   [Compose settings](DOCKER.md#rustfs-log-delivery) into the deployment,
   preserving the project name, existing mounts and public API settings.
   Replace the image only after the selected 4.x build is available. On a
   native host, install the new package or update the checkout and dependencies,
   then apply the management target as described below.
4. Verify service health and `logs status --json` separately. The old dashboard,
   broker, collector and rotation units are retired. Remove obsolete external
   dashboard routes separately. The CLI now handles management.
5. Verify the independent recovery backup and live delivery. Check that all
   runtime and MCP targets have updated and old workers have drained. Read
   the [historical move procedure](LOGGING.md) before starting the job.
   **The first `getbible logs backfill start` authorizes automatic deletion
   of the local historical sources after delivery.**

RustFS must acknowledge all parts and the completion manifest. The importer
then writes a durable receipt under `/var/lib/getbible/shipper-backfill`
before removing only unchanged files from its inventory of `traffic.sqlite3`,
the matching `-wal` and `-shm` files, and closed 3.x log archives. Active
files, CLI configuration and API serving data remain untouched. The importer
neither reads nor deletes independent recovery backups.

If interrupted, retain the receipt and remaining inputs. Inspect
`getbible logs backfill status`, correct any reported issue and use
`getbible logs backfill start` again to resume. A stop cannot reverse
completed deletions. Never point a 3.x container at these live volumes for
rollback. Its collector can resume oldest-first pruning.

## Docker image updates

From the Docker host, open the menu or a root command shell using the container
name shown by `docker ps`:

```sh
# Management menu
docker exec -it --user root <container-name> getbible
# Command shell
docker exec -it --user root <container-name> /bin/bash
```

Inside the root shell, run `getbible` commands without `sudo`. For example,
`getbible logs status --json` shows local delivery progress. Use `exit` to return to the host for the
Docker image commands below.

Docker installations run the shared manager package installed in
the image. Host image upgrades are manual by default. From the host directory
holding `compose.yaml`, select the desired numbered `GETBIBLE_IMAGE_TAG` in
`.env`, then:

```sh
docker compose pull
docker compose up -d
docker compose exec --user root getbible getbible doctor
docker compose exec --user root getbible getbible status
```

This replaces the whole system container and causes a service restart; allow
the configured graceful stop period. Mounted configuration, numeric account
identities, data, interpreters and saved runtime generations survive. After
restoring the saved services, `getbible-image-update.service` automatically applies
a new or previously unapplied image to management services, log shipping and enabled
endpoints. It uses bundled dependencies, checks runtime candidates before
switching traffic, and preserves previous generations on failure. It does not
fetch or scan Bible source data, issue certificates or change public DNS.

`getbible status` reports the image release, last applied release and update state.
Container health indicates availability while the systemd update job may still
be running. For a complete rollout, confirm the selected release is applied and
the state is `current`.
The persistent `/var/lib/getbible/state/image-update.conf` records `APPLIED_VERSION`
only when every required target is current. The per-target journal at
`/var/lib/getbible/state/upgrades.json` records desired/applied fingerprints,
serving generations and failed or interrupted attempts. Restarting an applied
image checks eligibility without redeploying unchanged targets. A successful
selected subset may leave the image `partial`; this is not an outage or a claim
that skipped changes were installed. Inspect the plan and retry from the root
container shell:

```sh
getbible update
getbible status
```

`getbible doctor` remains diagnostic; it does not apply updates. A replacement
image and manual Docker updates adopt the newest bundled patch of each runtime
endpoint's selected Python family, including MCP, without fetching packages.
The compatible offline bundle is checked before changing saved selections. Native ordinary
`update` retains the selected exact patch. Retained generations keep their exact
interpreter for rollback in both modes. Inside the container, both `getbible self-update`
and `getbible-api self-update` direct the operator to replace the image on the host.

The live shipper handles new records independently of historical import.
Image replacement alone leaves legacy sources on disk. Confirm remote
delivery separately. After updating, use these root-shell checks.

```sh
getbible logs status --json
getbible logs check
getbible capacity --json
```

`logs check` writes a separate conditional PUT probe. Confirm the live queue
is draining and check free space before starting the historical import.

`latest` follows accepted merges into `main`; it is not an automatic updater. Pulling and
recreating is still necessary. Numbered tags provide repeatability. Returning
to a previous image is different from runtime generation rollback: if a newer
image has already applied incompatible persisted configuration, restore the
matching backup as well. Keep a consistent, numeric-ownership-preserving
backup before updating; see [DOCKER.md](DOCKER.md).

### A failed startup service after a manual retry

A Telegram reminder can refer to the same startup attempt. In the container
root shell, compare the failed unit's exit time with the current plan and the
manager's last completion time. Keep journal output and target names private.

```sh
getbible status
getbible update --plan
systemctl show getbible-image-update.service -p ActiveState -p Result -p ExecMainExitTimestamp
grep -E '^(UPDATED_AT|STATUS|PENDING_TARGET)=' /var/lib/getbible/state/image-update.conf
journalctl -u getbible-image-update.service -n 80 --no-pager
```

Inspect the named pending target first. A retained generation can still answer
requests after the replacement failed. Resolve the reported cause and review
the plan again before running `getbible update --retry --yes` for previously
failed or interrupted targets. If the cause blocked planning or no targets
failed, review and run `getbible update --all --yes` for full reconciliation.
Verify zero pending targets, the desired applied version and `current` status.

Manual application leaves systemd's previous exit result intact. Under the
management lock, the manager captures the failed oneshot's boot identity and
monotonic exit time. It publishes that evidence as `MANUAL_REPAIR` with the
verified release only when the final plan confirms every required target.
The service monitor can then announce recovery once for that exact failed execution.
A later failure, a missing service observation, a partial application or a
matching version alone cannot establish recovery. Use the next fresh health
sample to confirm the incident cleared. Do not use `systemctl reset-failed`
as a substitute for successful application.

The completion record is replaced atomically. An interruption can leave
`updating` displayed with the previous applied release. Inspect the plan
for interrupted work before retrying. A target that fails its inspection
between selection and activation stays in the retry list even if it becomes
readable immediately afterwards.

## Update the native manager

For an APT installation, refresh the package index and upgrade the manager:

```sh
sudo apt update
sudo apt install --only-upgrade getbible-api
sudo getbible-api update --plan
```

`sudo getbible-api self-update` also runs the two APT operations. Review the
plan and use `sudo getbible-api update` when ready to apply it.
APT owns the program files. Domain definitions, credentials and service state
remain at their existing paths. Generated systemd units can refer to the
installed manager. After retiring or moving the deployments that use it,
remove the manager with `sudo apt remove getbible-api`.

For a Git installation, update the manager's checkout with one command:

```sh
cd /opt/getbible/api
sudo ./getbible.sh self-update
```

The menu offers the same as **Update manager script** and exits after a
successful update. `self-update` fetches the checked-out branch's upstream
over the clone's own remote, using root's deploy key from `/root/.ssh/config`
(see [INSTALL.md](INSTALL.md#1-clone)), and advances the checkout by
fast-forward only. It updates the whole repository (script, libraries,
templates); the next invocation runs the updated code. It does not apply
configuration, install helpers, restart services or redeploy hosted domains,
and takes no domain argument. The management lock keeps other manager
commands out while it runs.

The update stops, changing nothing, if git is missing, the installation is
not a Git checkout, the checkout has local modifications or untracked files,
HEAD is detached, the branch has no upstream, or a fast-forward is not
possible; so do authentication and network failures. Resolve the reported
problem and run it again: the updater never discards local changes or merges
divergent history, and `--yes` does not bypass these checks. `sudo
./getbible.sh self-update --dry-run` reports what would be fetched without
contacting the remote.

## Apply changes to hosted domains

After upgrading a native manager, use the separate domain update operation
to roll out to one domain first. The examples use the APT command. From a Git
checkout, run `sudo ./getbible.sh` with the same arguments.

```sh
sudo getbible-api doctor
sudo getbible-api update query.getbible.net
sudo getbible-api status query.getbible.net
sudo getbible-api update
```

Plain `update DOMAIN` applies that domain (every endpoint of it) from the
installed manager without fetching; `update` processes all registered domains
and reports failures. After trying one domain, plain `update` applies the same
release to the rest without fetching new code. Manager mutations are
locked to prevent concurrent commands from interleaving configuration changes.
Staged domains (see `NEW_SERVER.md`) are updated like the others and stay
staged: an update never requests a certificate or changes DNS for them. An
update rewrites every generated page and OpenAPI document; the ones an
operator has taken over are left alone (`PAGES.md`).

A domain-only update leaves the management target unselected. For the first
native 4.0 deployment, install the system Python dependencies first (included
by APT, or run `sudo ./getbible.sh install-deps` for a Git checkout). Apply
management separately, then configure the [RustFS destination](INSTALL.md#configure-the-rustfs-destination)
and review the remaining targets before updating domains.

```sh
sudo getbible-api update --plan
sudo getbible-api update --target management --yes
sudo getbible-api logs status --json
```

Saved settings and state stay under `/etc/getbible` and `/var/lib/getbible`.
If the shipper fails, check its unit, configuration and queue before retrying.
The public API targets can still be selected independently.

## Select targets and verify completion

```sh
getbible update --plan
getbible update --plan --json
getbible update --plan --retry
getbible update --select
getbible update --select --retry
getbible update --select --target runtime/query.example.com/v2 --force
getbible update --target runtime/query.example.com/v2 --target mcp/mcp.example.com --yes
getbible update --target management --yes
getbible update --targets '' --yes
getbible update --all --yes
getbible update --retry --yes
```

These examples use `getbible` in the Docker root shell. On a packaged host use
`sudo getbible-api` with the same arguments. Use the exact IDs reported by your plan: `management`,
`runtime/DOMAIN/vN` (or `root`), `mcp/DOMAIN`, and `static/DOMAIN`.
The terminal menu's **Upgrade targets** use this same controller. Changed
eligible targets are selected by default. Clear the selection to perform no
work. A displayed plan is rechecked under the management writer lock before
activation, and stale plans must be reviewed again.

Choose one scope for a command. Use `--all`, a domain name, repeated
`--target` options or a single `--targets` list. With `--retry`, only failed
or interrupted targets in that scope qualify. The terminal checklist offers
the same eligible targets as the noninteractive command. With `--force` it
also proposes current targets within the selected scope. In the plain
terminal, press Enter to accept the displayed choices or type `none` to
cancel. An ID outside the displayed list is rejected.

`--plan` accepts the same scope and retry filter. Filtered views retain the
full plan identifier for review. Each JSON target includes `last_attempt` and
`last_success` as Unix timestamps. A later failed or interrupted attempt
preserves the most recent recorded application or verification time. A null
value means no such time is known.

Keep `--plan` separate from `--select` and `--force`. For interactive review
use a terminal without `--yes` or `--json`. For scripts use `--plan --json`
to inspect and `--yes --json` to apply the reviewed scope.

A static target means its nginx/sync software, generated documentation and
configuration, not a Bible data synchronization. Use `sync` explicitly for data.
Software/image application neither downloads corpus data nor changes public DNS,
requests certificates or modifies Cloudflare rules. Explicit access-policy and
go-live actions remain the way to change those settings. Missing saved TLS
material blocks that target while its prior routing is retained.

Each selected target completes independently. Skipped required targets stay
pending; failed targets preserve diagnostics and can be retried. A successful
explicit subset returns success even when unrelated changes remain pending.
A failed selected target returns failure, and a full `--all` application returns
failure if any required target remains unresolved. Serving health is reported
separately: a healthy retained generation does not make a rejected upgrade
successful. Unselected runtime siblings retain their generation. A domain shares
one nginx route, so applying one version may refresh the shared vhost/docs, but
it does not redeploy another version. Resource admission can refuse a selected
upgrade that cannot safely overlap live/draining workers; it does not silently
redeploy unselected neighbours to obtain capacity.

## Management release recovery

Management code, launchers and service templates are staged under
`/opt/getbible/management/releases`. The `current` link selects a complete
generation. The activation journal and retained service definitions allow
compatible recovery. If no compatible CLI management release exists, inspect
the failure and retry the management target. Do not re-enable a retired 3.x
collector or rotation timer. Preserve the historical transfer receipt
and any pending files across recovery. A whole-container replacement still has a shutdown and startup window.

## Choose the operation

| Operation | Result |
| --- | --- |
| Docker image replacement | Automatically applies the installed release to management services and enabled endpoints after restoring saved services; an already applied image skips refresh on restart. |
| `status` | Shows service state and, in Docker, image release, applied release and image-update state. |
| `logs status [--json]` | Reports live queue and historical import progress. |
| `logs check` | Sends a unique conditional PUT probe and checks the acknowledgement. |
| `logs backfill start`, `status`, `stop` | Starts or resumes the 3.x move, checks progress or stops work. Starting authorizes automatic cleanup of unchanged inventoried historical files after acknowledgement. |
| `doctor` | Diagnoses the installation without applying an update. |
| `self-update` | Uses APT for the packaged manager, fast-forwards the upstream branch for a clean Git checkout, or directs Docker operators to replace the image. Native deployment to hosted domains is a separate action. |
| `update [DOMAIN]` | Uses the shared target planner. Without a domain, selects eligible changed targets; an interactive invocation presents a checklist. A domain restricts the scope to its targets and does not implicitly select management. Native retains the selected exact Python patch; Docker adopts the newest bundled patch of the selected family. |
| `update --plan [--json]` | Inspects relevant implementation/configuration, selected generation and serving readiness without changing services or upgrade state. |
| `update --target ID` | Applies only that target; repeat the option for multiple targets. `--targets ID,ID` is equivalent; `--targets ''` applies nothing. |
| `update --retry` | Retries failed/interrupted targets. A currently blocked retry reports failure rather than silently succeeding. |
| `update --force` | Explicitly allows fresh generations for selected unchanged targets. It is not needed for ordinary upgrades. |
| `capacity [--json]` | Reports measured usage, saturation, log queue observations and advisory limits without changing any setting. |
| `runtime DOMAIN update` | Rebuilds application dependencies and adopts the latest reviewed patch of each endpoint's selected Python family. `runtime DOMAIN v3 update` does it for one endpoint. |
| `runtime DOMAIN [vN] update --python 3.14` | Explicitly selects the catalog's current 3.14 patch and creates a new runtime release. An exact catalog patch is also accepted. |
| `runtime DOMAIN redeploy` | Starts a fresh deployment of every endpoint's current release and settings, rebuilding code only if its inputs changed. |
| `runtime DOMAIN [vN] set WORKERS 4` | Validates the endpoint's setting and activates a new generation; the running process receives the updated configuration. |
| `runtime DOMAIN [vN] rollback` | Activates the endpoint's retained previous code, interpreter and settings, preserving the domain's current access mode, quotas and tokens. |
| `version add DOMAIN v3` | Adds a version to a runtime domain as its own service (see `RUNTIME_ENDPOINTS.md`); `version default DOMAIN v3` makes it answer `/` and the short forms. |
| `sync DOMAIN v2` | Fetches and publishes the selected trusted static endpoint, then atomically changes its live symlink when needed. |

See `runtime versions` for the reviewed interpreter catalog. New upstream
Python releases become eligible after a repository change updates
`src/python/distributions.lock`; deployment never queries an unpinned latest
interpreter feed. Application dependency changes belong in the kind's pinned
`requirements.txt`. Built releases retain Python provenance and `packages.lock`.
Host Python updates cannot replace managed runtime Python or its standard
library. Kernel, glibc, systemd and nginx updates remain host maintenance.

## How an update preserves service

Runtime releases build beside the live release, for every endpoint of the
domain that needs a change. Each candidate gets a separate environment,
systemd service and socket. It must serve real scripture through `/readyz`;
search also passes its search probe before traffic changes. nginx
configuration is backed up, validated with `nginx -t`, and gracefully reloaded
once for all of them.
The old backend stays alive until the recorded pre-reload nginx workers exit;
PID start times guard against PID reuse. Retirement runs independently of the
CLI. Allow temporary memory for both generations and their warm-up work.

Preparation failures leave the old runtime serving. Activation failures restore
the prior routing and deployment state; a failed routing recovery retains
processes and reports the failure for inspection. nginx is never restarted by
the deployment pipeline. Static data rotation needs neither a runtime restart
nor an nginx reload: an interrupted export is never published. Upstream content
is copied as committed, without a second JSON or checksum validation pass.

Unchanged code and configuration reuse their existing deployment. Hand-edited
managed files are detected against `/var/lib/getbible/ledger`: an interactive
update asks before replacing them; `--yes` keeps and reports them. A declined
nginx route change aborts the deployment and restores its prior routing, so
review and reconcile local edits before retrying. Backup sets are retained
under `/var/backups/getbible/`.

### If nginx accepts the configuration but activation fails

`nginx -t` checks the configuration. Starting nginx or switching workers
can still fail if another process owns a listener. Capture the first error
and check the address and process before retrying.

```sh
sudo ss -ltnp '( sport = :80 or sport = :443 )'
sudo systemctl --no-pager --full status nginx.service
sudo tail -n 80 /var/log/nginx/error.log
sudo journalctl -b -u nginx.service --no-pager -n 80
sudo nginx -t
```

On a failed first deployment the manager removes the new enabled link and
its staged files before validating recovery. On an existing site it restores
the previous link and files together, then tests and gracefully reloads
the restored configuration. Check that the existing site still responds.
If recovery fails, keep the retained processes running while investigating.
Resolve any listener conflict with the owner of the other service. Avoid
stopping unrelated services or deleting files from `sites-enabled`.
Retry the original deployment or apply the affected domain once the
listener is available and the restored configuration passes validation.

## Maintenance checks

After updating the manager checkout, run `doctor` and the per-domain `update`
commands above. Each endpoint keeps its selected managed Python version on
ordinary updates. Runtime updates use the candidate, readiness, routing and
rollback process described above; static updates preserve published releases
and endpoint keys while applying the current configuration.

Before updating a token-only endpoint behind Cloudflare, grant the connector
Cache Purge permission. The update disables shared caching and purges that
hostname's previously public content before activation. Missing permission or
a failed purge aborts the protected transition. See [CLOUDFLARE.md](CLOUDFLARE.md).

### Static endpoint deploy keys

Static deploy keys are per endpoint and repository URL. Reapplying a domain
preserves each endpoint's key when its URL is unchanged. A repository URL
change selects a separate key, while branch and source-folder changes retain
the existing key. Register a new repository key as read-only before testing
access and syncing:

```sh
sudo getbible-api deploy-key api.getbible.net v2
# Register the displayed public key on v2's repository as a read-only deploy key.
sudo getbible-api repo-access api.getbible.net v2
sudo getbible-api sync api.getbible.net v2
```

Other endpoints keep their own keys and published data. Use `root` as the
label for a domain without version folders. Git installations use a separate key for the manager checkout.
See [STATIC_ENDPOINTS.md](STATIC_ENDPOINTS.md) for the complete
workflow with different repositories on one domain.

## Recovery and operational checks

```sh
sudo getbible-api status query.getbible.net
sudo getbible-api logs query.getbible.net journal v2 --lines 100
sudo getbible-api runtime query.getbible.net v2 rollback
sudo nginx -t
```

Use the rollback command instead of manually changing `current` or restarting
a historical unit name: code, settings, service names and sockets must agree.
If automatic routing restoration reports failure, inspect the nginx error and
backup sets before retrying; retain the old generation and interpreter files.
Manual nginx recovery must validate configuration before `systemctl reload
nginx`. Static data recovery can republish a corrected source commit with
`sync DOMAIN v2 --force`; retained releases also permit an operator-controlled
atomic symlink restore while holding that endpoint's sync lock.

CI exercises supported Python families, real nginx/Gunicorn, actual systemd
service users, upgrades, failure recovery and a request-load smoke test. These
checks do not establish an enterprise SLA. The source repositories remain authoritative; production
updates do not run corpus validation or introduce additional monitoring/load
tests. Maintain the host independently of the application.
