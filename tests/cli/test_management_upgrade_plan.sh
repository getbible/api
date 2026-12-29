#!/usr/bin/env bash
# Management inventory must never open or modify historical data.
# shellcheck disable=SC2329 # Deliberate service probe substitutions.
set -Eeuo pipefail
ROOT="$(cd -- "$(dirname -- "$0")/../.." && pwd -P)"
TEST_ROOT="$(mktemp -d)"
export GB_PREFIX="$TEST_ROOT/root" GB_REPO_DIR="$ROOT" GB_UI=none GB_YES=true
export GETBIBLE_EXECUTION_MODE=native GB_NGINX_FAKE_VERSION=1.26.0
for lib in core config deployment registry resources users telegram nginx certs systemd logs access sync python docs pages endpoint infrastructure update; do
    # shellcheck source=/dev/null
    source "$ROOT/src/lib/$lib.sh"
done
trap 'gb_cleanup; rm -rf -- "$TEST_ROOT"' EXIT
mkdir -p "$GB_LOG" "$GB_VAR/telemetry" "$GB_SYSTEMD"
candidate="$(management_release stage --source "$ROOT")"
management_release select --candidate "$candidate" --systemd "$GB_SYSTEMD" > /dev/null
management_release finish --status current
# No service action or database access is allowed during inspection.
sd_available() { return 0; }
shipper=active
sd_is_active() { [[ "$shipper" == active && "$1" == getbible-shipper.service ]]; }
row="$TEST_ROOT/row.json"
plan="$TEST_ROOT/plan.json"
assert_plan() {
    upgrade_describe management > "$row"
    upgrade_helper plan --inventory "$row" > "$plan"
    "$GB_PYTHON" - "$plan" "$1" "$2" <<'PY'
import json, sys
plan = json.load(open(sys.argv[1]))
row, = plan['targets']
assert row['status'] == sys.argv[2], row
assert row['serving'] == sys.argv[3], row
assert row['eligible'] == (row['status'] == 'pending'), row
PY
}
assert_plan current ready
[[ ! -f "$GB_VAR/telemetry/traffic.sqlite3" ]]
# A damaged, newer or locked SQLite file is a backfill issue only.  The new
# upgrade path must never try to read, prepare or replace any legacy history.
printf 'opaque legacy file\n' > "$GB_VAR/telemetry/traffic.sqlite3"
before="$(sha256sum "$GB_VAR/telemetry/traffic.sqlite3" "$(management_release_root)/state.json")"
for mode in native docker; do
    GETBIBLE_EXECUTION_MODE="$mode" assert_plan current ready
    shipper=inactive GETBIBLE_EXECUTION_MODE="$mode" assert_plan pending unavailable
    [[ "$(upgrade_helper select --plan "$plan" --format ids)" == management ]]
    grep -q 'getbible-shipper.service' "$plan"
done
[[ "$before" == "$(sha256sum "$GB_VAR/telemetry/traffic.sqlite3" "$(management_release_root)/state.json")" ]]
[[ ! -e "$GB_STATE/upgrades.json" && ! -e "$GB_BACKUPS/telemetry" ]]
# Shipper policy changes must be visible to the upgrade fingerprint without
# leaking settings into the plaintext plan.
assert_plan current ready
cp "$row" "$TEST_ROOT/old.json"
GETBIBLE_RUSTFS_SOURCE_ID=fixture-source-test assert_plan current ready
! grep -Fq 'fixture-source-test' "$plan" || exit 1
"$GB_PYTHON" - "$TEST_ROOT/old.json" "$row" <<'PY'
import json, sys
a,b = [json.load(open(p)) for p in sys.argv[1:]]
assert a['desired_fingerprint'] != b['desired_fingerprint']
PY
touch "$GB_SYSTEMD/getbible-telemetry.service"
assert_plan pending ready
grep -q 'Retire previous management services' "$plan"
printf 'Management plans track RustFS policy and service health independently of legacy history\n'
