#!/usr/bin/env python3
"""Acceptance of installed services on a disposable native host or container.

Exercise production users, units and raw producer streams while the object
store is unconfigured. No public traffic, domain or object store is used.
"""

import argparse
import hashlib
import json
import os
from pathlib import Path
import pwd
import secrets
import stat
import subprocess
import sys
import tempfile
import time


RUN = Path("/run/getbible")
VAR = Path("/var/lib/getbible")
LOG = Path("/var/log/getbible")
SHIPPER = "getbible-shipper.service"
SNAPSHOTS = ("shipper.env", "alerts.env", "adaptive.env", "storage.env", "telegram.conf")
AUXILIARY = (SHIPPER, "getbible-adapt.service", "getbible-storage.service")


def run(*args, **kwargs):
    return subprocess.check_output(args, text=True, timeout=kwargs.pop("timeout", 180), **kwargs).strip()


def check(condition, message):
    if not condition:
        raise AssertionError(message)
    print("ok: " + message, flush=True)


def wait_for(callback, message, seconds=45):
    deadline = time.monotonic() + seconds
    last_error = None
    while time.monotonic() < deadline:
        try:
            result = callback()
            if result:
                print("ok: " + message, flush=True)
                return result
        except (OSError, ValueError, subprocess.CalledProcessError) as exc:
            last_error = type(exc).__name__
        time.sleep(0.25)
    raise AssertionError(f"Timed out: {message} ({last_error or 'condition remained false'})")


def property_of(unit, key):
    return run("systemctl", "show", "--property=" + key, "--value", unit)


def pid(unit):
    return int(property_of(unit, "MainPID"))


def environment(process):
    return dict(entry.split("=", 1) for entry in
                Path(f"/proc/{process}/environ").read_text().split("\0") if "=" in entry)


def stream(domain, basename):
    """Read only synthetic fixture traffic, including a concurrent rotation."""
    folder = LOG / domain
    active = folder / basename if basename == "access.log" else folder / "app" / basename
    for path in (active, *(folder / "archive").glob(basename + "-*.spool")):
        try:
            with path.open() as source:
                for line in source:
                    if line.endswith("\n") and line.lstrip().startswith("{"):
                        yield json.loads(line)
        except FileNotFoundError:
            continue


def correlated(domain, runtime_file, matches):
    edges = {row["request_id"]: row for row in stream(domain, "access.log") if matches(row)}
    for record in stream(domain, runtime_file):
        key = record.get("request_id")
        if key in edges:
            return edges[key], record


def mcp_logs(domain, request_id, tool):
    edge, runtime = wait_for(lambda: correlated(domain, "mcp.log", lambda r: r["request_id"] == request_id),
                             "MCP nginx and runtime records correlate by request ID")
    check(runtime["endpoint_kind"] == "mcp" and runtime["mcp_method"] == "tools/call" and
          runtime["mcp_tool"] == tool and runtime["mcp_outcome"] == "success", "MCP operation metadata retained")
    if tool == "query_verses":
        check(runtime["upstream_service"] == "query" and runtime["upstream_api_version"] == "v2",
              "MCP upstream service and API version retained")
    token_file = VAR / "mcp-ci-token.json"
    if token_file.is_file():
        token = json.loads(token_file.read_text())
        check(edge["token"] == runtime["token"] == token["id"]
              and edge["auth_state"] == runtime["auth_state"] == "valid"
              and token["token"] not in json.dumps([edge, runtime]), "MCP retains the token ID without the credential")
    elif domain.endswith(".ci.example.test"):
        check(edge["auth_state"] == runtime["auth_state"] == "valid", "MCP authentication metadata retained")


def setuid_caps(process):
    status = Path(f"/proc/{process}/status").read_text().splitlines()
    return {line.split(":")[0]: bool(int(line.split()[1], 16) & (1 << 7))
            for line in status if line.startswith(("CapEff:", "CapPrm:"))}


def worker_probe(output):
    """Run inside a disposable installed unit with its normal sandbox."""
    helper = Path("/opt/getbible/management/current/apps/telemetry/getbible_telemetry/spools.py")
    historical = Path(output).name == ".probe-getbible-backfill.service"
    results = {"setuid": setuid_caps("self"), "historical": historical}
    with tempfile.TemporaryDirectory(dir=LOG) as temp:
        directory = Path(temp) / "archive"
        directory.mkdir()
        for owner, basename in (("www-data", "access"), ("getbible-mcp", "mcp")):
            suffix = ("20240906-120102-1725624062000000000" if historical
                      else f"rustfs-20260101T000000Z-{secrets.token_hex(16)}")
            spool = directory / f"{basename}.log-{suffix}.spool"
            spool.write_bytes(b"fixture\n")
            os.chown(spool, pwd.getpwnam(owner).pw_uid, -1)
            info = spool.stat()
            request = {"path": str(spool), "identity": f"{info.st_dev}:{info.st_ino}",
                       "size": info.st_size, "mtime_ns": info.st_mtime_ns, "ctime_ns": info.st_ctime_ns}

            def attempt(remove):
                data = json.dumps([dict(request, remove=remove, historical=historical and remove)])
                answer, = json.loads(run("/usr/bin/python3", "-IB", helper, input=data))
                if answer.get("reason"):
                    return [answer["reason"], answer.get("operation"), answer.get("errno")]
                return "ok" if answer["removed" if remove else "closed"] else "failed"

            with spool.open("ab"):
                held = attempt(True)
                assert spool.is_file()
            closed = attempt(False)
            removed = attempt(True)
            results[owner] = dict(held=held, closed=closed, removed=removed, retained=spool.exists())
    Path(output).write_text(json.dumps(results))


def spool_lease_check():
    """Compare explicit root with the installed service identity in the real units.

    Replace only the command and lifecycle on this disposable host. In
    particular, never start an actual historical import during the probe.
    """
    workers = (SHIPPER, "getbible-backfill.service")
    assert pid(SHIPPER) > 0 and property_of(workers[1], "ActiveState") == "inactive"
    check(property_of(workers[1], "UnitFileState") == "static" and
          not any(property_of(workers[1], key) for key in ("WantedBy", "RequiredBy")),
          "historical import is separate from automatic service startup")
    live = setuid_caps(pid(SHIPPER))
    check(all(property_of(unit, "User") == "" for unit in workers), "both workers use default system identity")
    run("systemctl", "stop", SHIPPER)
    overrides = []
    with tempfile.TemporaryDirectory(dir=RUN) as temp:
        probe = Path(temp) / "probe.py"
        probe.write_bytes(Path(__file__).read_bytes())
        try:
            for unit in workers:
                folder = Path("/run/systemd/system") / (unit + ".d")
                folder.mkdir(exist_ok=True)
                override = folder / "90-getbible-ci.conf"
                assert not override.exists()
                overrides.append(override)
            for explicit in (True, False):
                for unit, override in zip(workers, overrides):
                    # The shared log mount is writable by both workers. Keep
                    # probe output outside every producer and archive tree.
                    output = LOG / (".probe-" + unit)
                    assert not output.exists()
                    override.write_text(
                        "[Service]\nType=oneshot\nRestart=no\nExecStart=\n"
                        "Environment=GB_CI_DISPOSABLE_HOST=1\n"
                        f"ExecStart=/usr/bin/python3 -IB {probe} --worker-probe {output}\n"
                        + ("User=root\n" if explicit else ""))
                run("systemctl", "daemon-reload")
                for unit in workers:
                    output = LOG / (".probe-" + unit)
                    # An ignored drop-in must never launch the real importer.
                    check(property_of(unit, "LoadState") == "loaded"
                          and property_of(unit, "Type") == "oneshot"
                          and property_of(unit, "User") == ("root" if explicit else "")
                          and f"{probe} --worker-probe {output}" in property_of(unit, "ExecStart"),
                          f"{unit} loaded the isolated probe and intended user selection")
                    run("systemctl", "start", unit)
                    result = json.loads(output.read_text())
                    output.unlink()
                    assert result["historical"] == (unit != SHIPPER)
                    print("Worker lease probe", unit, "explicit" if explicit else "default", result, flush=True)
                    if not explicit:
                        assert result["setuid"] == live == {"CapEff": True, "CapPrm": True}
                        for user in ("www-data", "getbible-mcp"):
                            test = result[user]
                            assert test["held"][0] == "writer_open" and test["closed"] == "ok"
                            assert test["removed"] == "ok" and not test["retained"]
        finally:
            for override in overrides:
                override.unlink(missing_ok=True)
            run("systemctl", "daemon-reload")
            run("systemctl", "start", SHIPPER)
    check(setuid_caps(pid(SHIPPER)) == live, "installed shipper has the tested effective and permitted CAP_SETUID")


def unit_checks():
    spool_lease_check()
    check(property_of("getbible-prepare.service", "ActiveState") == "active",
          "volatile preparation completes before installed infrastructure starts")
    for unit in AUXILIARY:
        for relation in ("After", "Requires"):
            check("getbible-prepare.service" in property_of(unit, relation).split(),
                  f"{unit} declares preparation {relation.lower()}")
    for unit in ("getbible-storage.service", "getbible-prepare.service", SHIPPER):
        check(property_of(unit, "ProtectSystem") == "strict", f"{unit} uses its filesystem sandbox")
        check(property_of(unit, "MemoryMax").isdigit(), f"{unit} has a finite memory bound")
    for unit in ("getbible-adapt.service", "getbible-storage.service"):
        run("systemctl", "start", unit, timeout=900)
        check(property_of(unit, "Result") == "success", f"{unit} executes under systemd")
    # The native runtime-only fixture legitimately has no static sync units;
    # systemctl list-unit-files exits nonzero for an unmatched pattern.
    for installed in sorted(Path("/etc/systemd/system").glob("getbible-sync-*.service")):
        unit = installed.name
        check("getbible-prepare.service" in property_of(unit, "Requires").split(),
              f"{unit} requires effective snapshot preparation")
        check(str(RUN / "storage.env") in property_of(unit, "EnvironmentFiles"),
              f"{unit} reads the current storage cap")


def shipper_checks(mode):
    check(property_of(SHIPPER, "ActiveState") == "active", "shipper stays up with no remote configured")
    check(not stat.S_IMODE((RUN / "shipper.env").stat().st_mode) & 0o077,
          "effective shipper configuration is private to root")
    wait_for(lambda: "unconfigured" in json.loads((VAR / "shipper/status.json").read_text())["errors"],
             "shipper reports offline delivery independently of serving health")
    check(not (VAR / "telemetry/traffic.sqlite3").exists(), "fresh deployment has no local traffic database")
    check(not (Path("/etc/nginx/sites-enabled") / "getbible-dashboard.conf").is_symlink(),
          "no legacy management web route")
    for retired in ("getbible-admin.service", "getbible-dashboard.service", "getbible-telemetry.service",
                    "getbible-logrotate.timer", "getbible-backfill.service"):
        check(subprocess.run(["systemctl", "is-active", "--quiet", retired]).returncode != 0,
              retired + " is inactive")
    nonce = secrets.token_hex(12)
    for kind, request in (("query", "Ge1:1"), ("search", "beginning")):
        domain = kind + (".ci.example.test" if mode == "native" else ".example.test")
        # Both APIs reject unknown parameters. A unique validation error reaches
        # the runtime even when successful scripture responses are already in
        # nginx's cache, and proves fresh error/query-string capture after boot.
        path = f"/v2/test/{request}?ci_nonce={nonce}"
        if mode == "native":
            response = run("curl", "--silent", "--show-error", "--noproxy", "*",
                           "--max-time", "15", "--cacert", os.environ["CURL_CA_BUNDLE"],
                           "--write-out", "\n%{http_code}", "--resolve", domain + ":443:127.0.0.1",
                           "https://" + domain + path)
        else:
            auth = []
            if kind == "query" and os.environ.get("GB_TEST_QUERY_TOKEN"):
                auth = ["-H", "Authorization: Bearer " + os.environ["GB_TEST_QUERY_TOKEN"]]
            response = run("curl", "--silent", "--show-error", "--max-time", "15",
                           "--write-out", "\n%{http_code}", "-H", "Host: " + domain, *auth,
                           "http://127.0.0.1" + path)
        check(response.rsplit("\n", 1)[-1] == "400", f"{kind} validation request reaches the runtime")
        edge, runtime = wait_for(lambda: correlated(domain, "v2.log", lambda r: nonce in r["uri"]),
                                 f"nginx and {kind} producer retain the same request ID")
        check(edge["status"] == runtime["status"] == 400 and nonce in runtime["query"],
              f"{kind} records the rejected query and response status")
        wait_for(lambda: any(r.get("translation") == "test" and r.get("status") == 200
                             for r in stream(domain, "v2.log")), f"{kind} retains successful translation semantics")


def recreated_resources(manager):
    plan = json.loads(run(manager, "resources", "--json"))
    check("GETBIBLE_RUSTFS_ROTATE_SECONDS=30" in (RUN / "shipper.env").read_text().splitlines(),
          "recreation forwards changed shipper rotation settings")
    check(plan["cgroup_limit_bytes"] == 3 * 1024**3, "recreation applies the new aggregate memory cap")
    check(plan["cpu_capacity"] == 1.5, "recreation applies the new aggregate CPU cap")
    check(len(plan["endpoints"]) == 2, "recreation restores both runtime endpoint allocations")
    for item in plan["endpoints"]:
        kind = item["kind"]
        active = Path(f"/opt/getbible/{kind}/v2/active").resolve()
        unit = f"getbible-{kind}-v2-{active.name}.service"
        values = environment(pid(unit))
        expected = item["settings"]
        check(values["GETBIBLE_CACHE_TTL_SECONDS"] == "604800", f"{kind} process receives changed resident TTL")
        cache = sum(int(values[name]) for name in ("GETBIBLE_SHARED_CORPUS_BYTES", "GETBIBLE_CHAPTER_CACHE_BYTES",
                                                   "GETBIBLE_TRANSLATION_CACHE_BYTES"))
        check(cache == expected["MEMORY_MAX"] // expected["WORKERS"] * 35 // 100,
              f"{kind} process receives changed cache-memory percentage")
        cgroup = Path("/sys/fs/cgroup" + property_of(unit, "ControlGroup"))
        check(int((cgroup / "memory.max").read_text()) == expected["MEMORY_MAX"],
              f"{kind} child cgroup enforces the refreshed allocation")
        quota, period = map(int, (cgroup / "cpu.max").read_text().split())
        desired = 0.75 if kind == "query" else 1.25
        check(abs(quota / period - desired) < 0.001, f"{kind} child cgroup enforces its changed CPU quota")


def deployment_state():
    return {kind: (str(Path(f"/opt/getbible/{kind}/v2/active").resolve()),
                   str(Path(f"/opt/getbible/{kind}/v2/current").resolve())) for kind in ("query", "search")}


def persistent_state():
    paths = (Path("/etc/getbible/getbible.conf"), Path("/etc/getbible/telegram.conf"),
             VAR / "identities.json")
    return {str(path): hashlib.sha256(path.read_bytes()).hexdigest() for path in paths}


def native_recovery(manager):
    generations = deployment_state()
    saved = persistent_state()
    run("systemctl", "stop", "getbible-adapt.timer", "getbible-storage.timer", *AUXILIARY,
        "getbible-prepare.service")
    for name in SNAPSHOTS:
        (RUN / name).unlink(missing_ok=True)
    run("systemctl", "start", SHIPPER)
    check(all((RUN / name).is_file() for name in SNAPSHOTS), "native boot reconstructs all volatile settings")
    check(deployment_state() == generations, "volatile recovery preserves runtime and code generations")
    check(persistent_state() == saved, "volatile recovery preserves configuration and identities")
    shipper_checks("native")
    helper = Path("/usr/local/lib/getbible/getbible-shipper")
    source = Path(manager).resolve().parent / "src/bin/getbible-shipper"
    check(helper.read_bytes() == source.read_bytes(), "installed log delivery helper matches manager sources")
    run(manager, "update", "--targets", "management,runtime/query.ci.example.test/v2",
        "--force", "--yes", timeout=900)
    check(persistent_state() == saved, "explicit update preserves saved configuration and identities")
    shipper_checks("native")
    run("systemctl", "start", "getbible-adapt.timer", "getbible-storage.timer")


def upgrade_deployments():
    selected = {}
    for link in sorted(Path("/opt/getbible").glob("*/*/active")):
        if not link.is_symlink():
            continue
        generation = link.resolve(strict=True)
        if (generation / ".unit").is_file():
            unit = (generation / ".unit").read_text().strip() + ".service"
        else:
            kind, label = link.parts[-3:-1]
            unit = f"getbible-{kind}-{label}-{generation.name}.service"
        selected[str(link)] = (str(generation), pid(unit))
    return selected


def upgrade_checks(manager):
    """Exercise the public planner and real selected generation lifecycle."""
    plan = json.loads(run(manager, "update", "--plan", "--json", "--yes", timeout=180))
    again = json.loads(run(manager, "update", "--plan", "--json", "--yes", timeout=180))
    check(plan["plan_id"] == again["plan_id"], "read-only upgrade plan is stable without state changes")
    journal = VAR / "state/upgrades.json"
    before_journal = journal.read_bytes() if journal.exists() else None
    before = upgrade_deployments()
    master = pid("nginx.service")
    run(manager, "update", "--targets", "", "--json", "--yes", timeout=180)
    check(before_journal == (journal.read_bytes() if journal.exists() else None),
          "empty upgrade selection does not mutate upgrade state")
    check(upgrade_deployments() == before and pid("nginx.service") == master,
          "empty selection leaves every generation and nginx master unchanged")
    runtime = next(row for row in plan["targets"] if row["kind"] == "runtime")
    run(manager, "update", "--target", runtime["id"], "--force", "--yes", timeout=900)
    after = upgrade_deployments()
    changed = [name for name in before if before[name] != after.get(name)]
    expected = next(name for name, value in before.items() if value[0] == runtime["generation"])
    check(changed == [expected],
          "forced endpoint selection changes one generation, not its neighbours")
    check(pid("nginx.service") == master, "selected upgrade reloads rather than restarts nginx")
    run(manager, "update", "--all", "--yes", timeout=900)
    current = json.loads(run(manager, "update", "--plan", "--json", "--yes", timeout=180))
    check(current["pending"] == 0, "completed upgrades leave no required targets pending")
    before = upgrade_deployments()
    shipper = pid(SHIPPER)
    run(manager, "update", "--all", "--yes", timeout=900)
    check(before == upgrade_deployments() and pid("nginx.service") == master,
          "unchanged full upgrade preserves runtime generations and nginx master")
    check(pid(SHIPPER) == shipper, "unchanged full upgrade does not restart the shipper")
    status = json.loads(run(manager, "logs", "status", "--json", timeout=15))
    check("unconfigured" in status["live"]["errors"] and "backfill" in status,
          "CLI separates the live queue from the explicit historical import")
    capacity = json.loads(run(manager, "capacity", "--json", timeout=15))
    check(isinstance(capacity.get("limits"), list) and "collection" in capacity,
          "installed capacity command reports observations independently of upgrade status")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--mode", choices=("native", "docker"))
    parser.add_argument("--manager")
    parser.add_argument("--mcp", nargs=3, metavar=("DOMAIN", "REQUEST_ID", "TOOL"))
    parser.add_argument("--worker-probe")
    parser.add_argument("--leases-only", action="store_true")
    parser.add_argument("--shipper-only", action="store_true")
    parser.add_argument("--recreated-resources", action="store_true")
    args = parser.parse_args()
    check(os.geteuid() == 0 and Path("/run/systemd/system").is_dir()
          and os.environ.get("GB_CI_DISPOSABLE_HOST") == "1",
          "acceptance requires root, systemd and explicit disposable-host authorization")
    if args.worker_probe:
        return worker_probe(args.worker_probe)
    if args.leases_only:
        return spool_lease_check()
    if args.mcp:
        mcp_logs(*args.mcp)
        return
    if not args.mode or (args.mode == "native" and not args.manager):
        parser.error("--mode and native --manager are required")
    if args.recreated_resources:
        recreated_resources(args.manager or "/usr/local/bin/getbible")
    if args.shipper_only:
        shipper_checks(args.mode)
        return
    unit_checks()
    shipper_checks(args.mode)
    if args.mode == "native":
        native_recovery(args.manager)
    upgrade_checks(args.manager or "/usr/local/bin/getbible")
    print("Installed infrastructure acceptance passed.", flush=True)


if __name__ == "__main__":
    main()
