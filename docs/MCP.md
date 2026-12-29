# Dedicated MCP domain

The project documentation website is [getBible.net](https://getBible.net).
Read the [MCP usage guide](https://getBible.net/mcp) for client instructions.
The official MCP protocol endpoint is [https://mcp.getbible.net/](https://mcp.getbible.net/).

Deploy MCP as its own service on an operator-configured domain. Clients connect
to the domain root, for example **`https://mcp.example.org/`**. One protocol
endpoint covers every supported upstream API version; tools select those
versions through their arguments.

The installable **`getbible-mcp==2.2.0` PyPI package** owns the protocol, tools,
resources, prompts and API contracts. This engine owns the domain, Python
runtime, ASGI host, systemd lifecycle, local origin routing and nginx
configuration. Query and search remain separate services on their own domains.

## Deploy and maintain

Publish and verify the pinned MCP wheel on PyPI before deploying the service
or building its production image. Production deployments install the released
package; they do not install MCP from Git or another checkout.

The 2.2.0 parent requires `mcp==2.3.0`. Keep `mcp-types` at the same
version. Installing SDK 2.4.0 alongside this parent fails during dependency
resolution. Starlette can be updated independently in both the host manifest
and its lock file.

For the next SDK upgrade, first test and publish a compatible
[getbible-mcp release](https://github.com/getbible/mcp). Then update the parent
in `src/apps/mcp/pyproject.toml` and resolve the parent, SDK and types together
in `src/apps/mcp/requirements.txt`. Verify the full supported Python matrix,
`pip check`, the MCP integration test and both offline image bundles before
release. Dependabot skips routine standalone SDK and types version proposals.
Security updates and the daily dependency audit remain enabled.

The examples use the native APT command. In a Docker root shell use `getbible`;
in the native source checkout use `sudo ./getbible.sh` with the same arguments.

Create the dedicated domain:

```bash
sudo getbible-api deploy mcp --domain mcp.example.org --python 3.12
```

Configure the MCP client with `https://mcp.example.org/`. The root path speaks
MCP directly, without version folders or an additional path suffix. A normal
browser request is not a protocol check: an MCP client discovers the server's
supported protocol versions and capabilities before listing or calling tools.

Manage the domain's service:

```bash
sudo getbible-api mcp status mcp.example.org
sudo getbible-api mcp configure mcp.example.org --python 3.12
sudo getbible-api mcp update mcp.example.org
sudo getbible-api mcp rollback mcp.example.org
```

The Deploy menu offers **MCP service at its dedicated domain root**. The domain's
MCP menu provides configuration, updates, rollback and its service journal.
Hostname, publication state and TLS belong to this dedicated domain. Package
updates retain its configured identity and upstream settings.

Deployment accepts `--access open|metered|token`, `--python`, `--origin`,
`--env-file` and the normal `--staged` or `--live` selection. Omitting the
publication flag uses `DEFAULT_DEPLOY_MODE`. A staged MCP domain remains staged
through updates; use the standard domain go-live action when it is ready for
public traffic. TLS ownership follows the engine's existing managed or external
TLS configuration. See [staged domains and go-live](NEW_SERVER.md).

To stop serving MCP and remove its managed domain, use the normal domain action:

```bash
sudo getbible-api remove mcp.example.org
```

## Choose a tool profile

Existing MCP domains keep the default `full` profile. Its 23 tools include
the developer operations and the new dictionary, commentary and topic tools.
Keep [the general endpoint](https://mcp.getbible.net/) on this profile so
existing clients can continue to use `call_api_operation`.

For a separate study service, put this setting in that domain's environment
file, alongside any custom upstream settings.

```dotenv
GETBIBLE_MCP_PROFILE=study
```

For example, with the file saved as `/etc/getbible/study.env`, deploy a
dedicated domain or configure an existing study domain.

```bash
# New study domain
sudo getbible-api deploy mcp --domain study.example.org --env-file /etc/getbible/study.env

# Existing study domain
sudo getbible-api mcp configure study.example.org --env-file /etc/getbible/study.env
```

Connect to `https://study.example.org/` and request `tools/list`. The
`study` profile exposes 16 read-only tools, including `get_dictionary_entry`,
`get_commentary_passage` and `get_topic`. It omits the generic API executor
and developer tools. The server selects the profile for the whole domain.
To restore the full set, set `GETBIBLE_MCP_PROFILE=full` in the same file and
run `sudo getbible-api mcp update study.example.org`.

## Local upstream routing

The default upstream service names are the official GetBible domains. Requests
connect to the configured local nginx origin, preserving each upstream's Host
header and public source URL. The service never connects to public Bible APIs.
External TLS deployments default to the configured local HTTP origin port;
native managed TLS defaults to `https://127.0.0.1:443` with each upstream's real
TLS server name and certificate verification. `--origin` overrides the local
address when required.

Use an existing absolute environment file with `--env-file` when this
installation uses different upstream domain names. For example:

```dotenv
GETBIBLE_API_V2_BASE=https://api.example.org/v2
GETBIBLE_API_V3_BASE=https://api.example.org/v3
GETBIBLE_QUERY_V2_BASE=https://query.example.org/v2
GETBIBLE_QUERY_V3_BASE=https://query.example.org/v3
GETBIBLE_SEARCH_V2_BASE=https://search.example.org/v2
GETBIBLE_SEARCH_V3_BASE=https://search.example.org/v3
GETBIBLE_DICTIONARIES_BASE=https://dictionaries.example.org/v1
GETBIBLE_COMMENTARIES_BASE=https://commentaries.example.org/v1
GETBIBLE_BOOKMARKS_BASE=https://bookmarks.example.org/v1
```

These names must identify domains served by that local nginx origin. Missing
or private upstream data retains its normal HTTP failure; MCP does not bypass
source-domain access controls. This integration targets public source domains.
Source-domain metering records local service calls separately from callers of
the MCP domain. Bearer tokens are never forwarded across domains.

The environment file is authoritative service configuration and remains
independent of package releases. The library and host validate its settings
before starting a candidate.

## Updates, readiness and rollback

Each update builds an isolated release, starts an ASGI candidate on its own
Unix socket, checks readiness, tests/reloads nginx, then promotes the candidate.
Previous nginx workers keep their backend until their requests drain. Retained
releases support rollback.

The root MCP endpoint follows the dedicated domain's access policy, disables
proxy caching and buffering, and accepts protocol POST. The service runs with
a 256-MiB memory ceiling; aggregate planning reserves both serving and candidate
memory during updates.

## Traffic reporting

The [log archive](LOGGING.md) preserves MCP service classification and request IDs.
A separate analysis can filter by domain and time to inspect requests,
status, latency and errors, with protocol method, tool, client name/version,
user-agent and upstream service/API-version/operation details when available.
Client names and versions come from metadata supplied by the client.

Join protocol metadata to nginx by origin, domain and request ID. Count the nginx record once. Requests rejected before they reach the
MCP process, malformed requests and robot traffic still belong to the MCP
domain's reporting. Protocol and tool failures remain visible even when their
HTTP response status is 200.

Reporting excludes raw tool arguments, request bodies and credentials. It may
retain safe token identifiers and authentication state. Upgrading preserves
3.x history locally. Starting the [historical move](LOGGING.md) authorizes
automatic removal of unchanged historical sources once RustFS acknowledges
the data and completion manifest. Keep an independent recovery backup.

## Docker and package validation

Docker images bundle the pinned Python packages as wheels at image-build time.
Domain deployment, service updates and container startup use those bundles
without fetching packages or compiling code. A new image applies the normal
domain transaction after restoring saved service state.

Before the package is published, tests may install an explicitly supplied
local release wheel:

```bash
GB_TEST_MCP_WHEEL=/absolute/path/getbible_mcp-2.2.0-py3-none-any.whl tests/run.sh
```

This test-only option does not change production requirements.
