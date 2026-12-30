#!/usr/bin/env bash
# Deployment environment precedence, captured systemd settings, secret handling
# and menu-write protection. No services or external APIs are contacted.
set -Eeuo pipefail
ROOT="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/../.." && pwd -P)"
TEST_ROOT="$(mktemp -d)"
export GB_PREFIX="$TEST_ROOT/root" GB_REPO_DIR="$ROOT"
unset GETBIBLE_EXECUTION_MODE GB_EXECUTION_MODE
for lib in core config deployment logs; do
    # shellcheck source=/dev/null
    source "$ROOT/src/lib/$lib.sh"
done
trap 'rm -rf -- "$TEST_ROOT"; gb_cleanup' EXIT
passed=0
check() { "$@" || { printf 'FAILED: %s\n' "$*" >&2; exit 1; }; passed=$((passed + 1)); }
reject() {
    if "$@" > "$TEST_ROOT/rejected.out" 2>&1; then
        printf 'FAILED: invalid operation succeeded: %s\n' "$1" >&2; exit 1
    fi
    passed=$((passed + 1))
}

# A fixture prefix never becomes Docker just because the test runner lives in
# a container. Explicit modes remain independent of certificate ownership.
check test "$(gb_execution_mode)" = native
export container=docker
check test "$(gb_execution_mode)" = native
export GETBIBLE_EXECUTION_MODE=native
gb_global_init
check test "$(gb_global TLS_MODE)" = managed
check test "$(gb_global RUSTFS_ROTATE_SECONDS)" = 120
check test "$(gb_global RUSTFS_ROTATE_MIB)" = 8
export GETBIBLE_TLS_MODE=external
check test "$(gb_execution_mode)" = native
check test "$(gb_global TLS_MODE)" = external
check test "$(cfg_get_raw "$GB_GLOBAL_CONF" TLS_MODE)" = managed
reject cfg_set "$GB_GLOBAL_CONF" TLS_MODE managed
check test "$(cfg_get_raw "$GB_GLOBAL_CONF" TLS_MODE)" = managed
check grep -Fq 'GETBIBLE_TLS_MODE' "$TEST_ROOT/rejected.out"

# Empty Compose placeholders are unset, whereas false and numeric zero are
# explicit values and must not accidentally fall back to saved configuration.
export GETBIBLE_TLS_MODE=""
check test "$(gb_global TLS_MODE)" = managed
cfg_set "$GB_GLOBAL_CONF" CLOUDFLARE_ENABLED true
export GETBIBLE_CLOUDFLARE_ENABLED=false GETBIBLE_DEFAULT_QUOTA_HOUR=0
check test "$(gb_global CLOUDFLARE_ENABLED)" = false
check test "$(gb_global DEFAULT_QUOTA_HOUR)" = 0
check gb_environment_validate
check test "$(cfg_get_raw "$GB_GLOBAL_CONF" CLOUDFLARE_ENABLED)" = true

# A mounted secret is read as data. A conventional final newline is accepted;
# embedded newlines, unreadable paths, unsupported _FILE keys and simultaneous
# direct/file credentials are rejected without printing the credential.
secret=fixture-private-package-token
printf '%s\n' "$secret" > "$TEST_ROOT/cloudflare-token"
chmod 0600 "$TEST_ROOT/cloudflare-token"
export GETBIBLE_CLOUDFLARE_API_TOKEN_FILE="$TEST_ROOT/cloudflare-token"
check test "$(cfg_get "$GB_CLOUDFLARE_CONF" CLOUDFLARE_API_TOKEN)" = "$secret"
check gb_environment_validate
export GETBIBLE_CLOUDFLARE_API_TOKEN=conflicting-private-token
reject gb_environment_validate
if grep -Eq 'fixture-private-package-token|conflicting-private-token' "$TEST_ROOT/rejected.out"; then
    echo 'Secret leaked by validation' >&2; exit 1
fi
reject cfg_get "$GB_CLOUDFLARE_CONF" CLOUDFLARE_API_TOKEN
reject cfg_set "$GB_CLOUDFLARE_CONF" CLOUDFLARE_API_TOKEN replacement
unset GETBIBLE_CLOUDFLARE_API_TOKEN
printf 'first-line\nsecond-line\n' > "$TEST_ROOT/cloudflare-token"
reject gb_environment_validate
if grep -Eq 'first-line|second-line' "$TEST_ROOT/rejected.out"; then echo 'Multiline secret leaked' >&2; exit 1; fi
export GETBIBLE_CLOUDFLARE_API_TOKEN_FILE="$TEST_ROOT/missing-token"
reject gb_environment_validate
export GETBIBLE_CLOUDFLARE_API_TOKEN_FILE="$TEST_ROOT/cloudflare-token"
printf '%s\n' "$secret" > "$TEST_ROOT/cloudflare-token"
export GETBIBLE_TLS_MODE_FILE="$TEST_ROOT/cloudflare-token"
reject gb_environment_validate
unset GETBIBLE_TLS_MODE_FILE

# Capturing values once at boot gives later systemd/exec invocations the same
# settings, even if those processes have none of Docker's direct environment.
export GETBIBLE_EXECUTION_MODE=docker GETBIBLE_TLS_MODE=external
export GETBIBLE_TELEGRAM_BOT_TOKEN=fixture-telegram-token
export GETBIBLE_RUSTFS_ROTATE_SECONDS=1800 GETBIBLE_RUSTFS_ROTATE_MIB=128
gb_environment_capture
check test "$(stat -c %a "$GB_ENVIRONMENT_CONF")" = 600
check test "$(cfg_get_raw "$GB_ENVIRONMENT_CONF" TLS_MODE)" = external
check test "$(cfg_get_raw "$GB_CLOUDFLARE_CONF" CLOUDFLARE_API_TOKEN)" = ""
unset GETBIBLE_TLS_MODE GETBIBLE_CLOUDFLARE_API_TOKEN_FILE GETBIBLE_TELEGRAM_BOT_TOKEN
unset GETBIBLE_RUSTFS_ROTATE_SECONDS GETBIBLE_RUSTFS_ROTATE_MIB
check test "$(gb_global TLS_MODE)" = external
check test "$(cfg_get "$GB_CLOUDFLARE_CONF" CLOUDFLARE_API_TOKEN)" = "$secret"
reject cfg_set "$GB_GLOBAL_CONF" TLS_MODE managed
check test "$(cfg_get_raw "$GB_GLOBAL_CONF" TLS_MODE)" = managed
# shellcheck disable=SC2016 # Expansion happens in the independent child shell.
child_result="$(env -i PATH="$PATH" GB_PREFIX="$GB_PREFIX" GB_REPO_DIR="$ROOT" GETBIBLE_EXECUTION_MODE=docker bash -c '
    for lib in core config deployment logs; do source "$GB_REPO_DIR/src/lib/$lib.sh"; done
    printf "%s/%s/%s/%s\n" "$(gb_global TLS_MODE)" "$(gb_global CLOUDFLARE_ENABLED)" \
        "$(gb_global RUSTFS_ROTATE_SECONDS)" "$(gb_global RUSTFS_ROTATE_MIB)"
')"
check test "$child_result" = external/false/1800/128
gb_environment_status > "$TEST_ROOT/status.out"
if grep -Eq 'fixture-private-package-token|fixture-telegram-token' "$TEST_ROOT/status.out"; then
    echo 'Environment report leaked a credential' >&2; exit 1
fi
check grep -Fq '(configured; hidden)' "$TEST_ROOT/status.out"
check grep -Eq 'TLS_MODE +environment +external' "$TEST_ROOT/status.out"

# Direct values override the captured snapshot. Native execution ignores that
# Docker-only snapshot, allowing native installations to retain saved choices.
export GETBIBLE_TLS_MODE=managed
check test "$(gb_global TLS_MODE)" = managed
unset GETBIBLE_TLS_MODE
export GETBIBLE_EXECUTION_MODE=native
check test "$(gb_global TLS_MODE)" = managed
export GETBIBLE_EXECUTION_MODE=unknown
reject gb_environment_validate
export GETBIBLE_EXECUTION_MODE=docker

# Deployment validation must use the same limits as endpoint creation so a
# container cannot initialize with settings its runtime menu cannot deploy.
check gb_setting_validate DEFAULT_QUERY_WORKERS 64
reject gb_setting_validate DEFAULT_QUERY_WORKERS 65
reject gb_setting_validate DEFAULT_SEARCH_THREADS 128
check gb_setting_validate DEFAULT_QUERY_CACHE_TTL 31536000
reject gb_setting_validate DEFAULT_QUERY_CACHE_TTL 31536001
reject gb_setting_validate TRUSTED_PROXY_CIDRS 0.0.0.0/0
reject gb_setting_validate ORIGIN_HTTP_PORT 65536
check gb_setting_validate RUSTFS_ENDPOINT https://storage.example.test:9000
reject gb_setting_validate RUSTFS_ENDPOINT https://me:pass@storage.example.test
check gb_setting_validate RUSTFS_ROTATE_SECONDS 3600
reject gb_setting_validate RUSTFS_ROTATE_SECONDS 3601
check gb_setting_validate RUSTFS_SECRET_KEY_FILE /etc/getbible/secrets/secret
reject gb_setting_validate RUSTFS_SECRET_KEY_FILE relative
check gb_setting_validate RUSTFS_ROTATE_MIB 256
reject gb_setting_validate RUSTFS_ROTATE_MIB 257
reject gb_setting_validate RUSTFS_BACKFILL_MIB_PER_SECOND 0
reject gb_setting_validate RUSTFS_PREFIX /
# Wrong upload settings must not make the public origin unbootable or
# silently redirect its private traffic logs to a previously saved bucket.
(
    export GETBIBLE_RUSTFS_ENDPOINT=https://me:private@storage.example.test
    export GETBIBLE_RUSTFS_BUCKET=old-bucket GETBIBLE_RUSTFS_ROTATE_SECONDS=0
    gb_environment_capture
    logs_environment
    ! grep -Fq 'private' "$GB_ENVIRONMENT_CONF" || exit 1
    ! grep -Fq 'GETBIBLE_RUSTFS_' "$GB_RUN/shipper.env" || exit 1
    grep -Fq 'GETBIBLE_ALERT_' "$GB_RUN/shipper.env"
) > "$TEST_ROOT/bad-destination.out" 2>&1
reject grep -Fq private "$TEST_ROOT/bad-destination.out"

# Recreation replaces the snapshot; removing an explicit environment setting
# restores the saved value instead of carrying a stale override indefinitely.
unset GETBIBLE_CLOUDFLARE_ENABLED GETBIBLE_DEFAULT_QUOTA_HOUR
gb_environment_capture
check test "$(gb_global TLS_MODE)" = managed
check test "$(gb_global CLOUDFLARE_ENABLED)" = true
check test "$(cfg_get "$GB_CLOUDFLARE_CONF" CLOUDFLARE_API_TOKEN)" = ""

# A fresh Docker installation seeds its deployment defaults independently of
# native defaults, and direct overrides are never mistaken for saved values.
GB_GLOBAL_CONF="$GB_ETC/fresh-docker.conf"
export GETBIBLE_DEFAULT_QUERY_WORKERS=3
gb_global_init
check test "$(gb_global TLS_MODE)" = external
check test "$(gb_global DEFAULT_DEPLOY_MODE)" = staged
check test "$(gb_global DEFAULT_CLOUDFLARE_MODE)" = proxied
check test "$(gb_global DEFAULT_CLOUDFLARE_CACHE)" = respect
check test "$(gb_global DEFAULT_QUERY_WORKERS)" = 3
check test "$(cfg_get_raw "$GB_GLOBAL_CONF" DEFAULT_QUERY_WORKERS)" = auto

# Exercise the actual CLI handler and menu with enough trailing key data to
# exceed pipe capacity. An early-exit consumer deterministically breaks this
# producer instead of relying on the scheduler to expose the normal short list.
sed -n '/^cmd_settings() {$/,/^}$/p' "$ROOT/getbible.sh" > "$TEST_ROOT/settings-cli.sh"
check test -s "$TEST_ROOT/settings-cli.sh"
# shellcheck source=/dev/null
source "$TEST_ROOT/settings-cli.sh"
# shellcheck disable=SC2218 # Production definition is sourced above, before the fixture override below.
gb_environment_keys > "$TEST_ROOT/keys"
python3 - "$TEST_ROOT/keys" <<'PY'
from pathlib import Path
import sys
with Path(sys.argv[1]).open('a') as stream:
    stream.write('UNRELATED_FIXTURE_KEY\n' * 131072)
PY
gb_environment_keys() {
    cat -- "$TEST_ROOT/keys" || return
    (( KEY_SOURCE_STATUS == 0 )) || return "$KEY_SOURCE_STATUS"
    : > "$TEST_ROOT/keys-complete"
}
GB_GLOBAL_CONF="$GB_ETC/settings-keys.conf"
export GETBIBLE_EXECUTION_MODE=native
KEY_SOURCE_STATUS=0
settings_cli() { (trap - EXIT; cmd_settings set "$@"); }
check settings_cli QUERY_MEMORY_MAX 512M
check test "$(cfg_get_raw "$GB_GLOBAL_CONF" QUERY_MEMORY_MAX)" = 512M
check test -f "$TEST_ROOT/keys-complete"
for key in UNKNOWN_QUERY_MEMORY_MAX -eQUERY_MEMORY_MAX --help; do
    before="$(sha256sum "$GB_GLOBAL_CONF")"
    reject settings_cli "$key" 1G
    check grep -Fq -- "Unknown system setting: $key" "$TEST_ROOT/rejected.out"
    check test "$(sha256sum "$GB_GLOBAL_CONF")" = "$before"
done

# Menu answers use files because command substitutions run in child shells.
next_answer() {
    local answer
    IFS= read -r answer < "$1" || return 1
    sed '1d' "$1" > "$1.next"
    mv -- "$1.next" "$1"
    printf '%s\n' "$answer"
}
ui_menu() { next_answer "$TEST_ROOT/menu-choices"; }
ui_input() { next_answer "$TEST_ROOT/menu-answers"; }
ui_msg() { printf '%s\n' "$@" >> "$TEST_ROOT/menu-messages"; }
ui_run() { shift; "$@"; }
printf 'edit\nback\n' > "$TEST_ROOT/menu-choices"
printf 'QUERY_MEMORY_MAX\n1G\n' > "$TEST_ROOT/menu-answers"
rm -f "$TEST_ROOT/keys-complete"
check gb_settings_menu
check test "$(cfg_get_raw "$GB_GLOBAL_CONF" QUERY_MEMORY_MAX)" = 1G
check test -f "$TEST_ROOT/keys-complete"
for key in UNKNOWN_QUERY_MEMORY_MAX -eQUERY_MEMORY_MAX --help; do
    before="$(sha256sum "$GB_GLOBAL_CONF")"
    printf 'edit\nback\n' > "$TEST_ROOT/menu-choices"
    printf '%s\nunused-value\n' "$key" > "$TEST_ROOT/menu-answers"
    : > "$TEST_ROOT/menu-messages"
    check gb_settings_menu
    check test "$(cat "$TEST_ROOT/menu-answers")" = unused-value
    check grep -Fq 'Choose a system key' "$TEST_ROOT/menu-messages"
    check test "$(sha256sum "$GB_GLOBAL_CONF")" = "$before"
done

# A failed key producer must remain a failure even when it emitted a match.
KEY_SOURCE_STATUS=7
before="$(sha256sum "$GB_GLOBAL_CONF")"
reject settings_cli QUERY_MEMORY_MAX 2G
check test "$(sha256sum "$GB_GLOBAL_CONF")" = "$before"
printf 'edit\nback\n' > "$TEST_ROOT/menu-choices"
printf 'QUERY_MEMORY_MAX\nunused-value\n' > "$TEST_ROOT/menu-answers"
: > "$TEST_ROOT/menu-messages"
check gb_settings_menu
check test "$(cat "$TEST_ROOT/menu-answers")" = unused-value
check grep -Fq 'Choose a system key' "$TEST_ROOT/menu-messages"
check test "$(sha256sum "$GB_GLOBAL_CONF")" = "$before"
printf 'Deployment environment: %s assertions passed\n' "$passed"
