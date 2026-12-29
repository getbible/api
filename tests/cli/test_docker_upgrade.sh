#!/usr/bin/env bash
# Exercise the shipped host command without a daemon or production state.
set -Eeuo pipefail
root="$(cd "$(dirname "$0")/../.." && pwd -P)"
scratch="$(mktemp -d)"
trap 'rm -rf "$scratch"' EXIT
grep -qx '!docker/upgrade.sh' "$root/.dockerignore"
cd "$scratch"
export PATH="$scratch:$PATH"
cat > docker <<'PY'
#!/usr/bin/env python3
import json
import os
from pathlib import Path
import sys

args = sys.argv[1:]
case = os.environ["CASE"]
updated = Path("updated")
name = "new" if updated.exists() else "old"
config = {"GETBIBLE_RUSTFS_ENDPOINT": "https://store.example.test",
          "GETBIBLE_RUSTFS_BUCKET": "private", "GETBIBLE_RUSTFS_SOURCE_ID": "test",
          "GETBIBLE_RUSTFS_ACCESS_KEY_FILE": "/etc/getbible/secrets/key",
          "GETBIBLE_RUSTFS_SECRET_KEY_FILE": "/etc/getbible/secrets/secret",
          "GETBIBLE_TELEGRAM_BOT_TOKEN": "SENSITIVE"}
if case == "bad_prefix":
    config["GETBIBLE_RUSTFS_PREFIX"] = "//invalid"
if case == "bad_keys":
    config["GETBIBLE_RUSTFS_ACCESS_KEY_FILE"] = "/etc/getbible/secrets/../secret"
if case == "changed_env":
    config["GETBIBLE_TELEGRAM_BOT_TOKEN"] = "changed"


def record(step):
    with open("events", "a") as log:
        print(step, file=log)


if args[0] == "compose":
    file = Path(args[args.index("-f") + 1])
    env = Path(args[args.index("--env-file") + 1])
    if "ps" in args:
        print(name)
    elif "config" in args:
        if file.read_text() == "candidate\n":
            assert "GETBIBLE_IMAGE_TAG=ci\n" in env.read_text()
        else:
            assert file.read_text() == "original\n"
        service = dict(image="candidate:ci", environment=config,
                       volumes=[dict(type="bind", target="/etc/getbible", source="/data/config")],
                       ports=[dict(target=80, published="8080", host_ip="127.0.0.1")])
        if case == "custom" and file.read_text() == "original\n":
            service["command"] = "/custom"
        print(json.dumps(dict(name="prod", services=dict(getbible=service))))
    elif "up" in args:
        assert file.read_text() == "candidate\n"
        assert "--no-deps" in args and "--wait" in args and args[-1] == "getbible"
        assert args[args.index("--pull") + 1] == "never"
        record("recreate")
        updated.touch()
    else:
        raise AssertionError()
elif args[0] == "inspect":
    if "--format" in args:
        print("sha256:test")
    else:
        labels = {"com.docker.compose.project": "wrong" if case == "wrong" else "prod",
                  "com.docker.compose.project.config_files": str(Path.cwd() / "compose.yaml")}
        mounts = [{"Type": "bind", "Destination": "/etc/getbible", "RW": True,
                   "Source": "/different" if case == "mount" else "/data/config"}]
        bindings = {"80/tcp": [dict(HostIp="127.0.0.1", HostPort="8081" if case == "port" else "8080")]}
        print(json.dumps([dict(Mounts=mounts, NetworkSettings=dict(Networks={"prod_default": {}}),
                              Config=dict(Labels=labels, Env=["GETBIBLE_TELEGRAM_BOT_TOKEN=SENSITIVE"]),
                              HostConfig=dict(PortBindings=bindings))]))
elif args[:2] == ["image", "inspect"]:
    print("sha256:test")
elif args[0] == "run":
    assert "sha256:test" in args
    if args[-1].endswith("/VERSION"):
        print("3.8.0" if case == "old_candidate" else "4.0.1")
    elif args[-1].endswith("/compose.yaml"):
        print("candidate")
    else:
        assert args[args.index("--network") + 1] == "prod_default"
        assert args.count("--mount") == 2 and "--read-only" in args
        for value in args:
            if value.startswith("type=bind,"):
                assert "src=/data/config/secrets/" in value and value.endswith(",readonly")
        settings = json.load(sys.stdin)
        assert settings["GETBIBLE_RUSTFS_BUCKET"] == "private"
        assert all(k.startswith("GETBIBLE_RUSTFS_") for k in settings)
        compile(args[-1], "probe", "exec")
        record("probe")
        if case == "denied":
            sys.exit(1)
        if case == "edited":
            Path(".env").write_text("edited concurrently\n")
        print("" if case == "missing_ack" else "logs/test/_probe/ok.json")
elif args[0] == "exec":
    assert args[1:4] == ["--user", "root", name]
    cmd = args[4:]
    if cmd[-1].endswith("/VERSION"):
        print("4.0.1" if case == "wrong_source" else "3.8.0")
    elif cmd[-1].endswith("/compose.yaml"):
        print("original")
    elif cmd[:2] == ["systemctl", "stop"]:
        assert set(cmd[2:]) == {"getbible-telemetry.service", "getbible-logrotate.timer", "getbible-logrotate.service"}
        record("stop")
        if case == "stop_failed":
            sys.exit(1)
    elif cmd[:2] == ["systemctl", "show"]:
        assert "getbible-image-update.service" in cmd
        print("ActiveState=inactive\nResult=success\nExecMainExitTimestampMonotonic=10000")
    elif cmd[:2] == ["systemctl", "is-active"]:
        assert cmd[-1] == "getbible-shipper.service"
    elif cmd[-1].endswith("/image-update.conf"):
        record("application")
        print("DESIRED_VERSION=4.0.1\nAPPLIED_VERSION=4.0.1")
        print("STATUS=failed" if case == "failed" else "STATUS=current")
    elif cmd[-1].endswith("/healthcheck.sh"):
        record("health")
    elif cmd == ["getbible", "logs", "check", "--json"]:
        record("check")
        print(json.dumps(dict(acknowledged=("other" if case == "wrong_destination" else "logs/test") + "/_probe/check")))
    elif cmd == ["getbible", "logs", "status", "--json"]:
        record("live")
        print(json.dumps(dict(live=dict(healthy=True, delivery_healthy=True, uploaded_files=1, pending_files=0))))
    elif cmd[-1].endswith("/cutover.json"):
        record("cutover")
        print('{"pending":{}}')
    else:
        raise AssertionError()
else:
    raise AssertionError()
PY
chmod +x docker
printf '%s\n' '# Pin 2.0.0' 'TZ=Pacific/Auckland' 'GETBIBLE_IMAGE_TAG=latest' 'GETBIBLE_TELEGRAM_BOT_TOKEN=SENSITIVE' 'GETBIBLE_STOP_GRACE_PERIOD=120s' > saved
for CASE in wrong_source old_candidate wrong custom mount port changed_env bad_keys bad_prefix denied missing_ack edited stop_failed failed wrong_destination success; do
    export CASE
    rm -f updated
    : >events
    cp saved .env
    echo original >compose.yaml
    if bash -s -- candidate:ci <"$root/docker/upgrade.sh" >stdout 2>stderr; then
        [[ "$CASE" == success ]] || { echo "Unexpected success: $CASE" >&2; exit 1; }
    elif [[ "$CASE" == success ]]; then
        cat stderr >&2
        exit 1
    fi
    if grep -qE 'SENSITIVE|AssertionError' stdout stderr; then exit 1; fi
    case "$CASE" in
        failed|wrong_destination|success)
            grep -qx 'GETBIBLE_IMAGE_REPOSITORY=candidate' .env
            grep -qx 'GETBIBLE_IMAGE_TAG=ci' .env
            grep -qx 'TZ=Pacific/Auckland' .env
            grep -qx 'GETBIBLE_STOP_GRACE_PERIOD=120s' .env
            grep -qx 'GETBIBLE_TELEGRAM_BOT_TOKEN=SENSITIVE' .env
            [[ "$(stat -c '%a' .env)" == 600 ]]
            grep -qx candidate compose.yaml
            [[ "$(head -4 events | xargs)" == "probe stop recreate application" ]]
            [[ "$CASE" != success || "$(tail -4 events | xargs)" == "health check live cutover" ]] ;;
        *)
            grep -qx original compose.yaml
            if [[ "$CASE" == edited ]]; then grep -qx 'edited concurrently' .env; else cmp saved .env; fi
            case "$CASE" in
                stop_failed) [[ "$(xargs <events)" == "probe stop" ]] ;;
                denied|missing_ack|edited) [[ "$(xargs <events)" == probe ]] ;;
                *) [[ ! -s events ]] ;;
            esac ;;
    esac
done
echo 'Docker upgrade checks passed.'
