"""Compare additional public HTTP contracts on the disposable Docker origin."""

from hashlib import sha256
from http.client import HTTPConnection
import json
import os
from pathlib import Path
import sys


def check_routes(port, phase, directory):
    contracts = {}
    selection = json.loads((directory / "selection.json").read_text())
    book = selection["book"]
    stem = f"{selection['translation']}/{book}"
    auth = {"Authorization": "Bearer " + os.environ["GB_TEST_TOKEN"]}
    versions = ("v2", "v3")

    def fetch(service, path, status=200, method="GET", headers=None, *, stable=False):
        route = f"{service} {method} {path} {status}"
        if headers and "If-None-Match" in headers:
            route += " conditional"
        client = HTTPConnection("127.0.0.1", port, timeout=10)
        try:
            client.request(method, path, headers={"Host": service + ".example.test", **(headers or {})})
            response = client.getresponse()
            data = response.read()
        finally:
            client.close()
        assert response.status == status, (route, response.status)
        result = response.headers
        assert result.get("Access-Control-Allow-Origin") == "*" and result.get("X-Content-Type-Options") == "nosniff", route
        # Both releases return public operation labels on the MCP health probes.
        labels = {name.lower(): value for name, value in result.items()
                  if name.lower().startswith("x-getbible-telemetry-")}
        if service == "mcp" and path in ("/healthz", "/readyz"):
            assert labels == {"x-getbible-telemetry-endpoint-kind": "mcp",
                              "x-getbible-telemetry-operation": "health" if path == "/healthz" else "readiness"}, route
        else:
            assert not labels, route
        if status in (204, 304) or method == "HEAD":
            assert not data, route
        if status >= 400:
            assert result.get_content_type() == "application/problem+json" and json.loads(data)["status"] == status, route
        # Request IDs, dates, error instances and deployment-specific mtimes vary.
        contracts[route] = [result.get(name) for name in ("Content-Type", "Cache-Control", "Location", "Allow")]
        if stable:
            contracts[route].append(sha256(data).hexdigest())
        return result, data

    for service in ("static", "query", "search", "mcp"):
        domain = f"{service}.example.test"
        for path in ("/healthz", "/readyz"):
            if service == "static" and path == "/readyz":
                continue
            headers, body = fetch(service, path)
            state = "ready" if path == "/readyz" and service != "mcp" else "ok"
            assert json.loads(body)["status"] == state and "no-store" in headers["Cache-Control"], (service, path)
        allowed = "POST" if service in ("mcp", "search") else "GET"
        path = {"static": "/v2/test/1/1.json", "query": "/v2/test/Ge1:1", "search": "/v2/test", "mcp": "/"}[service]
        cors, _ = fetch(service, path, 204, "OPTIONS", {"Origin": "https://client.example.test",
                                                        "Access-Control-Request-Method": allowed})
        assert allowed in cors["Access-Control-Allow-Methods"] and "Authorization" in cors["Access-Control-Allow-Headers"]
        if service == "mcp":
            assert "MCP-Method" in cors["Access-Control-Allow-Headers"]
            for path in ("/mcp", "/v2/", "/versions.json", "/openapi.json"):
                fetch(service, path, 404)
            continue

        for path in ("/", "/v2/", "/v3/"):
            headers, page = fetch(service, path, stable=True)
            assert headers.get_content_type() == "text/html" and "style-src" in headers["Content-Security-Policy"]
            if service == "static" and path == "/v2/":
                assert page.strip() == b"Fixture documentation"
            else:
                assert b"<html" in page and b"getBible" in page, (service, path)
        _, index = fetch(service, "/versions.json", stable=True)
        assert fetch(service, "/version.json", stable=True)[1] == index
        discovery = json.loads(index)
        assert discovery["domain"] == domain
        if service == "static":
            assert discovery["endpoints"] == []  # The static fixture supplies no OpenAPI.
            continue
        fetch(service, "/probez", 404)
        assert {row["version"] for row in discovery["endpoints"]} == set(versions)
        specs = []
        for row in discovery["endpoints"]:
            prefix = f"/{row['version']}/"
            assert row["url"] == f"https://{domain}{prefix}" and row["openapi"] == row["url"] + "openapi.json"
            _, data = fetch(service, prefix + "openapi.json", stable=True)
            spec = json.loads(data)
            assert spec["openapi"] == "3.1.0" and spec["info"]["version"] == row["version"]
            assert "/readyz" in spec["paths"] and "/healthz" in spec["paths"]
            specs.append(data)
        assert fetch(service, "/openapi.json", stable=True)[1] in specs

    def document(service, path):
        headers, body = fetch(service, path, stable=True)
        folder = directory / "corpus"
        if service != "static":
            folder = folder / service
        assert body == (folder / path.lstrip("/")).read_bytes(), path
        if path.endswith(".sha"):
            assert headers.get_content_type() == "text/plain" and "max-age=300" in headers["Cache-Control"]
        else:
            assert headers.get_content_type() == "application/json" and "public" in headers["Cache-Control"]
        tag = headers["ETag"]
        assert tag and fetch(service, path, method="HEAD")[0]["ETag"] == tag
        assert fetch(service, path, 304, headers={"If-None-Match": tag})[0]["ETag"] == tag
        assert fetch(service, path + "?_=fixture")[1] == body
        return body

    for path in ("/v1/index.json", "/v1/topics.json", f"/v1/verses/{book}/1.json"):
        document("bookmarks", path)
    for service, kind in (("commentaries", "commentary"), ("dictionaries", "dictionary")):
        catalog = json.loads(document(service, f"/v1/{service}.json"))
        assert catalog["schema"] == f"getbible-{service}-catalog-v1" and catalog["version"] == 1
        assert len(catalog[service]) == catalog["module_count"] > 0
        # Fetch only the selected module's metadata. Keep text out of the test receipts.
        module, = (directory / "corpus" / service / "v1").glob("*/metadata.json")
        identity = module.parent.name
        entry, = (row for row in catalog[service] if row["id"] == identity)
        details = json.loads(document(service, f"/v1/{identity}/metadata.json"))
        assert details["schema"] == f"getbible-{kind}-metadata-v1" and details["id"] == identity
        assert details["entry_count"] == entry["entry_count"] > 0
    for version in versions:
        prefix = "/" + version
        assert fetch("static", prefix, 301)[0]["Location"] == prefix + "/"
        for name in (stem + ".json", stem + "/1.json", "test/1/1.sha"):
            document("static", prefix + "/" + name)
        fetch("static", prefix + "/test/1/1.json?_=bad&x=1", 400)
        fetch("static", prefix + "/missing.json", 404)
        query = prefix + "/test/Ge1:1"
        assert fetch("query", prefix + "/Ge1:1", 301, headers=auth)[0]["Location"] == query
        response, body = fetch("query", query, headers=auth, stable=True)
        tag = response["ETag"]
        assert tag and fetch("query", query, method="HEAD", headers=auth)[0]["ETag"] == tag
        # Protected queries bypass nginx's cache. A matching validator still
        # returns the private response, while public static documents return 304.
        conditional, data = fetch("query", query, headers={**auth, "If-None-Match": tag})
        assert data == body and conditional["ETag"] == tag
        assert conditional["X-Cache-Status"] == "BYPASS" and "no-store" in conditional["Cache-Control"]
        for method, status in (("GET", 301), ("POST", 308)):
            alias, _ = fetch("search", prefix + "/beginning?limit=1", status, method)
            assert alias["Location"] == prefix + "/test/beginning?limit=1"

    baseline = directory / "routes"
    if phase == "baseline":
        baseline.write_text(json.dumps(contracts))
    expected = json.loads(baseline.read_text())
    assert contracts.keys() == expected.keys()
    for route, value in contracts.items():
        assert value == expected[route], f"Changed {phase} route contract for {route}"
    print(f"HTTP routes {phase} passed ({len(contracts)} checks)")


if __name__ == "__main__":
    if not __debug__:
        raise SystemExit("Route acceptance requires assertions")
    try:
        check_routes(int(sys.argv[1]), sys.argv[2], Path(sys.argv[3]))
    except AssertionError:
        raise
    except Exception as exc:
        raise SystemExit(f"Fixture route check failed ({type(exc).__name__})") from None
