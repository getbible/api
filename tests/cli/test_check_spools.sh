#!/usr/bin/env bash
# The operator check must only report allowlisted evidence, even on old images.
set -Eeuo pipefail
ROOT="$(cd -- "$(dirname -- "$0")/../.." && pwd -P)"
CHECK="$ROOT/scripts/check-spools.sh"
WORK="$(mktemp -d)"
trap 'rm -rf "$WORK"' EXIT
export WORK PATH="$WORK:$PATH" DOCKER_HOST=unix:///run/docker.sock
unset DOCKER_CONTEXT
cat > "$WORK/sleep" <<'SH'
#!/usr/bin/env bash
[[ "$1" == 65 ]] || exit 1
touch "$WORK/second"
SH
cat > "$WORK/docker" <<'SH'
#!/usr/bin/env bash
set -eu
second=false
[[ ! -f "$WORK/second" ]] || second=true
echo 'redact-this-private-diagnostic' >&2
case "$*" in
    'compose config --services') echo getbible ;;
    'compose ps --status running --quiet getbible')
        [[ $CASE != duplicate ]] || echo bbbbbbbbbbbb
        if [[ $CASE == replaced && $second == true ]]; then echo bbbbbbbbbbbb; else echo aaaaaaaaaaaa; fi ;;
    'info --format {{.DockerRootDir}}') printf '%s\n' "$WORK" ;;
    'compose exec -T --user root getbible bash --noprofile --norc -c '*)
        cat <<'DETAIL'
manager=3.8.0
APPLIED_VERSION=3.7.7
STATUS=failed
unit=active
collector=3.7.7
logs=   1045M
history= 1055M
backups= 2045M
secret=redact-this-private-diagnostic
DETAIL
        ;;
    'compose exec -T --user getbible-dashboard getbible python3 -IB /usr/share/getbible/api/src/bin/getbible-capacity --config /dev/null --environment /dev/null --json')
        [[ $CASE != unavailable ]] || exit 1
        n=$(<"$WORK/now")
        if [[ "$second" == true && $CASE != repeated ]]; then n=$((n-1)); else n=$((n-30)); fi
        [[ $CASE != future ]] || n=$((n+180))
        [[ $CASE != stale ]] || n=$((n-180))
        cleanup=$n
        [[ $CASE != old_cleanup ]] || cleanup=$((n-100))
        active=120
        [[ "$CASE" != missing ]] || active=null
        cat <<DETAIL
{"state":"observed","stale":false,"age_seconds":2,"sampled_at":$n,
 "collection":{"state":"catching_up","unread_bytes":17,"unread_files":1,
               "active_bytes":$active,"active_files":3,"compressed_pending_bytes":0,
               "budgeted_spool_bytes":21474836480,"consumed_rotated_bytes":21474836360,
               "reclamation":{"state":"blocked","reason":"redact-this-private-diagnostic"}},
 "problems":{"spool_cleanup":{"time":$cleanup,"attempted_bytes":42,"removed_bytes":0,"retained_bytes":42,
             "reason_counts":{"writer_open":1,"redact-this-private-diagnostic":1}},
             "rotation_error":{"count":2,"path":"redact-this-private-diagnostic"},
             "settings_error":{"time":$n,"error":"redact-this-private-diagnostic"}}}
DETAIL
        ;;
    *) touch "$WORK/unexpected"; exit 1 ;;
esac
SH
chmod +x "$WORK/docker" "$WORK/sleep"
for CASE in valid stale future old_cleanup repeated replaced duplicate unavailable missing remote; do
    export CASE
    [[ "$CASE" != remote ]] || export DOCKER_HOST=ssh://example.invalid
    rm -f "$WORK/second"
    date +%s > "$WORK/now"
    status=0
    bash "$CHECK" > "$WORK/output" 2> "$WORK/error" || status=$?
    [[ ! -e "$WORK/unexpected" ]]
    if grep -Eq 'redact-this-private|aaaaaaaaaaaa|bbbbbbbbbbbb' "$WORK/output" "$WORK/error"; then
        echo "Sensitive diagnostic leaked in $CASE" >&2
        exit 1
    fi
    case "$CASE" in
        valid)
            [[ $status == 0 ]]
            jq -e '.evidence_complete and .capacity_advanced and .change.unread_bytes == 0 and
                .samples[0].free_mib.logs == 1045 and .samples[0].free_mib.backups == 2045 and
                .samples[0].image_state == "failed" and .samples[0].capacity.collection.unread_bytes == 17 and
                .samples[0].capacity.diagnostics.rotation_failures == 2 and
                .samples[0].capacity.cleanup.reason_counts == {"writer_open":1}' "$WORK/output" >/dev/null ;;
        duplicate|replaced)
            [[ $status == 1 && ! -s "$WORK/output" ]] ;;
        *)
            [[ $status == 2 ]]
            jq -e '.evidence_complete == false' "$WORK/output" >/dev/null ;;
    esac
done
echo 'ok: two-sample Compose inspection, redaction and incomplete evidence'
