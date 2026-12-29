# Disposable Docker and RustFS tests

The [upgrade workflow](../.github/workflows/upgrade-acceptance.yml) runs the
RustFS test on an isolated amd64 GitHub runner in parallel with the existing
amd64 and arm64 Docker upgrade tests. It uses the PR's package and Dockerfile,
checks the installed revision against the checkout and starts the local image.
The comparison image is pinned to the published 3.8.0 digest. Neither image
is published. The RustFS job has a 35-minute limit.

## Inputs

The private test runs for same-repository pull requests and manual dispatches.
External fork and Dependabot runs do not receive the private inputs. Make the
six Actions secrets from [octoleo/git-user](https://github.com/octoleo/git-user#inputs)
available to the test repository. Use a dedicated automation identity with
read access to the five input repositories.

| Action input | Actions secret |
| --- | --- |
| `gpg-key` | `GPG_KEY` |
| `gpg-user` | `GPG_USER` |
| `ssh-key` | `SSH_KEY` |
| `ssh-pub` | `SSH_PUB` |
| `git-user` | `GIT_USER` |
| `git-email` | `GIT_EMAIL` |

The pinned action sets up an isolated Git home. The test fetches only selected
paths from the default branches via shallow, blob-filtered Git over SSH.
No personal access token or production storage credentials are needed. Missing
credentials trigger a clearly labelled rehearsal with generated data so the
Docker and storage tests can still run. That job fails its final check until
it has run with all five real repositories. Once the six secrets are set,
re-run the failed job. A failed SSH login or missing path fails immediately.
There is no fallback to a live API.

- `getbible/v2_scripture` and `getbible/v3_scripture` supply the same selected book,
  its first chapter and book index. The fixture limits the index and translation
  document to that one book so search loads a consistent corpus.
- `getbible/bookmarks` supplies the index, topic list and selected chapter index.
- `getbible/commentaries` and `getbible/dictionaries` supply their v1 catalogs
  and one module's metadata each.

The workflow run number cycles through King James, Afrikaans Ou Vertaling
and Webster's Bible, paired with Genesis, Psalms, Isaiah, Matthew, John and
Revelation. All 18 pairs occur over 18 consecutive run numbers. A retry
keeps the same selection. Both releases use the same files in each run.

## Checks and cleanup

The test deploys seven domains using the normal CLI. It checks static,
query and search v2 and v3, the root MCP protocol including tools against
both versions, and bookmarks, dictionaries and commentaries v1. It compares
responses and exercises cache validators, token access, rejection, discovery,
documentation and readiness. Traffic runs before the upgrade, with live
shipping, with RustFS stopped and after recovery. The summaries give
request counts, expected rejections, cache hits and p50/p95/p99 latency.
Shared-runner timings are diagnostic.

The job keeps a separate copy of the stopped fixture state and logs while
upgrading the disposable working volumes in place. The original filesystem
identities allow matching 3.x ingestion offsets. The test checks that the
3.8.0 collector committed the measured traffic, adds one unread historical
record and verifies that a failed move preserves its inputs. It restarts the
shipper, restores RustFS and resumes the move. DuckDB on the runner reads the
Zstandard Parquet objects using a separate reader identity. It reconciles
HTTP receipts, status, bytes, timestamps and MCP outcomes, checks the
completion manifest and confirms local cleanup. RustFS uses a private bucket,
per-run prefix and generated credentials. Only the disposable runner uses
HTTP over the local Docker network.

The Git identity is removed before the containers start. The test stores
all private inputs, local fixture repositories, logs, objects and receipts
outside the build context. They are removed on exit and the hosted runner is
discarded. The private job uploads no test data or log artifacts. Only
progress, aggregate results and diagnostic source locations are printed.
