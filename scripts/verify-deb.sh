#!/usr/bin/env bash
# Run on a clean hosted Ubuntu VM after both APT pool files are available.
set -euo pipefail
deb=$(realpath "${1:?Pass the tested DEB}")
name=getbible-api
version=$(dpkg-deb -f "$deb" Version)
. /etc/os-release
[[ "$ID" == ubuntu && "$(dpkg --print-architecture)" == amd64 ]]
case "$VERSION_CODENAME" in noble|resolute) ;; *) exit 1 ;; esac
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
Architectures: amd64
Signed-By: $key
SOURCE

# Refresh Ubuntu dependency lists and the signed feed, excluding unrelated
# software sources preinstalled on the hosted runner.
apt_options=(-o Dir::Etc::sourceparts=- -o APT::Get::List-Cleanup=0 -o APT::Update::Error-Mode=any)
sudo apt-get "${apt_options[@]}" -o Dir::Etc::sourcelist=/etc/apt/sources.list.d/ubuntu.sources update
source_options=("${apt_options[@]}" -o "Dir::Etc::sourcelist=$source_file")
sudo apt-get "${source_options[@]}" update
apt-cache "${source_options[@]}" policy "$name"
(cd "$work" && apt-get "${source_options[@]}" download "$name=$version")
download="$work/${deb##*/}"
cmp -- "$deb" "$download"
gh attestation verify "$download" --repo "$GITHUB_REPOSITORY" \
    --signer-workflow "$GITHUB_REPOSITORY/.github/workflows/docker.yml" \
    --source-ref refs/heads/main --source-digest "$GITHUB_SHA" --deny-self-hosted-runners

previous=''
versions=$(apt-cache "${source_options[@]}" madison "$name" | awk '{print $3}')
while read -r candidate; do
    [[ -n "$candidate" ]] || continue
    if dpkg --compare-versions "$candidate" lt "$version" &&
        { [[ -z "$previous" ]] || dpkg --compare-versions "$candidate" gt "$previous"; }; then
        previous=$candidate
    fi
done <<< "$versions"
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
[[ "$(/usr/bin/getbible-api --version)" == "$version" ]]
sudo /usr/bin/getbible-api list
