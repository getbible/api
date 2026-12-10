# syntax=docker/dockerfile:1
FROM ubuntu:24.04

ARG GETBIBLE_VERSION=3.6.0
ARG GETBIBLE_REVISION
ARG GETBIBLE_IMAGE_PYTHONS=
LABEL org.opencontainers.image.title="getBible API" \
      org.opencontainers.image.source="https://github.com/getbible/api" \
      org.opencontainers.image.version="$GETBIBLE_VERSION" \
      org.opencontainers.image.revision="$GETBIBLE_REVISION" \
      org.opencontainers.image.description="Native getBible manager and services in one systemd container"

ENV container=docker \
    GB_EXECUTION_MODE=docker \
    LANG=C.UTF-8 \
    TZ=UTC

# Install the same manager artifact that goes to VDM. Its Depends field owns
# the shared dependencies. The additional packages provide container init,
# time zones and the optional certificate profile supported by this image.
RUN --mount=type=bind,source=dist,target=/mnt/packages \
    : "${GETBIBLE_REVISION:?Pass the source revision of the manager package}" \
    && printf '#!/bin/sh\nexit 101\n' > /usr/sbin/policy-rc.d \
    && chmod 0755 /usr/sbin/policy-rc.d \
    && apt-get update \
    && DEBIAN_FRONTEND=noninteractive apt-get install -y --no-install-recommends \
       "/mnt/packages/getbible-api_${GETBIBLE_VERSION}_all.deb" \
       systemd-sysv dbus tzdata certbot python3-certbot-dns-cloudflare \
    && test "$(dpkg-query -W -f='${Version} ${Architecture}' getbible-api)" = "$GETBIBLE_VERSION all" \
    && test "$(cat /usr/lib/getbible-api/DEBIAN_REVISION)" = "$GETBIBLE_REVISION" \
    && rm -rf /var/lib/apt/lists/*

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

