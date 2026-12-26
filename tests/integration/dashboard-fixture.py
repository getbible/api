"""Local socket fixture for dashboard-management.mjs. No privileged host access."""
import fcntl
import json
import os
from pathlib import Path
import sys
import tempfile
import threading
import time

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))
from tests.python.test_admin_broker import broker
from tests.python.test_dashboard_server import Config, Dashboard, DashboardHTTPServer, FakeTelegram
from getbible_telemetry import TelemetryStore


def fixture(root):
    # All manager commands inherit only the broker's disposable prefix.
    (root / "var/log/getbible/management/app").mkdir(parents=True)
    (root / "var/lib/getbible").mkdir(parents=True)
    registry = root / "etc/getbible/endpoints/query.example.test"
    (registry / "versions").mkdir(parents=True)
    (registry / "endpoint.conf").write_text(
        "DOMAIN=query.example.test\nKIND=query\nTYPE=runtime\nLIVE=true\nENABLED=true\n")
    for label in ("v2", "v3"):
        (registry / "versions" / (label + ".conf")).write_text(
            f"LABEL={label}\nAPP_VERSION={label}\nENABLED=true\n")
    history = root / "traffic.sqlite3"
    store = TelemetryStore(history)
    with store.db:
        for n, status in enumerate([200, 200, 503]):
            store.append({"time": time.time() - 90, "request_id": f"r{n}", "method": "GET",
                          "uri": "/v3/", "status": status, "request_time": .02,
                          "resolved_endpoint_kind": "query", "resolved_operation": "scripture",
                          "remote_addr": f"192.0.2.{1 + n % 2}", "cache": "HIT" if n == 0 else "MISS"},
                         endpoint="query.example.test", source="edge", record_key=f"fixture-{n}")
    store.close()
    release = root / "release.json"
    release.write_text(json.dumps({"version": "3.7.1", "revision": "fixture", "fingerprint": "a" * 64}))
    config = Config(enabled=True, domain="dashboard.example.test", state_dir=str(root / "sessions"),
                    socket_path=str(root / "http.sock"), broker_socket=str(root / "broker.sock"),
                    static_dir=str(ROOT / "src/apps/dashboard/static"), telemetry_db=str(history),
                    release_file=str(release))
    installed = root / "usr/local/lib/getbible/apps/dashboard/release.json"
    installed.parent.mkdir(parents=True)
    installed.write_text(json.dumps({"version": "3.7.2", "fingerprint": "b" * 64}))
    telegram = FakeTelegram()
    app = Dashboard(config, telegram=telegram)
    app.auth.set_password("Synthetic test password only")
    management = broker.Broker(root / "admin", ROOT / "getbible.sh", str(root))
    with broker.Server(config.broker_socket, broker.RequestHandler) as admin, \
            DashboardHTTPServer(config.socket_path, app) as http, \
            (root / "var/lib/getbible/manage.lock").open("w") as lock:
        admin.allowed_uids = {os.getuid()}
        admin.broker = management
        for server in (admin, http):
            threading.Thread(target=server.serve_forever, daemon=True).start()
        app.start()
        print(json.dumps(config.socket_path), flush=True)
        try:
            # Controls use the test process's private stdin, never a web route.
            for command in sys.stdin:
                result = True
                match command.strip():
                    case "code":
                        result = telegram.codes[-1][0]
                    case "lock":
                        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    case "unlock":
                        fcntl.flock(lock, fcntl.LOCK_UN)
                    case "offline":
                        Path(config.broker_socket).rename(root / "offline.sock")
                    case "online":
                        (root / "offline.sock").rename(config.broker_socket)
                    case "setting":
                        result = broker.read_config(root / "etc/getbible/getbible.conf")["ALERT_HOLD_SECONDS"]
                    case _:
                        raise ValueError("Unknown fixture command")
                print(json.dumps(result), flush=True)
        finally:
            fcntl.flock(lock, fcntl.LOCK_UN)
            http.shutdown()
            admin.shutdown()
            app.close()


if __name__ == "__main__":
    with tempfile.TemporaryDirectory(prefix="gb-ui-", dir="/tmp") as directory:
        fixture(Path(directory))
