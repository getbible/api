#!/usr/bin/env bash
# Only the disposable runner may need a narrower IPv4 listener. The runner's
# outbound proxy can already own 127.0.0.2:443. All TLS probes use 127.0.0.1.
set -Eeuo pipefail
root=$1
shift
listeners=$(ss -H -ltn4 'sport = :443')
if [[ "$listeners" != *" 127.0.0.2:443 "* ]]; then
    exec "$@"
fi

# Give just this test process and its children a private view of the template.
# The old and new packages stay intact for dpkg verification and upgrades.
# Render before ledger recording so real drift detection stays in effect.
echo 'Runner already uses 127.0.0.2:443. Binding the HTTPS fixture to 127.0.0.1:443.' >&2
template="$root/src/nginx/site.conf.tmpl"
fixture=$(mktemp)
trap 'rm -f -- "$fixture"' EXIT
sed 's/^    listen 443 ssl/    listen 127.0.0.1:443 ssl/' "$template" > "$fixture"
grep -q '^    listen 127\.0\.0\.1:443 ssl' "$fixture"
unshare --mount --propagation private bash -se -- "$fixture" "$template" "$@" <<'BASH'
    mount --bind "$1" "$2"
    shift 2
    exec "$@"
BASH
