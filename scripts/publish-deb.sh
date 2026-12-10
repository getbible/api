#!/usr/bin/env bash
# Upload only when the suite does not already contain this version. A retry
# also verifies suites already published before an interruption.
set -euo pipefail
deb=$(realpath "${1:?Pass the tested DEB}")
: "${VDM_PACKAGES_URL:?}" "${VDM_PACKAGES_USER:?}" "${VDM_PACKAGES_TOKEN:?}"
[[ "$VDM_PACKAGES_URL" =~ ^https://[^/?#@[:space:]]+/?$ ]] || { echo 'Expected an HTTPS registry origin.' >&2; exit 1; }
version=$(<VERSION)
[[ "$(dpkg-deb -f "$deb" Package)" == getbible-api ]]
[[ "$(dpkg-deb -f "$deb" Version)" == "$version" ]]
[[ "$(dpkg-deb -f "$deb" Architecture)" == all ]]
filename="getbible-api_${version}_all.deb"
[[ "${deb##*/}" == "$filename" ]]

served="${RUNNER_TEMP:?}/$filename"
request=(curl --proto '=https' --silent --show-error --connect-timeout 15 --max-time 180)
for suite in noble resolute; do
    pool="${VDM_PACKAGES_URL%/}/api/packages/getBible/debian/pool/$suite/main"
    url="$pool/$filename"
    status=$("${request[@]}" --output "$served" --write-out '%{http_code}' "$url")
    case "$status" in
        200) ;;
        404)
            status=$("${request[@]}" --user "$VDM_PACKAGES_USER:$VDM_PACKAGES_TOKEN" \
                --upload-file "$deb" --output /dev/null --write-out '%{http_code}' "$pool/upload")
            case "$status" in
                201|409) ;; # A concurrent identical upload is safe once compared.
                *) echo "VDM upload to $suite failed with HTTP $status." >&2; exit 1 ;;
            esac
            "${request[@]}" --fail --retry 3 --output "$served" "$url"
            ;;
        *) echo "VDM lookup in $suite failed with HTTP $status." >&2; exit 1 ;;
    esac
    cmp -- "$deb" "$served" || { echo "VDM serves different bytes for $url." >&2; exit 1; }
    digest=$(sha256sum "$served" | cut -d ' ' -f 1)
    printf '%s all · [%s](%s) · SHA-256 %s\n\n' \
        "$suite" "$filename" "$url" "$digest" >> "$GITHUB_STEP_SUMMARY"
done
printf 'path=%s\nsha256=%s\n' "$served" "$digest" >> "$GITHUB_OUTPUT"
printf 'Release %s · commit %s · [workflow run](%s/%s/actions/runs/%s)\n' \
    "$version" "$GITHUB_SHA" "$GITHUB_SERVER_URL" "$GITHUB_REPOSITORY" "$GITHUB_RUN_ID" >> "$GITHUB_STEP_SUMMARY"
