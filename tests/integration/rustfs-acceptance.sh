#!/usr/bin/env bash
# Sourced by docker.sh. All mounts, credentials and objects belong to this run.
# shellcheck source=tests/integration/rustfs-iam.sh
source "$ROOT/tests/integration/rustfs-iam.sh"

rustfs_download() {
    curl --fail --silent --show-error --location --retry 3 --max-time 180 "$1" -o "$TEST_ROOT/$2"
    printf '%s  %s\n' "$3" "$TEST_ROOT/$2" | sha256sum -c -
}

rustfs_tools() {
    printf 'Preparing pinned RustFS server, CLI and independent DuckDB reader.\n' >&3
    # Only the checksum-pinned static server binary goes into this image.
    rustfs_download https://github.com/rustfs/rustfs/releases/download/1.1.0/rustfs-linux-x86_64-musl-v1.1.0.zip \
        rustfs.zip 13774255d281bd54e0b8d44c63dc9e6923b64fe347eedfd23a2177733a108018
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
    rustfs_download https://github.com/rustfs/cli/releases/download/v0.1.40/rustfs-cli-linux-amd64-v0.1.40.tar.gz \
        rc.tar.gz 3cf9eb5216626f9600a51daecadb068af311adf466efcf95eb115b1bf0c78e85
    tar -C "$TEST_ROOT" -xzf "$TEST_ROOT/rc.tar.gz" rc
    python3 -m venv "$TEST_ROOT/reader"
    "$TEST_ROOT/reader/bin/python" -m pip install --no-cache-dir --only-binary=:all: duckdb==2.0.1 boto3==1.45.9
    rustfs_download https://extensions.duckdb.org/v2.0.1/linux_amd64/httpfs.duckdb_extension.gz \
        httpfs.gz c88a9686336b93d2cde3ef574ad7101f1c7be5396a2af8a6eb53c9cad1db2dc2
    gzip -dc "$TEST_ROOT/httpfs.gz" >"$TEST_ROOT/httpfs.duckdb_extension"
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
        if filename in ("rustfs_traffic.py", "rustfs_routes.py", "rustfs_reader.py"):
            print(f"{filename} line {frame.lineno}: {type(trace).__name__}", flush=True)
    raise
PY
}

rustfs_traffic() {
    printf 'Exercising public HTTP contracts and generating %s traffic.\n' "$1" >&3
    local script
    for script in routes traffic; do
        GB_TEST_TOKEN="${released_token:?}" rustfs_python python3 "$ROOT/tests/integration/rustfs_$script.py" \
            "$GETBIBLE_HTTP_PORT" "$1" "$TEST_ROOT" >&3
    done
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
        print("Verified",len(ids),"measured requests committed in 3.8.0.")
        break
    time.sleep(1)
else:
    print("Missing 3.8.0 origins",len(ids-found))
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

rustfs_cutover() {
    printf 'Snapshotting stopped 3.8.0 data and starting isolated RustFS.\n' >&3
    # Keep a pristine copy. The disposable working set retains its original
    # filesystem identities so that 3.x cursors still identify overlapping logs.
    mkdir "$TEST_ROOT/before"
    sudo cp -a --reflink=auto "$GETBIBLE_DATA_ROOT/state" "$GETBIBLE_DATA_ROOT/logs" "$TEST_ROOT/before/"
    S3_URL="http://127.0.0.1:$(free_port)"
    S3_BUCKET="$PROJECT-logs"
    export GETBIBLE_RUSTFS_ENDPOINT=http://rustfs:9000 GETBIBLE_RUSTFS_ALLOW_HTTP=true
    export GETBIBLE_RUSTFS_BUCKET="$S3_BUCKET" GETBIBLE_RUSTFS_SOURCE_ID=origin
    export GETBIBLE_RUSTFS_PREFIX="$PROJECT" GETBIBLE_RUSTFS_ROTATE_SECONDS=3 GETBIBLE_RUSTFS_ROTATE_MIB=1
    export GETBIBLE_RUSTFS_ACCESS_KEY_FILE=/etc/getbible/secrets/test.key
    export GETBIBLE_RUSTFS_SECRET_KEY_FILE=/etc/getbible/secrets/test.secret
    S3_PREFIX="$GETBIBLE_RUSTFS_PREFIX/$GETBIBLE_RUSTFS_SOURCE_ID"
    # Create (do not start) the actual Compose container and its network.
    compose create --pull never getbible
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
    printf 'Starting candidate from the local build on populated mounts.\n' >&3
}

rustfs_reader() {
    HOME="$TEST_ROOT" AWS_ENDPOINT_URL="$S3_URL" S3_BUCKET="$S3_BUCKET" S3_PREFIX="$S3_PREFIX" \
        AWS_ACCESS_KEY_ID="$(<"$TEST_ROOT/read.key")" AWS_SECRET_ACCESS_KEY="$(<"$TEST_ROOT/read.secret")" \
        GB_TEST_TOKEN="${released_token:?}" rustfs_python "$TEST_ROOT/reader/bin/python" \
        "$ROOT/tests/integration/rustfs_reader.py" "$TEST_ROOT" "$1" >&3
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
    jq -c '{errors:.live.errors,pending:.live.pending_files,backfill:.backfill.state,error:.backfill.error}' <<<"$status" >&3
    return 1
}

rustfs_exercise() {
    container getbible logs check --json | jq -e '.acknowledged | contains("/_probe/")' >/dev/null
    rustfs_traffic live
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
    docker start "$RUSTFS_CONTAINER"
    rustfs_ready
    # Require a real authenticated write from the restarted worker before
    # retrying the transfer. The health endpoint alone cannot prove delivery.
    rustfs_wait '.live.healthy and .live.uploaded_files > 0'
    container getbible logs backfill start
    rustfs_traffic recovery
    rustfs_wait '.live.healthy and .live.pending_files == 0 and .backfill.state == "complete" and .backfill.cleared_files >= 2'
    rustfs_reader final
    container sh -ec '
        for suffix in "" -wal -shm; do test ! -e "/var/lib/getbible/telemetry/traffic.sqlite3$suffix"; done
        test ! -e /var/log/getbible/static.example.test/archive/access.log-old.spool
        test -s /var/lib/getbible/state/image-update.conf
        test -s /srv/getbible/static.example.test/v2/test/1/1.json'
    sudo test -s "$TEST_ROOT/before/state/telemetry/traffic.sqlite3"
    sudo test -s "$TEST_ROOT/before/logs/static.example.test/archive/access.log-old.spool"
    docker rm -f "$RUSTFS_CONTAINER"
    RUSTFS_CONTAINER=""
    printf 'Verified outage buffering, independent reads, migration and acknowledged cleanup.\n' >&3
}

rustfs_acceptance() {
    mv "$RUNNER_TEMP/getbible-input/corpus" "$RUNNER_TEMP/getbible-input/selection.json" "$TEST_ROOT/"
    rustfs_tools
    extract_deployment_files "$BASE_IMAGE" "$TEST_ROOT/candidate"
    cmp "$ROOT/compose.yaml" "$TEST_ROOT/candidate/compose.yaml"
    printf 'Deploying the pinned 3.8.0 baseline with isolated data.\n' >&3
    upgrade_released_image "$GETBIBLE_TEST_PREVIOUS_IMAGE"
}
