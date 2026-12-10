#!/usr/bin/env bash
# Sourced by docker.sh. Run both releases with the operator's original Compose
# files and the same mounts, then leave the fresh-install acceptance isolated.

released_domain_state() {
    # Compare the identities, credentials and corpus selected by the old image.
    # shellcheck disable=SC2016
    container bash -Eeuo pipefail -c '
        domain=/etc/getbible/endpoints/static.example.test
        user=$(sed -n "s/^SYNC_USER=//p" "$domain/endpoint.conf")
        id "$user"
        id getbible-query
        stat -Lc "%u:%g" /srv/getbible/static.example.test/v2/test/1/1.json
        sha256sum "$domain"/{endpoint.conf,versions/v2.conf} /var/lib/getbible/machine-id \
            /var/lib/getbible/sync/"$user"/.ssh/keys/v2/*/id_ed25519
        readlink /srv/getbible/static.example.test/v2
        curl --fail --silent --show-error -H "Host: static.example.test" http://127.0.0.1/v2/test/1/1.json'
    container curl --fail --silent --show-error -H 'Host: query.example.test' http://127.0.0.1/v2/test/Ge1:1 |
        python3 -c 'import json, sys; print(json.load(sys.stdin)["test_1_1"]["verses"][0]["text"])'
    container systemctl is-active --quiet getbible-sync-static_example_test-v2.timer
}

upgrade_released_image() {
    local prior=$1 candidate_repo=$GETBIBLE_IMAGE_REPOSITORY candidate_tag=$GETBIBLE_IMAGE_TAG
    local prior_version candidate_version old_manager command diagnostic
    local -x GETBIBLE_DATA_ROOT="$TEST_ROOT/upgrade-data" GETBIBLE_IMAGE_REPOSITORY GETBIBLE_IMAGE_TAG
    # The extracted production .env warms KJV. This deployment serves the test corpus.
    local -x GETBIBLE_QUERY_WARM_TRANSLATIONS=test
    local DEPLOYMENT_COMPOSE DEPLOYMENT_ENV CONTAINER
    extract_deployment_files "$prior" "$TEST_ROOT/released"
    DEPLOYMENT_COMPOSE="$TEST_ROOT/released/compose.yaml"
    DEPLOYMENT_ENV="$TEST_ROOT/released/.env"
    GETBIBLE_IMAGE_REPOSITORY="${prior%:*}"
    GETBIBLE_IMAGE_TAG="${prior##*:}"
    compose config --quiet
    compose up -d --wait --wait-timeout 240
    CONTAINER="$(compose ps -q getbible)"
    prior_version="$(container getbible --version)"
    [[ "$prior_version" == "$GETBIBLE_IMAGE_TAG" ]]
    container test ! -e /usr/lib/getbible-api/DEBIAN_REVISION
    wait_image_update "$prior_version"

    prepare_fixture_repository
    deploy_fixture_static_domain
    manager deploy runtime --domain query.example.test --kind query --repository /srv/getbible/ci-fixture \
        --warm test --default-translation test --default-reference Ge1:1 --access open --staged
    released_domain_state > "$TEST_ROOT/released-state"
    old_manager="$(container sed -n 's/^ExecStart=\([^ ]*\) infrastructure-prepare .*/\1/p' /etc/systemd/system/getbible-prepare.service)"
    [[ "$old_manager" == /usr/share/getbible/api/getbible.sh ]]
    compose down --timeout 120

    GETBIBLE_IMAGE_REPOSITORY="$candidate_repo"
    GETBIBLE_IMAGE_TAG="$candidate_tag"
    candidate_version="$(docker image inspect --format '{{index .Config.Labels "org.opencontainers.image.version"}}' "$BASE_IMAGE")"
    dpkg --compare-versions "$candidate_version" gt "$prior_version"
    compose up -d --wait --wait-timeout 240
    CONTAINER="$(compose ps -q getbible)"
    wait_image_update "$candidate_version"
    [[ "$(container sed -n 's/^APPLIED_VERSION=//p' /var/lib/getbible/state/image-update.conf)" == "$candidate_version" ]]
    [[ "$(container "$old_manager" --version)" == "$candidate_version" ]]
    # shellcheck disable=SC2016 # dpkg-query expands its own fields.
    [[ "$(container dpkg-query -W -f='${Version} ${Architecture}' getbible-api)" == "$candidate_version all" ]]
    for command in getbible getbible-api; do
        if diagnostic="$(container env -u GB_EXECUTION_MODE -u GETBIBLE_EXECUTION_MODE "$command" self-update --dry-run 2>&1)"; then
            echo "$command accepted a native manager update inside Docker" >&2
            return 1
        fi
        [[ "$diagnostic" == *'docker compose pull'* ]]
    done
    released_domain_state > "$TEST_ROOT/candidate-state"
    cmp "$TEST_ROOT/released-state" "$TEST_ROOT/candidate-state"
    compose down --timeout 120
    printf 'Verified populated %s -> %s package-backed image migration.\n' "$prior_version" "$candidate_version"
}
