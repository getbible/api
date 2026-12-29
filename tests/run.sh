#!/usr/bin/env bash
# The test suite. Lint, Python unit tests and sandboxed CLI tests always run;
# integration tests (real nginx and gunicorn) run with --all when nginx is
# installed and the caller is root.
set -Eeuo pipefail
ROOT="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.." && pwd -P)"
cd "$ROOT"
ALL=false
[[ "${1:-}" == --all ]] && ALL=true
FAILED=0
step() { printf '\n== %s ==\n' "$*"; }
fail() { printf 'FAILED: %s\n' "$*"; FAILED=$((FAILED + 1)); }

step "syntax"
for f in getbible.sh docker/*.sh src/lib/*.sh src/types/*/type.sh src/bin/getbible-sync src/bin/getbible-notify src/bin/getbible-runtime-retire tests/run.sh tools/update-encoder.sh tests/cli/*.sh tests/integration/*.sh; do
    bash -n "$f" || fail "bash -n $f"
done
python3 -m py_compile src/bin/getbible-render src/bin/getbible-tokens src/bin/getbible-export-tree src/bin/getbible-shipper src/bin/getbible-log-deps src/bin/getbible-cloudflare src/bin/getbible-identities src/bin/getbible-resources || fail "py_compile tools"
find src/apps -name '*.py' -not -path '*/build/*' -print0 | xargs -0 python3 -m py_compile || fail "py_compile apps"

step "shellcheck"
if command -v shellcheck >/dev/null; then
    shellcheck -x -s bash getbible.sh docker/*.sh src/lib/*.sh src/types/*/type.sh src/bin/getbible-sync src/bin/getbible-notify src/bin/getbible-runtime-retire tests/run.sh tools/update-encoder.sh tests/cli/*.sh tests/integration/*.sh || fail "shellcheck"
else
    if [[ "${CI:-false}" == true ]]; then fail "shellcheck is required in CI"; else echo "shellcheck not installed; skipped"; fi
fi

step "runtime kinds carry every required file"
# An implementation directory is src/apps/<kind> or src/apps/<kind>-<version>;
# its manifest names the kind and the Python package.
for manifest in src/apps/*/manifest.conf; do
    dir="$(basename "$(dirname "$manifest")")"
    kind="$(sed -n 's/^KIND=//p' "$manifest")"
    package="$(sed -n 's/^PACKAGE=//p' "$manifest")"
    [[ "$dir" == "$kind" || "$dir" == "$kind"-v[0-9]* ]] || fail "src/apps/$dir must be named after its kind ($kind), optionally with -vN"
    [[ -n "$package" ]] || fail "$manifest declares no PACKAGE"
    for required in pyproject.toml requirements.txt manifest.conf openapi.json.tmpl docs.html.tmpl "$package/app.py" "$package/config.py" "$package/wsgi.py" "$package/check.py"; do
        [[ -e "src/apps/$dir/$required" ]] || fail "src/apps/$dir/$required is missing"
    done
    [[ -e "tests/python/test_${dir//-/_}_app.py" ]] || fail "tests/python/test_${dir//-/_}_app.py is missing"
done
echo "ok"

step "the repository icons every domain serves by default"
for icon in icon-96.png icon-180.png icon-230.png logo.png social.png; do
    [[ -s "img/$icon" ]] || fail "img/$icon is missing"
done
echo "ok"

step "python unit tests"
VENV="${GB_TEST_VENV:-$ROOT/.venv-test}"
if [[ ! -x "$VENV/bin/python" ]]; then
    echo "creating $VENV"
    python3 -m venv "$VENV"
    "$VENV/bin/python" -m pip install --quiet --upgrade pip
fi
if [[ "$("$VENV/bin/python" -c 'import sys; print(sys.version_info[:2])')" != "$(python3 -c 'import sys; print(sys.version_info[:2])')" ]]; then
    printf 'The test virtual environment uses another Python version; choose a fresh GB_TEST_VENV.\n' >&2
    exit 1
fi
# Install both kinds on every invocation: cached virtual environments must
# follow changes to the pinned dependencies instead of silently staying stale.
MCP_REQUIREMENTS=src/apps/mcp/requirements.txt
if [[ -n "${GB_TEST_MCP_WHEEL:-}" ]]; then
    # A release candidate may verify an explicitly supplied local wheel before
    # publication. Production/native/image requirements always remain PyPI pins.
    [[ "$GB_TEST_MCP_WHEEL" == /*.whl && -f "$GB_TEST_MCP_WHEEL" ]] || { echo 'GB_TEST_MCP_WHEEL must be an absolute wheel path' >&2; exit 1; }
    MCP_REQUIREMENTS="$(mktemp)"
    sed '/^getbible-mcp==/d' src/apps/mcp/requirements.txt > "$MCP_REQUIREMENTS"
    "$VENV/bin/python" -m pip install --quiet --no-deps "$GB_TEST_MCP_WHEEL"
fi
"$VENV/bin/python" -m pip install --quiet --only-binary=:all: --no-deps --require-hashes --requirement src/apps/telemetry/requirements.txt
"$VENV/bin/python" -m pip install --quiet --only-binary=:all: "duckdb==2.0.1"
"$VENV/bin/python" -m pip install --quiet "boto3>=1.34,<2" --requirement src/apps/query/requirements.txt --requirement src/apps/search/requirements.txt --requirement "$MCP_REQUIREMENTS"
[[ "$MCP_REQUIREMENTS" == src/apps/mcp/requirements.txt ]] || rm -f "$MCP_REQUIREMENTS"
"$VENV/bin/python" -m pip install --quiet --no-deps --force-reinstall src/apps/common src/apps/query src/apps/search src/apps/mcp
"$VENV/bin/python" -m pip check || fail "python dependency compatibility"
rm -rf src/apps/*/build src/apps/*/*.egg-info
"$VENV/bin/python" -m unittest discover -s tests/python -t . -v 2>&1 | tail -50 || fail "python unit tests"

step "read-only Parquet tools"
"$VENV/bin/python" -m unittest discover -s tools -p 'test_*.py' -v || fail "query tools"

step "command line tests (sandbox prefix)"
for script in tests/cli/test_*.sh; do
    bash "$script" || fail "cli tests: $script"
done

if [[ "$ALL" == true ]]; then
    step "integration"
    if command -v nginx >/dev/null && [[ "$(id -u)" -eq 0 ]]; then
        bash tests/integration/static.sh || fail "integration static"
        bash tests/integration/runtime.sh || fail "integration runtime"
        bash tests/integration/runtime_rollback.sh || fail "integration runtime rollback"
        bash tests/integration/deploy_keys.sh || fail "integration SSH deploy keys"
        bash tests/integration/external_proxy.sh || fail "integration external proxy"
        bash tests/integration/mcp.sh || fail "integration MCP domain"
    else
        fail "--all requires nginx and root; integration tests were not run"
    fi
fi

printf '\n'
if (( FAILED == 0 )); then
    echo "ALL TESTS PASSED"
else
    echo "$FAILED test group(s) failed"
    exit 1
fi
