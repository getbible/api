#!/usr/bin/env bash
# Exercise the installed package and populated services on a disposable Ubuntu VM.
set -Eeuo pipefail

fail() { printf '%s\n' "$*" >&2; exit 1; }
[[ $# == 2 ]] || fail "Usage: $0 PRIOR_DEB_OR_DASH TESTED_DEB"
[[ ${GB_CI_DISPOSABLE_HOST:-} == 1 && $EUID == 0 && -d /run/systemd/system ]] ||
    fail 'Requires root and GB_CI_DISPOSABLE_HOST=1 on a fresh systemd VM.'
[[ ! -e /etc/getbible && ! -e /var/lib/getbible && ! -e /usr/bin/getbible-api ]] ||
    fail 'Use a VM without an existing getBible API installation.'

tested=$(realpath -- "$2")
[[ $(dpkg-deb -f "$tested" Package) == getbible-api && $(dpkg-deb -f "$tested" Architecture) == all ]] ||
    fail "Expected an architecture-independent manager: $tested"
after=$(dpkg-deb -f "$tested" Version)
prior=
if [[ $1 != - ]]; then
    prior=$(realpath -- "$1")
    prior_arch=$(dpkg-deb -f "$prior" Architecture)
    [[ $(dpkg-deb -f "$prior" Package) == getbible-api && ( $prior_arch == all || $prior_arch == "$(dpkg --print-architecture)" ) ]] ||
        fail "Incompatible previous release: $prior"
    before=$(dpkg-deb -f "$prior" Version)
    dpkg --compare-versions "$before" lt "$after" || fail "Expected an upgrade from $before to $after."
fi
integration="$(dirname -- "$(realpath -- "${BASH_SOURCE[0]}")")/../integration"
https=(bash "$integration/fixture-https.sh" /usr/lib/getbible-api)
cd /

export DEBIAN_FRONTEND=noninteractive GB_YES=true GB_UI=none
unset GB_PREFIX
domain=package.example.test
fixture=$(mktemp -d /srv/getbible-package-test.XXXXXXXX)
chmod 0755 "$fixture"
manager=/usr/bin/getbible-api

check_version() {
    local expected=$1
    [[ $(dpkg-query -W -f='${Version}' getbible-api) == "$expected" ]] ||
        fail "APT did not install getbible-api $expected."
    [[ $("$manager" --version) == "$expected" ]] || fail "Manager does not report $expected."
}

check_domain() {
    "$manager" list | grep -Fx "$domain"
    systemctl is-active --quiet nginx
    curl --noproxy '*' --fail --silent --show-error --retry 4 --retry-connrefused \
        --cacert "/etc/getbible/placeholder-certs/$domain/fullchain.pem" \
        --resolve "$domain:443:127.0.0.1" "https://$domain/v2/fixture.json" |
        cmp - "$fixture/corpus/fixture.json"
}

apt-get -y install "${prior:-$tested}"
check_version "${before:-$after}"
# A local Git remote feeds the real sync service without network access or credentials.
git init --quiet --initial-branch=main "$fixture/corpus"
printf '{"package":"getbible-api"}\n' > "$fixture/corpus/fixture.json"
git -C "$fixture/corpus" add fixture.json
git -C "$fixture/corpus" -c user.name=Fixture -c user.email=fixture@example.test \
    commit --quiet -m 'Add local package test document'
git clone --quiet --bare "$fixture/corpus" "$fixture/remote.git"

"$manager" settings deploy-mode staged
"${https[@]}" bash "$integration/observe-nginx.sh" "$manager" deploy static --domain "$domain" --version v2 --staged --access open \
    --repo "file://$fixture/remote.git" --ref main
sync_user=$(systemctl show --property=User --value getbible-sync-package_example_test-v2.service)
[[ -n $sync_user ]] || fail 'Static deployment did not create the expected sync service.'
# Git requires the account serving a local remote to own the bare repository.
chown -R "$sync_user" "$fixture/remote.git"
"$manager" sync "$domain" v2
check_domain

if [[ -n $prior ]]; then
    "${https[@]}" /usr/bin/python3 -B "$integration/upgrade-native.py" before "$fixture"
    domain_dir="/etc/getbible/endpoints/$domain"
    sha256sum /etc/getbible/getbible.conf "$domain_dir/endpoint.conf" "$domain_dir/versions/v2.conf" \
        "/var/lib/getbible/state/$domain/state.conf" \
        "/var/lib/getbible/sync/$sync_user"/.ssh/keys/v2/*/id_ed25519 > "$fixture/before.sha256"
    release=$(readlink "/srv/getbible/$domain/v2")

    apt-get -y --only-upgrade install "$tested"
    check_version "$after"
    sha256sum --check "$fixture/before.sha256"
    [[ $(readlink "/srv/getbible/$domain/v2") == "$release" ]] || fail 'APT changed the serving release.'
    "${https[@]}" /usr/bin/python3 -B "$integration/upgrade-native.py" after "$fixture"
fi
[[ $(dpkg-query -W -f='${Architecture}' getbible-api) == all ]] || fail 'APT did not select the architecture-independent package.'
"$manager" selftest
preview=$("$manager" self-update --dry-run 2>&1)
[[ $preview == *'apt-get install --only-upgrade getbible-api'* ]] || fail 'Package update did not identify APT.'
check_domain

# Explicitly apply the new manager, then exercise the service it rendered from packaged files.
"${https[@]}" "$manager" apply "$domain"
"$manager" sync "$domain" v2
check_domain
printf 'Verified getbible-api %s -> %s, configuration, deploy key and serving domain.\n' "${before:-fresh install}" "$after"
