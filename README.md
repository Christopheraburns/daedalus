# Daedalus MCP Builder

Build and test MCP tools locally with a persistent canvas, PostgreSQL registry,
and a supervised Agent Gateway. Track completed features and remaining work in
[the implementation tracker](docs/IMPLEMENTATION_STATUS.md).

## Local development

Prerequisites: Docker Desktop with Compose, Python 3 for setup, and the custom
runtime image described in [runtime/README.md](runtime/README.md).

```sh
python3 scripts/dev_setup.py
docker compose up --build -d
```

Open **http://localhost:5173**. The local Compose stack uses
`FACTORY_AUTH_MODE=development-open`, so the Builder enters as an administrator
without a management token. It binds every exposed port to `127.0.0.1` only.
The setup script preserves an existing `.env`; keep it private because it still
contains the separate MCP endpoint token. Set `MCP_FACTORY_RUNTIME_IMAGE` if your
runtime image has a different tag.

1. Add an API connection using `http://mock-api:8080`.
2. Click or drag **Find inventory item** onto the canvas.
3. Edit and save the tool, then validate it and run it in the test playground.
4. Review and publish. Wait for the release to become active.

Publishing runs the release in a temporary candidate gateway first. A running,
unpinned Server for that MCP server then hot-swaps to it and verifies the switch.
When no Server will (the server is not deployed yet, or it is a Workbench
deployment pinned to `FACTORY_DEPLOYED_RELEASE_ID`), the Builder activates the
release itself (audited as `release.active` with the reason); use **Deploy** to
roll it out.

Use **Import OpenAPI** in the left panel to inspect a Swagger/OpenAPI URL. The
Builder lists supported GET and POST operations without creating tools. Select
an operation to reuse an existing connection or create a new approved connection
and add that operation as a draft. The left building-blocks panel and right
inspector can be collapsed with their header controls for a wider canvas view.

The live MCP endpoint is **http://localhost:8081/mcp** and uses the separate
`FACTORY_MCP_TOKEN` as a Bearer token. Management tokens cannot access it.
Draft tests use isolated candidate gateways; saving a draft does not publish it.
Moving nodes only changes the saved layout. Release history can restore a
previous published snapshot while keeping the current drafts.

Backend source and UI source are mounted into Docker with reload enabled.
PostgreSQL data survives `docker compose down` and subsequent startup.
`docker compose down -v` deletes the local database, dependency and S3 data volumes.
After changing frontend dependencies, run `docker compose exec ui npm ci`.

```sh
docker compose ps
docker compose logs --tail=100 api server
docker compose exec ui npm run build
```

If a release is blocked, test every included tool after changing its definition
or connection. For a revision conflict, reload before saving. Add real backend
origins to `FACTORY_ALLOWED_API_ORIGINS` and recreate the API and Server services;
the same allowlist must apply to both. Browser origins are configured separately.

## Checks

Use a separate Compose project and ports to preserve your working drafts:

```sh
docker compose -p daedalus-checks --env-file .env --env-file tests/ports.env up --build -d
docker compose -p daedalus-checks --env-file .env --env-file tests/ports.env exec -T ui npm run build
docker compose -p daedalus-checks --env-file .env --env-file tests/ports.env restart api
docker compose -p daedalus-checks --env-file .env --env-file tests/ports.env exec -T api /opt/mcp-factory/venv/bin/python -m pytest -q -p no:cacheprovider tests
cd apps/builder-ui
npm ci
npx playwright install chromium
npm run test:e2e
cd ../..
python3 tests/check_restart.py
docker compose -p daedalus-checks --env-file .env --env-file tests/ports.env down
```

Backend tests create and remove unique PostgreSQL schemas. Browser tests author
fixtures in the separate test project's database. Never point these tests at a
shared deployment. Screenshots are stored under `apps/builder-ui/test-results/`;
request traces are disabled because requests contain local credentials.
For a fresh test database, use `down -v` with the same `-p daedalus-checks`
and environment-file arguments before starting the test project again.

## Run as containers anywhere

Daedalus does not depend on Cloudera AI Workbench. The services read their
configuration from `FACTORY_*` environment variables and `DATABASE_URL` only, and
[deploy/container/Dockerfile](deploy/container/Dockerfile) packages the Builder
and the Server in one image built from `python:3.12-slim` (the UI is built in a
Node stage; agentgateway is pinned by checksum for amd64 and arm64; the Python set
is the same lock as the Workbench runtime). The entrypoint takes one command:
`builder` (migrates the registry, then serves the UI and API on
`FACTORY_BUILDER_PORT`, default 8000), `server` (serves the MCP server named by
`FACTORY_SERVER_ID` on `FACTORY_GATEWAY_PORT`, default 8081) or `migrate`. In a
container both listen on all interfaces; set `FACTORY_BUILDER_BIND` or
`FACTORY_GATEWAY_BIND` to change that. The image records its Git revision in
`FACTORY_CODE_REVISION`, which `/healthz` and the UI show.

```sh
docker build -f deploy/container/Dockerfile --build-arg GIT_REVISION=$(git rev-parse --short=12 HEAD) -t daedalus:local .
docker compose -f deploy/container/compose.yaml --env-file .env up -d
```

[deploy/container/compose.yaml](deploy/container/compose.yaml) is the reference
deployment: PostgreSQL, the Builder, and one Server container per MCP server
(copy the `server` service and change `FACTORY_SERVER_ID` for each additional
server). Health: the Builder answers `GET /healthz` and `GET /readyz`; a Server
answers on its MCP port once its release is live, and its heartbeat shows in the
Builder.

### Deployment providers

`FACTORY_DEPLOYMENT_PROVIDER` chooses how the Builder's **Deploy** turns a published
release into a running Server. Every provider implements the same interface
([services/factory/providers](services/factory/providers)): deploy, refresh, stop,
delete, plus the facts the Deploy dialog shows (what it creates, the endpoint
pattern, configuration problems).

| Provider | Creates | Needs |
|---|---|---|
| `manual` (default) | nothing; shows the name, image and environment to create by hand | |
| `docker` | one container per MCP server, through the Docker Engine API | the Docker socket mounted into the Builder and usable by the Builder's unprivileged user: on Linux grant the socket's group (`DOCKER_GID` in the reference compose), on Docker Desktop run the Builder as root (`DAEDALUS_BUILDER_USER=0`) because the socket is mounted `root:root 755`; or `FACTORY_DOCKER_HOST=tcp://…`. Also `FACTORY_SERVER_IMAGE`; optional `FACTORY_DOCKER_NETWORK`, `FACTORY_DOCKER_PUBLISH` (host port, default on), `FACTORY_DOCKER_HOST_NAME` (for the endpoint) |
| `kubernetes` | one Deployment and Service per MCP server | a service account with the Role in [deploy/kubernetes/builder.yaml](deploy/kubernetes/builder.yaml) (or `FACTORY_K8S_API_URL` + `FACTORY_K8S_TOKEN`), `FACTORY_SERVER_IMAGE`; optional `FACTORY_K8S_NAMESPACE`, `FACTORY_K8S_CPU`, `FACTORY_K8S_MEMORY`, `FACTORY_K8S_IMAGE_PULL_SECRET`. Verified with the Builder running in a [kind](https://kind.sigs.k8s.io) cluster: `kind load docker-image daedalus:local`, apply the manifest with your image and a PostgreSQL Service, then Deploy from the Builder |
| `cloudera-ai` | a Cloudera AI Workbench application | `FACTORY_CAI_*` (filled from `CDSW_*` by the Workbench launcher) |
| `cloudera-bridge` | a customer bridge's application (legacy) | `FACTORY_CLOUDERA_*` |

`FACTORY_ENDPOINT_TEMPLATE` (for example `https://{name}.mcp.example.com/mcp`) sets
the endpoint clients are told about when an ingress fronts the Servers; otherwise
docker reports the published host port and kubernetes the in-cluster Service
address. Servers started by the docker and kubernetes providers receive the
Builder's `DATABASE_URL`, `FACTORY_MCP_TOKEN`, `FACTORY_AUTH_MODE`,
`FACTORY_ALLOWED_API_ORIGINS`, JWT settings and every `FACTORY_SECRET_*` variable,
plus `FACTORY_SERVER_ID` and the pinned `FACTORY_DEPLOYED_RELEASE_ID`. A redeploy
recreates a container under the same name (keeping its host port) or patches the
Deployment; Stop stops the container or scales the Deployment to zero; Delete
removes it. Deploy also adopts a container or Deployment that already carries the
server's label, so a lost registry record does not produce a duplicate.

## Cloudera Workbench preparation

The runtime image supplies dependencies; this repository supplies application
code. Pull the repository into the Workbench project, select the custom runtime,
and build the frontend:

```sh
cd apps/builder-ui
npm ci
npm run build
cd ../..
PYTHONPATH=services /opt/mcp-factory/venv/bin/python -m factory.migrate
```

Before migration and startup, configure `DATABASE_URL` as a
`postgresql+psycopg://...` URL for an external PostgreSQL database. Both
applications must use the same registry. Configure the management role tokens,
`FACTORY_MCP_TOKEN`, `FACTORY_ALLOWED_API_ORIGINS`, `FACTORY_BROWSER_ORIGINS`, and
`FACTORY_PUBLIC_MCP_URL`. This evaluation build requires an explicit
authentication mode: local Compose uses `development-open`; Workbench must use
`development-token` until production identity integration is implemented.
The Docker-only hostname `mock-api` will not exist in Workbench.

### PostgreSQL inside the Workbench project

When no external PostgreSQL is available, host the registry in a third
application. This needs a runtime built from the current `runtime/Dockerfile`
(it adds the PostgreSQL 16 server) and direct pod-to-pod networking in the
cluster.

1. Set `FACTORY_PG_PASSWORD` (16+ characters) as a project environment variable
   and leave `DATABASE_URL` unset.
2. Create an application with the script `postgres_app.py` and start it first.
   It initializes the data directory in project storage (`~/.daedalus/postgres`)
   and writes its current `IP:port` to `~/.daedalus/postgres-host`.
3. Run the migration from a session with `/opt/mcp-factory/venv/bin/python
   deploy/workbench/migrate.py` (it builds the database URL from that file, as the
   applications do; `python -m factory.migrate` alone needs `DATABASE_URL`), then
   start the Builder and Server applications. They read that file to build their
   database URL.

The pod IP changes whenever the PostgreSQL application restarts, so restart the
Builder and Server applications after it. Connections are password-protected
but not encrypted, and the data lives on network project storage: use this for
evaluation, not production.

Create one Builder application and one Server application for each deployed MCP
server in the same Workbench project. A dedicated Server application must set
`FACTORY_SERVER_ID` to the workspace ID shown in the Builder's server picker.
Use [the Server Application template](deploy/workbench/server-application.template.yaml)
to configure its runtime, launcher, registry access, and endpoint.

Workbench is one platform adapter: [deploy/workbench/workbench_env.py](deploy/workbench/workbench_env.py)
translates what Workbench provides (`CDSW_APP_PORT`, `CDSW_DOMAIN`, `CDSW_APIV2_KEY`,
`CDSW_PROJECT_ID`, `MCP_FACTORY_RUNTIME_IMAGE`, the project PostgreSQL's host file)
into the `FACTORY_*` variables and `DATABASE_URL` the services read, and the
launchers under `deploy/workbench/` supervise the process the way Workbench
applications need. Explicit `FACTORY_*` values set on the application win over the
derived ones. For the Builder application, set the Workbench application script to the
repository-root `app.py`. It delegates to `deploy/workbench/launch_builder.py`,
uses the `CDSW_APP_PORT` supplied by Workbench, and serves the built UI and
management API. Each generated MCP Server is a separate application; use
`mcp_server_app.py` or the rendered `deploy/workbench/launch_server.py` launcher
for that application, with its own `FACTORY_SERVER_ID`, release, database, and
MCP token settings.

Create the applications using these scripts:

- Builder: `deploy/workbench/launch_builder.py` serves the built UI and management
  API on the same application port.
- Server: `deploy/workbench/launch_server.py` runs the controller and MCP gateway.

The Builder's **Deploy** panel uses the provider chosen by `FACTORY_DEPLOYMENT_PROVIDER`
(see [Deployment providers](#deployment-providers) for the full list). On Workbench:

- `manual` (default) records a reviewable application intent and returns
  `ready_to_deploy`; create the application from the template by hand.
- `cloudera-ai` creates and manages the Server application through the
  Workbench API v2 from inside the project: Deploy creates the application (or
  updates and restarts it for a newer release), Refresh reads its live status,
  Stop and Delete act on it. Configuration defaults to what Workbench sets in a
  session: `CDSW_DOMAIN`, `CDSW_APIV2_KEY`, `CDSW_PROJECT_ID`. The Server's runtime is
  the Builder's own, looked up in the Runtime Catalog by its `ML_RUNTIME_*`
  metadata (or `MCP_FACTORY_RUNTIME_IMAGE` locally); override any of them with
  `FACTORY_CAI_API_URL`, `FACTORY_CAI_API_KEY`, `FACTORY_CAI_PROJECT_ID`,
  `FACTORY_CAI_RUNTIME_IDENTIFIER`, `FACTORY_CAI_SCRIPT` (the Server script as a path from the project
  root; by default worked out from where the repository sits, e.g. `daedalus/mcp_server_app.py`), and size with `FACTORY_CAI_CPU` /
  `FACTORY_CAI_MEMORY`. Set `FACTORY_CAI_BYPASS_AUTH=true` when MCP clients
  authenticate with a Knox JWT instead of a Workbench login. The deployed
  application pins `FACTORY_DEPLOYED_RELEASE_ID`; deploy again to roll a newer
  release out. Deploy, Stop and Delete act only on applications whose script is the
  Server launcher (`mcp_server_app.py` or `launch_server.py`): an application found by
  `FACTORY_SERVER_ID` or by name that runs anything else, such as the Builder, is
  refused with its name, never updated or restarted. So do not set `FACTORY_SERVER_ID`
  on the Builder. The provider is tested against a fake of the API and still needs
  verification on the target Workbench release.
- `cloudera-bridge` sends a versioned request to
  `FACTORY_CLOUDERA_API_BASE_URL/v1/daedalus/applications`, a customer-supplied
  bridge.

**Updating Daedalus in Workbench:** `git pull`; run
`PYTHONPATH=services /opt/mcp-factory/venv/bin/python -m factory.migrate` if new
migrations arrived; `npm run build` in `apps/builder-ui` if the UI changed; then
restart the Builder and Server applications (stop and start if a restart does not
take). The Builder's `/healthz` reports the code revision its process loaded, so you
can confirm the restart picked up the pull.

Both launchers relay the Builder's or controller's output into the application log. A copy in project storage is opt-in: set `FACTORY_LOG_DIR` (for example `/home/cdsw/.daedalus/logs`) and each run writes `<name>.log`, keeping the previous run as `<name>.previous.log`. When a process exits with an error, the launcher raises with the time, code revision, host and the last 40 output lines, so the cause shows in the Workbench application page.

The launchers require Workbench's `CDSW_APP_PORT`. They default to loopback
binding; verify the deployment's ingress requirements before overriding
`FACTORY_BUILDER_BIND` or `FACTORY_GATEWAY_BIND`. Gateway admin remains loopback
only. Actual Workbench ingress, registration, authentication, and MCP protocol
qualification remain unverified; see [compatibility.yaml](compatibility.yaml).

## Export and import

**Export** (header, any role) downloads the selected server as
`<name>.daedalus.json` (format `daedalus-server/v1`): approved origins,
connections with secret *names* only, tools, canvas layout, MCP connections'
discovered tools, and the source of the project packs its tools use. Record IDs
are replaced by references (`c1`, `t1`, …) and records are listed by name, so the
same server always exports to the same file. **Import** (administrators) creates
a new server workspace from a file: fresh IDs, imported tools untested, project
packs written to this project (a pack with different code is replaced only when
you choose to), and a list of the secrets to set on the Server application.
Release history is not carried over: test and publish in the new environment.
The API equivalents are `GET /api/export?server_id=…` and
`POST /api/servers/import`.

## Deleting a server

**Stop** (header, next to *New server*; publishers and administrators) stops what
the provider created for the selected server (its container, Deployment or
application) after a confirmation, the same as *Stop* in the Deploy dialog.
Clients lose access until it is started or deployed again. It is disabled when
the server has not been deployed, when it is already stopped, and in manual mode
(stop the process yourself, where you created it).

**Delete** (header, administrators) removes the selected server workspace and
everything in it: tools, connections, approved origins, canvas layout, releases
and the deployment record. Project tool packs are kept, because other servers may
use them. The dialog shows what will be deleted, offers an Export first, and asks
you to type the server's name. If Daedalus deployed the server, *Also delete its
container / Deployment / Workbench application* (on by default) deletes that too;
with it unticked the deployment must already be stopped, and the deletion is
refused while any Server process still serves the server (the message names it).
The default server workspace cannot be removed, because requests without a
`server_id` land in it; *Delete* empties it instead (same dialog, titled *Empty*):
everything in it is deleted and its name resets to *My MCP server*. Deletions are
audited as `server.delete`, emptying as `server.empty`. API:
`DELETE /api/servers/{id}?delete_application=true` with `If-Match: <server revision>`.

## Languages

The Builder is available in English and Korean. The selector next to the signed-in
user switches languages and remembers the choice per browser; the default follows
the browser language. Strings live in
[apps/builder-ui/src/locales](apps/builder-ui/src/locales): `en.ts` is the key
list, `ko.ts` must define every key (TypeScript enforces this), and `errors.ts`
translates backend messages by exact text or pattern. Help pages are per language
under `apps/builder-ui/public/help/`. Tool names, descriptions and pack docstrings
are user content and stay in whatever language they are written in.

## Connection authentication and caller identity

Each connection has a `protocol` (`rest`, `webhdfs`, `s3`) that says what the
endpoint speaks; packs declare the protocol their tools need with a module-level
`PROTOCOL`, and the canvas, the inspector and the compiler only accept matching
pairs. A failed test shows on the canvas as a red dashed edge and a *Failed*
status.

**Connection checks.** Saving a connection (or **Check connection** in the
inspector) runs the matching pack's `probe(ctx)` through an isolated candidate:
`rest` answers any HTTP status, `hdfs` describes `/`, `s3` lists buckets. The
verdict is stored on the connection and shown in the inspector and as the
connection node's status dot. Packs declare a probe with `@pack_probe`.

**Federated MCP servers.** A connection with protocol `mcp` (base URL
including the `/mcp` path, authentication as usual) is another MCP server, for
example one built by Daedalus. Checking it discovers its tools; with *Serve this
server's tools from here* enabled, releases include them as an agentgateway
`mcp` target behind this server's authentication, and tool names must stay
unique across local and federated tools. The upstream must speak the client's
MCP protocol profile, because agentgateway forwards it unchanged.

**MCP tools.** To use *some* tools of another MCP server, or to rename,
re-describe or reclassify them, add them individually instead: each tool listed
under an `mcp` connection in the palette (click, drag or **Add all**) becomes a
`kind: mcp` tool node with its own name, description and read/write effect. Its
input schema is copied from the connection's discovery. Calls run in the
executor through Daedalus's own MCP client, which speaks the latest protocol
profile and falls back to the earlier session-based profile, so servers built on
older SDKs work too. The connection's credentials and the caller's identity are
applied per call, and results that arrive as a single JSON text block are
returned as structured data. Upstream servers that nest inputs under `body`
(agentgateway, so any Daedalus server) are unwrapped automatically. The mock
API hosts an SDK-built upstream at `http://mock-api:8080/upstream/mcp`. Each connection also has an `auth_mode` (see [services/factory/auth.py](services/factory/auth.py)):

| Mode | What a tool call sends to the API | Where the credential lives |
| --- | --- | --- |
| `none` | nothing | — |
| `static` | `Authorization: Bearer <secret>` | a `FACTORY_SECRET_*` variable on the Server application; the registry stores only its name |
| `basic` | `Authorization: Basic <user:password>` | a `FACTORY_SECRET_*` variable holding `user:password`; Python and REST tools alike (Ranger, Atlas, Recon, LDAP-backed APIs) |
| `forward-token` | the caller's own bearer token | the client's request; requires caller identity below |
| `proxy-doas` | `doAs=<caller>` as a fixed service principal (Python tools only) | keytab reference; the Kerberos exchange is integrated per cluster |
| `s3-sigv4` | AWS Signature Version 4 on every request (Python tools only) | a `FACTORY_SECRET_*` variable holding `ACCESS_KEY:SECRET_KEY` (Ozone S3 Gateway, MinIO, AWS) |
| `cdp-apikey` | CDP request signing V1: `x-altus-date` and `x-altus-auth` on every request (Python tools only) | a `FACTORY_SECRET_*` variable holding `ACCESS_KEY_ID:PRIVATE_KEY` from the CDP console's credentials file; Ed25519 seeds sign as `ed25519v1`, RSA PEM keys as `rsav1` |

Python tools get this through `ctx.client()`; REST tools get the equivalent
agentgateway backend policy, with static secrets written as 0600 files per
release. A missing secret fails the test or release with its name.

**Caller identity.** Set `FACTORY_JWT_ISSUER`, optionally `FACTORY_JWT_AUDIENCE`,
and `FACTORY_JWT_JWKS_FILE` (the issuer's JWKS, for example Knox's) on the Server
application. The public MCP port then accepts only that issuer's JWTs, the
verified `sub` becomes `ctx.caller.username` for every tool, `forward-token`
connections pass the JWT to backends, and the controller verifies the live
catalog through a loopback probe port (`FACTORY_PROBE_PORT`, default 15001)
with its own token. Without an issuer the behaviour is unchanged: one static
MCP token and the `development` caller.

## HDFS pack

The built-in `hdfs` pack manages files over the WebHDFS REST API, which HDFS
exposes natively and Ozone exposes through HttpFS. Create a connection whose
base URL is the HttpFS, NameNode or Knox origin, then add the tools you want:
`list_directory`, `get_file_status`, `make_directory`, `move`, `delete`,
`download_file`, `upload_file`, `copy`. Per-tool configuration (inspector →
Configuration JSON):

| Key | Default | Meaning |
| --- | --- | --- |
| `prefix` | `/webhdfs/v1` | Path prefix on the connection; Knox uses `/gateway/<topology>/webhdfs/v1` |
| `follow_redirects` | `false` | Follow NameNode 307 redirects to DataNodes for reads and writes. HttpFS needs none and keeps traffic inside the approved origin |
| `pseudo_auth` | `false` | Send `user.name=<caller>` for clusters without Kerberos |
| `allow_recursive_delete` | `false` | Permit deleting non-empty directories |
| `max_download_bytes` / `max_upload_bytes` / `max_copy_bytes` | 256 KiB / 1 MiB / 64 MiB | Size caps; downloads are sliced with `offset` and `max_bytes` |

Text comes back as UTF-8 and other data as base64; uploads accept either.
Credentials come from the connection's authentication mode, so the same tools
run with a static Knox token, the caller's forwarded token, or a proxy identity.
The mock API hosts an in-memory WebHDFS (`/webhdfs/v1`, and `/webhdfs-nn/v1`
with NameNode-style redirects) for tests and the playground.

## S3 / Ozone pack

The built-in `s3` pack manages objects through the S3 API, which the Ozone S3
Gateway, MinIO and AWS S3 all speak. Create a connection with `auth_mode`
`s3-sigv4` whose secret reference holds `ACCESS_KEY:SECRET_KEY` (for Ozone,
the pair from `ozone s3 getsecret`), base URL = the S3 Gateway origin, then add
tools: `list_buckets`, `list_objects` (folder-style with `delimiter`, paged with
`continuation_token`), `get_object_info`, `download_object` (sliced, UTF-8 or
base64), `upload_object` (inline content), `copy_object`, `move_object`,
`delete_object`. Copies are server-side; objects above `multipart_threshold`
(default 64 MiB) copy as a multipart upload of `part_size` parts, so large
files never pass through the executor. Requests are signed with AWS Signature
Version 4 using the standard library; no SDK is needed in the runtime image.
Per-tool configuration: `region`, `max_download_bytes`, `max_upload_bytes`,
`multipart_threshold`, `part_size`, `max_copy_bytes`.

Locally, `docker compose up -d s3` starts a SeaweedFS S3 gateway
(`http://s3:8333`, access key `daedalus`, secret `daedalus-secret-key` from
`tests/s3-identities.json`) that verifies signatures as Ozone does; approve its
origin in Policies and set `FACTORY_SECRET_S3=daedalus:daedalus-secret-key` on
the stack to try it in the playground. Its objects live in the named `s3-data`
volume with preallocation off and volumes capped at 256 MB x 8; before 2026-12-01
the service had no named volume and SeaweedFS preallocated 1 GB per volume file,
so every recreated container left an 8 GB orphan behind (`docker volume ls -f
dangling=true` shows them; `docker volume prune` removes anonymous ones). Ozone's per-user S3 credentials are the one part that waits for the
customer environment (question B4).

## Helios semantic models

The built-in `helios` pack serves [Helios](https://github.com/Christopheraburns/helios)'s
tools, so an agent answers questions from a reviewed semantic model instead of writing
SQL: `list_models`, `describe_model`, `search_semantics`, `describe`, `compile_query` and
`run_query` (and `explain_lineage` when a Helios catalog plugin offers lineage). Each tool
is an entry of Helios's own tool registry, offered with the registry's name, description
and input schema, so the tools are described once, in Helios.

Two server shapes: drag all the tools onto the canvas for a server that answers
questions, or leave `run_query` off for a metadata server that finds and compiles but
runs no SQL. Do not put the `trino_sql` seed pack beside it on the same server unless
agents are meant to write their own SQL; it bypasses the model.

**Installing Helios.** The pack needs helios-serve in the Builder's and the Servers'
Python. Helios is on PyPI; until it is in `runtime/requirements.lock`, install it into a
directory and name the directory in `FACTORY_PACK_SITE` (separated like `PATH`; added
after the runtime's own packages, so the locked versions win):

```sh
PIP_USER=0 /opt/mcp-factory/venv/bin/python -m pip install --target ~/daedalus-helios \
    "helios-cortex[trino]==0.3.0" helios-model==0.3.0 helios-serve==0.3.0
```

(`PIP_USER=0` because Workbench and the runtime image set pip to `--user`, which
`--target` refuses. Add `helios-cloudera` for Impala and Atlas.) Without Helios the pack
is listed with no tools and says why.

**Configuration**, on the Builder application and passed on to every Server it deploys
(all `FACTORY_PACK_*` variables are):

| Variable | Meaning |
|---|---|
| `FACTORY_PACK_SITE` | the directory Helios was installed into (above) |
| `FACTORY_PACK_HELIOS_CONFIG` | the `helios.toml` to read: connections, the registry, where published models are |
| `FACTORY_PACK_HELIOS_PROFILE` | optional Helios settings profile, for example `workbench` (helios-cloudera) |
| `FACTORY_PACK_HELIOS_SERVICE_QUERIES` | `allow` lets `run_query` run on a connection in `service` identity mode |

Secrets stay in the environment, not in the file. A connection's password is the
Daedalus secret `FACTORY_SECRET_HELIOS_<NAME>_PASSWORD` (it reaches every Server a
provider deploys), or Helios's own `HELIOS_CONNECTIONS__<NAME>__PASSWORD`, which wins
when both are set. The Server must reach the Helios registry and the published models named in
`helios.toml`: the same project disk, or a database and object storage.

**Who a query runs as** is the connection's `identity` in `helios.toml`. With
`impersonate` or `token`, the warehouse runs the query as the caller this server
verified and enforces their permissions. With `service`, every caller's query would run
as one service account, so Helios refuses `run_query` (`data_authorization_denied`)
unless `FACTORY_PACK_HELIOS_SERVICE_QUERIES=allow` says that is intended: a
demonstration, or a server whose every caller may read whatever the service account can.

Tested in `tests/test_helios_pack.py` on Helios's DuckDB sample, in the runtime image and
through the gateway; the tests skip in a Python without Helios. Not yet verified against
Trino or Impala from Daedalus, or in `impersonate` and `token` modes end to end.

## Python tool packs

Tools that need more than one API call, binary data, or computation are Python
functions in a *pack* under `services/factory/packs/`. A tool record with
`kind: python` names the pack and function; the function's typed parameters become
the MCP input schema and its docstring the description. A tool that takes lists or
objects declares its schema instead (`pack_tool(input_schema=..., description=...)`)
and receives the validated arguments as keyword arguments. `GET /api/packs` lists what
is available. The `demo` pack (`echo`, `whoami`, `fetch_json`) exercises the path.

Packs come from three places. *Built-in* packs ship in the runtime image and are
read-only. *Seed* packs (`services/factory/seedpacks/`) ship in the code too but
are inert until enabled: set `FACTORY_PACKS_ENABLED=webhdfs_admin,...` on the
Builder application, or switch them on in TOOL PACKS → ⚙ *Seed packs* (a toggle
stored in the registry overrides the environment per pack). This is how every
pack from the API catalogue ships (see `docs/BURNDOWN.md`): all of them in the
image, none active until an administrator wants it, and a published server
carries only the tools on its canvas. The first seed, `webhdfs_admin`, completes
WebHDFS coverage with 26 tools: content summary, quota usage, filesystem status,
checksums, paged listing of large directories, home and trash directories,
permissions, owner, ACL status, access checks, replication, storage policy,
timestamps, extended attributes (list, get, set, remove), snapshots (list
snapshottable directories, list, diff, create, rename, delete), append and
concat. Appending through a NameNode-style endpoint follows the DataNode
redirect only with `follow_redirects` in the tool configuration, as in the
`hdfs` pack; allowing snapshots on a directory stays an administrator's job.
The second seed, `s3_extras`, adds to the `s3` pack what the catalogue kept from
the Ozone S3 Gateway: a bucket access check, deleting up to 1,000 objects in one
request, and object tags (read, set with merge or replace, remove named tags or
all). The third seed, `ranger_public`, is a read-only view of Apache Ranger
(31 tools: service types, services, policies, roles, security zones, tags) so an
agent can explain who may access what. It is configured rather than built for one
deployment: `prefix` points at Ranger Admin directly or at a Knox path, the
connection's `auth_mode` is `basic` (a service account; Ranger's Auditor role is
the read-only fit), `forward-token` (the caller's Knox JWT) or `static`, and
`scope` is `all` or `caller`. In caller scope every policy and role answer is
narrowed to the calling user's own grants, through their groups and roles, using
Ranger's own search filters, while services, service types and zones stay
visible because they describe structure rather than grants. A Ranger without
roles or security zones (before 2.0) produces a clear message on those tools,
and the connection check reports which feature groups answered. All seeds are
tested against fakes in `mock-api` and the SeaweedFS S3 gateway; the Ranger fake
serves two prefixes, Basic and Bearer credentials, an auditor and a limited
account, and an old-Ranger prefix. The fourth seed, `atlas_discovery` (13
tools), finds data in Apache Atlas: basic, filtered, DSL, full-text and quick
searches, attribute prefix search, relationship and related-entity search, saved
searches and name suggestions. Atlas filters results by the authenticated
identity itself, so a `forward-token` connection through Knox answers with the
caller's own view and a `basic` connection with the service account's; `prefix`
again selects direct or Knox, and the four endpoints Atlas added in 2.1 report a
clear message on older servers. The fifth seed, `atlas_entities` (13 tools),
explains what discovery found: an entity in full or as a header, by guid or by
type and qualified name, several at once, recently classified entities, its
classifications with propagated ones marked, its change history, its lineage
upstream and downstream as datasets, processes and edges, and any relationship by
guid. The Atlas fake in `mock-api` has a sales mart alice may see and a finance
ledger bob may see, with a four-step lineage from an HDFS path through two
processes to a summary table. The sixth seed, `atlas_glossary` (13 tools), is
the business vocabulary: glossaries, their category hierarchy, each term's
definition, related terms (synonyms, see-also, broader and narrower) and the
data assets a term is assigned to, so an agent can go from "customer data" to
the tables and columns that hold it. Glossary objects are visible to every Atlas
user; the assigned entities follow the caller's view. The seventh seed,
`atlas_types` (5 tools), reads the type system: which types exist, each type's
definition, an entity type with every attribute it carries including the ones
inherited from Asset and Referenceable, and a classification with the entity
types it may be applied to, so an agent can write a correct DSL or filtered
search before running it. The eighth seed, `ozone_recon` (13 tools), is the
inventory and capacity view of an Ozone cluster through Recon: volumes, buckets
and keys, what a path holds and how much space it uses, quotas, file size
distributions, open and pending-deletion keys, and the cluster's datanodes,
containers and storage. Recon's own authentication varies by deployment, so the
pack takes the connection's mode (none, basic or forward-token through Knox) and
a `simple_user` setting for a Recon whose simple authentication wants a
`user.name`. The ninth seed, `cdp_lakehouseopt` (14 tools), reads Cloudera
Lakehouse Optimizer through the CDP control plane: which environments run it,
the Iceberg namespaces and tables it maintains, the compaction, snapshot-expiry
and orphan-cleanup policies with their decoded schedules and arguments, which
tables each policy covers, why a table is paused or what its last task did, and
the tasks that ran. It brought the `cdp-apikey` connection mode above; set the
Data Hub CRN once in the tool configuration and agents need not pass it. The
tenth seed, `cdp_datacatalog` (4 tools), completes the catalogue backlog: the
Data Shares a Data Lake publishes with their tables, columns, external readers
and expiry, whether tables carry fine-grained Ranger policies before they are
shared, and the sensitivity tags the Data Compliance profiler suggests. The
eleventh seed, `trino_sql` (6 tools), is read-only SQL over Trino's HTTP
statement protocol, so it works against any Trino or Presto coordinator
including a Cloudera Data Warehouse virtual warehouse: catalogs, schemas,
tables, a table's columns, row counts and one SELECT at a time with a row cap
and cancellation past it. Its `run()` helper is importable, so a project pack
written in the Builder can add a purpose-built query tool in a few lines. Editing a seed makes a
project copy that shadows it; the Builder flags the copy when a newer seed ships,
and deleting the copy adopts it. *Project* packs are written by administrators in
the Builder (TOOL PACKS → +), validated in an isolated subprocess on save, stored
in the registry (`packs` table) and visible in the palette immediately: no push,
image rebuild or application restart. What a pack contains is found by importing
it once per distinct source and cached in `pack_inspections`. Nothing about packs
is written to the filesystem, so a Builder restarted on a new pod has exactly the
packs it had, and the Server reads pack code only from release snapshots. Pack
files written by earlier versions under `~/daedalus-packs` are imported into the
registry once by the migrate step. Every release snapshots the pack code it uses,
so editing a pack later invalidates test evidence for its tools but never changes
a published server, and a restored release runs the code it was published with. Anyone can view pack
and tool source from the palette or the inspector. The in-app guide for writing
packs is served at `/help/tool-packs.html` (source:
[apps/builder-ui/public/help/tool-packs.html](apps/builder-ui/public/help/tool-packs.html))
and linked from the Builder's header and the pack editor.

Each release that contains Python tools starts an *executor*: a loopback HTTP
service (`factory.executor`) that the Server controller supervises next to the
gateway and swaps atomically between releases. agentgateway reaches it as an
OpenAPI target with a per-process key, so Python tools get the same discovery,
protocol handling, argument shape (`body` for JSON inputs) and verification as HTTP
tools. Tool code receives the caller identity and connection through a
`ToolContext` and never reads headers or credentials itself; registry credentials
and management tokens are withheld from the executor process.

## Current scope

This is a local evaluation implementation: one server, reusable unauthenticated
REST connections, GET/POST JSON tools, scalar path/query inputs, and a restricted
object body schema. Production OAuth/OIDC, backend secret providers, per-tool
caller authorization, general OpenAPI import, comprehensive protocol conformance,
and enterprise network enforcement are remaining developer-plan work.
