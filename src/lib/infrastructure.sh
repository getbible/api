#!/usr/bin/env bash
# Effective service settings, CLI credential entry and storage accounting.
[[ -n "${GB_INFRASTRUCTURE_LOADED:-}" ]] && return 0
GB_INFRASTRUCTURE_LOADED=1
# shellcheck source=management-release.sh
source "$GB_LIB/management-release.sh"

infrastructure_shipper_fingerprint() {
    if [[ -f "$GB_RUN/shipper.env" ]]; then gb_sha256_file "$GB_RUN/shipper.env"; else printf 'missing\n'; fi
}

# A separate lock allows a systemd boot prerequisite to run while the manager
# holds its deployment lock. Release it before invoking any service action.
infrastructure_environment() (
    local lock_fd file complete=true before after
    gb_ensure_dir "$GB_RUN" 0755 || return 1
    exec {lock_fd}>"$GB_RUN/effective-settings.lock" || return 1
    flock "$lock_fd" || return 1
    if [[ "${1:-}" == --if-missing ]]; then
        for file in shipper.env alerts.env adaptive.env storage.env telegram.conf; do
            [[ -f "$GB_RUN/$file" ]] || complete=false
        done
        [[ "$complete" != true ]] || return 0
    fi
    before="$(infrastructure_shipper_fingerprint)" || return 1
    infrastructure_environment_write || return 1
    after="$(infrastructure_shipper_fingerprint)" || return 1
    flock -u "$lock_fd" || return 1
    if [[ -z "${1:-}" && "$before" != "$after" && "${GB_CONTAINER_BOOTSTRAP:-false}" != true && "$GB_DRY_RUN" != true ]] \
        && sd_is_active getbible-shipper.service; then
        sd_restart getbible-shipper.service || return 1
    fi
)

infrastructure_prepare() {
    infrastructure_environment --if-missing
}

infrastructure_environment_write() {
    local key stage telegram value
    logs_environment || return 1
    stage="$(gb_tmpdir)/adaptive.env"
    : > "$stage" || return 1
    while IFS= read -r key; do
        case "$key" in
            ADAPTIVE_*|MEMORY_BUDGET) ;;
            QUERY_*|SEARCH_*)
                # Only forward explicit overrides. Otherwise the controller
                # must respect each endpoint's own worker configuration.
                gb_environment_managed "$GB_GLOBAL_CONF" "$key" || continue ;;
            *) continue ;;
        esac
        value="$(gb_global "$key")" || return 1
        printf 'GETBIBLE_%s=%s\n' "$key" "$value" >> "$stage" || return 1
    done < <(gb_environment_keys)
    printf 'GB_TELEGRAM_CONF=%s/telegram.conf\n' "$GB_RUN" >> "$stage" || return 1
    gb_install_file "$stage" "$GB_RUN/adaptive.env" 0600 || return 1
    printf 'GETBIBLE_STORAGE_MAX_GIB=%s\n' "$(gb_global STORAGE_MAX_GIB 0)" > "$(gb_tmpdir)/storage.env" || return 1
    printf 'GETBIBLE_STORAGE_SCAN_MAX_SECONDS=%s\n' "$(gb_global STORAGE_SCAN_MAX_SECONDS 900)" >> "$(gb_tmpdir)/storage.env" || return 1
    gb_install_file "$(gb_tmpdir)/storage.env" "$GB_RUN/storage.env" 0640 "root:$GB_READERS_GROUP" || return 1
    # Native and container services use the same readable effective snapshot;
    # the original configuration remains root controlled under /etc/getbible.
    telegram="$(gb_tmpdir)/effective-telegram.conf"
    : > "$telegram" || return 1
    for key in TELEGRAM_ENABLED TELEGRAM_BOT_TOKEN TELEGRAM_CHAT_ID TELEGRAM_HOSTNAME; do
        printf '%s=%s\n' "$key" "$(cfg_get "$GB_TELEGRAM_CONF" "$key")" >> "$telegram" || return 1
    done
    gb_install_file "$telegram" "$GB_RUN/telegram.conf" 0640 "root:$GB_NOTIFY_GROUP"
}

infrastructure_storage_initial_sample() {
    local root
    local -a args=(sample --config "$GB_GLOBAL_CONF" --environment "$GB_RUN/storage.env" --state "$GB_VAR/storage")
    [[ "$GB_DRY_RUN" != true ]] || return 0
    if [[ -n "$GB_PREFIX" ]]; then
        for root in "$GB_SRV" "$GB_OPT" "$GB_CACHE" "$GB_PREFIX/var/cache/nginx/getbible" "$GB_LOG" "$GB_VAR" "$GB_BACKUPS" "$GB_WWW" "$GB_ETC"; do
            args+=(--root "$root")
        done
    elif sd_available; then
        # Native systemd enforces the sampler's own finite resource limits.
        if ! sd_start getbible-storage.service; then
            gb_warn 'Initial storage accounting failed. Existing APIs remain available; new budgeted publications wait for a fresh sample.'
        elif [[ "$(gb_global STORAGE_MAX_GIB 0)" != 0 && ! -s "$GB_VAR/storage/usage.json" ]]; then
            gb_warn 'Initial storage accounting is still in progress. The timer resumes the scan; new budgeted publications wait for its first complete sample.'
        fi
        return
    fi
    # Container first boot has no running systemd yet. Start one bounded slice;
    # the independent timer resumes a large scan after boot. Admission refuses
    # publication until the first complete snapshot exists.
    if ! timeout --kill-after=5s 75s prlimit --as=536870912 --cpu=60:65 -- "$GB_PYTHON" "$GB_LIBEXEC/getbible-storage-guard" "${args[@]}" >/dev/null; then
        gb_warn 'Initial storage accounting failed. Existing APIs remain available; new budgeted publications wait for a fresh sample.'
        tg_notify fail 'Initial storage accounting failed' 'Existing APIs remain available. New publications with a storage budget wait for the independent sampler to recover.'
    elif [[ "$(gb_global STORAGE_MAX_GIB 0)" != 0 && ! -s "$GB_VAR/storage/usage.json" ]]; then
        gb_warn 'Initial storage accounting is still in progress. The timer resumes the scan; new budgeted publications wait for its first complete sample.'
    fi
    return 0
}

# Called by ordinary commands only to initialize a missing installation. Boot
# explicitly refreshes effective settings/identities without a DNS/TLS action.
infrastructure_ensure() {
    if [[ ! -f "$GB_SYSTEMD/getbible-prepare.service" || ! -f "$GB_SYSTEMD/getbible-shipper.service" || ! -f "$GB_SYSTEMD/getbible-backfill.service" || ! -f "$GB_SYSTEMD/getbible-storage.timer" || "${GB_CONTAINER_BOOTSTRAP:-false}" == true ]]; then
        infrastructure_install
    else
        infrastructure_environment
    fi
}

# Noninteractive credential forms use stdin so secrets never appear in process
# arguments. The ordinary menu keeps its existing secure password dialogs.
infrastructure_telegram_configure() {
    local token="" chat="" key
    [[ $# == 3 && "$1" == --chat && "$3" == --token-stdin ]] || { gb_warn 'telegram configure --chat CHAT --token-stdin'; return 1; }
    chat="$2"
    [[ "$chat" =~ ^-?[0-9]+$ || "$chat" =~ ^@[A-Za-z0-9_]+$ ]] || { gb_warn 'Invalid Telegram chat identifier.'; return 1; }
    IFS= read -r token || [[ -n "$token" ]] || return 1
    [[ "$token" =~ ^[0-9]+:[A-Za-z0-9_-]+$ ]] || { gb_warn 'Invalid Telegram bot token.'; return 1; }
    for key in TELEGRAM_ENABLED TELEGRAM_BOT_TOKEN TELEGRAM_CHAT_ID; do
        gb_environment_managed "$GB_TELEGRAM_CONF" "$key" && { gb_warn "$key is controlled by the deployment environment."; return 1; }
    done
    cfg_set "$GB_TELEGRAM_CONF" TELEGRAM_BOT_TOKEN "$token" || return 1
    cfg_set "$GB_TELEGRAM_CONF" TELEGRAM_CHAT_ID "$chat" || return 1
    cfg_set "$GB_TELEGRAM_CONF" TELEGRAM_ENABLED true || return 1
    unset token
    tg_install_helper || return 1
    infrastructure_environment || return 1
    tg_notify ok 'Telegram configured' 'Notification delivery settings changed.'
}

infrastructure_cloudflare_token() {
    local token=""
    gb_environment_managed "$GB_CLOUDFLARE_CONF" CLOUDFLARE_API_TOKEN && { gb_warn 'CLOUDFLARE_API_TOKEN is controlled by the deployment environment.'; return 1; }
    IFS= read -r token || [[ -n "$token" ]] || return 1
    [[ "$token" =~ ^[A-Za-z0-9_-]{20,256}$ ]] || { gb_warn 'Invalid Cloudflare API token format.'; return 1; }
    cfg_set "$GB_CLOUDFLARE_CONF" CLOUDFLARE_API_TOKEN "$token" || return 1
    chmod 0600 "$GB_CLOUDFLARE_CONF" || return 1
    unset token
    if ! cf_external_tls; then certs_cloudflare_credentials_write || return 1; fi
    cf_human verify || return 1
    gb_global_set CLOUDFLARE_ENABLED true || return 1
    tg_notify info 'Cloudflare credentials changed' 'The configured API token was updated and verified.'
}
