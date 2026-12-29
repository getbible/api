#!/usr/bin/env bash
# Local input for the disposable Docker test. No private checkout or credentials.
set -Eeuo pipefail
umask 077
: "${RUNNER_TEMP:?}"
[[ "${GB_CI_DISPOSABLE_HOST:-}" == 1 ]]
fixture="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/../python/fixtures/repository/v2" && pwd -P)"
out="$RUNNER_TEMP/getbible-input"
mkdir -m 700 "$out"
printf '%s\n' '{"book":1,"translation":"sample","reference":"Ge1:1"}' > "$out/selection.json"

# Leave test as the default for aliases. Exercise explicit translation selection
# and the same single-book search index layout as the private Git job.
for version in v2 v3; do
    dest="$out/corpus/$version"
    mkdir -p "$dest/sample/1"
    cp -R "$fixture/." "$dest/"
    sha1sum "$dest/test/1/1.json" | cut -d' ' -f1 > "$dest/test/1/1.sha"
    jq '.abbreviation = "sample" | .books = [.books[0]]' "$fixture/test.json" > "$dest/sample.json"
    jq '.books[0]' "$dest/sample.json" > "$dest/sample/1.json"
    jq '{"1": (.["1"] | .abbreviation = "sample")}' "$fixture/test/books.json" > "$dest/sample/books.json"
    jq '.abbreviation = "sample"' "$fixture/test/1/1.json" > "$dest/sample/1/1.json"
done

bookmarks="$out/corpus/bookmarks/v1"
mkdir -p "$bookmarks/verses/1"
printf '%s\n' '{"schema_version":1,"topics":"topics.json"}' > "$bookmarks/index.json"
cat > "$bookmarks/topics.json" <<'JSON'
{"schema_version":1,"topics":[{"id":"test","name":"Example","color":"black","aliases":[],"default":true,"verses":1}]}
JSON
printf '%s\n' '{"schema_version":1,"book":1,"chapter":1,"verses":{"1":["test"]}}' > "$bookmarks/verses/1/1.json"

for service in dictionaries commentaries; do
    dest="$out/corpus/$service/v1"
    mkdir -p "$dest/sample"
    cat > "$dest/$service.json" <<JSON
{"schema":"getbible-$service-catalog-v1","version":1,"module_count":1,"$service":[{"id":"sample","entry_count":1}]}
JSON
    cat > "$dest/sample/metadata.json" <<JSON
{"schema":"getbible-${service%ies}y-metadata-v1","id":"sample","entry_count":1}
JSON
done
printf 'Prepared synthetic v2/v3 inputs, bookmarks and study resources from the local fixture.\n'
