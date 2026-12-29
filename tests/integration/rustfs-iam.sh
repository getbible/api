#!/usr/bin/env bash
# Sourced by the disposable integration test. Use a single private bucket
# with disjoint permissions for the API writer and the off-host reader.
rustfs_admin() {
    HOME="$TEST_ROOT" XDG_CONFIG_HOME="$TEST_ROOT/config" "$TEST_ROOT/rc" --quiet "$@"
}

rustfs_accounts() {
    local writer reader role user secret
    writer="$(openssl rand -hex 8)"
    reader="$(openssl rand -hex 8)"
    rustfs_admin alias set ci "$S3_URL" "$RUSTFS_ACCESS_KEY" "$RUSTFS_SECRET_KEY"
    rustfs_admin bucket create "ci/$S3_BUCKET"
    cat > "$TEST_ROOT/write.json" <<EOF
{"Version":"2012-10-17","Statement":[
  {"Effect":"Allow","Action":["s3:PutObject"],"Resource":["arn:aws:s3:::$S3_BUCKET/$S3_PREFIX/*"]}
]}
EOF
    cat > "$TEST_ROOT/read.json" <<EOF
{"Version":"2012-10-17","Statement":[
  {"Effect":"Allow","Action":["s3:ListBucket"],"Resource":["arn:aws:s3:::$S3_BUCKET"]},
  {"Effect":"Allow","Action":["s3:GetObject"],"Resource":["arn:aws:s3:::$S3_BUCKET/$S3_PREFIX/*"]}
]}
EOF
    for role in write read; do
        user="$writer"
        if [[ "$role" == read ]]; then user="$reader"; fi
        secret="$(openssl rand -hex 20)"
        printf '%s' "$user" > "$TEST_ROOT/$role.key"
        printf '%s' "$secret" > "$TEST_ROOT/$role.secret"
        rustfs_admin admin user add ci "$user" --secret-file "$TEST_ROOT/$role.secret"
        rustfs_admin admin policy create ci "origin-$role" "$TEST_ROOT/$role.json"
        rustfs_admin admin policy attach ci "origin-$role" --user "$user"
    done
}
