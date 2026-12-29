#!/usr/bin/env bash
# shellcheck disable=SC2317,SC2329 # Service substitutions are called by sourced management helpers.
# Native reboot recovery, live settings, and explicit reviewed source updates.
set -Eeuo pipefail
ROOT="$(cd -- "$(dirname -- "$0")/../.." && pwd -P)"
TEST_ROOT="$(mktemp -d)"
export GB_PREFIX="$TEST_ROOT/root" GB_REPO_DIR="$ROOT" GB_UI=none
export GETBIBLE_EXECUTION_MODE=native GB_NGINX_FAKE_VERSION=1.26.0
mkdir -p "$GB_PREFIX"
fail() { printf 'FAIL: %s\n' "$*" >&2; exit 1; }
# A normal installation writes durable defaults outside the source checkout.
bash "$ROOT/getbible.sh" settings deploy-mode staged --yes >/dev/null
source "$ROOT/src/lib/core.sh"
trap 'gb_cleanup; rm -rf "$TEST_ROOT"' EXIT
for lib in platform ui config deployment registry resources users telegram nginx certs systemd logs access sync python docs pages endpoint infrastructure; do
    # shellcheck source=/dev/null
    source "$ROOT/src/lib/$lib.sh"
done
GB_SELF="$ROOT/getbible.sh"
tg_notify() { :; }
for unit in shipper backfill adapt storage; do
    grep -qFx 'Requires=getbible-prepare.service' "$GB_SYSTEMD/getbible-$unit.service" || fail "$unit must require preparation"
    grep -qE '^After=getbible-prepare[.]service( |$)' "$GB_SYSTEMD/getbible-$unit.service" || fail "$unit must wait for preparation"
done
grep -qFx 'ProtectSystem=strict' "$GB_SYSTEMD/getbible-prepare.service" || fail 'preparation must have a read-only filesystem'
grep -qFx 'RuntimeDirectoryPreserve=yes' "$GB_SYSTEMD/getbible-prepare.service" || fail 'preparation must preserve runtime snapshots'
for unit in telemetry dashboard admin logrotate; do
    [[ ! -e "$GB_SYSTEMD/getbible-$unit.service" ]] || fail "$unit must not be installed"
done
[[ ! -e "$GB_VAR/telemetry/traffic.sqlite3" ]] || fail 'clean installation created reporting history'
[[ ! -e "$GB_RUN/dashboard.conf" ]] || fail 'clean installation created dashboard configuration'
[[ ! -e "$GB_LIBEXEC/getbible-dashboard" ]] || fail 'clean installation installed a web management helper'
[[ "$(stat -c %a "$GB_VAR/shipper")" == 700 && "$(stat -c %a "$GB_VAR/shipper-backfill")" == 700 ]] || fail 'shipper state permissions'
[[ -d "$GB_LOG/management/app" ]] || fail 'missing management producers directory'
[[ "$(stat -c %a "$GB_RUN/shipper.env")" == 600 ]] || fail 'shipper settings must stay private'

# Exercise the installed adaptive executable, including its sibling planner,
# without configured endpoints or external systemctl/manager operations.
"$GB_PYTHON" "$GB_LIBEXEC/getbible-adapt" --once --config "$GB_GLOBAL_CONF" \
    --environment "$GB_ENVIRONMENT_CONF" --state "$GB_VAR/adaptive.json" \
    --registry "$GB_ENDPOINTS" --runtime-root "$GB_OPT" --cache-root "$GB_CACHE" \
    > "$TEST_ROOT/adaptive-result.json"
"$GB_PYTHON" - "$TEST_ROOT/adaptive-result.json" <<'PYRESULT'
import json
import sys
with open(sys.argv[1]) as stream:
    assert json.load(stream)["status"] == "sampled"
PYRESULT

persisted="$(sha256sum "$GB_GLOBAL_CONF" "$GB_TELEGRAM_CONF")"
# A complete command-generated native override must survive first service start.
GETBIBLE_RUSTFS_ROTATE_SECONDS=9 infrastructure_environment
grep -qFx 'GETBIBLE_RUSTFS_ROTATE_SECONDS=9' "$GB_RUN/shipper.env" || fail 'native override was not rendered'
before="$(sha256sum "$GB_RUN"/*.conf "$GB_RUN"/*.env)"
infrastructure_prepare
grep -qFx 'GETBIBLE_RUSTFS_ROTATE_SECONDS=9' "$GB_RUN/shipper.env" || fail 'preparation lost a native override'
[[ "$(sha256sum "$GB_RUN"/*.conf "$GB_RUN"/*.env)" == "$before" ]] || fail 'preparation replaced a complete native override'
# A reboot loses /run, not /etc. Reconstruct without the manager lock or services.
rm -f "$GB_RUN"/*.conf "$GB_RUN"/*.env
env -u GB_TMP bash "$ROOT/getbible.sh" infrastructure-prepare --yes
for file in alerts.env shipper.env adaptive.env storage.env telegram.conf; do
    [[ -s "$GB_RUN/$file" ]] || fail "reboot failed to regenerate $file"
done
[[ "$(sha256sum "$GB_GLOBAL_CONF" "$GB_TELEGRAM_CONF")" == "$persisted" ]] || fail 'preparation mutated persistent configuration'
# A clean systemd child in Docker consumes captured overrides, not host defaults.
GETBIBLE_MEMORY_CACHE_TTL=4321 GETBIBLE_RUSTFS_ROTATE_SECONDS=7 gb_environment_capture
rm "$GB_RUN/shipper.env"
env -i PATH="$PATH" GB_PREFIX="$GB_PREFIX" GB_UI=none GETBIBLE_EXECUTION_MODE=docker bash "$ROOT/getbible.sh" infrastructure-prepare --yes
grep -qFx 'GETBIBLE_RUSTFS_ROTATE_SECONDS=7' "$GB_RUN/shipper.env" || fail 'Docker capture was ignored in a clean child'
rm "$GB_ENVIRONMENT_CONF"
infrastructure_environment

# Record service actions: unchanged snapshots never reload, and preparation
# never signals services. Telegram writes on native hosts refresh immediately.
export SERVICE_ACTIONS="$TEST_ROOT/actions"
GB_SYSTEMCTL="$TEST_ROOT/systemctl"
cat > "$GB_SYSTEMCTL" <<'MOCK'
#!/usr/bin/env bash
printf '%s\n' "$*" >> "$SERVICE_ACTIONS"
MOCK
chmod +x "$GB_SYSTEMCTL"
sd_is_active() { [[ "$1" == getbible-shipper.service ]]; }
sd_restart() { printf 'restart %s\n' "$*" >> "$SERVICE_ACTIONS"; }
: > "$SERVICE_ACTIONS"
infrastructure_environment
[[ ! -s "$SERVICE_ACTIONS" ]] || fail 'unchanged settings restarted the shipper'
cfg_set "$GB_TELEGRAM_CONF" TELEGRAM_CHAT_ID -98765
grep -qFx 'TELEGRAM_CHAT_ID=-98765' "$GB_RUN/telegram.conf" || fail 'native Telegram effective settings are stale'
gb_global_set STORAGE_MAX_GIB 0
[[ ! -s "$SERVICE_ACTIONS" ]] || fail 'unrelated settings restarted the shipper'
gb_global_set RUSTFS_ROTATE_SECONDS 42
[[ "$(cat "$SERVICE_ACTIONS")" == 'restart getbible-shipper.service' ]] || fail 'new settings must restart the shipper exactly once'
: > "$SERVICE_ACTIONS"
rm "$GB_RUN/shipper.env"
infrastructure_prepare
[[ ! -s "$SERVICE_ACTIONS" ]] || fail 'boot preparation invoked systemctl'
GB_CONTAINER_BOOTSTRAP=true GETBIBLE_RUSTFS_ROTATE_SECONDS=120 infrastructure_environment
[[ ! -s "$SERVICE_ACTIONS" ]] || fail 'container bootstrap invoked systemctl'

# Ordinary commands retain installed implementation. Explicit update replaces
# damaged helpers with a newly validated generation.
printf '# stale installed source marker\n' >> "$GB_LIBEXEC/getbible-shipper"
infrastructure_ensure
grep -qF 'stale installed source marker' "$GB_LIBEXEC/getbible-shipper" || fail 'ordinary command replaced installed infrastructure code'
persisted="$(sha256sum "$GB_GLOBAL_CONF" "$GB_TELEGRAM_CONF")"
: > "$SERVICE_ACTIONS"
infrastructure_update
cmp "$GB_TOOLS/getbible-shipper" "$GB_LIBEXEC/getbible-shipper" || fail 'explicit update did not refresh installed sources'
[[ "$(cat "$SERVICE_ACTIONS")" == 'restart getbible-shipper.service' ]] || fail 'unexpected lifecycle actions'
[[ "$(sha256sum "$GB_GLOBAL_CONF" "$GB_TELEGRAM_CONF")" == "$persisted" ]] || fail 'explicit infrastructure update mutated saved configuration'
management_release_manifest > "$TEST_ROOT/source-release.json"
management_release validate > "$TEST_ROOT/installed-release.json"
cmp "$TEST_ROOT/source-release.json" "$TEST_ROOT/installed-release.json" || fail 'installed marker differs from reviewed source'

# Simulate pre-systemd bootstrap with persisted 3.x unit links, history, raw
# spools and nginx vhosts. Retirement must leave all log bytes and APIs alone.
mkdir -p "$GB_SYSTEMD"/{multi-user.target.wants,timers.target.wants} "$GB_NGINX"/{sites-available,sites-enabled}
mkdir -p "$GB_VAR/telemetry" "$GB_VAR/dashboard" "$GB_LOG/example.test/archive" "$GB_BACKUPS/telemetry"
for file in "$GB_VAR/telemetry/traffic.sqlite3" "$GB_VAR/telemetry/traffic.sqlite3-wal" \
    "$GB_VAR/dashboard/auth.sqlite3" "$GB_LOG/example.test/archive/access.log-1.spool" "$GB_BACKUPS/telemetry/prior.sqlite3"; do
    printf 'preserve %s\n' "$file" > "$file"
done
sha256sum "$GB_VAR/telemetry/"* "$GB_VAR/dashboard/"* "$GB_LOG/example.test/archive/"* "$GB_BACKUPS/telemetry/"* > "$TEST_ROOT/preserved"
for unit in telemetry.service admin.service dashboard.service logrotate.service logrotate.timer; do
    printf '[Unit]\n' > "$GB_SYSTEMD/getbible-$unit"
    wanted=multi-user.target.wants
    [[ "$unit" != *.timer ]] || wanted=timers.target.wants
    ln -s "../getbible-$unit" "$GB_SYSTEMD/$wanted/getbible-$unit"
done
for file in getbible-dashboard.conf example.test.conf; do
    printf 'server {}\n' > "$GB_NGINX/sites-available/$file"
    ln -s "../sites-available/$file" "$GB_NGINX/sites-enabled/$file"
done
sd_is_active() { return 1; }
sd_enable() { local IFS=' '; printf 'enable %s\n' "$*" >> "$SERVICE_ACTIONS"; }
# Image application runs after the restored nginx service, never inside the
# pre-systemd bootstrap path. The release marker decides whether it has work.
: > "$SERVICE_ACTIONS"
GB_CONTAINER_BOOTSTRAP=true GETBIBLE_EXECUTION_MODE=docker infrastructure_install > "$TEST_ROOT/image-bootstrap" 2>&1
image_unit="$GB_SYSTEMD/getbible-image-update.service"
grep -qFx "ExecStart=$GB_SELF image-update --yes" "$image_unit" || fail 'container bootstrap did not install the image apply job'
grep -qFx 'After=local-fs.target nginx.service getbible-prepare.service' "$image_unit" || fail 'image apply must run after the restored API frontend'
grep -qFx 'WantedBy=multi-user.target' "$image_unit" || fail 'image apply must be part of normal container startup'
grep -qFx 'enable getbible-image-update.service' "$SERVICE_ACTIONS" || fail 'container bootstrap did not schedule image application'
grep -qFx 'enable --now getbible-shipper.service' "$SERVICE_ACTIONS" || fail 'live shipper is not enabled'
if grep -Eq 'backfill|^stop |^restart ' "$SERVICE_ACTIONS"; then fail 'bootstrap invoked a service or scheduled historical processing'; fi
for unit in telemetry.service admin.service dashboard.service logrotate.service logrotate.timer; do
    [[ ! -e "$GB_SYSTEMD/getbible-$unit" && ! -L "$GB_SYSTEMD/multi-user.target.wants/getbible-$unit" && ! -L "$GB_SYSTEMD/timers.target.wants/getbible-$unit" ]] || fail "retired unit still enabled: $unit"
done
[[ ! -L "$GB_NGINX/sites-enabled/getbible-dashboard.conf" && -f "$GB_NGINX/sites-enabled/example.test.conf" ]] || fail 'unexpected routing change'
sha256sum --check --quiet "$TEST_ROOT/preserved"

# A management upgrade cannot succeed when it failed to schedule live
# shipping, even though independent API targets can still be applied.
sd_enable() { local IFS=' '; [[ "$*" != *getbible-shipper.service* ]]; }
if infrastructure_update > "$TEST_ROOT/shipper-failure" 2>&1; then
    fail 'full infrastructure update must report a failed shipper'
fi
grep -q 'Live log shipping could not start' "$TEST_ROOT/shipper-failure" || fail 'wrong cause of update failure'
printf 'ok: boot preparation, effective overrides, history-safe v3 retirement and explicit source refresh\n'
