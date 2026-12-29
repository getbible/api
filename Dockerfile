# syntax=docker/dockerfile:1
FROM debian:trixie-slim

ARG GETBIBLE_VERSION
ARG GETBIBLE_REVISION
ARG GETBIBLE_IMAGE_PYTHONS=
LABEL org.opencontainers.image.title="getBible API" \
      org.opencontainers.image.source="https://github.com/getbible/api" \
      org.opencontainers.image.description="Native getBible manager and services in one systemd container"

ENV container=docker \
    GB_EXECUTION_MODE=docker \
    LANG=C.UTF-8 \
    TZ=UTC

# The signed index changes when VDM publishes a package. Tracking it as a
# build input also refreshes the APT layer on cached, unpinned builds.
ADD https://get.vastdevelopmentmethod.com/api/packages/getBible/debian/dists/resolute/InRelease /tmp/vdm-InRelease
ADD --chmod=0644 https://get.vastdevelopmentmethod.com/api/packages/getBible/debian/repository.key /etc/apt/keyrings/getbible.asc
RUN <<'SH'
set -eu
export DEBIAN_FRONTEND=noninteractive
printf '#!/bin/sh\nexit 101\n' > /usr/sbin/policy-rc.d
chmod 0755 /usr/sbin/policy-rc.d
apt-get update
apt-get install -y --no-install-recommends ca-certificates adduser
# Allocate D-Bus from the low system IDs before its package is configured.
# Existing volumes use the high system IDs for getBible service accounts.
adduser --system --group --no-create-home --home /nonexistent \
    --shell /usr/sbin/nologin --comment 'System Message Bus' messagebus
# Only the architecture-independent manager comes from VDM. Debian supplies
# the system services, including the optional certificate profile.
echo 'deb [arch=all signed-by=/etc/apt/keyrings/getbible.asc,588F09B0F298AB9F4C95524905DB97D4B93E1C04] https://get.vastdevelopmentmethod.com/api/packages/getBible/debian resolute main' > /etc/apt/sources.list.d/getbible.list
apt-get -o APT::Update::Error-Mode=any update
apt-get install -y --no-install-recommends \
    "getbible-api${GETBIBLE_VERSION:+=$GETBIBLE_VERSION}" \
    systemd-sysv dbus tzdata certbot python3-certbot-dns-cloudflare
test -x /usr/lib/getbible-api/src/bin/getbible-shipper
# Preload the two log workers' encoder. No package index is needed at boot.
/usr/bin/python3 -IB /usr/lib/getbible-api/src/bin/getbible-log-deps install
/usr/bin/python3 -IB /usr/lib/getbible-api/src/bin/getbible-log-deps check
test "$(dpkg-query -W -f='${Version} ${Architecture}' getbible-api)" = "$(cat /usr/lib/getbible-api/VERSION) all"
if [ -n "${GETBIBLE_REVISION:-}" ]; then
    test "$(cat /usr/lib/getbible-api/DEBIAN_REVISION)" = "$GETBIBLE_REVISION"
fi
rm -f /tmp/vdm-InRelease
rm -rf /var/lib/apt/lists/*
SH

WORKDIR /usr/lib/getbible-api
COPY docker/ docker/
COPY compose.yaml .env.example ./
# Persisted services and deployment-file extraction use the previous image path.
RUN mkdir -p /usr/share/getbible \
    && ln -s /usr/lib/getbible-api /usr/share/getbible/api \
    && ln -s /usr/bin/getbible-api /usr/local/bin/getbible \
    && ln -s /usr/bin/getbible-api /usr/local/bin/getbible.sh \
    && chmod 0755 docker/*.sh \
    && GETBIBLE_IMAGE_PYTHONS="$GETBIBLE_IMAGE_PYTHONS" \
       bash docker/build-runtimes.sh /usr/share/getbible/runtime \
    && bash docker/prepare-image.sh

EXPOSE 80
STOPSIGNAL SIGRTMIN+3
HEALTHCHECK --interval=30s --timeout=15s --start-period=180s --retries=3 \
    CMD ["/usr/share/getbible/api/docker/healthcheck.sh"]
ENTRYPOINT ["/usr/share/getbible/api/docker/entrypoint.sh"]
CMD ["/sbin/init"]

