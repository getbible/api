#!/usr/bin/env bash
# Image entry points share target planning, partial progress and no-op semantics.
# shellcheck disable=SC2329 # Upgrade callbacks are exercised indirectly.
set -Eeuo pipefail
ROOT="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/../.." && pwd -P)"
TEST_ROOT="$(mktemp -d)"
export GB_PREFIX="$TEST_ROOT/root" GB_REPO_DIR="$ROOT" GB_UI=none GB_YES=true
export GETBIBLE_EXECUTION_MODE=docker
for lib in core config deployment registry update; do
    # shellcheck source=/dev/null
    source "$ROOT/src/lib/$lib.sh"
done
trap 'gb_cleanup; rm -rf -- "$TEST_ROOT"' EXIT
mkdir -p "$TEST_ROOT/image" "$TEST_ROOT/generations" "$GB_LOG"
GB_REPO_DIR="$TEST_ROOT/image"
printf '1.0.0\n' > "$GB_REPO_DIR/VERSION"
ep_create query.example.test runtime query
ep_version_set query.example.test v2 ENABLED true
ep_version_set query.example.test v3 ENABLED false
ep_create api.example.test static static
ep_create mcp.example.test mcp mcp
ep_create disabled.example.test runtime search
ep_set disabled.example.test ENABLED false
calls="$TEST_ROOT/calls"; : > "$calls"
CODE=a
FAIL=''
resources_plan() { :; }
# shellcheck disable=SC2317 # Called by the sourced upgrade planner.
sd_available() { return 1; }
tg_notify() { :; }
upgrade_describe() {
    local id="$1" domain kind label generation='' file
    local -a flags=()
    kind="${id%%/*}"; domain="${id#*/}"; domain="${domain%%/*}"; label="${id##*/}"
    [[ "$kind" != management ]] || domain=''
    [[ "$kind" == runtime ]] || label=''
    file="$TEST_ROOT/generations/${id//\//_}"
    [[ ! -f "$file" ]] || generation="$(cat "$file")"
    [[ "$generation" != "$CODE" ]] || flags+=(--matches)
    upgrade_helper row --target "$id" --domain "$domain" --label "$label" --kind "$kind" \
        --fingerprint "$(printf '%064d' 0 | tr 0 "$CODE")" --generation "$generation" --serving ready "${flags[@]}"
}
upgrade_apply_target() {
    printf '%s\n' "$1" >> "$calls"
    [[ "$1" != "$FAIL" ]] || return 1
    printf '%s\n' "$CODE" > "$TEST_ROOT/generations/${1//\//_}"
}
update_image >/dev/null
[[ "$(cfg_get "$(update_image_state)" APPLIED_VERSION)" == 1.0.0 ]]
[[ "$(cfg_get "$(update_image_state)" STATUS)" == current && "$(wc -l < "$calls")" == 4 ]]
if grep -Eq 'disabled|/v3$' "$calls"; then echo 'A disabled domain or endpoint was upgraded' >&2; exit 1; fi
before="$(cat "$calls")"
update_image >/dev/null
[[ "$(cat "$calls")" == "$before" ]]
# Changing only image metadata must not restart unchanged implementation.
printf '2.0.0\n' > "$GB_REPO_DIR/VERSION"
update_image >/dev/null
[[ "$(cat "$calls")" == "$before" && "$(cfg_get "$(update_image_state)" APPLIED_VERSION)" == 2.0.0 ]]
printf '3.0.0\n' > "$GB_REPO_DIR/VERSION"
CODE=b; FAIL=management; : > "$calls"
if update_image >/dev/null; then echo 'Management failure was hidden' >&2; exit 1; fi
[[ "$(cfg_get "$(update_image_state)" STATUS)" == failed && "$(cfg_get "$(update_image_state)" APPLIED_VERSION)" == 2.0.0 ]]
[[ "$(wc -l < "$calls")" == 4 ]]
grep -qx 'mcp/mcp.example.test' "$calls"
grep -qx 'runtime/query.example.test/v2' "$calls"
[[ "$(cfg_get "$(update_image_state)" PENDING_TARGET)" == management ]]
# A direct manual retry does not rewrite systemd's failed result. Record the
# failed execution only after the real planner verifies the complete inventory.
GB_SYSTEMCTL="$TEST_ROOT/systemctl"
cat > "$GB_SYSTEMCTL" <<'SYSTEMCTL'
#!/usr/bin/env bash
[[ "$1" == show && "$2" == getbible-image-update.service ]] || exit 1
printf 'ActiveState=failed\nResult=exit-code\nExecMainExitTimestampMonotonic=100000000\n'
SYSTEMCTL
chmod +x "$GB_SYSTEMCTL"
# shellcheck disable=SC2317 # Called by the sourced upgrade planner.
sd_available() { return 0; }
[[ -z "$(GB_IMAGE_UPDATE_WAIT=true upgrade_failed_image_run)" ]]
[[ -z "$(GB_SYSTEMCTL=/bin/false upgrade_failed_image_run)" ]]
FAIL=''; : > "$calls"
upgrade_cli --all >/dev/null
[[ "$(cfg_get "$(update_image_state)" MANUAL_REPAIR)" == "$(cat /proc/sys/kernel/random/boot_id):100000000" ]]
[[ -z "$(cfg_get "$(update_image_state)" PENDING_TARGET)" ]]
# shellcheck disable=SC2317 # Called by the sourced upgrade planner.
sd_available() { return 1; }
[[ "$(cat "$calls")" == management ]]
[[ "$(cfg_get "$(update_image_state)" STATUS)" == current && "$(cfg_get "$(update_image_state)" APPLIED_VERSION)" == 3.0.0 ]]
[[ -z "$(cfg_get "$(update_image_state)" LAST_ERROR)" ]]
# Simulate failure of the last write after a new version was staged. The old
# version and updating state must still be visible, never a torn success.
cfg_set "$(update_image_state)" STATUS updating
(
    original="$(declare -f cfg_set)"
    eval "${original/cfg_set/cfg_set_saved}"
    # shellcheck disable=SC2317 # Called by the sourced atomic result writer.
    cfg_set() { [[ "$2" != MANUAL_REPAIR ]] && cfg_set_saved "$@"; }
    if upgrade_image_result "$(update_image_state)" 4.0.0 current 0 0 '' ''; then exit 1; fi
)
[[ "$(cfg_get "$(update_image_state)" STATUS)" == updating ]]
[[ "$(cfg_get "$(update_image_state)" APPLIED_VERSION)" == 3.0.0 ]]
# An interrupted global marker reconciles journalled targets, not every worker.
cfg_set "$(update_image_state)" STATUS updating
: > "$calls"
update_image --force >/dev/null
[[ ! -s "$calls" && "$(cfg_get "$(update_image_state)" STATUS)" == current ]]
before="$(sha256sum "$GB_STATE/upgrades.json" "$(update_image_state)")"
GB_DRY_RUN=true update_image --force >/dev/null
[[ ! -s "$calls" && "$before" == "$(sha256sum "$GB_STATE/upgrades.json" "$(update_image_state)")" ]]
if update_image --invalid >/dev/null 2>&1; then echo 'Invalid image option accepted' >&2; exit 1; fi
[[ -z "${GB_LOCAL_APPLY:-}" ]]
printf 'Image release selection, metadata-only no-op, disabled targets, independent failures and retries passed\n'
