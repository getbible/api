#!/usr/bin/env bash
# Run with Bash in the original getBible Compose directory. Requires Docker
# Compose v2, jq 1.6+ and GNU coreutils. No credentials or arguments are needed.
# Only the final JSON goes to stdout. No reports, logs or configuration are saved.
# Exit 0 = two fresh observations, 1 = cannot safely inspect, 2 = incomplete
# evidence. A successful inspection does not establish recovery.
set +x
set -euo pipefail
export LC_ALL=C

stop_check() { printf '%s\n' "$1" >&2; exit 1; }
[[ $# == 0 ]] || stop_check 'Run this script without arguments from the Compose directory.'
for tool in docker jq timeout sleep grep df tail; do
    command -v "$tool" >/dev/null || stop_check "Required command unavailable: $tool"
done

# Suppress raw Compose output on failures. It can contain deployment details.
compose_read() { timeout -k 2s 15s docker compose "$@" 2>/dev/null; }
running_instance() {
    local id
    id=$(compose_read ps --status running --quiet getbible) || return 1
    [[ $id =~ ^[a-f0-9]{12,64}$ ]] || return 1
    printf '%s' "$id"
}
if ! compose_read config --services | grep -Fx getbible >/dev/null; then
    stop_check 'Could not confirm a getbible service. Check the Compose directory and Docker access.'
fi
instance=$(running_instance) || stop_check 'Expected exactly one running getbible service.'
check_instance() {
    [[ $(running_instance) == "$instance" ]] || stop_check 'Service stopped or changed during inspection. Repeat once stable.'
}

# Never report free space on this client for a remote Docker daemon.
docker_free_mib() {
    local host=${DOCKER_HOST:-} root free
    if [[ -z "$host" || -n "${DOCKER_CONTEXT:-}" ]]; then
        host=$(timeout -k 2s 10s docker context inspect --format '{{.Endpoints.docker.Host}}' 2>/dev/null) || return 1
    fi
    [[ $host == unix:///* ]] || return 1
    root=$(timeout -k 2s 10s docker info --format '{{.DockerRootDir}}' 2>/dev/null) || return 1
    [[ "$root" == /* && "$root" != *$'\n'* ]] || return 1
    free=$(timeout -k 2s 10s df -BM --output=avail -- "$root" 2>/dev/null | tail -n 1) || return 1
    [[ $free =~ ^[[:space:]]*([0-9]{1,15})M$ ]] || return 1
    printf '%d' "$((10#${BASH_REMATCH[1]}))"
}

# Read only fixed release records and available space. A running collector
# label is available only when its process names an immutable management release.
# Never print its command line, PID, paths, service journal or raw state.
read_installation() {
    # shellcheck disable=SC2016 # Evaluate these variables inside the running container only.
    compose_read exec -T --user root getbible bash --noprofile --norc -c '
        export LC_ALL=C
        printf "manager=%s\n" "$(head -c 64 /usr/share/getbible/api/VERSION)"
        grep -E "^(APPLIED_VERSION|STATUS)=" /var/lib/getbible/state/image-update.conf
        unit=getbible-telemetry.service
        printf "unit=%s\n" "$(systemctl show --value -p ActiveState "$unit")"
        pid=$(systemctl show --value -p MainPID "$unit")
        if [[ $pid =~ ^[1-9][0-9]*$ && -r /proc/$pid/cmdline ]]; then
            while IFS= read -r -d "" arg; do
                if [[ $arg =~ ^(/opt/getbible/management/releases/(retained-)?[a-f0-9]{64}(-[a-f0-9]{12})?)/bin/getbible-telemetry$ ]]; then
                    marker=${BASH_REMATCH[1]}/apps/dashboard/release.json
                    release=$(python3 -IB -c "import json,sys; print(json.load(open(sys.argv[1]))[\"version\"])" "$marker")
                    if [[ $pid == "$(systemctl show --value -p MainPID "$unit")" ]]; then
                        printf "collector=%s\n" "$release"
                    fi
                    break
                fi
            done < "/proc/$pid/cmdline"
        fi
        printf "logs=%s\n" "$(df -BM --output=avail /var/log/getbible | tail -n 1)"
        printf "history=%s\n" "$(df -BM --output=avail /var/lib/getbible/telemetry | tail -n 1)"
        printf "backups=%s\n" "$(df -BM --output=avail /var/backups/getbible | tail -n 1)"
    ' | jq -Rsc '
        def ver: if type=="string" and test("^[0-9]{1,9}([.][0-9]{1,9}){2}$") then . else null end;
        def mib: try (capture("^ *(?<n>[0-9]{1,16})M$").n | tonumber) catch null;
        split("\n") | map(select(contains("=")) | split("=") | select(length==2) |
            {key:.[0],value:.[1]}) | from_entries |
        {manager_version:(.manager|ver), applied_version:(.APPLIED_VERSION|ver),
         image_state:(.STATUS|select(IN("updating","partial","failed","pending","current")) // null),
         collector_version:(.collector|ver),
         telemetry_unit:(.unit|select(IN("active","inactive","failed","activating","deactivating","reloading","maintenance")) // null),
         free_mib:{logs:(.logs|mib // null),history:(.history|mib // null),backups:(.backups|mib // null)}}' 2>/dev/null
}

# Use the package's read-only, bounded metadata reader as the unprivileged
# dashboard identity. Avoid manager startup, Python bytecode and config reads.
# Older images without this helper give unavailable evidence.
read_capacity() {
    compose_read exec -T --user getbible-dashboard getbible python3 -IB \
        /usr/share/getbible/api/src/bin/getbible-capacity \
        --config /dev/null --environment /dev/null --json |
    jq -esc '
        def count: if type=="number" and .>=0 and .<=9007199254740991 and floor==. then . else null end;
        def stamp: if type=="number" and .>0 and .<100000000000 then . else null end;
        def reasons:
            if type=="object" then with_entries(select(.key | IN(
                "writer_open","writer_open_or_lease_unavailable","lease_unsupported","permission_denied",
                "filesystem_error","source_changed","source_changed_or_opening","source_missing",
                "helper_failed","not_a_transport_spool","unknown")) | .value |= count)
            else null end;
        if length!=1 or (.[0]|type)!="object" then error("missing") else .[0] end |
        now as $now | (.sampled_at|stamp) as $at | .collection as $c |
        .problems.spool_cleanup as $p | $c.reclamation as $r |
        (($p.time // $r.attempted_at)|stamp) as $attempt |
        (.state=="observed" and .stale==false and $at!=null and $at<=$now and
         $now-$at<=60 and (.age_seconds|type)=="number" and .age_seconds>=0 and .age_seconds<=60) as $fresh |
        {state:(.state|select(IN("observed","stale","insufficient_data","unavailable")) // "unknown"),
         sampled_at:$at, fresh:$fresh,
         collection: {state:($c.state|select(IN("unknown","caught_up","stalled","falling_behind","catching_up","stale")) // "unknown"),
             unread_bytes:($c.unread_bytes|count), unread_files:($c.unread_files|count),
             active_bytes:($c.active_bytes|count), active_files:($c.active_files|count),
             rotated_spool_bytes:($c.rotated_spool_bytes|count), pending_archive_bytes:($c.pending_archive_bytes|count),
             compressed_pending_bytes:($c.compressed_pending_bytes|count),
             budgeted_spool_bytes:($c.budgeted_spool_bytes|count),
             consumed_rotated_bytes:($c.consumed_rotated_bytes|count)},
         diagnostics:{rotation_failures:(.problems.rotation_error.count|count),
             settings_error_at:(.problems.settings_error.time|stamp),
             nginx_reopen_failed_at:(.problems.nginx_reopen_failed.time|stamp)},
         cleanup:{state:($r.state|select(IN("unknown","caught_up","stale","blocked","pending")) // "unknown"),
             attempted_at:$attempt, fresh:($fresh and $attempt!=null and $attempt<=$now and $now-$attempt<=60),
             attempted_bytes:($p.attempted_bytes|count), removed_bytes:(($p.removed_bytes // $r.removed_bytes)|count),
             retained_bytes:(($p.retained_bytes // $r.retained_bytes)|count),
             reason_counts:(($p.reason_counts // $r.reason_counts)|reasons)}}' 2>/dev/null
}

sample_spools() {
    local facts capacity docker_space
    check_instance
    facts=$(read_installation) || facts='{}'
    docker_space=$(docker_free_mib) || docker_space=null
    capacity=$(read_capacity) || capacity='{"state":"unavailable","fresh":false}'
    check_instance
    jq -cn --argjson facts "$facts" --argjson capacity "$capacity" --argjson docker_space "$docker_space" \
        '$facts + {checked_at_utc:(now|todateiso8601),capacity:$capacity} | .free_mib.docker=$docker_space' 2>/dev/null
}

first=$(sample_spools) || exit 1
printf 'First observation complete. Waiting 65 seconds for a second sample.\n' >&2
sleep 65
second=$(sample_spools) || exit 1
summary=$(jq -n --argjson first "$first" --argjson second "$second" '
    def delta($a;$b): if $a!=null and $b!=null then $b-$a else null end;
    def complete:
        .manager_version!=null and .applied_version!=null and .image_state!=null and
        .telemetry_unit=="active" and .collector_version!=null and
        .free_mib.logs!=null and .free_mib.history!=null and .free_mib.backups!=null and
        .free_mib.docker!=null and .capacity.fresh and
        .capacity.cleanup.fresh and .capacity.cleanup.reason_counts!=null and
        (.capacity.cleanup.reason_counts|all(.[]; .!=null)) and
        (.capacity.cleanup|.attempted_bytes!=null and .removed_bytes!=null and .retained_bytes!=null) and
        (.capacity.collection|.unread_bytes!=null and .unread_files!=null and .compressed_pending_bytes!=null and
         .consumed_rotated_bytes!=null and .budgeted_spool_bytes!=null and .active_bytes!=null and .active_files!=null);
    ($first.capacity.fresh and $second.capacity.fresh and
     $second.capacity.sampled_at > $first.capacity.sampled_at) as $advanced |
    {samples:[$first,$second],
     capacity_advanced:$advanced,
     evidence_complete:($advanced and ($first|complete) and ($second|complete) and
         $first.collector_version==$second.collector_version and
         $second.capacity.cleanup.attempted_at > $first.capacity.cleanup.attempted_at),
     change:{free_mib:{logs:delta($first.free_mib.logs;$second.free_mib.logs),
                       backups:delta($first.free_mib.backups;$second.free_mib.backups),
                       docker:delta($first.free_mib.docker;$second.free_mib.docker),
                       history:delta($first.free_mib.history;$second.free_mib.history)},
         active_bytes:(if $advanced then delta($first.capacity.collection.active_bytes;$second.capacity.collection.active_bytes) else null end),
         unread_bytes:(if $advanced then delta($first.capacity.collection.unread_bytes;$second.capacity.collection.unread_bytes) else null end),
         consumed_rotated_bytes:(if $advanced then delta($first.capacity.collection.consumed_rotated_bytes;$second.capacity.collection.consumed_rotated_bytes) else null end)}}' 2>/dev/null) ||
    stop_check 'Unable to validate the observations.'
printf '%s\n' "$summary"
if ! printf '%s\n' "$summary" | jq -e '.evidence_complete' >/dev/null; then
    printf 'Incomplete evidence. Missing, stale or repeated observations cannot demonstrate recovery.\n' >&2
    exit 2
fi
