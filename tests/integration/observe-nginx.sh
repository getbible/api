#!/usr/bin/env bash
# Observe the first real deployment, including an older signed manager that
# may already have rolled back by the time the deploy command returns.
set -euo pipefail
[[ ${GB_CI_DISPOSABLE_HOST:-} == 1 ]] || exit 1

nginx_listeners() {
    ss -ltnp '( sport = :80 or sport = :443 )' >&2 || true
}

nginx_failure() {
    printf '\nnginx activation failure (%s)\n' "$1" >&2
    nginx_listeners
    command systemctl --no-pager --full status nginx.service >&2 || true
    tail -n 80 /var/log/nginx/error.log >&2 || true
    journalctl --no-pager -b -u nginx.service -n 80 >&2 || true
}

# Keep the real command and unit paths. Take the snapshot synchronously
# before a failed start or reload returns to the manager's recovery path.
systemctl() {
    local status=0
    command systemctl "$@" || status=$?
    if (( status != 0 )) && [[ ${1:-} == @(start|reload) && ${2:-} == nginx?(.service) ]]; then
        nginx_failure "$1"
    fi
    return "$status"
}
export -f nginx_listeners nginx_failure systemctl

echo 'HTTP and HTTPS listeners before deployment:' >&2
nginx_listeners
# A successful HUP can still fail asynchronously in the nginx master.
"$@" 2>&1 | while IFS= read -r line; do
    printf '%s\n' "$line"
    if [[ $line == *'WARNING: nginx did not finish its configuration switch'* ]]; then
        nginx_failure 'worker switch'
    fi
done
