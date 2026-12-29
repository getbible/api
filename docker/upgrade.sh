#!/usr/bin/env bash
# Run on the Docker host. The image supplies this helper and its Compose file.
set -Eeuo pipefail
run_upgrade() {
exec python3 -I -u - "$@" <<'PY'
import fcntl
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import time


def require(condition, message):
    if not condition:
        sys.exit("Upgrade stopped. " + message)


def docker(*args, data=None):
    # Never print rendered Compose configuration or Docker's environment.
    return subprocess.run(["docker", *args], check=True, text=True,
                          input=data or "", stdout=subprocess.PIPE).stdout


def compose(directory, *args):
    return docker("compose", "--project-directory", str(root), "--env-file", str(directory / ".env"),
                  "-f", str(directory / "compose.yaml"), *args)


def current():
    ids = compose(root, "ps", "-q", "getbible").split()
    require(len(ids) == 1, "Expected one running getbible service in this Compose project.")
    return ids[0]


def prepare(env, image):
    repo, tag = image.rsplit(":", 1)
    for name, value in (("GETBIBLE_IMAGE_REPOSITORY", repo), ("GETBIBLE_IMAGE_TAG", tag)):
        os.environ.pop(name, None)
        env, count = re.subn(r"(?m)^[ \t]*(?:export[ \t]+)?" + name + r"[ \t]*=.*$", name + "=" + value, env)
        require(count <= 1, "Duplicate " + name + " in .env.")
        if not count:
            env += "\n" + name + "=" + value + "\n"
    return env


def validate(old, plan, image):
    labels = old["Config"]["Labels"]
    service = plan["services"]["getbible"]
    require(labels["com.docker.compose.project"] == plan["name"]
            and labels["com.docker.compose.project.config_files"] == str(root / "compose.yaml")
            and service["image"] == image, "Unexpected Compose project, overrides or image.")
    binds = {v["target"]: v["source"] for v in service["volumes"] if v["type"] == "bind"}
    mounted = {m["Destination"]: m["Source"] for m in old["Mounts"] if m["Type"] == "bind" and m["RW"]}
    require(binds == mounted, "Persistent mounts differ. Check GETBIBLE_DATA_ROOT.")
    port, = service["ports"]
    require(old["HostConfig"]["PortBindings"] == {str(port["target"]) + "/tcp": [
        {"HostIp": port["host_ip"], "HostPort": str(port["published"])}]}, "Origin port or address differs.")
    old_env = dict(pair.split("=", 1) for pair in old["Config"]["Env"])
    for key, value in service["environment"].items():
        if key in old_env and not key.startswith("GETBIBLE_RUSTFS_"):
            require(value == old_env[key], "Deployment value changed for " + key + ".")
    network, = old["NetworkSettings"]["Networks"]
    return binds["/etc/getbible"], network, service["environment"]


def probe(image_id, config, network, env):
    settings = {k: v for k, v in env.items() if k.startswith("GETBIBLE_RUSTFS_") and v}
    require(all("\n" not in v and "\r" not in v for v in settings.values()), "Invalid RustFS setting.")
    prefix = settings.get("GETBIBLE_RUSTFS_PREFIX", "")
    require("//" not in prefix and len(prefix) <= 256, "Invalid RustFS prefix.")
    mounts = []
    for name in ("ACCESS_KEY_FILE", "SECRET_KEY_FILE", "CA_FILE"):
        path = settings.get("GETBIBLE_RUSTFS_" + name)
        if not path and name == "CA_FILE":
            continue
        require(path and re.fullmatch(r"/etc/getbible/secrets/[A-Za-z0-9_-][A-Za-z0-9_.-]*", path),
                "Set GETBIBLE_RUSTFS_" + name + " to a file under /etc/getbible/secrets/.")
        mounts += ["--mount", f"type=bind,src={config}/secrets/{Path(path).name},dst={path},readonly"]
    # Use the actual candidate SDK and write-only conditional PUT on the project
    # network, with no API data, Docker socket or writable host directories.
    result = docker("run", "--rm", "-i", "--network", network, "--read-only", "--cap-drop=ALL",
                    "--security-opt=no-new-privileges", *mounts, "--entrypoint", "/usr/bin/python3",
                    image_id, "-IB", "-c", """
import json, os, sys
sys.path.insert(0, '/usr/lib/getbible-api/src/apps/telemetry')
from getbible_telemetry.settings import numeric_setting, SETTING_NAMES
from getbible_telemetry.rustfs import RustFS, DeliveryError
env = json.load(sys.stdin)
for name in SETTING_NAMES:
    if 'GETBIBLE_' + name in env:
        numeric_setting(name, env['GETBIBLE_' + name])
for name in ('ACCESS_KEY_FILE', 'SECRET_KEY_FILE'):
    info = os.stat(env['GETBIBLE_RUSTFS_' + name])
    if info.st_uid != 0 or info.st_mode & 0o077:
        sys.exit('Use root-owned, mode 0600 RustFS key files.')
try:
    print(RustFS.from_env(env).probe())
except DeliveryError as error:
    sys.exit('RustFS rejected the write probe: ' + str(error))
""", data=json.dumps(settings)).strip()
    require("/_probe/" in result, "No acknowledgement from RustFS.")
    return result.split("/_probe/")[0]


def verify(container, version, destination):
    def run(*args):
        return docker("exec", "--user", "root", container, *args)

    deadline = time.monotonic() + 600
    while True:
        snapshot = run("systemctl", "show", "getbible-image-update.service",
                       "-p", "ActiveState,Result,ExecMainExitTimestampMonotonic")
        status = dict(line.split("=", 1) for line in snapshot.splitlines() if "=" in line)
        require(status.get("ActiveState") != "failed", "Image application failed. Inspect getbible status.")
        if status.get("ActiveState") == "inactive" and int(status.get("ExecMainExitTimestampMonotonic", 0)):
            require(status.get("Result") == "success", "Image application did not succeed.")
            break
        require(time.monotonic() < deadline, "Image application timed out. Inspect getbible status.")
        time.sleep(3)
    raw = run("cat", "/var/lib/getbible/state/image-update.conf")
    state = dict(line.split("=", 1) for line in raw.splitlines() if "=" in line)
    require(state.get("DESIRED_VERSION") == state.get("APPLIED_VERSION") == version
            and state.get("STATUS") == "current", "Image application incomplete. Inspect getbible status.")
    run("systemctl", "is-active", "--quiet", "getbible-shipper.service")
    run("/usr/lib/getbible-api/docker/healthcheck.sh")
    key = json.loads(run("getbible", "logs", "check", "--json"))["acknowledged"]
    require(key.startswith(destination + "/_probe/"), "The running shipper uses a different destination.")
    deadline = time.monotonic() + 120
    while True:
        live = json.loads(run("getbible", "logs", "status", "--json"))["live"]
        if live.get("healthy") and live.get("delivery_healthy"):
            if json.loads(run("cat", "/var/lib/getbible/shipper/cutover.json")).get("pending") == {}:
                print("Serving checks passed. RustFS acknowledged the probe. Live files uploaded:",
                      live["uploaded_files"], "pending:", live["pending_files"])
                return
        require(time.monotonic() < deadline, "Check getbible logs status. Leave historical import stopped.")
        time.sleep(3)


def upgrade(stage):
    require(len(sys.argv) == 2 and re.fullmatch(r"[a-z0-9][a-z0-9./_:-]*:[A-Za-z0-9_.-]+", sys.argv[1]),
            "Pass the local candidate image with an explicit tag.")
    image = sys.argv[1]
    for name in (".env", "compose.yaml"):
        require(Path(name).is_file() and not Path(name).is_symlink(), "Run in the deployment directory.")
    old = current()
    source = docker("exec", "--user", "root", old, "cat", "/usr/share/getbible/api/VERSION").strip()
    require(source == "3.8.0", "This migration requires the running 3.8.0 image.")
    previous = Path("compose.yaml").read_text()
    original = json.loads(compose(root, "config", "--format", "json"))
    old_env = Path(".env").read_text()
    (stage / ".env").write_text(prepare(old_env, image))
    image_id = docker("image", "inspect", "--format", "{{.Id}}", image).strip()
    extract = ("run", "--rm", "--network", "none", "--entrypoint", "cat", image_id)
    version = docker(*extract, base + "/VERSION").strip()
    tag = image.rsplit(":", 1)[1]
    require(re.fullmatch(r"4\.[0-9]+\.[0-9]+", version) and (tag == version or not tag[0].isdigit()),
            "Expected a 4.x release matching the requested image tag.")
    (stage / "compose.yaml").write_text(docker(*extract, base + "/compose.yaml"))
    plan = json.loads(compose(stage, "config", "--format", "json"))
    # Older stock Compose files can have different comments, tags and retired
    # telemetry variables. Preserve service settings and reject custom services.
    require(set(original["services"]) == {"getbible"}, "Keep custom services and upgrade manually.")
    prior = original["services"]["getbible"]
    candidate = plan["services"]["getbible"]
    for key in set(prior) | set(candidate):
        if key not in ("image", "environment"):
            require(prior.get(key) == candidate.get(key), "Compose overrides differ for " + key + ".")
    config = validate(json.loads(docker("inspect", old))[0], plan, image)
    print("Checking RustFS while 3.8.0 continues serving.")
    destination = probe(image_id, *config)
    require(current() == old and docker("image", "inspect", "--format", "{{.Id}}", image).strip() == image_id
            and Path(".env").read_text() == old_env and Path("compose.yaml").read_text() == previous,
            "The deployment changed during preflight.")
    print("RustFS acknowledged. Stopping only legacy collection and rotation before replacing getbible.")
    docker("exec", "--user", "root", old, "systemctl", "stop", "getbible-logrotate.timer",
           "getbible-logrotate.service", "getbible-telemetry.service")
    (stage / ".env").replace(".env")
    try:
        (stage / "compose.yaml").replace("compose.yaml")
    except OSError:
        (stage / ".env").write_text(old_env)
        (stage / ".env").replace(".env")
        raise
    compose(root, "up", "-d", "--no-deps", "--pull", "never", "--wait", "--wait-timeout", "240", "getbible")
    new = current()
    require(new != old and docker("inspect", "--format", "{{.Image}}", new).strip() == image_id,
            "Unexpected image after replacement.")
    print("Waiting for image application and live delivery readiness.")
    verify(new, version, destination)
    print("Upgrade complete. Historical import has not started.")


root = Path.cwd()
base = "/usr/lib/getbible-api"
os.umask(0o077)
try:
    # Replacing .env must not release the lock during reconciliation.
    lock = os.open(root, os.O_DIRECTORY)
    fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    with tempfile.TemporaryDirectory(dir=root) as tmp:
        upgrade(Path(tmp))
except (OSError, ValueError, KeyError, subprocess.CalledProcessError) as error:
    sys.exit(f"Upgrade stopped ({type(error).__name__}). Check Docker Compose and service state before retrying.")
PY
}

# A truncated pipe must never run a partial upgrade.
run_upgrade "$@"
