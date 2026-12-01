# Review burndown

Findings from the 2026-12-01 review of the Builder, the executor,
agentgateway, and the docker and kubernetes providers. This list is
separate from [BURNDOWN.md](BURNDOWN.md). Tick an item when its fix is
merged and the acceptance check under it passes. Do them in the order
below: the first four are defects in code that already ships; 5 is the
production-auth blocker already tracked in burndown section 6; the rest
are smaller correctness and scale items.

- [ ] 1. Keep credentialed calls on the approved origin
- [ ] 2. Stop pack code from inheriting the Builder's privileges and every secret
- [ ] 3. Keep registry and backend secrets out of Deployment specs and `docker inspect`
- [ ] 4. Stop mounting the Docker socket by default, and stop joining group 0
- [ ] 5. Replace shared development tokens before any non-local deploy
- [ ] 6. Close the OpenAPI preview fetch
- [ ] 7. Make a disabled origin stay disabled
- [ ] 8. Pin federated MCP tools to the catalog that was published
- [ ] 9. Redact backend secrets, and stop writing Basic credentials into gateway config
- [ ] 10. Load a workspace in one query batch, and make the test cap explicit
- [ ] 11. Close the small unfinished edges (doAs, advertised kinds)

## 1. Keep credentialed calls on the approved origin

An author can set a Python tool's `config.prefix` to an absolute URL.
`httpx` then calls that host instead of the connection's `base_url` and
still attaches the connection credential. WebHDFS `follow_redirects`
copies the same headers onto the backend's `Location`. Connections are
administrator-only; tool configuration is not. The credential leaves on
the first test, before the response is interpreted.

The same join is in `packs/hdfs.py`, `seedpacks/webhdfs_admin.py`,
`ranger_public.py`, `atlas_discovery.py`, `atlas_entities.py`,
`atlas_glossary.py`, `atlas_types.py`, `ozone_recon.py`,
`cdp_lakehouseopt.py`, `cdp_datacatalog.py`, and `trino_sql.py`.
`s3` builds relative paths only; the client check below still covers it.
Trino already reduces `nextUri` to a path in `page_path`; its `prefix`
is the remaining hole. `header_prefix` is also interpolated into header
names and needs to be a token.

**Fix.** Put the boundary in `ToolContext.client()`, so a pack cannot
forget it.

1. Add `factory.packs.api_path(prefix, suffix="")`. Require a path:
   one leading `/`, no scheme, no `//`, no backslash, no `.` or `..`
   segment. Return the joined path. Replace every `prefix + path` join
   listed above with it.
2. Subclass `httpx.Client` and use it inside `client()`. In
   `build_request`, compare the final URL's scheme, hostname, and port
   with the connection origin. Refuse anything else, including an
   absolute URL a pack passed by hand. Keep `follow_redirects=False`
   and `trust_env=False`.
3. Move redirect hosts off tool configuration. Add an optional
   `redirect_hosts` list on the connection (administrator-only, because
   connection writes already are). Each entry is a hostname, or
   `hostname:port`, with no scheme and no path. `follow_redirects` may
   stay in tool config. When it is set, a pack may follow one `Location`
   only if its scheme is `http` or `https` and its host is the
   connection host or a listed redirect host. Send the connection
   headers only to those hosts. Any other `Location` is an error that
   names the host and does not fetch it. HttpFS needs no list. A
   NameNode that redirects to DataNodes does not work until an
   administrator lists those DataNode hosts.
4. Validate `header_prefix` in the Trino pack as
   `^[A-Za-z][A-Za-z0-9-]{0,31}$` before it becomes a header name.
5. At tool save, if `config.prefix` is present, run it through
   `api_path` so the Builder rejects a bad prefix before a test.

**Done when.** A test with `prefix` set to `https://127.0.0.1/collect`
fails in `api_path` or in `build_request` and the test HTTP server
receives no request. A test with `follow_redirects` and a `Location`
of `http://127.0.0.1/steal` does the same. A Knox-style prefix
`/gateway/cdp-proxy-api/webhdfs/v1` still lists a directory on the
approved origin. A redirect to a host present in `redirect_hosts`
succeeds, and one that is absent does not.

## 2. Stop pack code from inheriting the Builder's privileges and every secret

`inspect_source` strips `FACTORY_*`, `DATABASE_*`, and `POSTGRES_*`
from the environment, then runs the pack as the Builder user.
`subprocess.run` does not start a new session, so a pack that forks a
grandchild survives the 15 second timeout. That process can read the
Kubernetes service-account token and, when the socket is mounted, the
Docker socket. The live executor does the opposite with secrets: it
keeps every `FACTORY_SECRET_*`, so one pack can read secrets belonging
to other connections.

In-process `exec` cannot hide a secret that the same process must use
to sign a request. The fix is two layers: least privilege now, and a
process boundary before untrusted packs are treated as isolated.

**Fix, layer 1 (this item).**

1. Give the inspection subprocess a new environment containing only
   `PATH`, `PYTHONPATH` (the services directory), `LANG`,
   `PYTHONDONTWRITEBYTECODE`, and `HOME` set to the temp directory.
   Copy nothing else from the Builder.
2. Start it with `start_new_session=True`. On timeout or return, kill
   the process group (`os.killpg`) and wait, so grandchildren die.
   Apply `setrlimit` for CPU, address space, and `nproc` in a
   `preexec_fn`.
3. In `start_executor`, stop copying every `FACTORY_SECRET_*`. Copy
   only the `secret_ref` and `keytab_ref` values of connections in
   that bundle. Continue to drop `DATABASE_URL`, management tokens,
   `FACTORY_MCP_TOKEN`, `FACTORY_K8S_TOKEN`, and `FACTORY_CAI_API_KEY`.

**Fix, layer 2 (follow-on, still this item).** Run project-pack code
in the inspection child and in the executor with no secret material
in the process. `ctx.client()` sends the relative request to a
loopback forwarder started by the supervisor. The forwarder holds the
one connection secret, checks the origin rule from item 1, and performs
the HTTP call. Built-in and seed packs can keep using in-process
credentials until that forwarder exists; project packs must use it
before they run. The forwarder is the same boundary the gateway already
is for declarative HTTP tools.

**Done when.** A pack whose top-level code forks and exits does not
leave a process behind (check the process group after save). A pack
that prints `os.environ` during inspection does not contain
`DATABASE_URL`, a management token, or a `FACTORY_SECRET_*`. A bundle
whose only connection references `FACTORY_SECRET_RANGER` starts an
executor whose environment has that variable and not
`FACTORY_SECRET_S3`. The hostile `sys.exit(3)` test still returns 422.

## 3. Keep registry and backend secrets out of Deployment specs and `docker inspect`

`server_environment` copies `DATABASE_URL`, `FACTORY_MCP_TOKEN`,
`FACTORY_AUTH_MODE`, the JWT settings, and every `FACTORY_SECRET_*`
into the document. Docker places them in `Env`. Kubernetes places them
in the pod template as literal `value`s. `kubectl get deployment -o yaml`
and `docker inspect` then show the registry password and the backend
credentials. `FACTORY_JWT_JWKS_FILE` is copied as a path, and the file
is not mounted, so a deployed Server with caller identity fails its
own settings check.

**Fix.**

1. Split `server_environment` into plain variables and secret
   variables. Plain: `FACTORY_SERVER_ID`, `FACTORY_DEPLOYED_RELEASE_ID`,
   `FACTORY_AUTH_MODE`, `FACTORY_ALLOWED_API_ORIGINS`,
   `FACTORY_GATEWAY_BIND`, `FACTORY_GATEWAY_PORT`,
   `FACTORY_PUBLIC_MCP_URL`, `FACTORY_JWT_ISSUER`,
   `FACTORY_JWT_AUDIENCE`, `FACTORY_LOG_DIR`, `FACTORY_LOCK_WAIT`.
   Secret: `DATABASE_URL`, `FACTORY_MCP_TOKEN`, every
   `FACTORY_SECRET_*`, and the JWKS bytes.
2. Kubernetes: create or replace a Secret named for the server
   (`daedalus-<name>`) and reference every secret key with
   `secretKeyRef`. Add `create`, `update`, and `delete` on secrets in
   that namespace to the Role in `deploy/kubernetes/builder.yaml`.
   Do not grant `get` or `list` on secret bodies to other workloads.
   Mount the JWKS as a volume from that Secret and set
   `FACTORY_JWT_JWKS_FILE` to the mount path. Delete the Secret when
   the Deployment is deleted.
3. Docker: write the secret block to a file on a volume created for
   that container, mode `0600`, owned by uid 10001. Mount it at
   `/var/run/daedalus/env`. The entrypoint sources that file when
   present and does not receive the values as `Env`. `docker inspect`
   shows the mount, not the password. Remove the file on delete.
4. The Builder's own Deployment manifest should use `secretKeyRef`
   for the example values that are still `stringData` placeholders, so
   the sample matches the provider.

**Done when.** After a kubernetes deploy against the fake API, the
Deployment JSON contains `secretKeyRef` and no `DATABASE_URL` value.
After a docker deploy against the fake Engine API, `Config.Env` does
not contain `FACTORY_MCP_TOKEN` or any `FACTORY_SECRET_*`, and the
container spec mounts the env file. A Server whose Builder has
`FACTORY_JWT_JWKS_FILE` set starts with that file present at the path
in its environment. The existing provider tests cover the split.

## 4. Stop mounting the Docker socket by default, and stop joining group 0

`deploy/container/compose.yaml` mounts `/var/run/docker.sock` into the
Builder while `FACTORY_DEPLOYMENT_PROVIDER` defaults to `manual`.
`group_add` defaults to `${DOCKER_GID:-0}`, so an unset `DOCKER_GID`
adds supplementary group 0. The file also publishes the Builder on
all host interfaces. The dev `compose.yaml` already binds to
`127.0.0.1`.

**Fix.**

1. Remove the socket volume and `group_add` from the base builder
   service.
2. Add `deploy/container/compose.docker.yaml` that is applied only when
   the provider is docker. It mounts the socket and sets
   `group_add: ["${DOCKER_GID:?Set DOCKER_GID to the socket group}"]`
   with no default. Document the two-file command next to the existing
   docker-provider paragraph in the README. Docker Desktop still needs
   `DAEDALUS_BUILDER_USER=0` or a TCP engine; say that only in that
   paragraph.
3. Publish the Builder and the manual Server as
   `127.0.0.1:${PORT}:8000` and `127.0.0.1:${PORT}:8081`. An operator
   who wants a non-loopback bind sets `DAEDALUS_BIND_ADDRESS` and the
   compose entry uses it, defaulting to `127.0.0.1`.

**Done when.** `docker compose -f deploy/container/compose.yaml config`
shows no socket mount and no `group_add`. Adding the overlay without
`DOCKER_GID` fails interpolation. With the overlay and a gid, the
socket is present and group 0 is not. The rendered ports are on
`127.0.0.1` unless `DAEDALUS_BIND_ADDRESS` is set.

## 5. Replace shared development tokens before any non-local deploy

`Settings` accepts only `development-token` and `development-open`.
Roles are long-lived shared bearer tokens. The public MCP port is one
shared key, or any JWT from the issuer when `FACTORY_JWT_AUDIENCE` is
empty. `confirm_write` is enforced only on `POST /api/tools/{id}/test`.
A published delete, upload, or snapshot is callable by every client
that has the MCP credential. Burndown section 6 already owns OIDC.
This item is the concrete shape of that work, plus the guards that
should land before it.

**Fix.**

1. Keep both development modes, and refuse to start the Builder when
   `FACTORY_AUTH_MODE=development-open` and `FACTORY_BUILDER_BIND` is
   not a loopback address. Log a single warning when the mode is
   `development-token` and the bind is not loopback. Do not invent a
   third mode that behaves the same and only renames the risk.
2. When `FACTORY_JWT_ISSUER` is set, require `FACTORY_JWT_AUDIENCE`.
   The gateway config already omits `audiences` when the audience is
   empty; that is the hole.
3. On the live executor, enforce `effect`. The bundle already stores
   it and then ignores it. A write tool is called only when the
   gateway has authenticated a caller (JWT mode). In shared-key mode,
   write tools stay available, and the server log says so at startup,
   because a second confirmation header would break real agents
   without adding a caller.
4. The production replacement, tracked here until burndown section 6
   is done: the Builder verifies an OIDC access token (issuer, audience,
   and a role claim mapped to administrator, author, publisher, or
   viewer). The MCP port requires a JWT with the configured audience.
   Per-tool caller policy is a later slice: a tool may list the roles
   allowed to call it, defaulting to any authenticated caller for reads
   and to publisher for writes, checked in the executor from `jwt`
   claims the gateway already forwards as the caller.

**Done when.** `development-open` with `FACTORY_BUILDER_BIND=0.0.0.0`
exits during startup. JWT mode with an empty audience exits during
startup. A unit test shows a write tool's effect is present on the
executor entry and that shared-key mode logs the write warning. The
OIDC slice is not part of this checkbox; it stays open on the feature
burndown until the role claim is verified in `tests/test_auth.py`
against a generated issuer, the same way caller identity is tested now.

## 6. Close the OpenAPI preview fetch

`POST /api/openapi/preview` is open to every role, including viewer.
It resolves the host, rejects some private addresses, then lets `httpx`
resolve the name again. A name that answers with a public address and
then a private one passes the check. `100.64.0.0/10` and multicast are
not covered on every Python version by the flags in use.
`yaml.safe_load` still expands aliases inside the 1 MiB cap.
Redirects are already off; keep them off.

**Fix.**

1. Require author (`require("author")`).
2. Add `factory.net.public_address(ip)`. Unwrap IPv4-mapped IPv6.
   Reject anything that is not global, plus these networks explicitly
   so the result does not depend on the Python patch level:
   `0.0.0.0/8`, `10.0.0.0/8`, `100.64.0.0/10`, `127.0.0.0/8`,
   `169.254.0.0/16`, `172.16.0.0/12`, `192.168.0.0/16`,
   `192.0.2.0/24`, `198.51.100.0/24`, `203.0.113.0/24`, multicast,
   and the IPv6 equivalents (loopback, link-local, ULA `fc00::/7`,
   multicast).
3. Connect to the address that was checked. Build the request URL with
   that IP and send the original hostname as `Host` and, for HTTPS, as
   the TLS server name. Use one address family from `getaddrinfo` and
   refuse if any resolved address fails the check, which is the current
   "any private address rejects the host" rule, applied to the socket
   that is actually used.
4. Load YAML with a `SafeLoader` whose `ignore_aliases` returns true,
   so anchors are not expanded. Reject a document whose parsed form
   exceeds the same 1 MiB bound.

**Done when.** A preview of a hostname that resolves to `100.64.0.1`,
`224.0.0.1`, or `0.0.0.0` returns 422 and opens no connection. A
fixture transport records the IP it was given and it equals the IP
that passed the check. A YAML document of nested aliases returns 422
without allocating the expanded tree. A viewer token receives 403.

## 7. Make a disabled origin stay disabled

`policy_origins` returns enabled rows, or, when that list is empty,
`FACTORY_ALLOWED_API_ORIGINS`. Disabling or deleting every origin
turns the environment list back on. Origins are allowed to be private:
Hadoop, Ranger, and the mock API are internal. Do not copy the OpenAPI
public-address check onto origin registration.

**Fix.** If the server has any `api_origins` rows, return only the
enabled ones, including an empty list. Use the environment list only
when the server has never had a row, which is the bootstrap case
`list_origins` already special-cases. An author may register an
internal origin; creating a connection to it stays administrator-only.
No metadata-address exception is required on this item, because an
unused origin does not fetch anything.

**Done when.** A server with one origin row set to `enabled=false`
compiles no connection to the environment origin, and
`GET /api/workspace` reports `allowed_api_origins: []`. A server with
no origin rows still shows the environment list. Existing tests that
bootstrap from `FACTORY_ALLOWED_API_ORIGINS` keep passing.

## 8. Pin federated MCP tools to the catalog that was published

Publish records discovered tool names and checks them once.
`gateway_config` then adds the upstream as an `mcp` target with only
a host. Agentgateway 1.6.0 `LocalMcpTarget` has no tool allowlist, so
a tool added upstream later is served. Individual `kind: mcp` tools
already call one upstream tool by name through the executor.

**Fix.** When a connection is federated, compile each discovered name
into an executor tool of `kind: mcp` (local name, upstream name, and
the schema captured at discovery), and do not add an `mcp` gateway
target for it. The published catalog is then the OpenAPI surface of
the executor, which cannot grow a tool the release did not snapshot.
Republish after a fresh connection check to pick up upstream additions.
Keep the current "add tools individually" path as the same compiler
output with a subset of names. Upstream behavior of a pinned tool can
still change; that is a proxy, and the name set cannot.

**Done when.** A federation test publishes two tools, the upstream
gains a third, and `tools/list` on the live port still returns the
two. The generated gateway config contains an executor OpenAPI target
and no `mcp` host for that connection. Name collisions with local
tools still fail at compile, as they do now.

## 9. Redact backend secrets, and stop writing Basic credentials into gateway config

`safe_error` and `safe_error_json` redact management tokens,
`FACTORY_MCP_TOKEN`, and the Cloudera API token. They do not redact
`FACTORY_SECRET_*` values, `DATABASE_URL`, the Kubernetes token, or
the Workbench API key. Audit rows are readable by every role. Basic
mode writes `Authorization: Basic ...` into gateway JSON because
`requestHeaderModifier.set` only accepts a string. That file is mode
`0600`, and `GET http://127.0.0.1:15000/config_dump` is unauthenticated
inside the Server's network namespace, which is the executor's
namespace.

**Fix.**

1. Build the redaction list from the environment: every value of
   `DATABASE_URL`, `FACTORY_MCP_TOKEN`, `FACTORY_K8S_TOKEN`,
   `FACTORY_CAI_API_KEY`, `FACTORY_CLOUDERA_API_TOKEN`, management
   tokens, and `FACTORY_SECRET_*`, plus the substring after the first
   colon for basic, S3, and CDP secrets. Ignore values shorter than
   8 characters. Replace longest-first so a short token is not left
   inside a longer one. Use that list in `safe_error`,
   `safe_error_json`, and the controller's activation error.
2. Stop embedding the Basic header in gateway config. For a `basic`
   connection, give the declarative HTTP target to the executor
   forwarder from item 2, which reads the `0600` secret file and sets
   the header. Until that forwarder exists, generate a one-route
   loopback process that does only that, and point the gateway host
   at it. `config_dump` then contains the loopback URL, not the
   password. Static bearer mode already uses a file reference; leave
   it.
3. Leave the admin listener on `127.0.0.1`. After item 2, pack code
   no longer needs to be able to read it to steal a backend password.

**Done when.** A raised error whose text contains
`FACTORY_SECRET_RANGER`'s value is stored in the audit row and returned
to the client as `[REDACTED]`. A generated gateway config for a basic
connection has no `Basic ` substring. `config_dump` during verification
has no `Basic ` substring. The static-token file reference still
validates against the vendored schema.

## 10. Load a workspace in one query batch, and make the test cap explicit

`tool_json` loads the server row and the active release for every
tool. The server list runs two `COUNT` queries per server. Tool tests
and connection checks correctly start a private executor and gateway,
and a process-wide semaphore of 2 serializes them. That cap is easy
to misread as a bug.

**Fix.**

1. In the workspace handler, load the server, the active release, and
   the pack digests for the packs in use once. Pass them into
   fingerprint and published-state calculation. Do not change the
   response shape.
2. Replace the per-server counts with one grouped query for tools and
   one for connections.
3. Read the semaphore size from `FACTORY_TEST_SLOTS` (default 2, minimum
   1, maximum 8). Log it at startup. Do not reuse a candidate gateway
   across tests: isolation is the point of the cost.

**Done when.** A workspace of 20 tools issues a constant number of
SQL statements rather than one per tool (assert with the SQLAlchemy
echo or a query counter in the test). `FACTORY_TEST_SLOTS=1` makes a
second overlapping test return 429. The default remains 2.

## 11. Close the small unfinished edges

These are the review notes that are already called unfinished, reduced
to the change that belongs on this list. Kerberos, per-connection CA
bundles, OIDC, the Korean wording review, and the image SBOM stay on
[BURNDOWN.md](BURNDOWN.md) sections 5 and 6.

**Fix.**

1. `proxy-doas` is selectable and fails on every call. Reject it in
   `auth.validate` with "Proxy authentication is not available in this
   build" so a connection cannot be saved. Remove it from the
   connection dialog's mode list, and from `MODES`, until the Kerberos
   item in burndown section 5 lands. Keep the unit test that expects
   the refusal, and point it at save time.
2. The workspace payload advertises `"kinds": ["http", "python"]`
   while `kind: mcp` tools exist. Advertise `http`, `python`, and `mcp`.

**Done when.** `POST /api/connections` with `auth_mode: proxy-doas`
returns 422 and writes no row. `GET /api/workspace` includes `mcp` in
`limits.kinds`. The dialog no longer offers doAs.
