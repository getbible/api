#!/usr/bin/env bash
# Sourced by docker.sh. Run both releases with the operator's original Compose
# files and the same mounts, then leave the fresh-install acceptance isolated.

# Submit a harmless job as the dashboard's actual Unix user and keep its durable
# result for the comparison. There is no public dashboard route in this fixture.
released_dashboard_job() {
    container systemctl start getbible-admin.service
    container runuser -u getbible-dashboard -- /usr/bin/python3 - "$@" <<'PY'
import json
import socket
import sys
import time


def call(method, params):
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as connection:
        connection.settimeout(10)
        connection.connect("/run/getbible-admin/broker.sock")
        request = {"id": "upgrade", "method": method, "params": params}
        connection.sendall(json.dumps(request).encode() + b"\n")
        with connection.makefile("rb") as stream:
            return json.loads(stream.readline(1048576))["result"]


deadline = time.monotonic() + 45
while True:
    try:
        call("state", {})
        break
    except (FileNotFoundError, ConnectionRefusedError):
        if time.monotonic() >= deadline:
            raise
        time.sleep(.2)
job = sys.argv[1] if len(sys.argv) > 1 else call("submit", {
    "operation": "domain.status", "arguments": {"domain": "query.example.test"}})["job_id"]
while True:
    result = call("job", {"job_id": job})
    if result["status"] not in {"queued", "waiting", "running"}:
        assert result["operation"] == "domain.status" and result["status"] == "succeeded"
        assert result["exit_code"] == 0 and result["finished"] and result["output"]
        print(job)
        break
    if time.monotonic() >= deadline:
        raise RuntimeError("Status job did not complete")
    time.sleep(.2)
PY
}

released_history() {
    container /usr/bin/python3 - "$@" <<'PY'
import json
from pathlib import Path
import sqlite3
import sys
import time

snapshot = Path("/var/lib/getbible/state/upgrade-traffic.json")
deadline = time.monotonic() + 45
with sqlite3.connect("file:/var/lib/getbible/telemetry/traffic.sqlite3?mode=ro", uri=True) as db:
    if sys.argv[1] == "before":
        while True:
            rows = db.execute("SELECT id, endpoint, request_id, edge_json FROM requests "
                              "WHERE endpoint IN ('static.example.test', 'query.example.test', 'search.example.test') "
                              "AND edge_json IS NOT NULL").fetchall()
            offsets = dict(db.execute("SELECT identity, offset FROM sources WHERE closed=0 AND offset>0"))
            if len({row[1] for row in rows}) == 3 and offsets:
                snapshot.write_text(json.dumps([rows, offsets]))
                break
            if time.monotonic() >= deadline:
                raise RuntimeError("Fixture requests did not reach the collector")
            time.sleep(.25)
    else:
        rows, offsets = json.loads(snapshot.read_text())
        for row in rows:
            saved = db.execute("SELECT id, endpoint, request_id, edge_json FROM requests WHERE id=?", (row[0],)).fetchone()
            assert saved == tuple(row), row[0]
        for identity, offset in offsets.items():
            saved = db.execute("SELECT offset FROM sources WHERE identity=?", (identity,)).fetchone()
            assert saved and saved[0] >= offset
PY
}

released_domain_state() {
    local label sync_account
    # Compare the identities, credentials and corpus selected by the old image.
    sync_account="$(container sed -n 's/^SYNC_USER=//p' /etc/getbible/endpoints/static.example.test/endpoint.conf)"
    container /usr/bin/python3 - "$sync_account" getbible-query getbible-search getbible-mcp getbible-dashboard \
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
    mcp_service_checks >&2
    container systemctl is-active --quiet getbible-sync-static_example_test-v2.timer
}

upgrade_released_image() {
    local prior=$1 candidate_repo=$GETBIBLE_IMAGE_REPOSITORY candidate_tag=$GETBIBLE_IMAGE_TAG
    local prior_version candidate_version old_manager command diagnostic kind released_token job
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
    compose config --quiet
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
    manager deploy mcp --domain "$MCP_DOMAIN" --access open --origin http://127.0.0.1:80 --staged
    for kind in query search; do
        manager version add "$kind.example.test" v3 --repository /srv/getbible/ci-fixture \
            --warm test --default-translation test --default-reference Ge1:1
    done
    released_token="$(manager token query.example.test add upgrade-fixture |
        python3 -c 'import json,sys; print(json.load(sys.stdin)["token"])')"
    manager access query.example.test token
    job="$(released_dashboard_job)"
    released_domain_state > "$TEST_ROOT/released-state"
    released_history before
    old_manager="$(container sed -n 's/^ExecStart=\([^ ]*\) infrastructure-prepare .*/\1/p' /etc/systemd/system/getbible-prepare.service)"
    container test -x "$old_manager"
    compose down --timeout 120

    GETBIBLE_IMAGE_REPOSITORY="$candidate_repo"
    GETBIBLE_IMAGE_TAG="$candidate_tag"
    candidate_version="$(docker run --rm --network=none --entrypoint /usr/bin/getbible-api "$BASE_IMAGE" --version)"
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
    [[ "$(released_dashboard_job "$job")" == "$job" ]]
    released_history after
    released_domain_state > "$TEST_ROOT/candidate-state"
    cmp "$TEST_ROOT/released-state" "$TEST_ROOT/candidate-state"
    compose down --timeout 120
    printf 'Verified populated %s -> %s package-backed image migration.\n' "$prior_version" "$candidate_version"
}
