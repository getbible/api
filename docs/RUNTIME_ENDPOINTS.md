# Runtime domains and their endpoints

A runtime domain serves Python services built on the getBible librarian,
running as their own system user in immutable releases, behind systemd
sockets, proxied and cached by nginx. Two kinds exist today, one domain of
each per server:

| Kind | Domain (typical) | Route | Librarian call |
| --- | --- | --- | --- |
| `query` | `query.getbible.net` | `GET /{version}/{translation}/{reference}` | `select()` |
| `search` | `search.getbible.net` | GET or POST `/{version}/{translation}/{search string}` | `search()` (and `select()` when the string is a reference) |

Both kinds support `v2` and `v3`. Select the version when deploying a domain or
adding an endpoint through the CLI, terminal menu or dashboard. The selected
version controls both the public route and the local scripture folder; it is
independent of the manager's release number.

Both read the Bible files from an existing local folder, normally the data
root of the static domain that serves `api.getbible.net`. Remote repository
URLs are refused; no runtime scripture request calls the public API.
The static endpoint that publishes each version uses its own repository and
deploy key. Runtime services read the resulting local files and do not use
those SSH credentials; see [STATIC_ENDPOINTS.md](STATIC_ENDPOINTS.md).

Sync the matching static endpoint before creating a runtime endpoint. Choose
`/srv/getbible/api.getbible.net` as the parent root for either version:

| Runtime version | Local scripture folder |
| --- | --- |
| `v2` | `/srv/getbible/api.getbible.net/v2/` |
| `v3` | `/srv/getbible/api.getbible.net/v3/` |

The terminal menu and dashboard list available, enabled static endpoints for
the selected version and show the actual folder each choice reads. You can also
enter an existing absolute local root containing the selected version folder.
Creating a domain, adding a version or changing its repository is refused
while that version directory is missing. A v2 folder cannot supply a v3 runtime.
The selected path stays on the static endpoint's published symlink so new
syncs remain visible; it never pins the runtime to one retained release.

The upstream repositories are trusted. Setup checks only that the selected
version directory is available. It does not scan scripture content or
revalidate checksums. Runtime checksum files are optional. The pinned librarian
still checks any published checksums it encounters while loading data and
uses content hashes for its cache; removing that library behavior requires
a public librarian option.

Query and search require Librarian 3.1.1 or newer so nested source metadata
does not encounter the older fixed nesting-depth ceiling during startup or
requests. The library handles metadata traversal; runtime resource allocation
and response contracts remain unchanged. Deploy the updated manager or image
through the normal update process to install the corrected dependency in a new
generation, replacing any temporary edits to an older installation.

## Endpoints: one service per version

A runtime domain's endpoints are its versions. Every endpoint is its own
service: its own release and generations under `/opt/getbible/<kind>/<label>/`,
its own units (`getbible-<kind>-<label>-<generation>`), sockets
(`/run/getbible/<kind>/<label>/`), librarian cache
(`/var/cache/getbible/<kind>/<label>/`), environment file
(`/etc/getbible/endpoints/<domain>/runtime-<label>.env`), application log
(`/var/log/getbible/<domain>/app/<label>.log`) and settings
(`/etc/getbible/endpoints/<domain>/versions/<label>.conf`). nginx routes
`/v2/` to the v2 service and `/v3/` to the v3 service; `/`, the short forms
(`/John3:16`), `/healthz` and `/readyz` go to the **default endpoint**
(Domain > Endpoints > Choose the default; `version default DOMAIN vN`).

Which versions a kind can serve is declared by its implementations under
`src/apps/`: `src/apps/<kind>/manifest.conf` lists the versions that code
supports (`SUPPORTED_VERSIONS`); a version that needs code of its own lives in
`src/apps/<kind>-<version>/` with a manifest of its own. The tool never
hard-codes a version: the deploy walkthrough and `version add` offer what the
implementations declare, and a version nobody implements is refused. Adding
`v3` to a running domain is one action (Domain > Endpoints > Add a version):
its release is built, its service started and checked for readiness, nginx
switches to the new configuration in one reload, and the domain's pages and
`versions.json` list the new endpoint. Removing an endpoint stops its service
and deletes its releases and cache; the last endpoint cannot be removed
(remove the domain instead).

A domain may instead serve a **single version at its root** (deploy with
`--root`, or answer yes to "Serve it at the domain root"): the endpoint's
label is `root`, `https://search.getbible.net/kjv/faith%20hope` is the route,
and nginx prepends the version the service speaks to every request on its
way to the service and strips it from the service's redirects again; the
access rules apply as on any other domain. Such a domain cannot add other
versions later; a domain with version folders can.

## Response data and v3 metadata

The runtime passes the librarian's result through without rebuilding its verse
objects. Query results remain keyed by `{translation}_{book}_{chapter}`, and
search keeps its `query`, `results` and `matches` envelope. Chapter entries carry
the compact API translation metadata, book/chapter identifiers and `ref` values.
Full translation catalog metadata is available from the static API.

V3 retains the same core verse fields and can add metadata when the source
provides it:

| Verse member | Meaning |
| --- | --- |
| `paragraph` | `true` when the verse begins a paragraph |
| `tokens` | Words in reading order, with word positions and source lexical attributes such as `lemma`, `morph`, `xlit` and `src` |
| `spans` | Source annotations with inclusive token ranges (zero-based) and word ranges (one-based; zero when unlocated) |

These members are optional; the runtime does not manufacture them for a v2
source or a v3 verse that lacks them. Other source verse members, including
nested values, are retained. Chapter-level `editorial` from static v3 documents
is excluded from the librarian's assembled query/search chapter results.
The [v3 source OpenAPI](https://api.getbible.net/v3/openapi.json) documents the
static documents; the runtime's own `/v3/openapi.json` describes its routes,
envelopes and preserved verse metadata. The source definitions are maintained
in the [v3 builder schemas](https://github.com/getbible/v3_builder/tree/master/schema).

## The query endpoint

- `/{version}/{translation}/{reference}` is the only data route. It takes no
  parameters; a query string answers `400 parameters_not_accepted`.
- References follow the librarian's grammar; several are joined with `;`.
  One unresolvable reference rejects the whole request with an RFC 9457
  `404` problem document (`invalid_reference`, or `not_found` when the requested
  scripture is unavailable).
- A missing reference, such as `/{version}/{translation}`, returns `404
  missing_reference`. An explicitly supplied unknown translation returns `404
  translation_not_found`. No missing or invalid input is replaced by a default
  verse or another translation.
- Valid shorter references redirect with `301` to their canonical route.
  `/{reference}` and `/{version}/{reference}` use the configured default
  translation when no translation was supplied. `/{translation}/{reference}`
  retains the supplied translation. Public documentation and health routes
  remain available independently of scripture requests.
- Responses are the librarian's chapter-keyed object, with an ETag and public
  caching in open/metered mode. Token-only responses use `private, no-store`
  and bypass both reads and writes of nginx's shared response cache.

## The search endpoint

- The search string is the last path segment; `/{version}/{search string}` without
  a translation redirects to the default translation.
- GET accepts filters in the URL query string. POST accepts the same query
  parameters and/or a JSON body (`Content-Type: application/json`). Both
  methods use the same search implementation. Precedence: path, then query
  string, then POST body, then the endpoint's configured defaults. GET does
  not require a body; omit filters to use their defaults.
- `q` and `translation` may travel in the query string or body when they are
  not in the path. A request without a search string answers `400
  missing_search`. Unknown or repeated parameters answer `400`.
- A search string that parses as a scripture reference returns that
  scripture in the same envelope with `query.kind = "reference"`.
- Search execution has a librarian deadline (5 s) and work budget. Its
  per-worker gate answers `503 busy` when a gate is occupied (a smaller
  share for expensive criteria); requests may already have queued in
  gunicorn before reaching it. Corpus loading and shared index preparation
  are separate from the execution deadline. A cold search can therefore
  exceed nginx's 15 s response timeout even while preparation continues.
- The translations named in the warm-up list (default `kjv`) are indexed
  before workers fork, so the first search after a restart is fast.

### Retaining every translation

The local `<version>/<translation>.json` is one complete translation; book and
chapter files are overlapping views, not additional search corpora. The
matching `<translation>.sha` is its content-version token. An unchanged SHA
reuses the index when freshness is checked; changed text needs a replacement
index. These reads remain local. The [V2 cache contract](https://github.com/getbible/mcp/blob/main/site/v2/cache-policy.md)
describes the scope hashes separately from HTTP validators and cache lifetimes.

A long `WARM_TRANSLATIONS` list alone does not keep every translation warm.
The pinned librarian retains four decoded translations and four client
corpora by default, with a separate process-wide corpus registry of eight.
All retention capacities must cover the intended set. Warm-up prepares the
default case/diacritics policy; other index variants may still build lazily.
The current search service has a 3 GiB ceiling and a 180 s startup timeout.

Budget memory for decoded text and search indexes, worker-private refreshes,
temporary search work and overlapping deployment generations. Pre-fork pages
are shared initially, so adding worker RSS values overcounts shared pages;
service memory or proportional set size is the useful measure. The source
catalog and MCP schema contain no measured resident-memory sizes. Do not
treat compressed JSON sizes or the MCP response-size cap as an all-warm RAM
estimate, or raise the warm list without sizing these resources together.

Both endpoints answer `/healthz` (liveness) and `/readyz` (the default
translation's actual scripture can be read). Every endpoint publishes its
documentation page at `/vN/` and its OpenAPI document at `/vN/openapi.json`;
the domain page at `/` lists the endpoints and `/versions.json` maps them to
their documents (see [PAGES.md](PAGES.md)). Search additionally exposes
`/probez` on its private Unix socket, which opens the search corpus and
executes a bounded search through the librarian; deployment checks it before
activation. nginx does not publish this probe. Public `/healthz` and
`/readyz` remain available, as do documentation and OpenAPI files, without
an API token. Readiness failures use an `application/problem+json` response
with status 503 and `Retry-After: 5`.

## How an endpoint is deployed

1. A system user `getbible-<kind>` (no shell, no home) in the
   `getbible-readers` group, shared by the kind's endpoints.
2. A unique root-owned release under `/opt/getbible/<kind>/<label>/releases/`
   with a virtual environment referencing a separately managed CPython
   interpreter and standard library under `/opt/getbible/python/`. The
   reviewed interpreter catalog is checksum-verified; package versions come
   from the implementation's pinned requirements. Releases retain
   `.python-version`, `.python-distribution` and `packages.lock`. `current`
   points to the active code; successful installation never upgrades a
   serving release in place.
3. A generation under `/opt/getbible/<kind>/<label>/deployments/` stores the
   environment, gunicorn configuration, unit files, a copy of the endpoint's
   record and its release reference together. `active` and `previous`
   identify the serving and rollback generations. The endpoint's
   `runtime-<label>.env` mirrors the active environment; both copies are
   root-only. Configuration changes create a new generation even when
   application code is unchanged.
4. Each generation has its own `getbible-<kind>-<label>-<generation>.socket`
   and `/run/getbible/<kind>/<label>/<generation>.sock` (`SocketGroup=www-data`,
   mode 0660). nginx continues using the old socket while the candidate starts.
5. Each generation's `.service` uses `Type=notify`; `ExecStartPre` runs the
   implementation's check module (readiness and warm-up), then gunicorn with
   `preload_app`. The sandbox: `ProtectSystem=strict`, `ProtectHome`, no
   capabilities, `MemoryDenyWriteExecute`, private devices and tmp, read-only
   everything except the endpoint's cache directory and the application log
   directory; plus the memory, CPU and task ceilings from the manifest as a
   drop-in.
6. After every candidate of the domain is ready, nginx switches to the new
   sockets using one validated graceful reload. Open/metered responses can
   use its GET/HEAD cache. It passes the request id and the token id
   upstream, never forwards the `Authorization` header, and replaces upstream
   CORS with its own.
7. Old services remain running until the pre-reload nginx workers exit.
   Worker identities include PID start times. A retirement service then stops
   the old backend; an old worker that remains alive delays retirement rather
   than losing its backend. Failures restore routing and prior deployment
   state of every endpoint, and manual rollback restores an endpoint's code
   plus settings while preserving the domain's current authentication. Keep
   memory available for overlapping generations, particularly search warm-up.

## Commands

These examples use the APT-installed manager. In a Docker root shell use
`getbible` with the same arguments. From a source checkout use `sudo ./getbible.sh`.

```sh
sudo getbible-api deploy runtime --domain query.getbible.net --kind query --version v3 --repository /srv/getbible/api.getbible.net --access metered --warm kjv --python auto
sudo getbible-api deploy runtime --domain search.getbible.net --kind search --version v3 --repository /srv/getbible/api.getbible.net --access metered --warm kjv --python auto
```

For existing v2 domains, add v3 alongside v2 and choose the default separately:

```sh
sudo getbible-api version add query.getbible.net v3 --repository /srv/getbible/api.getbible.net --warm kjv --python 3.14
sudo getbible-api version add search.getbible.net v3 --repository /srv/getbible/api.getbible.net --warm kjv --python 3.14
sudo getbible-api version default query.getbible.net v3
sudo getbible-api version default search.getbible.net v3
```

Adding v3 preserves the v2 endpoint and its settings. The explicit `version
default` command changes where unversioned routes lead. A fresh deployment can
serve a single selected version at the domain root by adding `--root`.
Maintenance commands continue to select endpoints by their version:

```sh
sudo getbible-api runtime versions
sudo getbible-api runtime query.getbible.net update --python 3.14        # every endpoint
sudo getbible-api runtime query.getbible.net v3 update --python 3.14     # one endpoint
sudo getbible-api runtime query.getbible.net redeploy
sudo getbible-api runtime query.getbible.net v2 set WORKERS 4
sudo getbible-api runtime query.getbible.net v2 rollback
sudo getbible-api status query.getbible.net
sudo getbible-api logs query.getbible.net app v2
sudo getbible-api logs query.getbible.net journal v2
```

The endpoint name may be left out of `set` and `rollback` when the domain has
one endpoint. The domain menu separates redeployment, application/dependency
updates, Python selection, rollback, logs and settings, each asking which
endpoint when there is more than one, and has an Endpoints screen to add or
remove a version and choose the default. Supported `set` keys: `WORKERS`,
`THREADS`, `WARM_TRANSLATIONS`, `DEFAULT_TRANSLATION`, `DEFAULT_REFERENCE`,
`ALLOWED_TRANSLATIONS`, `REPOSITORY`, `CACHE_TTL`. Values are checked before
activation.

For query endpoints, the saved `DEFAULT_REFERENCE` setting (environment
`QUERY_DEFAULT_REFERENCE`, CLI `--default-reference`) configures the readiness
probe and its documentation example only. Its default remains `Mat7:7`; it is
never substituted for a missing or unresolved client reference. This query
error policy does not change search's reference detection or search results.

`update DOMAIN` preserves each endpoint's selected exact Python patch while
applying checked-out code and dependency changes. Explicit `runtime DOMAIN
update` adopts the reviewed latest patch in each endpoint's current family;
`--python` selects a family or exact catalog patch. See
[UPDATING.md](UPDATING.md) for updates, failure recovery and operational
validation.
