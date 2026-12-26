"""Check populated native upgrades on the disposable APT acceptance runner."""

import json
import os
from pathlib import Path
import shutil
import sys

from infrastructure import VAR, check, pid, run, sql_rows, upgrade_deployments, wait_for


MANAGER = "/usr/bin/getbible-api"
QUERY = "runtime/query.package.example.test/v2"
SEARCH = "runtime/search.package.example.test/v2"
HISTORY = """SELECT id, endpoint, request_id FROM requests WHERE edge_json IS NOT NULL
             AND endpoint IN ('package.example.test','query.package.example.test','search.package.example.test')
             ORDER BY id"""


def plan():
    report = json.loads(run(MANAGER, "update", "--plan", "--json"))
    return {row["id"]: row for row in report["targets"]}


def request(kind, path):
    host = kind + ".package.example.test"
    body = run("curl", "--noproxy", "*", "--fail", "--silent", "--show-error", "--max-time", "15",
               "--cacert", f"/etc/getbible/placeholder-certs/{host}/fullchain.pem",
               "--resolve", f"{host}:443:127.0.0.1", f"https://{host}{path}")
    return json.loads(body)


def probe():
    check("test_1_1" in request("query", "/v2/test/Ge1:1"), "packaged query returns the fixture")
    check(request("search", "/v2/test/beginning")["results"], "packaged search returns matches")
    check(request("mcp", "/readyz")["status"] in ("ready", "ok"), "packaged MCP is ready")


def history():
    rows = sql_rows(HISTORY)
    offsets = dict(sql_rows("SELECT identity, offset FROM sources WHERE closed=0 AND offset>0"))
    if len({row[1] for row in rows}) == 3 and offsets:
        return rows, offsets


def before(fixture):
    repo = fixture / "repository"
    shutil.copytree(Path(__file__).resolve().parents[1] / "python/fixtures/repository", repo)
    for kind in ("query", "search"):
        run(MANAGER, "deploy", "runtime", "--kind", kind, "--domain", kind + ".package.example.test",
            "--version", "v2", "--repository", repo, "--default-translation", "test",
            "--default-reference", "Ge1:1", "--warm", "test", "--access", "open", "--staged", timeout=900)
    run(MANAGER, "deploy", "mcp", "--domain", "mcp.package.example.test", "--access", "open",
        "--staged", timeout=900)
    probe()
    rows, offsets = wait_for(history, "collector stored static, query and search traffic")
    deployments = upgrade_deployments()
    check(len(deployments) == 3 and all(worker > 0 for _, worker in deployments.values()),
          "all three packaged services are running")
    (fixture / "baseline.json").write_text(json.dumps([deployments, pid("nginx.service"), rows, offsets]))

    # Stop at the precise journal boundary before activation. The initiating
    # process really exits before APT runs. No service is killed or replaced.
    row = fixture / "search.json"
    row.write_text(json.dumps(plan()[SEARCH]))
    run(sys.executable, "/usr/lib/getbible-api/src/bin/getbible-upgrades", "record",
        "--state", VAR / "state/upgrades.json", "--row", row, "--owner", str(os.getpid()), "--outcome", "updating")
    check(plan()[SEARCH]["status"] == "updating", "live journal owner recognized before APT")


def after(fixture):
    saved, master, rows, offsets = json.loads((fixture / "baseline.json").read_text())
    original = {key: tuple(value) for key, value in saved.items()}
    check(upgrade_deployments() == original, "APT preserved serving generations and processes")
    initial = plan()
    check(initial[SEARCH]["outcome"] == "interrupted", "new manager recognizes the interrupted operation")
    run(MANAGER, "update", "--target", QUERY, "--force", "--yes", timeout=900)
    selected = upgrade_deployments()
    changed = [key for key, value in original.items() if selected.get(key) != value]
    check(changed == ["/opt/getbible/query/v2/active"], "selective upgrade switched only query")
    current = plan()
    check(current[QUERY]["status"] == "current" and current[SEARCH]["outcome"] == "interrupted",
          "unselected search still needs its retry")
    run(MANAGER, "update", "--retry", "--yes", timeout=900)
    retried = plan()
    check(retried[SEARCH]["outcome"] == "applied" and retried[SEARCH]["status"] == "current",
          "retry completed the interrupted search target")
    check(all(retried[key]["last_attempt"] == row["last_attempt"]
              for key, row in current.items() if key != SEARCH), "retry preserved independent targets")
    run(MANAGER, "update", "--all", "--yes", timeout=900)
    check(all(row["status"] == "current" for row in plan().values()), "all packaged targets verified")
    check(pid("nginx.service") == master, "upgrades kept the original nginx master")
    prior_id = sql_rows("SELECT max(id) FROM requests")[0][0]
    probe()
    wait_for(lambda: len({row[1] for row in sql_rows(HISTORY) if row[0] > prior_id}) >= 2,
             "collection continues after the management upgrade")
    retained, cursors = history()
    check(set(map(tuple, rows)).issubset(retained), "earlier request identities survived the update")
    check(all(cursors.get(key, -1) >= value for key, value in offsets.items()),
          "active ingestion offsets survived the update")


if __name__ == "__main__":
    if os.geteuid() or os.environ.get("GB_CI_DISPOSABLE_HOST") != "1" or not Path("/run/systemd/system").is_dir():
        raise SystemExit("Requires a disposable root systemd runner")
    phase, directory = sys.argv[1:]
    {"before": before, "after": after}[phase](Path(directory))
