"""Exercise the disposable Docker origin before, during and after a RustFS outage.

Read only disposable local fixtures. Keep response bodies, verse text, bearer
tokens and tool arguments out of receipts, diagnostics and CI artifacts.
"""

from concurrent.futures import ThreadPoolExecutor
from hashlib import sha256
from http.client import HTTPConnection
import json
import math
import os
from pathlib import Path
import re
import sys
import time
from urllib.parse import quote


class Origin(HTTPConnection):
    # No chunk framing or compression, so len(body) is nginx's $body_bytes_sent.
    _http_vsn = 10
    _http_vsn_str = "HTTP/1.0"


CATALOGS = ("dictionaries", "commentaries")
MCP = {
    **{f"mcp_{name}": ("tools/call", {"name": f"list_{name}", "arguments": {}}, "success")
       for name in CATALOGS},
    "mcp_search": ("tools/call", {"name": "search_verses"}, "success"),
    "mcp_topics": ("tools/call", {"name": "list_topics", "arguments": {"limit": 1}}, "success"),
    "ping": ("ping", {}, "success"),
    "discovery": ("tools/call", {"name": "discover_apis", "arguments": {"service": "query"}}, "success"),
    "bad_tool": ("tools/call", {"name": "missing", "arguments": {}}, "tool_error"),
    "bad_method": ("missing", {}, "protocol_error"),
}
CASES = [
    (kind, version)
    for version in ("v2", "v3")
    for kind in ("static", "query", "denied", "search", "post", "reference", "mcp_search")
] + [(name, "v1") for name in ("bookmarks", *CATALOGS)] + [(kind, "") for kind in MCP if kind != "mcp_search"]


def request(port, case, selection, chapters, catalogs):
    kind, version = case
    service = {"denied": "query", "post": "search", "reference": "search"}.get(kind, kind)
    if kind in MCP:
        service = "mcp"
    if version in chapters:
        chapter, verse, term = chapters[version]
    translation = selection["translation"]
    reference = selection["reference"]
    domain = service + ".example.test"
    path = f"/{version}/{translation}"
    headers = {"Host": domain, "Accept-Encoding": "identity", "Connection": "close"}
    payload = None
    if service == "mcp":
        path = "/"
        headers["Accept"] = "application/json, text/event-stream"
        method, params, outcome = MCP[kind]
        if kind == "mcp_search":
            params = {**params, "arguments": {"translation": translation, "search": reference,
                                              "api_version": version, "limit": 1}}
        payload = {"jsonrpc": "2.0", "id": 1, "method": method, "params": params}
    elif service == "query" or kind == "reference":
        path += "/" + quote(reference, safe=":")
        if kind == "query":
            headers["Authorization"] = "Bearer " + os.environ["GB_TEST_TOKEN"]
    elif kind == "static":
        path += f"/{selection['book']}/1.json"
    elif service in catalogs:
        path = "/v1/topics.json" if service == "bookmarks" else f"/v1/{service}.json"
    elif kind == "post":
        payload = {"q": term, "limit": 3}
    else:
        path += "/" + quote(term) + "?limit=3"

    if payload:
        headers["Content-Type"] = "application/json"
    client = Origin("127.0.0.1", port, timeout=10)
    started = time.perf_counter()
    try:
        if payload:
            client.request("POST", path, json.dumps(payload), headers)
        else:
            client.request("GET", path, headers=headers)
        response = client.getresponse()
        body = response.read()
        observed = int(time.time())
        elapsed = (time.perf_counter() - started) * 1000
    finally:
        client.close()

    assert response.status == (401 if kind == "denied" else 200), (case, response.status)
    assert not response.chunked and not response.getheader("Content-Encoding"), case
    request_id = response.getheader("X-Request-ID", "")
    assert re.fullmatch("[0-9a-f]{32}", request_id), case
    assert response.getheader("Access-Control-Allow-Origin") == "*", case
    assert all(not key.lower().startswith("x-getbible-telemetry-") for key in response.headers), case
    cache = response.getheader("Cache-Control", "")
    cache_status = response.getheader("X-Cache-Status")
    row = dict(request_id=request_id, endpoint=domain, status=response.status, bytes=len(body), time=observed)
    if cache_status == "HIT":
        row["cache"] = cache_status
    record = f"{translation}_{selection['book']}_1"
    data = json.loads(body)
    if kind == "static":
        assert body == chapter and "public" in cache, case
    elif kind in catalogs:
        assert body == catalogs[kind] and "public" in cache, case
    elif kind == "denied":
        assert data["code"] == "unauthorized" and "no-store" in cache, case
        assert data.pop("instance") == "urn:request:" + request_id, case
    elif kind == "query":
        assert data[record]["verses"] == [verse], case
        assert "private" in cache and "no-store" in cache and cache_status != "HIT", case
    elif service == "search":
        assert data["query"]["kind"] == ("reference" if kind == "reference" else "search"), case
        assert data["results"][record]["verses"][0] == verse, case
        assert ("no-store" if kind == "post" else "public") in cache, case
        if kind != "reference":
            data["query"]["cache"].pop("checked_at")
    else:
        assert data["id"] == 1 and data["jsonrpc"] == "2.0" and "no-store" in cache, case
        row.update(mcp_method=method, mcp_outcome=outcome)
        if method == "tools/call":
            row.update(mcp_tool=params["name"])
        if kind == "mcp_search":
            result = data["result"]["structuredContent"]
            assert not data["result"]["isError"] and result["source"]["url"].startswith(
                f"https://search.example.test/{version}/{translation}/"), case
            data = result["data"]
            assert data["query"]["kind"] == "reference" and data["results"][record]["verses"] == [verse], case
        elif kind == "mcp_topics":
            result = data["result"]["structuredContent"]
            assert not data["result"]["isError"] and result["source"]["url"] == (
                "https://bookmarks.example.test/v1/topics.json"), case
            catalog = json.loads(catalogs["bookmarks"])["topics"]
            assert result["total"] == len(catalog) and result["count"] == 1, case
            data = result["data"]
            assert data["topics"] == catalog[:1], case
        elif kind.removeprefix("mcp_") in CATALOGS:
            name = kind.removeprefix("mcp_")
            result = data["result"]["structuredContent"]
            assert not data["result"]["isError"] and result["source"]["url"] == (
                f"https://{name}.example.test/v1/{name}.json"), case
            data = result["data"]
            assert data["schema"] == f"getbible-{name}-catalog-v1" and data == json.loads(catalogs[name]), case
        elif kind == "discovery":
            assert {item["version"] for item in data["result"]["structuredContent"]["apis"]} == {"v2", "v3"}
        elif kind == "bad_tool":
            assert data["result"]["isError"] is True
        elif kind == "bad_method":
            assert data["error"]["code"] == -32601
        else:
            assert data["result"] == {}

    # Compare stable bytes. Normalize the request ID, search check time
    # and MCP's independently timestamped wrapper around the native result.
    if kind in ("denied", "search", "post") or kind.startswith("mcp_"):
        body = json.dumps(data, sort_keys=True).encode()
    contract = [response.getheader("Content-Type"), cache, sha256(body).hexdigest()]
    return row, elapsed, cache_status, contract


def main(port, phase, directory):
    assert phase in ("baseline", "live", "offline", "recovery") and os.environ["GB_TEST_TOKEN"]
    selection = json.loads((directory / "selection.json").read_text())
    corpus = directory / "corpus"
    catalogs = {name: (corpus / name / "v1" / f"{name}.json").read_bytes() for name in CATALOGS}
    catalogs["bookmarks"] = (corpus / "bookmarks/v1/topics.json").read_bytes()
    chapters = {}
    for version in ("v2", "v3"):
        raw = (corpus / version / selection["translation"] / str(selection["book"]) / "1.json").read_bytes()
        verse = json.loads(raw)["verses"][0]
        assert verse["verse"] == 1 and verse["chapter"] == 1
        # Choose a complete word from the selected language, not an English literal.
        words = re.findall(r"(?<![\w'’-])[^\W\d_]{3,40}(?![\w'’-])", verse["text"])
        chapters[version] = raw, verse, max(words, key=len)

    def hit(case):
        return request(port, case, selection, chapters, catalogs)

    cases = CASES * 6
    # Warm each route once before concurrent calls, retaining every warm-up receipt.
    results = [hit(case) for case in CASES]
    with ThreadPoolExecutor(max_workers=4) as pool:
        results.extend(pool.map(hit, cases[len(CASES):]))
    records, timings, hits, contracts = zip(*results)
    assert len({row["request_id"] for row in records}) == len(records)
    for version in ("v2", "v3"):
        for kind in ("search", "reference"):
            assert any(hit == "HIT" and case == (kind, version) for hit, case in zip(hits, cases)), (kind, version)
    baseline = directory / "contract"
    if phase == "baseline":
        baseline.write_text(json.dumps(contracts[:len(CASES)]))
    expected = json.loads(baseline.read_text())
    for idx, contract in enumerate(contracts):
        assert contract == expected[idx % len(CASES)], (phase, cases[idx], "response changed")
    (directory / f"{phase}.json").write_text(json.dumps(records))
    stats = {f"p{p}_ms": round(sorted(timings)[math.ceil(len(timings) * p / 100) - 1], 3) for p in (50, 95, 99)}
    print("Docker origin", phase, json.dumps(dict(requests=len(records), hits=hits.count("HIT"),
                                                  expected_401=sum(r["status"] == 401 for r in records), **stats)))


if __name__ == "__main__":
    if not __debug__:
        raise SystemExit("Traffic acceptance requires assertions")
    try:
        main(int(sys.argv[1]), sys.argv[2], Path(sys.argv[3]))
    except AssertionError:
        raise
    except Exception as exc:
        # HTTP, JSON and mapping errors can include input fragments.
        raise SystemExit(f"Fixture traffic failed ({type(exc).__name__})") from None
