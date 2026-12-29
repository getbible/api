#!/usr/bin/env bash
# Run before the Docker test, on the same ephemeral runner. No package,
# workflow artifact, layer or cache ever receives a private Git checkout.
set -Eeuo pipefail
umask 077
: "${RUNNER_TEMP:?}"
[[ "${GB_CI_DISPOSABLE_HOST:-}" == 1 ]]
repo="$PWD"
work="$(mktemp -d)"
out="$RUNNER_TEMP/getbible-input"
mkdir -m 700 "$out"
exec 3>&1 >"$work/private.log" 2>&1
trap 'printf "Private Git fixture failed at line %s (exit %s).\n" "$LINENO" "$?" >&3' ERR
export GIT_TERMINAL_PROMPT=0
trap 'rm -rf -- "$work"' EXIT
cd "$work"
# Resolve public metadata with the runner token before Git or Docker.
# Anonymous requests share a quota with unrelated hosted jobs.
metadata() {
    printf 'Authorization: Bearer %s\n' "${GH_TOKEN:?}" |
        curl --header @- --retry 3 --retry-all-errors --max-time 20 -fsS "https://api.github.com/$1" -o "$2"
}
metadata meta github.json
for repo_name in rustfs cli; do
    metadata "repos/rustfs/$repo_name/releases/latest" "$out/$repo_name.json"
done
unset GH_TOKEN
jq -er '.ssh_keys[] | "github.com " + .' github.json > "$HOME/.ssh/known_hosts"
sparse() {
    local name=$1 path
    shift
    printf 'Checking out selected paths from %s.\n' "$name" >&3
    git clone --quiet --depth=1 --no-checkout --filter=blob:none --no-tags --single-branch \
        "git@github.com:getbible/$name.git" "$name"
    printf '/%s\n' "$@" | git -C "$name" sparse-checkout set --no-cone --stdin
    git -C "$name" checkout --quiet
    # Git succeeds even if a sparse path does not exist on this branch.
    for path in "$@"; do
        if [[ ! -s "$name/$path" || -L "$name/$path" ]]; then
            printf 'Missing or invalid fixture in %s at %s.\n' "$name" "$path" >&3
            return 1
        fi
    done
}

# Cycle all 18 translation/book pairs, using the same inputs on retries and
# on both sides of the upgrade. Only one book is needed for full-text search.
books=(1 19 23 40 43 66)
refs=(Ge Ps Is Mt Jn Rev)
translations=(kjv aov wb)
run=$((GITHUB_RUN_NUMBER - 1))
idx=$((run % 6))
book=${books[idx]}
code=${translations[(run + run / 6) % 3]}
jq -n --argjson book "$book" --arg translation "$code" --arg reference "${refs[idx]}1:1" \
    '{book:$book,translation:$translation,reference:$reference}' > "$out/selection.json"
for v in v2 v3; do
    printf 'Fetching one book via private Git for %s.\n' "$v" >&3
    sparse "${v}_scripture" "$code/books.json" "$code/$book.json" "$code/$book/1.json"
    src="${v}_scripture/$code"
    dest="$out/corpus/$v"
    mkdir -p "$dest/$code/$book"
    cp -R "$repo/tests/python/fixtures/repository/v2/." "$dest/"
    sha1sum "$dest/test/1/1.json" | cut -d' ' -f1 > "$dest/test/1/1.sha"
    cp "$src/$book.json" "$dest/$code/"
    cp "$src/$book/1.json" "$dest/$code/$book/"
    # Scope the independent index to the same single book as the search corpus.
    jq -e --arg b "$book" 'select(.[$b] != null) | {($b):.[$b]}' "$src/books.json" > "$dest/$code/books.json"
    jq -e --slurpfile volume "$src/$book.json" \
        '{translation,abbreviation,lang,language,direction,encoding,books:$volume}' \
        "$src/$book/1.json" > "$dest/$code.json"
    # Fail before deployment if the search fixture spans the wrong book.
    jq -e --arg book "$book" '(.books | length) == 1 and
        ((.books[0].nr // .books[0].book_nr) | tostring) == $book' "$dest/$code.json" >/dev/null
done
sparse bookmarks v1/index.json v1/topics.json "v1/verses/$book/1.json"
sparse commentaries v1/commentaries.json v1/abbott/metadata.json
sparse dictionaries v1/dictionaries.json v1/abbottsmith/metadata.json
for source in bookmarks commentaries dictionaries; do
    mkdir -p "$out/corpus/$source"
    cp -R "$source/v1" "$out/corpus/$source/"
done
printf 'Prepared matching single-book inputs, bookmarks and study resources from five Git repositories.\n' >&3
