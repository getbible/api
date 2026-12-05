#!/usr/bin/env bash
# Build the native host manager. Optional version/architecture arguments also
# let package acceptance exercise upgrades without changing the checkout.
set -Eeuo pipefail
umask 022
[[ $# -ge 1 && $# -le 3 ]] || { echo 'Usage: build-deb.sh OUTPUT_DIR [VERSION] [ARCH]' >&2; exit 2; }
output="$(realpath -m -- "$1")"
cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.."
version="${2:-$(<VERSION)}"
arch="${3:-$(dpkg --print-architecture)}"
[[ "$version" =~ ^(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)$ ]] || { echo 'Expected a numeric X.Y.Z release version.' >&2; exit 2; }
case "$arch" in amd64|arm64) ;; *) echo "Unsupported architecture: $arch" >&2; exit 2 ;; esac
mkdir -p -- "$output"
work="$(mktemp -d)"
trap 'rm -rf -- "$work"' EXIT
root="$work/package"
app="$root/usr/lib/getbible-api"
doc="$root/usr/share/doc/getbible-api"
install -d "$app" "$root/usr/bin" "$doc" "$root/DEBIAN"

# Only ship tracked runtime files. Local settings, Python build caches and
# node_modules can exist alongside a developer's checkout.
git ls-files -z -- getbible.sh src img docs ':!src/apps/dashboard/ui' |
    tar -cf - --null -T - | tar -xf - -C "$app"
chmod -R u=rwX,go=rX "$app"
ln -s ../lib/getbible-api/getbible.sh "$root/usr/bin/getbible-api"
install -m 0644 LICENSE "$doc/copyright"
printf '%s\n' "$version" > "$app/VERSION"
git rev-parse --verify HEAD > "$app/DEBIAN_REVISION"

cat > "$root/DEBIAN/control" <<CONTROL
Package: getbible-api
Version: $version
Section: admin
Priority: optional
Architecture: $arch
Maintainer: getBible <roline@vdm.io>
Homepage: https://github.com/getbible/api
Depends: bash, systemd, nginx, python3 (>= 3.11), python3-venv, python3-pip, whiptail, rsync, git, openssh-client, curl, logrotate, acl, ca-certificates, openssl, xz-utils, tar, util-linux, procps, passwd, iproute2
Recommends: certbot, python3-certbot-dns-cloudflare
Description: Host manager for getBible API domains
 Deploy and maintain static Bible content, query and search endpoints, MCP,
 and the private management dashboard on a systemd host.
CONTROL
(cd "$root" && find usr -type f -print0 | LC_ALL=C sort -z | xargs -0 md5sum > DEBIAN/md5sums)
# dpkg clamps newer timestamps; normalize older source mtimes as well.
SOURCE_DATE_EPOCH="${SOURCE_DATE_EPOCH:-$(git log -1 --format=%ct)}"
export SOURCE_DATE_EPOCH
find "$root" -exec touch -h -d "@$SOURCE_DATE_EPOCH" {} +
dpkg-deb --build --root-owner-group -Zxz "$root" "$output/getbible-api_${version}_${arch}.deb"
