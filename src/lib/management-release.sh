#!/usr/bin/env bash
# Immutable management code, bounded activation and compatible recovery.
[[ -n "${GB_MANAGEMENT_RELEASE_LOADED:-}" ]] && return 0
GB_MANAGEMENT_RELEASE_LOADED=1

management_release_root() { printf '%s/management\n' "$GB_OPT"; }
management_release() { "$GB_PYTHON" "$GB_TOOLS/getbible-management-release" "$@" --root "$(management_release_root)"; }
management_release_manifest() { management_release manifest --source "$GB_REPO_DIR"; }

# Retire only manager-owned 3.x control files. The prior DB, sidecars, any
# migration backups and all producer files are inputs to the offline importer.
# Docker runs this before PID 1, so remove persisted enable links explicitly.
infrastructure_retire_v3() {
    local unit file link previous
    [[ "$GB_DRY_RUN" != true ]] || return 0
    for unit in getbible-logrotate.timer getbible-logrotate.service getbible-telemetry.service getbible-dashboard.service getbible-admin.service; do
        file="$GB_SYSTEMD/$unit"
        if [[ -e "$file" || -L "$file" ]]; then
            if sd_available; then
                "$GB_SYSTEMCTL" stop "$unit" || return 1
                "$GB_SYSTEMCTL" disable "$unit" || return 1
            fi
            rm -f -- "$file" || return 1
            gb_ledger_forget "$file" || return 1
        fi
        for link in "$GB_SYSTEMD"/*.wants/"$unit" "$GB_SYSTEMD"/*.requires/"$unit"; do
            [[ -L "$link" ]] || continue
            rm -f -- "$link" || return 1
        done
    done
    for file in getbible-telemetry getbible-dashboard getbible-admin-broker getbible-analytics getbible-logrotate-hook; do
        rm -f -- "$GB_LIBEXEC/$file" || return 1
    done
    link="$GB_NGINX/sites-enabled/getbible-dashboard.conf"
    [[ -L "$link" || -e "$link" ]] || return 0
    if [[ ! -L "$link" || "$(readlink -m -- "$link")" != "$GB_NGINX/sites-available/getbible-dashboard.conf" ]]; then
        gb_warn "Unexpected dashboard site at $link. Inspect the operator-owned route before continuing."
        return 1
    fi
    previous="$(readlink -- "$link")" || return 1
    rm -f -- "$link" || return 1
    if [[ "${GB_CONTAINER_BOOTSTRAP:-false}" != true ]] && sd_is_active nginx.service; then
        if ! nginx_test || ! nginx_reload; then
            ln -s -- "$previous" "$link" || return 1
            nginx_test && nginx_reload || gb_warn 'Could not restore nginx configuration after route retirement.'
            return 1
        fi
    fi
}

management_release_prepare() {
    local current phase
    GB_MANAGEMENT_CODE_CHANGED=false
    GB_MANAGEMENT_ACTIVATED=false
    GB_MANAGEMENT_CANDIDATE=""
    [[ "$GB_DRY_RUN" != true ]] || { GB_MANAGEMENT_TEMPLATES="$GB_SRC/systemd"; return 0; }
    management_release recover --systemd "$GB_SYSTEMD" || return 1
    current="$(management_release current)" || return 1
    # On later image replacements, restore the compatible generation before
    # applying the image. A 3.x generation may never start its collector again.
    if [[ "${GB_CONTAINER_BOOTSTRAP:-false}" == true && -n "$current" ]] \
        && management_release validate --candidate "$current" >/dev/null 2>&1; then
        GB_MANAGEMENT_CANDIDATE="$current"
    else
        GB_MANAGEMENT_CANDIDATE="$(management_release stage --source "$GB_REPO_DIR")" || return 1
    fi
    GB_MANAGEMENT_TEMPLATES="$GB_MANAGEMENT_CANDIDATE/templates"
    [[ "$current" == "$GB_MANAGEMENT_CANDIDATE" ]] || GB_MANAGEMENT_CODE_CHANGED=true
    phase="$(management_release status | "$GB_PYTHON" -c 'import json,sys; print(json.load(sys.stdin).get("phase", "pending"))')" || return 1
    [[ "$phase" == current && "${GB_MANAGEMENT_FORCE:-false}" != true ]] || GB_MANAGEMENT_CODE_CHANGED=true
}

management_release_activate() {
    local helper target temporary
    [[ "$GB_DRY_RUN" != true ]] || return 0
    management_release select --candidate "$GB_MANAGEMENT_CANDIDATE" --systemd "$GB_SYSTEMD" >/dev/null || return 1
    GB_MANAGEMENT_ACTIVATED=true
    # These small launcher links are replaced atomically. The launchers resolve
    # their real path before imports, so old processes keep their own packages.
    for helper in getbible-shipper getbible-capacity getbible-runtime-control getbible-adapt getbible-resources getbible-storage-guard; do
        target="$(management_release_root)/current/bin/$helper"
        temporary="$(mktemp "$GB_LIBEXEC/.management-link.XXXXXXXX")" || return 1
        rm -f -- "$temporary" || return 1
        if ! ln -s -- "$target" "$temporary" || ! mv -fT -- "$temporary" "$GB_LIBEXEC/$helper"; then
            rm -f -- "$temporary"
            return 1
        fi
    done
    # Fresh installations retain the historical inspection path. Existing
    # package directories stay untouched for pre-adoption processes.
    if [[ ! -e "$GB_LIBEXEC/apps" && ! -L "$GB_LIBEXEC/apps" ]]; then
        ln -s -- "$(management_release_root)/current/apps" "$GB_LIBEXEC/apps" || return 1
    fi
}

management_release_recover() {
    local shipper="$1"
    [[ "$GB_DRY_RUN" != true && "${GB_MANAGEMENT_ACTIVATED:-false}" == true && "${GB_MANAGEMENT_CODE_CHANGED:-false}" == true ]] || return 0
    if ! management_release rollback --systemd "$GB_SYSTEMD"; then
        gb_warn 'No compatible CLI management release available for rollback. Public API generations and history were retained. Retry the update.'
        return 1
    fi
    sd_daemon_reload || return 1
    infrastructure_environment --install || return 1
    [[ "$shipper" != true ]] || sd_restart getbible-shipper.service || return 1
}

infrastructure_install() {
    local unit stage python unit_python template before after shipper_active=false
    GB_SHIPPER_START_FAILED=false
    # Docker ships the verified codec in the image. Never fetch dependencies
    # on image startup, during a sandbox render or in an API worker.
    if [[ -z "$GB_PREFIX" && "$GB_DRY_RUN" != true ]] && ! gb_is_docker; then
        /usr/bin/python3 -IB "$GB_TOOLS/getbible-log-deps" install || return 1
    fi
    gb_ensure_dir "$GB_VAR/shipper" 0700 || return 1
    gb_ensure_dir "$GB_VAR/shipper-backfill" 0700 || return 1
    gb_ensure_dir "$GB_VAR/storage" 02770 "root:$GB_READERS_GROUP" || return 1
    gb_ensure_dir "$GB_LOG/management" 0750 || return 1
    gb_ensure_dir "$GB_LOG/management/app" 0750 || return 1
    gb_ensure_dir "$GB_LIBEXEC" 0755 || return 1
    management_release_prepare || return 1
    if sd_is_active getbible-shipper.service; then shipper_active=true; fi
    before="$(infrastructure_shipper_fingerprint)" || return 1
    infrastructure_environment --install || return 1
    after="$(infrastructure_shipper_fingerprint)" || return 1
    stage="$(gb_tmpdir)/infrastructure-units"
    rm -rf -- "$stage" || return 1
    gb_ensure_dir "$stage" 0755 || return 1
    python="$(command -v "$GB_PYTHON")" || return 1
    # Render everything before selecting code or touching installed units.
    for unit in getbible-prepare.service getbible-shipper.service getbible-backfill.service getbible-adapt.service getbible-adapt.timer getbible-storage.service getbible-storage.timer getbible-alert@.service; do
        template="$GB_MANAGEMENT_TEMPLATES/$unit.tmpl"
        [[ -f "$template" ]] || template="$GB_SRC/systemd/$unit.tmpl"
        unit_python="$python"
        # Only the two log units need the distribution's boto3 and PyArrow ABI.
        case "$unit" in
            getbible-shipper.service|getbible-backfill.service) unit_python=/usr/bin/python3 ;;
        esac
        gb_render "$template" "$stage/$unit" \
            "PYTHON=$unit_python" "PREFIX=$GB_PREFIX" "ETC=$GB_ETC" "VAR=$GB_VAR" "LOG=$GB_LOG" "RUN=$GB_RUN" \
            "OPT=$GB_OPT" "SRV=$GB_SRV" "CACHE=$GB_CACHE" "LIBEXEC=$GB_LIBEXEC" "MANAGER=$GB_SELF" \
            "MANAGEMENT_RELEASE=${GB_MANAGEMENT_CANDIDATE:-$GB_LIBEXEC}" \
            "SYSTEMCTL=$GB_SYSTEMCTL" "NGINX_USER=$GB_NGINX_USER" "NOTIFY_GROUP=$GB_NOTIFY_GROUP" "READERS_GROUP=$GB_READERS_GROUP" || return 1
    done
    infrastructure_retire_v3 || return 1
    management_release_activate || return 1
    for unit in "$stage/"*; do sd_install_unit "$unit" "$(basename -- "$unit")" || return 1; done
    if gb_is_docker; then
        unit=getbible-image-update.service
        gb_render "$GB_SRC/systemd/$unit.tmpl" "$stage/$unit" "MANAGER=$GB_SELF" || return 1
        sd_install_unit "$stage/$unit" "$unit" || return 1
        sd_enable "$unit" || return 1
    fi
    sd_daemon_reload || return 1
    infrastructure_storage_initial_sample || return 1
    if sd_available && [[ "$GB_DRY_RUN" != true ]]; then
        "$GB_SYSTEMCTL" reset-failed getbible-shipper.service || return 1
    fi
    sd_enable --now getbible-adapt.timer getbible-storage.timer || return 1
    # Backfill is an explicit, independently controlled operation. The live
    # shipper is the only archive worker that starts with this installation.
    if ! sd_enable --now getbible-shipper.service; then
        GB_SHIPPER_START_FAILED=true
    elif [[ "$shipper_active" == true && ( "$before" != "$after" || "$GB_MANAGEMENT_CODE_CHANGED" == true ) ]]; then
        sd_restart getbible-shipper.service || GB_SHIPPER_START_FAILED=true
    fi
    if [[ "$GB_SHIPPER_START_FAILED" == true ]]; then
        gb_warn 'Live log shipping could not start. Public API services are independent. Inspect getbible-shipper.service and available spool space.'
    fi
}

infrastructure_update() {
    local shipper_active=false
    if sd_is_active getbible-shipper.service; then shipper_active=true; fi
    if ! infrastructure_install; then
        management_release_recover "$shipper_active" || true
        return 1
    fi
    [[ "$GB_DRY_RUN" != true ]] || return 0
    if [[ "$GB_SHIPPER_START_FAILED" == true ]]; then
        management_release finish --status degraded --detail 'Live shipping unavailable. Public API upgrades remain independent.' || return 1
        management_release_recover "$shipper_active" || true
        return 1
    fi
    management_release finish --status current
}
