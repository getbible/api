#!/usr/bin/env bash
# RustFS queue and historical import controls. No retention or reset commands.

[[ -n "${GB_LOGS_LOADED:-}" ]] && return 0
GB_LOGS_LOADED=1

logs_ensure_endpoint_dir() {
    local domain="$1" dir
    dir="$(ep_log_dir "$domain")"
    gb_ensure_dir "$GB_LOG" 0755
    gb_ensure_dir "$dir" 0755
    gb_ensure_dir "$dir/archive" 0755
}

logs_environment() {
    local key value staged alerts invalid=false
    staged="$(gb_tmpdir)/shipper.env" || return 1
    alerts="$(gb_tmpdir)/alerts.env" || return 1
    : > "$staged" || return 1
    : > "$alerts" || return 1
    while IFS= read -r key; do
        case "$key" in RUSTFS_*|ALERT_*) ;; *) continue ;; esac
        value="$(gb_global "$key")" || return 1
        if ! gb_setting_validate "$key" "$value"; then
            [[ "$key" == RUSTFS_* ]] || return 1
            invalid=true
            continue
        fi
        printf 'GETBIBLE_%s=%s\n' "$key" "$value" >> "$staged" || return 1
        if [[ "$key" == ALERT_* ]]; then
            printf 'GETBIBLE_%s=%s\n' "$key" "$value" >> "$alerts" || return 1
        fi
    done < <(gb_environment_keys)
    if [[ "$invalid" == true ]]; then
        # Never partially apply a bad destination, key, TLS or pacing policy.
        gb_warn 'RustFS settings invalid. Keeping the local queue and operational alerts active.'
        cat "$alerts" > "$staged" || return 1
    fi
    gb_install_file "$alerts" "$GB_RUN/alerts.env" 0600 || return 1
    gb_install_file "$staged" "$GB_RUN/shipper.env" 0600
}

logs_delivery() {
    gb_require_root || return 1
    local action="$1"
    shift
    case "$action" in
        backfill)
            [[ $# -le 1 ]] || gb_die "logs backfill [start|status|stop]"
            case "${1:-status}" in
                start|stop)
                    sd_available || gb_die "The import requires systemd."
                    if [[ "$GB_DRY_RUN" == true ]]; then gb_log "Would $1 the historical import."; return 0; fi
                    if [[ "$1" == start ]]; then
                        printf 'After full RustFS acknowledgement the importer removes the exported logs and old traffic database.\n'
                    fi
                    "$GB_SYSTEMCTL" "$1" --no-block getbible-backfill.service || return 1
                    printf 'Submitted %s request. Check getbible logs backfill status for progress.\n' "$1"
                    tg_notify info 'RustFS historical import' "Requested $1. Check getbible logs status."
                    return ;;
                status) action=status; set -- ;;
                *) gb_die 'logs backfill [start|status|stop]' ;;
            esac ;;
        check)
            if [[ "$GB_DRY_RUN" == true ]]; then gb_log "Would write a RustFS probe."; return 0; fi ;;
    esac
    [[ $# == 0 || ( $# == 1 && "$1" == --json ) ]] || gb_die 'logs status|check [--json]'
    "$GB_PYTHON" "$GB_TOOLS/getbible-shipper" "$action" --settings "$GB_RUN/shipper.env" --state "$GB_VAR/shipper" "$@"
}

logs_archives() {
    local dir
    gb_valid_domain "$1" || gb_die 'Expected a valid domain'
    dir="$(ep_log_dir "$1")"
    [[ -d "$dir/archive" && ! -L "$dir" && ! -L "$dir/archive" ]] || { printf 'No local archives for this domain.\n'; return 0; }
    find "$dir/archive" -maxdepth 1 -type f -name '*.log-rustfs-*.spool' -printf 'Live queue  %f  %s bytes\n' \
        -o -type f ! -name '*.log-rustfs-*.spool' -printf 'Retained  %f  %s bytes\n'
}

logs_tail() {
    local file="$1" lines="$2"
    [[ "$lines" =~ ^[1-9][0-9]{0,4}$ ]] || gb_die 'Expected 1 to 99999 lines'
    [[ -f "$file" && ! -L "$file" ]] || { printf 'No active buffer for this source.\n'; return 0; }
    tail -n "$lines" -- "$file" | "$GB_PYTHON" "$GB_TOOLS/getbible-shipper" redact
}

capacity_cli() {
    [[ $# == 0 || ( $# == 1 && "$1" == --json ) ]] || { gb_warn 'capacity [--json]'; return 1; }
    "$GB_PYTHON" "$GB_TOOLS/getbible-capacity" --snapshot "$GB_VAR/shipper/capacity.json" \
        --config "$GB_GLOBAL_CONF" --environment "$GB_ENVIRONMENT_CONF" "$@"
}
