#!/usr/bin/env bash
# Sourced by docker.sh. Run both releases with the operator's original Compose
# files and the same mounts, then leave the fresh-install acceptance isolated.

# Keep the real telemetry collector's database, WAL and a mixed-time archive
# unchanged through cutover and failed transfers. The CI fixture uses only hashes.
released_history() {
    container /usr/bin/python3 -IB - "$1" "$prior_logs" <<'PY'
import hashlib
import json
from pathlib import Path
import subprocess
import sys

phase, prior = sys.argv[1:]
root = Path("/var/lib/getbible")
db = root / "telemetry/traffic.sqlite3"
snapshot = root / "state/upgrade-traffic.json"
archive = Path("/var/log/getbible/static.example.test/archive/access.log-20240906-120102-1725624062000000000.spool")
if phase == "before" and prior == "telemetry":
    subprocess.run(["systemctl", "stop", "getbible-logrotate.timer", "getbible-logrotate.service",
                    "getbible-telemetry.service"], check=True)
    archive.parent.mkdir(exist_ok=True)
    # Persist a dashboard vhost just as an enabled legacy installation would.
    nginx = Path("/etc/nginx")
    route = nginx / "sites-available/getbible-dashboard.conf"
    route.write_text("# retired fixture\n")
    (nginx / "sites-enabled" / route.name).symlink_to(route)
else:
    assert not (Path("/etc/nginx/sites-enabled/getbible-dashboard.conf")).is_symlink()
    assert not subprocess.run(["systemctl", "is-active", "--quiet", "getbible-shipper.service"]).returncode
    for unit in ("getbible-dashboard.service", "getbible-admin.service", "getbible-telemetry.service",
                 "getbible-logrotate.timer", "getbible-backfill.service"):
        assert subprocess.run(["systemctl", "is-active", "--quiet", unit]).returncode, unit
    if prior == "shipper":
        assert not db.exists() and not archive.exists()
        sys.exit(0)

record = phase == "before" and prior == "telemetry"
if record:
    with archive.open("x") as out:
        # One old rotation spans two event hours and an untimed diagnostic.
        for event in (dict(time=1700000000, status=200, request_id="deadbeef" * 4),
                      dict(time="2024-01-01T00:30:00+02:00", status=200, request_id="feedface" * 4),
                      dict(event="fixture_without_timestamp")):
            print(json.dumps(event), file=out)
assert db.stat().st_size > 0
assert archive.stat().st_size > 0
files = (db, Path(str(db) + "-wal"), archive)
hashes = {str(p): hashlib.sha256(p.read_bytes()).hexdigest() for p in files if p.is_file()}
if record:
    snapshot.write_text(json.dumps(hashes))
else:
    assert json.loads(snapshot.read_text()) == hashes, "legacy history changed"
PY
}

released_domain_state() {
    local label sync_account
    # Compare the identities, credentials and corpus selected by the old image.
    sync_account="$(container sed -n 's/^SYNC_USER=//p' /etc/getbible/endpoints/static.example.test/endpoint.conf)"
    container /usr/bin/python3 - "$sync_account" getbible-query getbible-search getbible-mcp \
        < "$ROOT/tests/integration/image_identities.py"
    # shellcheck disable=SC2016
    container bash -Eeuo pipefail -c '
        domain=/etc/getbible/endpoints/static.example.test
        user=$1
        for name in static query search mcp; do
            grep -qx LIVE=false "/etc/getbible/endpoints/$name.example.test/endpoint.conf"
        done
        stat -Lc "%u:%g:%a" /srv/getbible/static.example.test/v2/test/1/1.json \
            /etc/getbible/endpoints/query.example.test/tokens.json \
            /var/www/getbible/static.example.test/v2/index.html \
            /var/lib/getbible/sync/"$user"/.ssh/keys/v2/*/id_ed25519
        sha256sum /etc/getbible/endpoints/query.example.test/tokens.json \
            /var/www/getbible/static.example.test/v2/index.html
        sha256sum "$domain"/{endpoint.conf,versions/v2.conf} /var/lib/getbible/machine-id \
            /var/lib/getbible/sync/"$user"/.ssh/keys/v2/*/id_ed25519
        readlink /srv/getbible/static.example.test/v2
        curl --fail --silent --show-error -H "Host: static.example.test" http://127.0.0.1/v2/test/1/1.json' -- "$sync_account"
    [[ "$(container curl --silent -o /dev/null -w '%{http_code}' -H 'Host: query.example.test' http://127.0.0.1/v2/test/Ge1:1)" == 401 ]]
    for label in v2 v3; do
        container curl --fail --silent --show-error -H 'Host: query.example.test' \
            -H "Authorization: Bearer $released_token" "http://127.0.0.1/$label/test/Ge1:1" |
            python3 -c 'import json, sys; print(json.load(sys.stdin)["test_1_1"]["verses"][0]["text"])'
        container curl --fail --silent --show-error -H 'Host: search.example.test' "http://127.0.0.1/$label/test/beginning" |
            python3 -c 'import json, sys; data=json.load(sys.stdin); assert data["query"]["kind"] == "search" and data["results"]'
    done
    container curl --fail --silent --show-error -H 'Host: mcp.example.test' http://127.0.0.1/readyz >/dev/null
    # A successful readiness check is deliberately silent. Exercise the
    # protocol before checking the ownership of the lazily created log.
    container curl --max-time 10 --fail --silent --show-error -H 'Host: mcp.example.test' \
        -H 'Content-Type: application/json' -H 'Accept: application/json, text/event-stream' \
        --data '{"jsonrpc":"2.0","id":1,"method":"ping","params":{}}' http://127.0.0.1/ |
        python3 -c 'import json, sys; reply=json.load(sys.stdin); assert reply["id"] == 1 and "result" in reply'
    mcp_service_checks >&2
    container systemctl is-active --quiet getbible-sync-static_example_test-v2.timer
}

upgrade_released_image() {
    local prior=$1 candidate_repo=$GETBIBLE_IMAGE_REPOSITORY candidate_tag=$GETBIBLE_IMAGE_TAG
    local prior_version candidate_version prior_logs old_manager command diagnostic kind released_token
    local -x GETBIBLE_DATA_ROOT="$TEST_ROOT/upgrade-data" GETBIBLE_IMAGE_REPOSITORY GETBIBLE_IMAGE_TAG
    # The extracted production .env warms KJV. This deployment serves the test corpus.
    local -x GETBIBLE_QUERY_WARM_TRANSLATIONS=test GETBIBLE_SEARCH_WARM_TRANSLATIONS=test
    local DEPLOYMENT_COMPOSE DEPLOYMENT_ENV CONTAINER
    docker image inspect --format '{{.RepoTags}} {{.Size}} bytes' "$prior" "$BASE_IMAGE"
    extract_deployment_files "$prior" "$TEST_ROOT/released"
    DEPLOYMENT_COMPOSE="$TEST_ROOT/released/compose.yaml"
    DEPLOYMENT_ENV="$TEST_ROOT/released/.env"
    GETBIBLE_IMAGE_REPOSITORY="${prior%:*}"
    GETBIBLE_IMAGE_TAG="${prior##*:}"
    candidate_version="$(docker run --rm --network=none --entrypoint /usr/bin/getbible-api "$BASE_IMAGE" --version)"
    dpkg --compare-versions "$candidate_version" ge "$GETBIBLE_IMAGE_TAG"
    compose config --quiet
    if [[ -f "$TEST_ROOT/released/systemd/getbible-shipper.service.tmpl" ]]; then
        prior_logs=shipper
        if [[ "${GETBIBLE_TEST_RUSTFS:-}" == 1 ]]; then
            printf 'The RustFS migration test requires a published telemetry baseline.\n' >&3
            return 1
        fi
    elif [[ -f "$TEST_ROOT/released/systemd/getbible-telemetry.service.tmpl" ]]; then
        prior_logs=telemetry
    else
        printf 'Unsupported baseline log service.\n' >&2
        return 1
    fi
    compose up -d --wait --wait-timeout 240
    CONTAINER="$(compose ps -q getbible)"
    prior_version="$(container getbible --version)"
    [[ "$prior_version" == "$GETBIBLE_IMAGE_TAG" ]]
    wait_image_update "$prior_version"

    prepare_fixture_repository
    deploy_fixture_static_domain
    manager pages static.example.test docs v2 custom
    container sh -c 'echo "Fixture documentation" > /var/www/getbible/static.example.test/v2/index.html'
    for kind in query search; do
        manager deploy runtime --domain "$kind.example.test" --kind "$kind" --repository /srv/getbible/ci-fixture \
            --warm test --default-translation test --default-reference Ge1:1 --access open --staged
    done
    local -a mcp_settings=()
    if [[ "${GETBIBLE_TEST_RUSTFS:-}" == 1 ]]; then
        manager version add static.example.test v3 --repo file:///srv/getbible/ci-origin.git --path v3
        manager sync static.example.test v3 --force
        rustfs_study_domains
        container sh -c 'cat > /etc/getbible/mcp-fixture.env' <<'ENV'
GETBIBLE_API_V2_BASE=https://static.example.test/v2
GETBIBLE_API_V3_BASE=https://static.example.test/v3
GETBIBLE_QUERY_V2_BASE=https://query.example.test/v2
GETBIBLE_QUERY_V3_BASE=https://query.example.test/v3
GETBIBLE_BOOKMARKS_BASE=https://bookmarks.example.test/v1
GETBIBLE_DICTIONARIES_BASE=https://dictionaries.example.test/v1
GETBIBLE_COMMENTARIES_BASE=https://commentaries.example.test/v1
GETBIBLE_SEARCH_V2_BASE=https://search.example.test/v2
GETBIBLE_SEARCH_V3_BASE=https://search.example.test/v3
ENV
        mcp_settings=(--env-file /etc/getbible/mcp-fixture.env)
    fi
    manager deploy mcp --domain "$MCP_DOMAIN" --access open --origin http://127.0.0.1:80 "${mcp_settings[@]}" --staged
    for kind in query search; do
        manager version add "$kind.example.test" v3 --repository /srv/getbible/ci-fixture \
            --warm test --default-translation test --default-reference Ge1:1
    done
    released_token="$(manager token query.example.test add upgrade-fixture |
        python3 -c 'import json,sys; print(json.load(sys.stdin)["token"])')"
    manager access query.example.test token
    if [[ "${GETBIBLE_TEST_RUSTFS:-}" == 1 && "${GETBIBLE_TEST_LOAD:-}" == 1 ]]; then
        # Compare the same real per-client policies on both images. Leave the
        # study catalogs and the token-only query domain as deployed above.
        for kind in static search mcp; do
            manager access "$kind.example.test" metered
        done
        manager limits static.example.test --rate 10 --burst 72
    fi
    released_domain_state > "$TEST_ROOT/released-state"
    if [[ "${GETBIBLE_TEST_RUSTFS:-}" == 1 ]]; then
        rustfs_traffic baseline
        rustfs_wait_for_history
    fi
    released_history before
    old_manager="$(container sed -n 's/^ExecStart=\([^ ]*\) infrastructure-prepare .*/\1/p' /etc/systemd/system/getbible-prepare.service)"
    container test -x "$old_manager"
    if [[ "${GETBIBLE_TEST_RUSTFS:-}" == 1 ]]; then
        # The candidate's own helper must upgrade the running origin in place.
        rustfs_cutover
    else
        compose down --timeout 120
        GETBIBLE_IMAGE_REPOSITORY="$candidate_repo"
        GETBIBLE_IMAGE_TAG="$candidate_tag"
        compose up -d --wait --wait-timeout 240
    fi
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
    released_history after
    released_domain_state > "$TEST_ROOT/candidate-state"
    cmp "$TEST_ROOT/released-state" "$TEST_ROOT/candidate-state"
    if [[ "${GETBIBLE_TEST_RUSTFS:-}" == 1 ]]; then
        rustfs_exercise
    fi
    compose down --timeout 120
    if [[ "$prior_version" == "$candidate_version" ]]; then
        printf 'Verified populated image recreation at version %s.\n' "$candidate_version"
    else
        printf 'Verified populated %s -> %s package-backed image migration.\n' "$prior_version" "$candidate_version"
    fi
}
