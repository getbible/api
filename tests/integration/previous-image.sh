#!/usr/bin/env bash
# Print a local Compose tag for the published image selected by latest.
# Keep the version and digest in the job log, never in the source tree.
set -Eeuo pipefail
repository=ghcr.io/getbible/api
docker pull --quiet "$repository:latest" >&2
metadata=$(docker image inspect "$repository:latest")
id=$(jq -er '.[0].Id' <<<"$metadata")
version=$(jq -er '.[0].Config.Labels["org.opencontainers.image.version"]' <<<"$metadata")
revision=$(jq -er '.[0].Config.Labels["org.opencontainers.image.revision"]' <<<"$metadata")
digest=$(jq -er --arg prefix "$repository@" '.[0].RepoDigests | map(select(startswith($prefix))) | first' <<<"$metadata")
[[ "$version" =~ ^[0-9]+\.[0-9]+\.[0-9]+$ && "$revision" =~ ^[0-9a-f]{40}$ ]]
[[ "${digest#*@}" =~ ^sha256:[0-9a-f]{64}$ && "$id" =~ ^sha256:[0-9a-f]{64}$ ]]
# Compose treats :latest as pullable even if the image is already present.
# Alias the exact downloaded image by ID for the lifetime of this runner.
tag="getbible-ci-baseline:$version"
docker tag "$id" "$tag"
printf 'Published baseline %s (%s, revision %s)\n' "$version" "$digest" "$revision" >&2
printf '%s\n' "$tag"
