"""Check populated native upgrades on the disposable APT acceptance runner."""

import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys

from infrastructure import VAR, check, pid, run, upgrade_deployments, wait_for


MANAGER = "/usr/bin/getbible-api"
QUERY = "runtime/query.package.example.test/v2"
SEARCH = "runtime/search.package.example.test/v2"
DB = VAR / "telemetry/traffic.sqlite3"
ARCHIVE = Path("/var/log/getbible/package.example.test/archive/access.log-20240906-120102-1725624062000000000.spool")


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
    paths = (DB, Path(str(DB) + "-wal"), Path(str(DB) + "-shm"), ARCHIVE)
    return {str(path): hashlib.sha256(path.read_bytes()).hexdigest() for path in paths if path.is_file()}


def producer_sizes():
    return {name: sum(path.stat().st_size for path in list(directory.glob("access.log"))
                      + list(directory.glob("archive/access.log-*.spool")) if path.is_file())
            for name in ("query", "search")
            for directory in [Path("/var/log/getbible") / (name + ".package.example.test")]}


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
    # Isolate APT from periodic manager invocations. An adaptive source
    # refresh can otherwise apply new defaults between checksum and verify.
    run("systemctl", "stop", "getbible-adapt.timer", "getbible-adapt.service")
    if DB.exists():
        run("systemctl", "stop", "getbible-logrotate.timer", "getbible-logrotate.service",
            "getbible-telemetry.service")
        check(DB.stat().st_size > 0, "legacy installation has a populated traffic store")
    ARCHIVE.parent.mkdir(parents=True, exist_ok=True)
    ARCHIVE.write_bytes(b"unread archive fixture\n")
    deployments = upgrade_deployments()
    check(len(deployments) == 3 and all(worker > 0 for _, worker in deployments.values()),
          "all three packaged services are running")

    # Stop at the precise journal boundary before activation. The initiating
    # process really exits before APT runs. No service is killed or replaced.
    row = fixture / "search.json"
    row.write_text(json.dumps(plan()[SEARCH]))
    run(sys.executable, "/usr/lib/getbible-api/src/bin/getbible-upgrades", "record",
        "--state", VAR / "state/upgrades.json", "--row", row, "--owner", str(os.getpid()), "--outcome", "updating")
    check(plan()[SEARCH]["status"] == "updating", "live journal owner recognized before APT")
    # Even the read-only 3.x schema check can create empty WAL and SHM
    # sidecars. Capture every file after the final legacy planner has exited.
    (fixture / "baseline.json").write_text(json.dumps([deployments, pid("nginx.service"), history()]))


def after(fixture):
    saved, master, retained = json.loads((fixture / "baseline.json").read_text())
    original = {key: tuple(value) for key, value in saved.items()}
    check(upgrade_deployments() == original, "APT preserved serving generations and processes")
    check(history() == retained, "APT preserved historical data and raw archives")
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
    check(history() == retained, "management upgrade left historical data and raw archives intact")
    check(not subprocess.run(["systemctl", "is-active", "--quiet", "getbible-shipper.service"]).returncode,
          "the live shipper runs after the upgrade")
    check(subprocess.run(["systemctl", "is-active", "--quiet", "getbible-telemetry.service"]).returncode != 0,
          "the previous collector cannot resume retention")
    check(not subprocess.run(["systemctl", "is-active", "--quiet", "getbible-adapt.timer"]).returncode,
          "management upgrade restarted the adaptive timer")
    previous = producer_sizes()
    probe()
    wait_for(lambda: all(n > previous[name] for name, n in producer_sizes().items()),
             "producers keep logging even with the remote store unconfigured")


if __name__ == "__main__":
    if os.geteuid() or os.environ.get("GB_CI_DISPOSABLE_HOST") != "1" or not Path("/run/systemd/system").is_dir():
        raise SystemExit("Requires a disposable root systemd runner")
    phase, directory = sys.argv[1:]
    {"before": before, "after": after}[phase](Path(directory))
