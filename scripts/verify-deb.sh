#!/usr/bin/env bash
# Before publication, exercise the candidate against the previous signed release.
# After publication, install the exact accepted package through the signed feed.
set -euo pipefail
candidate=false
if [[ ${1:-} == --candidate ]]; then candidate=true; shift; fi
[[ $# == 1 ]] || { echo 'Usage: verify-deb.sh [--candidate] TESTED_DEB' >&2; exit 2; }
deb=$(realpath "$1")
name=getbible-api
version=$(dpkg-deb -f "$deb" Version)
. /etc/os-release
arch=$(dpkg --print-architecture)
[[ "$ID" == ubuntu && "$(dpkg-deb -f "$deb" Package)" == "$name" && "$(dpkg-deb -f "$deb" Architecture)" == all ]]
case "$arch" in amd64|arm64) ;; *) echo "Unsupported architecture: $arch" >&2; exit 1 ;; esac
case "$VERSION_CODENAME" in noble|resolute) ;; *) exit 1 ;; esac
: "${VDM_PACKAGES_URL:?Configure the public VDM package registry origin.}"
feed="${VDM_PACKAGES_URL%/}/api/packages/getBible/debian"
work=$(mktemp -d)
trap 'rm -rf -- "$work"' EXIT

curl --fail --silent --show-error --proto '=https' --retry 3 --max-time 90 \
    "$feed/repository.key" --output "$work/key.asc"
fingerprint=$(gpg --batch --show-keys --with-colons "$work/key.asc" |
    awk -F: '$1=="pub" {primary=1} $1=="fpr" && primary {print $10; primary=0}')
[[ "$fingerprint" == 588F09B0F298AB9F4C95524905DB97D4B93E1C04 ]] || {
    echo "Unexpected GetBible APT primary key: $fingerprint" >&2
    exit 1
}
key=/etc/apt/keyrings/gitea-getbible.asc
source_file=/etc/apt/sources.list.d/getbible.sources
sudo install -D -m 0644 "$work/key.asc" "$key"
sudo tee "$source_file" >/dev/null <<SOURCE
Types: deb
URIs: $feed
Suites: $VERSION_CODENAME
Components: main
Architectures: $arch all
Signed-By: $key
SOURCE

# Refresh Ubuntu dependency lists and the signed feed, excluding unrelated
# software sources preinstalled on the hosted runner.
apt_options=(-o Dir::Etc::sourceparts=- -o APT::Get::List-Cleanup=0 -o APT::Update::Error-Mode=any)
sudo apt-get "${apt_options[@]}" -o Dir::Etc::sourcelist=/etc/apt/sources.list.d/ubuntu.sources update
source_options=("${apt_options[@]}" -o "Dir::Etc::sourcelist=$source_file")
sudo apt-get "${source_options[@]}" update
apt-cache "${source_options[@]}" policy "$name"
previous=''
versions=$(apt-cache "${source_options[@]}" madison "$name" | awk '{print $3}')
while read -r listed_version; do
    [[ -n "$listed_version" ]] || continue
    if dpkg --compare-versions "$listed_version" lt "$version" &&
        { [[ -z "$previous" ]] || dpkg --compare-versions "$listed_version" gt "$previous"; }; then
        previous=$listed_version
    fi
done <<< "$versions"
# amd64 hosts have existing releases. The first arm64 deployment has no
# compatible predecessor until the first Architecture: all version is served.
if [[ -z "$previous" && "$arch" == amd64 ]]; then
    echo "The signed $VERSION_CODENAME feed has no previous amd64-compatible release to upgrade." >&2
    exit 1
fi

verify_shipper() {
    local app=/usr/lib/getbible-api
    [[ -x "$app/src/bin/getbible-shipper" && ! -e "$app/src/apps/dashboard/getbible_dashboard/server.py" ]]
    cmp -- src/bin/getbible-shipper "$app/src/bin/getbible-shipper"
    cmp -- src/bin/getbible-log-deps "$app/src/bin/getbible-log-deps"
    cmp -- src/apps/telemetry/requirements.txt "$app/src/apps/telemetry/requirements.txt"
    /usr/bin/python3 -IB "$app/src/bin/getbible-log-deps" check
}

if "$candidate"; then
    prior=-
    if [[ -n "$previous" ]]; then
        (cd "$work" && apt-get "${source_options[@]}" download "$name=$previous")
        prior_files=("$work"/"${name}_${previous}_"*.deb)
        [[ ${#prior_files[@]} == 1 && -f "${prior_files[0]}" ]]
        prior=${prior_files[0]}
    fi
    sudo env GB_CI_DISPOSABLE_HOST=1 tests/packaging/deb.sh "$prior" "$deb"
    verify_shipper
    exit 0
fi

(cd "$work" && apt-get "${source_options[@]}" download "$name=$version")
download="$work/${deb##*/}"
cmp -- "$deb" "$download"
gh attestation verify "$download" --repo "$GITHUB_REPOSITORY" \
    --signer-workflow "$GITHUB_REPOSITORY/.github/workflows/docker.yml" \
    --source-ref refs/heads/main --source-digest "$GITHUB_SHA" --deny-self-hosted-runners

if [[ -n "$previous" ]]; then
    sudo apt-get install -y "$name=$previous"
    [[ "$(dpkg-query -W -f='${Version}' "$name")" == "$previous" ]]
    sudo apt-get install -y --only-upgrade "$name=$version"
    printf 'Upgraded %s from %s to %s through signed APT.\n' "$name" "$previous" "$version" >> "$GITHUB_STEP_SUMMARY"
else
    sudo apt-get install -y "$name=$version"
    printf 'First signed APT install of %s %s.\n' "$name" "$version" >> "$GITHUB_STEP_SUMMARY"
fi
[[ "$(dpkg-query -W -f='${Status} ${Version}' "$name")" == "install ok installed $version" ]]
[[ "$(dpkg-query -W -f='${Architecture}' "$name")" == all ]]
[[ "$(/usr/bin/getbible-api --version)" == "$version" ]]
[[ "$(< /usr/lib/getbible-api/DEBIAN_REVISION)" == "$GITHUB_SHA" ]]
# APT deliberately has no installation hooks. This signed-feed smoke test
# does not deploy services, so prepare the encoder as the manager would.
sudo /usr/bin/python3 -IB /usr/lib/getbible-api/src/bin/getbible-log-deps install
verify_shipper
sudo /usr/bin/getbible-api list
