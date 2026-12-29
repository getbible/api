#!/usr/bin/env bash
# Sourced by docker.sh. All mounts, credentials and objects belong to this run.
# shellcheck source=tests/integration/rustfs-iam.sh
source "$ROOT/tests/integration/rustfs-iam.sh"

# Select release assets and their published checksums together. No version or
# checksum in this script needs editing when the test dependencies advance.
rustfs_download() {
    local repo=$1 pattern=$2 file=$3 asset url digest
    local release="$RUNNER_TEMP/getbible-input/$repo.json"
    # Hosted tests already resolved these with the job token. Local synthetic
    # runs have no GitHub credentials and can use public release metadata.
    if [[ ! -s "$release" ]]; then
        curl -fsS --retry 3 --max-time 30 "https://api.github.com/repos/rustfs/$repo/releases/latest" -o "$release"
    fi
    asset=$(jq -er --arg pattern "$pattern" '
        [.assets[] | select(.name | test($pattern))] | select(length == 1) |
        .[0] | [.browser_download_url, .digest] | @tsv' "$release")
    IFS=$'\t' read -r url digest <<<"$asset"
    [[ "$url" == "https://github.com/rustfs/$repo/releases/download/"* && "$digest" =~ ^sha256:[a-f0-9]{64}$ ]]
    curl -fsSL --retry 3 --max-time 180 "$url" -o "$TEST_ROOT/$file"
    printf '%s  %s\n' "${digest#sha256:}" "$TEST_ROOT/$file" | sha256sum -c -
    printf 'Verified %s release %s.\n' "$repo" "${url##*/}" >&3
}

rustfs_tools() {
    printf 'Preparing RustFS server, CLI and independent DuckDB reader.\n' >&3
    rustfs_download rustfs '^rustfs-linux-x86_64-musl-v[0-9.]+[.]zip$' rustfs.zip
    mkdir "$TEST_ROOT/image"
    unzip -p "$TEST_ROOT/rustfs.zip" rustfs >"$TEST_ROOT/image/rustfs"
    chmod 755 "$TEST_ROOT/image/rustfs"
    UPGRADE_IMAGES+=("$PROJECT-rustfs:local")
    docker build --network=none -t "$PROJECT-rustfs:local" -f - "$TEST_ROOT/image" <<'DOCKER'
FROM scratch
COPY rustfs /rustfs
USER 10001:10001
ENTRYPOINT ["/rustfs","server","/data"]
DOCKER
    rustfs_download cli '^rustfs-cli-linux-amd64-v[0-9.]+[.]tar[.]gz$' rc.tar.gz
    tar -C "$TEST_ROOT" -xzf "$TEST_ROOT/rc.tar.gz" rc
    python3 -m venv "$TEST_ROOT/reader"
    "$TEST_ROOT/reader/bin/python" -m pip install --no-cache-dir --only-binary=:all: 'duckdb>=1.4.4,<3' 'boto3>=1.34,<2'
    # DuckDB checks the signature when loading its matching official extension.
    local version
    version=$("$TEST_ROOT/reader/bin/python" -c 'import duckdb; print(duckdb.__version__)')
    curl -fsSL --retry 3 --max-time 90 "https://extensions.duckdb.org/v$version/linux_amd64/httpfs.duckdb_extension.gz" |
        gzip -dc >"$TEST_ROOT/httpfs.duckdb_extension"
    (cd "$TEST_ROOT" && HOME="$TEST_ROOT" reader/bin/python - <<'PY'
import duckdb
duckdb.execute("INSTALL './httpfs.duckdb_extension'")
duckdb.execute("LOAD httpfs")
PY
    )
}

rustfs_study_domains() {
    local name bare sync_user
    for name in bookmarks dictionaries commentaries; do
        printf 'Deploying %s v1 with a separate sync identity.\n' "$name" >&3
        bare="/srv/getbible/ci-$name.git"
        container git clone --bare --no-hardlinks /srv/getbible/ci-fixture "$bare"
        container chmod -R a+rX "$bare"
        manager deploy static --domain "$name.example.test" --version v1 \
            --repo "file://$bare" --path "$name/v1" --access open --staged
        sync_user="$(container sed -n 's/^SYNC_USER=//p' "/etc/getbible/endpoints/$name.example.test/endpoint.conf")"
        container chown -R "${sync_user:?}" "$bare"
        manager sync "$name.example.test" v1 --force
    done
}

# Emit only source locations, never exception messages or input values.
rustfs_python() {
    local interpreter="$1"
    shift
    "$interpreter" -B - "$@" <<'PY'
from pathlib import Path
import runpy, sys, traceback
sys.argv = sys.argv[1:]
try:
    runpy.run_path(sys.argv[0], run_name="__main__")
except BaseException as exc:
    trace = exc.__cause__ or exc.__context__ or exc
    for frame in traceback.extract_tb(trace.__traceback__):
        filename = Path(frame.filename).name
        if filename in ("rustfs_traffic.py", "rustfs_routes.py", "rustfs_reader.py", "rustfs_load.py"):
            print(f"{filename} line {frame.lineno}: {type(trace).__name__}", flush=True)
    raise
PY
}

# Install the same timing observer on the two disposable images. The regular
# acceptance job does not load this file or modify the selected units.
rustfs_observe_workers() {
    [[ "$GB_CI_DISPOSABLE_HOST" == 1 && "$GETBIBLE_TEST_LOAD" == 1 ]]
    container install -d -m 0755 /run/gb-observer
    container sh -c 'cat > /run/gb-observer/sitecustomize.py && chmod 644 /run/gb-observer/sitecustomize.py' \
        < "$ROOT/tests/integration/worker_timing.py"
    container bash -euo pipefail -s <<'SH'
units=()
for kind in query search; do
    for version in v2 v3; do
        generation="$(readlink -e "/opt/getbible/$kind/$version/active")"
        unit="getbible-$kind-$version-$(basename "$generation").service"
        systemctl is-active --quiet "$unit"
        mkdir -p "/run/systemd/system/$unit.d"
        cat > "/run/systemd/system/$unit.d/observer.conf" <<EOF
[Service]
RuntimeDirectory=gb-trace-$kind-$version
RuntimeDirectoryMode=0700
Environment=GB_CI_DISPOSABLE_HOST=1 PYTHONPATH=/run/gb-observer
EOF
        units+=("$unit")
    done
done
systemctl daemon-reload
systemctl restart "${units[@]}"
SH
}

rustfs_capture_workers() {
    container sh -e > "$TEST_ROOT/$1.timings" <<'SH'
for kind in query search; do
    for version in v2 v3; do
        trace="/run/gb-trace-$kind-$version/timings"
        test -s "$trace"
        cat "$trace"
    done
done
SH
}

rustfs_traffic() {
    printf 'Exercising public HTTP contracts and generating %s traffic.\n' "$1" >&3
    local script recovery_pid=""
    if [[ "${GETBIBLE_TEST_LOAD:-}" == 1 && ( "$1" == baseline || "$1" == live ) ]]; then
        rustfs_observe_workers
    fi
    for script in routes traffic; do
        GB_TEST_TOKEN="${released_token:?}" rustfs_python python3 "$ROOT/tests/integration/rustfs_$script.py" \
            "$GETBIBLE_HTTP_PORT" "$1" "$TEST_ROOT" >&3
    done
    if [[ "${GETBIBLE_TEST_LOAD:-}" == 1 ]]; then
        if [[ "$1" == recovery ]]; then
            # Do not let a small backlog drain before the load generator starts.
            rustfs_resume &
            recovery_pid=$!
        fi
        GB_TEST_TOKEN="${released_token:?}" rustfs_python python3 "$ROOT/tests/integration/rustfs_load.py" \
            "$GETBIBLE_HTTP_PORT" "$1" "$TEST_ROOT" "$CONTAINER" >&3
        if [[ -n "$recovery_pid" ]]; then wait "$recovery_pid"; fi
        if [[ "$1" == baseline ]]; then rustfs_capture_workers baseline; fi
    fi
}

rustfs_wait_for_history() {
    # Wait for the actual 3.8 collector, including buffered nginx access logs.
    container /usr/bin/python3 -c '
import json, sqlite3, sys, time
ids = {r["request_id"] for r in json.load(sys.stdin)}
db = sqlite3.connect("file:/var/lib/getbible/telemetry/traffic.sqlite3?mode=ro", uri=True)
for _ in range(45):
    found = {i for i, in db.execute("SELECT request_id FROM requests WHERE edge_json IS NOT NULL")}
    if ids <= found:
        print("Verified",len(ids),"measured requests committed by the legacy collector.")
        break
    time.sleep(1)
else:
    print("Missing legacy origins",len(ids-found))
    sys.exit(1)
' < "$TEST_ROOT/baseline.json" >&3
}

rustfs_ready() {
    local attempt
    for attempt in {1..60}; do
        if curl --silent --fail --max-time 2 -o /dev/null "$S3_URL/health/ready"; then
            return 0
        fi
        sleep 1
    done
    return 1
}

rustfs_upgrade() (
    cd "$TEST_ROOT/released" || exit 1
    export COMPOSE_PROJECT_NAME="$PROJECT"
    docker run --rm --network none --entrypoint cat "$BASE_IMAGE" /usr/lib/getbible-api/docker/upgrade.sh |
        bash -s -- "$BASE_IMAGE"
)

rustfs_cutover() {
    printf 'Starting isolated RustFS alongside the running origin.\n' >&3
    S3_URL="http://127.0.0.1:$(free_port)"
    S3_BUCKET="$PROJECT-logs"
    S3_PREFIX="$PROJECT/origin"
    # The operator adds the destination to the existing deployment's .env.
    # Only the isolated CI network uses HTTP and a three-second rotation.
    cat >> "$DEPLOYMENT_ENV" <<EOF

GETBIBLE_RUSTFS_ENDPOINT=http://rustfs:9000
GETBIBLE_RUSTFS_ALLOW_HTTP=true
GETBIBLE_RUSTFS_BUCKET=$S3_BUCKET
GETBIBLE_RUSTFS_SOURCE_ID=origin
GETBIBLE_RUSTFS_PREFIX=$PROJECT
GETBIBLE_RUSTFS_ROTATE_SECONDS=3
GETBIBLE_RUSTFS_ROTATE_MIB=1
GETBIBLE_RUSTFS_ACCESS_KEY_FILE=/etc/getbible/secrets/test.key
GETBIBLE_RUSTFS_SECRET_KEY_FILE=/etc/getbible/secrets/test.secret
EOF
    sudo install -d -m 0700 -o 10001 -g 10001 "$TEST_ROOT/objects"
    local RUSTFS_ACCESS_KEY RUSTFS_SECRET_KEY
    RUSTFS_ACCESS_KEY="$(openssl rand -hex 8)"
    RUSTFS_SECRET_KEY="$(openssl rand -hex 20)"
    RUSTFS_CONTAINER="$PROJECT-store"
    RUSTFS_ACCESS_KEY="$RUSTFS_ACCESS_KEY" RUSTFS_SECRET_KEY="$RUSTFS_SECRET_KEY" \
        docker run -d --name "$RUSTFS_CONTAINER" --network "${PROJECT}_default" --network-alias rustfs \
        --cap-drop=ALL --security-opt=no-new-privileges --tmpfs /tmp:mode=1777 \
        -v "$TEST_ROOT/objects:/data" -p "${S3_URL#http://}:9000" \
        -e RUSTFS_ACCESS_KEY -e RUSTFS_SECRET_KEY -e RUSTFS_ADDRESS=0.0.0.0:9000 \
        -e RUSTFS_CONSOLE_ENABLE=false -e RUSTFS_OBS_LOG_DIRECTORY=/tmp/logs "$PROJECT-rustfs:local"
    rustfs_ready
    rustfs_accounts
    sudo install -D -m 0600 "$TEST_ROOT/write.key" "$GETBIBLE_DATA_ROOT/config/secrets/test.key"
    sudo install -D -m 0600 "$TEST_ROOT/write.secret" "$GETBIBLE_DATA_ROOT/config/secrets/test.secret"
    printf 'Verifying a denied write leaves the running origin and deployment files intact.\n' >&3
    local before
    before="$(sha256sum "$DEPLOYMENT_COMPOSE" "$DEPLOYMENT_ENV")"
    if GETBIBLE_RUSTFS_PREFIX=denied rustfs_upgrade; then
        printf 'Upgrade accepted an unauthorized RustFS prefix.\n' >&3
        return 1
    fi
    [[ "$before" == "$(sha256sum "$DEPLOYMENT_COMPOSE" "$DEPLOYMENT_ENV")" ]]
    [[ "$CONTAINER" == "$(compose ps -q getbible)" ]]
    container curl -fsS -H 'Host: static.example.test' http://127.0.0.1/v2/test/1/1.json >/dev/null
    printf 'Running the upgrade helper from the locally built image.\n' >&3
    rustfs_upgrade
    # Reuse the same operator directory and ensure its saved image now wins.
    [[ "$(env -u GETBIBLE_IMAGE_REPOSITORY -u GETBIBLE_IMAGE_TAG docker compose --env-file "$DEPLOYMENT_ENV" \
         -p "$PROJECT" -f "$DEPLOYMENT_COMPOSE" config --images)" == "$BASE_IMAGE" ]]
    unset GETBIBLE_IMAGE_REPOSITORY GETBIBLE_IMAGE_TAG
    cmp "$DEPLOYMENT_COMPOSE" "$TEST_ROOT/candidate/compose.yaml"
}

rustfs_summary() {
    # Never expose producer records, request bodies, keys, or service journals.
    container getbible logs status --json | jq -c '{
        live:(.live | {healthy, state, errors, active_bytes, pending_bytes, pending_files,
                      uploaded_bytes, uploaded_files, legacy_files, spool_failures, oldest_pending_age_seconds, journal}),
        backfill:(.backfill | {state, error, rows, parts, cleared_files})}' >&3
    container systemctl show getbible-shipper.service -p ActiveState -p Result -p NRestarts -p MemoryPeak >&3
}

rustfs_reader() {
    if ! HOME="$TEST_ROOT" AWS_ENDPOINT_URL="$S3_URL" S3_BUCKET="$S3_BUCKET" S3_PREFIX="$S3_PREFIX" \
        AWS_ACCESS_KEY_ID="$(<"$TEST_ROOT/read.key")" AWS_SECRET_ACCESS_KEY="$(<"$TEST_ROOT/read.secret")" \
        GB_TEST_TOKEN="${released_token:?}" rustfs_python "$TEST_ROOT/reader/bin/python" \
        "$ROOT/tests/integration/rustfs_reader.py" "$TEST_ROOT" "$1" >&3; then
        rustfs_summary
        return 1
    fi
}

rustfs_wait() {
    local deadline=$((SECONDS + 120)) status
    while (( SECONDS < deadline )); do
        status="$(container getbible logs status --json)"
        if jq -e "$1" <<<"$status" >/dev/null; then
            jq -c '{healthy:.live.healthy,pending:.live.pending_files,uploaded:.live.uploaded_files,backfill:.backfill.state}' <<<"$status" >&3
            return 0
        fi
        sleep 2
    done
    rustfs_summary
    return 1
}

rustfs_resume() {
    if [[ "${GETBIBLE_TEST_LOAD:-}" == 1 ]]; then
        local deadline=$((SECONDS + 30))
        until [[ -e "$TEST_ROOT/recovery.measuring" ]]; do
            (( SECONDS < deadline )) || return 1
            sleep 1
        done
    fi
    docker start "$RUSTFS_CONTAINER"
    rustfs_ready
    # Require a real authenticated write from the restarted worker before
    # retrying the transfer. The health endpoint alone cannot prove delivery.
    rustfs_wait '.live.healthy and .live.uploaded_files > 0'
    # The CLI submits a non-blocking systemd request. The load sampler
    # independently checks for acknowledged import progress during traffic.
    container getbible logs backfill start
}

# Only the disposable candidate, after the outage drill and successful import.
# Alternate shipping on/off/off/on without restarting the API processes.
rustfs_compare_worker() {
    local block resumed
    for block in 0 1 2 3; do
        if (( block == 1 )); then
            container systemctl stop getbible-shipper.service
        elif (( block == 3 )); then
            resumed="$(date +%s)"
            container systemctl start getbible-shipper.service
            rustfs_wait ".live.healthy and .live.last_success >= $resumed and .live.pending_files == 0"
        fi
        if (( block == 1 || block == 2 )); then
            [[ "$(container systemctl show getbible-shipper.service -p ActiveState --value)" == inactive ]]
        else
            container systemctl is-active --quiet getbible-shipper.service
        fi
        GB_TEST_TOKEN="${released_token:?}" rustfs_python python3 "$ROOT/tests/integration/rustfs_load.py" \
            "$GETBIBLE_HTTP_PORT" "probe$block" "$TEST_ROOT" "$CONTAINER" >&3
    done
}

rustfs_exercise() {
    container sh -c 'cat > /run/getbible/infrastructure-ci.py' < "$ROOT/tests/integration/infrastructure.py"
    container env GB_CI_DISPOSABLE_HOST=1 /usr/bin/python3 -IB /run/getbible/infrastructure-ci.py --leases-only >&3
    container getbible logs check --json | jq -e '.acknowledged | contains("/_probe/")' >/dev/null
    rustfs_traffic live
    rustfs_summary
    rustfs_reader live
    docker stop -t 15 "$RUSTFS_CONTAINER"
    rustfs_traffic offline
    rustfs_wait '.live.pending_bytes > 0 and (.live.healthy == false) and any(.live.errors[]?; startswith("put_failed"))'
    # A failed import must keep *all* sources. Restart the shipper while the
    # destination is offline to exercise replay of the on-disk queue too.
    container getbible logs backfill start
    rustfs_wait '.backfill.state == "incomplete" and .backfill.error == "DeliveryError"'
    container systemctl stop getbible-backfill.service
    released_history after
    container systemctl restart getbible-shipper.service
    if [[ "${GETBIBLE_TEST_LOAD:-}" != 1 ]]; then rustfs_resume; fi
    rustfs_traffic recovery
    rustfs_wait '.live.healthy and .live.pending_files == 0 and .backfill.state == "complete" and .backfill.cleared_files >= 2'
    if [[ "${GETBIBLE_TEST_LOAD:-}" == 1 ]]; then
        rustfs_compare_worker
        rustfs_capture_workers candidate
        rustfs_wait '.live.healthy and .live.pending_files == 0'
    fi
    rustfs_reader final
    container sh -e <<'SH'
        for suffix in "" -wal -shm; do test ! -e "/var/lib/getbible/telemetry/traffic.sqlite3$suffix"; done
        test ! -e /var/log/getbible/static.example.test/archive/access.log-20240906-120102-1725624062000000000.spool
        test -s /var/lib/getbible/state/image-update.conf
        test -s /srv/getbible/static.example.test/v2/test/1/1.json
SH
    docker rm -f "$RUSTFS_CONTAINER"
    RUSTFS_CONTAINER=""
    printf 'Verified outage buffering, independent reads, migration and acknowledged cleanup.\n' >&3
}

rustfs_acceptance() {
    mv "$RUNNER_TEMP/getbible-input/corpus" "$RUNNER_TEMP/getbible-input/selection.json" "$TEST_ROOT/"
    rustfs_tools
    extract_deployment_files "$BASE_IMAGE" "$TEST_ROOT/candidate"
    cmp "$ROOT/compose.yaml" "$TEST_ROOT/candidate/compose.yaml"
    printf 'Deploying published telemetry baseline %s with isolated data.\n' "${GETBIBLE_TEST_PREVIOUS_IMAGE##*:}" >&3
    upgrade_released_image "$GETBIBLE_TEST_PREVIOUS_IMAGE"
}
