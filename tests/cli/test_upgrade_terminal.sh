#!/usr/bin/env bash
# Exercise the real parser, plain checklist and selection helper under a PTY.
# shellcheck disable=SC2317,SC2329 # Planner hooks are called by the sourced library.
set -Eeuo pipefail
ROOT="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/../.." && pwd -P)"
if [[ ${1:-} == --probe ]]; then
    shift
    [[ -t 0 && -t 1 ]]
    export GB_PREFIX="$TEST_ROOT/root" GB_REPO_DIR="$ROOT" GB_UI=cli GB_YES=false
    for lib in core ui config deployment update; do
        # shellcheck source=/dev/null
        source "$ROOT/src/lib/$lib.sh"
    done
    # No manager lock, application or service operation can escape this fixture.
    gb_management_lock() {
        touch "$TEST_ROOT/locked"
        if [[ "${STALE:-false}" == true ]]; then
            sed -i 's/"old"/"new"/' "$TEST_ROOT/inventory"
        fi
    }
    upgrade_plan() { upgrade_helper plan --inventory "$TEST_ROOT/inventory" --version 1.0.0; }
    upgrade_apply_selection() {
        printf 'force=%s\n' "$3" > "$TEST_ROOT/applied"
        cat "$2" >> "$TEST_ROOT/applied"
    }
    upgrade_helper row --target management --generation old --serving ready > "$TEST_ROOT/inventory"
    upgrade_helper record --row "$TEST_ROOT/inventory" --outcome failed
    for label in v2 v3; do
        flags=()
        [[ "$label" != v3 ]] || flags+=(--matches)
        upgrade_helper row --target "runtime/query.example.test/$label" --domain query.example.test \
            --generation old --serving ready "${flags[@]}" >> "$TEST_ROOT/inventory"
    done
    upgrade_cli "$@"
    exit
fi

TEST_ROOT="$(mktemp -d)"
export TEST_ROOT
trap 'rm -rf -- "$TEST_ROOT"' EXIT
v2=runtime/query.example.test/v2
v3=runtime/query.example.test/v3
output="$TEST_ROOT/output"
applied="$TEST_ROOT/applied"
probe() {
    local answer="$1" cmd
    shift
    rm -f "$applied" "$TEST_ROOT/locked"
    printf -v cmd '%q ' bash "$ROOT/tests/cli/test_upgrade_terminal.sh" --probe "$@"
    printf '%s\n' "$answer" | timeout 30 script -qec "$cmd" /dev/null > "$output"
}
reject() {
    if probe '' "$@"; then cat "$output"; exit 1; fi
    [[ ! -e "$applied" && ! -e "$TEST_ROOT/locked" ]]
    ! grep -q 'Space separated selection' "$output" || exit 1
}

probe '' --retry
[[ "$(cat "$applied")" == $'force=false\nmanagement' ]]
grep -Fq 'management [on]' "$output"
! grep -Fq "$v2 [on]" "$output" || exit 1
probe '' --force --select --target "$v3"
[[ "$(cat "$applied")" == "force=true"$'\n'"$v3" ]]
probe '' --select query.example.test
[[ "$(cat "$applied")" == "force=false"$'\n'"$v2" ]]
probe '' --force --retry
[[ "$(cat "$applied")" == $'force=true\nmanagement' ]]
probe none --force
grep -Fq "$v3 [on]" "$output"
[[ ! -e "$applied" && ! -e "$TEST_ROOT/locked" ]]
probe '' --select --targets ''
[[ ! -e "$applied" && ! -e "$TEST_ROOT/locked" ]]
if probe "$v2" --retry; then exit 1; fi
[[ ! -e "$applied" && ! -e "$TEST_ROOT/locked" ]]
grep -Fq 'Choose only targets shown' "$output"
if STALE=true probe '' --select --target "$v2"; then exit 1; fi
[[ ! -e "$applied" && -f "$TEST_ROOT/locked" ]]
grep -Fq 'Upgrade plan changed' "$output"
reject --select --expected-plan stale
reject --plan --select
reject --force --plan
reject --select --json
reject --all --target "$v2"
reject --select --targets "$v3" --target "$v2"
reject --select --target "$v2" query.example.test
probe '' --plan --retry --json
grep -Fq '"id": "management"' "$output"
! grep -Fq "$v2" "$output" || exit 1
[[ ! -e "$applied" && ! -e "$TEST_ROOT/locked" ]]
printf 'ok: PTY retry, force, scoped selection and plan guards\n'
