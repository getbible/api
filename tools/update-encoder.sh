#!/usr/bin/env bash
# Maintainer tool. Refresh the lock in one operation, never on the API host.
set -euo pipefail
cd "$(dirname -- "$0")/.."
lock=src/apps/telemetry/requirements.txt
version=${1:-$(sed -n 's/^pyarrow==\([^ ]*\).*/\1/p' "$lock")}
[[ $# -le 1 && $version =~ ^[0-9]+\.[0-9]+\.[0-9]+$ ]] || { echo "Expected a single PyArrow release" >&2; exit 2; }
work=$(mktemp -d "${lock}.tmp.XXXXXXXX")
trap 'rm -rf -- "$work"' EXIT
curl --proto '=https' -fsS --retry 3 --max-time 60 "https://pypi.org/pypi/pyarrow/$version/json" >"$work/release"
{
    printf '%s\n' '# Dedicated log delivery dependency. PyPI manylinux_2_28 CPython wheels for' \
        '# 3.11 through 3.15, in aarch64 and x86_64 pairs. No source builds.'
    printf 'pyarrow==%s' "$version"
    for abi in cp3{11..15}; do
        for arch in aarch64 x86_64; do
            name="pyarrow-$version-$abi-$abi-manylinux_2_28_$arch.whl"
            hash=$(jq -er --arg name "$name" '[.urls[] | select(.filename == $name and .yanked == false)
                | .digests.sha256] | select(length == 1) | .[0] | select(test("^[a-f0-9]{64}$"))' "$work/release") ||
                { echo "Missing or invalid wheel $name" >&2; exit 1; }
            printf ' \\\n    --hash=sha256:%s' "$hash"
        done
    done
    printf '\n'
} >"$work/lock"
chmod 0644 "$work/lock"
mv -- "$work/lock" "$lock"
