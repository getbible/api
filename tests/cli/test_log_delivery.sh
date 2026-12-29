#!/usr/bin/env bash
# Exercise the public CLI and both menu renderers without a host service or S3 access.
# shellcheck disable=SC2317,SC2329 # The manager calls the test doubles indirectly.
set -Eeuo pipefail
ROOT="$(cd -- "$(dirname -- "$0")/../.." && pwd -P)"
TEST_ROOT="$(mktemp -d)"
trap 'rm -rf -- "$TEST_ROOT"' EXIT
export GB_PREFIX="$TEST_ROOT/root" GB_SYSTEMCTL="$TEST_ROOT/systemctl"
export GB_UI=none GETBIBLE_EXECUTION_MODE=native GB_DRY_RUN=false GB_YES=false
export TEST_ROOT
unset GB_TMP
mkdir -p "$GB_PREFIX"
fail() { printf 'FAIL: %s\n' "$*" >&2; exit 1; }
cli() { env -u GB_TMP bash "$ROOT/getbible.sh" "$@"; }
# Load the same handlers as the real commands. The list action on an empty
# registry does not initialize services or require a manager lock.
# shellcheck source=/dev/null
source "$ROOT/getbible.sh" list >/dev/null
trap 'gb_cleanup; rm -rf -- "$TEST_ROOT"' EXIT

cli --help > "$TEST_ROOT/help"
for command in 'logs status' 'logs check' 'logs backfill' 'logs archives'; do
    grep -Fq "$command" "$TEST_ROOT/help" || fail "missing $command in help"
done
grep -Eiq 'backfill .*remove' "$TEST_ROOT/help" || fail 'missing move warning'
cli logs status --json > "$TEST_ROOT/status"
"$GB_PYTHON" - "$TEST_ROOT/status" <<'PY'
import json, sys
status = json.load(open(sys.argv[1]))
assert status["live"]["state"] == status["backfill"]["state"] == "no_sample"
PY
[[ ! -d "$GB_VAR" && ! -d "$GB_RUN" ]] || fail 'status initialized infrastructure'
mkdir -p "$GB_VAR/shipper" "$GB_VAR/shipper-backfill" "$GB_RUN"
printf '{"heartbeat":1,"healthy":true,"pending_files":7}\n' > "$GB_VAR/shipper/status.json"
printf '{"state":"stopped","rows":17}\n' > "$GB_VAR/shipper-backfill/status.json"
cli logs status --json > "$TEST_ROOT/status"
cli logs backfill status > "$TEST_ROOT/import"
"$GB_PYTHON" - "$TEST_ROOT/status" "$TEST_ROOT/import" <<'PY'
import json, sys
live, job = (json.load(open(path)) for path in sys.argv[1:])
assert live == job and not live["live"]["healthy"] and live["live"]["state"] == "stale"
assert live["live"]["pending_files"] == 7 and live["backfill"] == {"state": "stopped", "rows": 17}
PY

# An unconfigured check exercises the real, offline failure path. The successful
# probe below substitutes the transport only, so even a regression cannot PUT.
: > "$GB_RUN/shipper.env"
if cli logs check > "$TEST_ROOT/check" 2>&1; then fail 'unconfigured check succeeded'; fi
grep -q 'RustFS check failed' "$TEST_ROOT/check" || fail 'missing check failure'
cat > "$TEST_ROOT/offline-python" <<'PY'
#!/usr/bin/env python3
import os
import runpy
import sys
from pathlib import Path
if not sys.argv[1].endswith("/getbible-shipper"):
    os.execv(sys.executable, [sys.executable, *sys.argv[1:]])
sys.argv.pop(0)
assert sys.argv[1] == "check"
sys.path.insert(0, str(Path(sys.argv[0]).resolve().parents[1] / "apps/telemetry"))
from getbible_telemetry.rustfs import RustFS
class Offline:
    def probe(self):
        with Path(os.environ["TEST_ROOT"], "probes").open("a") as out:
            out.write("probe\n")
        return "test-object"
RustFS.from_env = staticmethod(lambda env: Offline())
runpy.run_path(sys.argv[0], run_name="__main__")
PY
chmod 0755 "$TEST_ROOT/offline-python"
GB_PYTHON="$TEST_ROOT/offline-python" cli logs check --dry-run > "$TEST_ROOT/check" 2>&1
[[ ! -e "$TEST_ROOT/probes" ]] || fail 'dry run sent a probe'
grep -qi 'would .*probe' "$TEST_ROOT/check" || fail 'missing dry-run message'
GB_PYTHON="$TEST_ROOT/offline-python" cli logs check > "$TEST_ROOT/check"
grep -q 'test-object' "$TEST_ROOT/check" || fail 'missing probe acknowledgement'
[[ "$(cat "$TEST_ROOT/probes")" == probe ]] || fail 'expected one probe'

# Exercise actual argument dispatch. Prefix mode intentionally disables systemd,
# so permit only our recording executable for direct calls to the loaded CLI.
cat > "$GB_SYSTEMCTL" <<'MOCK'
#!/usr/bin/env bash
printf '%s\n' "$*" >> "$TEST_ROOT/actions"
if [[ -f "$TEST_ROOT/reject" ]]; then echo 'synthetic service failure' >&2; exit 1; fi
MOCK
chmod 0755 "$GB_SYSTEMCTL"
sd_available() { [[ "$GB_SYSTEMCTL" == "$TEST_ROOT/systemctl" ]]; }
tg_notify() { :; }
for action in start stop; do
    GB_DRY_RUN=true main logs backfill "$action" > "$TEST_ROOT/dry" 2>&1
    grep -Fq "Would $action" "$TEST_ROOT/dry" || fail "missing $action dry run"
done
[[ ! -e "$TEST_ROOT/actions" ]] || fail 'dry run touched a service'
if (main logs backfill start unexpected) >/dev/null 2>&1; then fail 'unexpected import argument accepted'; fi
main logs backfill start > "$TEST_ROOT/start"
grep -qi 'remove' "$TEST_ROOT/start" || fail 'CLI omitted automatic source removal warning'
main logs backfill stop >/dev/null
printf '%s --no-block getbible-backfill.service\n' start stop > "$TEST_ROOT/expected"
cmp "$TEST_ROOT/actions" "$TEST_ROOT/expected"

# Whiptail writes selection tags to stderr. Read each scripted choice from
# stdin so the real menu's command substitutions see successive dialogs.
whiptail() {
    local answer IFS=' '
    printf '%s\n' "$*" >> "$TEST_ROOT/dialogs"
    while (( $# )); do
        case "$1" in
            --menu) read -r answer || return 1; printf '%s' "$answer" >&2; return 0 ;;
            --yesno) read -r answer || return 1; [[ "$answer" == confirm ]]; return ;;
            --textbox) cat -- "$2" >> "$TEST_ROOT/results"; return 0 ;;
        esac
        shift
    done
    fail 'unexpected dialog'
}
menu_check_tools() { :; }
menu_overview() { printf 'Fixture\n'; }
: > "$TEST_ROOT/actions"
GB_UI=whiptail
menu_logs <<< $'start\ncancel'
grep -Eq -- '--defaultno --yesno .*remove' "$TEST_ROOT/dialogs" || fail 'unsafe import default'
GB_UI=cli menu_logs <<< $'3\n' > "$TEST_ROOT/plain" 2>&1
[[ ! -s "$TEST_ROOT/actions" ]] || fail 'cancelled import started'
GB_UI=cli menu_logs <<< $'3\ny' >> "$TEST_ROOT/plain" 2>&1
menu_logs <<< stop
cmp "$TEST_ROOT/actions" "$TEST_ROOT/expected"

# Fail both a service action and a probe. The operator must see each error
# and be able to open the next view without restarting the manager.
: > "$TEST_ROOT/reject"
: > "$TEST_ROOT/results"
menu_main <<< $'logs\nstart\nconfirm\nlogs\ncheck\nlogs\nstatus\nexit'
grep -q 'synthetic service failure' "$TEST_ROOT/results" || fail 'hidden service failure'
grep -q 'RustFS check failed' "$TEST_ROOT/results" || fail 'hidden probe failure'
grep -q 'Result: failed' "$TEST_ROOT/results" || fail 'failed operation shown as successful'
grep -q 'pending_files' "$TEST_ROOT/results" || fail 'failure closed the menu'
GB_UI=cli menu_logs <<< 4 > "$TEST_ROOT/plain" 2>&1
grep -q 'Result: failed' "$TEST_ROOT/plain" || fail 'plain menu hid failure'

# Keep log views type-specific and preserve unsent data beyond domain removal.
for kind in static runtime mcp; do
    domain="$kind.example.test"
    mkdir -p "$(ep_dir "$domain")" "$(ep_log_dir "$domain")/app"
    printf 'TYPE=%s\nDOMAIN=%s\n' "$kind" "$domain" > "$(ep_conf "$domain")"
    : > "$TEST_ROOT/dialogs"
    menu_endpoint_logs "$domain" <<< back
    if [[ "$kind" == static ]]; then
        if grep -q 'Application log' "$TEST_ROOT/dialogs"; then fail 'static domain offers app logs'; fi
    else
        grep -q 'Application log' "$TEST_ROOT/dialogs" || fail "missing $kind app logs"
    fi
done
printf '%s\n' '{"query":"discard"}' '{"query":"token=private&name=test"}' > "$GB_LOG/mcp.example.test/app/mcp.log"
cli logs mcp.example.test app --lines 1 > "$TEST_ROOT/tail"
grep -q 'name=test' "$TEST_ROOT/tail" || fail 'MCP log not visible'
if grep -Eq 'private|discard' "$TEST_ROOT/tail"; then fail 'tail leaked data'; fi
: > "$TEST_ROOT/results"
menu_endpoint_logs mcp.example.test <<< $'journal\napp\nback'
grep -q 'no active generation' "$TEST_ROOT/results" || fail 'missing journal error'
grep -q 'name=test' "$TEST_ROOT/results" || fail 'journal error closed domain logs'

domain=static.example.test
archive="$(ep_log_dir "$domain")/archive"
mkdir -p "$archive" "$(ep_www_dir "$domain")"
printf 'unshipped\n' > "$archive/access.log-rustfs-20260101T000000Z-aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa.spool"
printf 'historical\n' > "$archive/access.log-legacy.spool"
sha256sum "$archive"/* > "$TEST_ROOT/queue"
nginx_remove_endpoint() { :; }
certs_placeholder_remove() { :; }
resources_reconcile() { :; }
endpoint_remove "$domain" true
[[ ! -d "$(ep_dir "$domain")" && ! -d "$(ep_www_dir "$domain")" ]] || fail 'purge was not exercised'
sha256sum -c "$TEST_ROOT/queue" >/dev/null
cli logs archives "$domain" > "$TEST_ROOT/archives"
grep -q 'Live queue .*access.log-rustfs-' "$TEST_ROOT/archives" || fail 'missing purged-domain queue'
grep -q 'Retained .*access.log-legacy' "$TEST_ROOT/archives" || fail 'missing purged-domain archive'
if cli logs archives ../.. >/dev/null 2>&1; then fail 'invalid archive domain accepted'; fi
printf 'ok: RustFS CLI, whiptail and plain menus, service controls and purge safety\n'
