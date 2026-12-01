# Daedalus environment request

The one page that goes to each environment owner. It is the sendable form of
[BURNDOWN.md](BURNDOWN.md) section 2. Last updated: 2026-11-02.

## Why we are asking

Daedalus ships twelve tool packs covering 151 platform operations, and ten of them are verified only against fakes of their APIs. One page of endpoints and yes/no answers from your environment lets us verify them for real. Nothing here is code work on your side: most items are a URL, a version number or a short answer, and three are credentials that must travel through a secure channel.

We can start with whatever arrives first. Identity (Knox) unblocks the most, so it is listed first.

## Identity: Knox

The MCP server verifies each caller's Knox JWT on its public port and can pass that token on to backends, so every tool answers as the person asking. For that we need:

- The Knox gateway base URL and the topology names in use, for example `https://knox.example.com/gateway/cdp-proxy` and `cdp-proxy-api`.
- The `iss` value Knox puts in its tokens and the JWKS URL that publishes its signing keys (on Knox this is usually `/gateway/knoxsso/knoxtoken/api/v1/jwks.json`). If an `aud` claim is set, its value.
- Token lifetime, and whether tokens are renewable.
- Which services sit behind Knox (WebHDFS, Ranger, Atlas, Recon, Ozone S3) and which are reachable directly from a Workbench pod.
- The CA certificate chain, as PEM, that signed the Knox and service certificates, when it is not a public CA.

## Files: WebHDFS and Ozone S3

**WebHDFS or HttpFS.** The URL of an HttpFS endpoint (preferred, because reads and writes stay on one origin) or of the NameNode's WebHDFS, and whether it is reached through Knox or directly. Whether the cluster is Kerberized; if not, whether simple authentication with a `user.name` parameter is accepted. A path a test account may list, write under and delete from.

**Ozone S3 Gateway.** The gateway URL. The credential model: do users each get an access key pair from `ozone s3 getsecret`, or is there a service account pair for the server? One pair for a test account, with a bucket it may read, write and tag in. The Ozone release, because object tags and bulk delete depend on it.

**Acting as the caller (doAs).** Whether the server's service principal may impersonate users on your cluster (the `hadoop.proxyuser.<principal>.hosts` and `.groups` settings), and how its keytab would be delivered: a secret store, or a file in the Workbench project.

## Governance and catalogue: Ranger, Atlas, Recon

For each of the three services, the same five answers. The packs are built to accept any combination, so there is no wrong answer; we only need to know which it is.

| Question | Ranger | Atlas | Recon |
| --- | --- | --- | --- |
| URL, and direct or through Knox | Ranger Admin, for example `https://ranger.example.com:6182` or the `cdp-proxy-api/ranger` path | Atlas server or the `cdp-proxy-api/atlas` path | Recon, for example `https://recon.example.com:9889` or its Knox path |
| Authentication the service expects | Basic with a local or LDAP account, Knox JWT, or Kerberos | same | anonymous simple, simple with `user.name`, Knox JWT, or Kerberos |
| A read-only service account | an account with the Auditor role | an account with a read-only Atlas role | an account that may reach the Recon API |
| Who may see what | should every caller see every policy, or only policies and roles that name them | Atlas filters by the caller itself; nothing to decide | Recon shows the whole cluster; nothing to decide |
| Version | 1.x or 2.x (roles and security zones arrived in 2.0) | before or after 2.1 (quick search, relationship search and suggestions arrived in 2.1) | Ozone 1.3, 1.4 or 2.0 (key listing and the storage report arrived in 2.0) |

Plus the CA certificate for each, when it is not covered by the chain in the identity section.

## CDP control plane: Lakehouse Optimizer and Data Catalog

Two packs call the CDP control plane with a signed API key, the same way the `cdp` CLI does. We need:

- Your control plane region endpoint: `api.us-west-1.cdp.cloudera.com`, `api.eu-1...`, `api.ap-1...`, or `api.usg-1.cdp.clouderagovt.com`.
- A CDP API key (access key ID and private key) for a machine user that holds EnvironmentUser plus the Lakehouse Optimizer and Data Catalog roles on one environment. The key file the CDP console generates has both values. Default Ed25519 keys and legacy RSA keys both work.
- The CRNs of that environment, its Lakehouse Optimizer Data Hub and its Data Lake. The console shows them on each resource's details page.
- Confirmation that Workbench pods have egress to the control plane endpoint.

## Platform: Cloudera AI Workbench

- The Workbench version, and whether it is Private Cloud or Public Cloud. We record it with the runtime image digest in `compatibility.yaml`.
- Whether the Daedalus runtime image can be registered in the Runtime Catalog for the project, or which existing runtime the applications should use.
- Whether an external PostgreSQL is available to the project, or the registry should run as a third Workbench application (which needs direct pod-to-pod networking in the cluster).
- Whether a project API key (`CDSW_APIV2_KEY`) may create, restart and delete applications in the project, so the Builder can deploy MCP servers itself.
- The application domain (`CDSW_DOMAIN`), so the MCP endpoint URL of each server can be advertised to agent clients.
- Confirmation that Workbench pods can reach each service named above, and on which ports.

## How to hand it over

URLs, versions and answers can go straight into the checklist below or in a reply. The three credentials (the S3 key pair, the service account passwords, the CDP API key) and any keytab go through your secret manager or a shared vault, never email or chat; tell us the secret names and we set them on the Server application as `FACTORY_SECRET_*` variables. Daedalus stores only those names.

We verify in this order as items arrive, about half a day each: Knox identity, WebHDFS, Ozone S3, Ranger, Atlas, Recon, then the CDP control plane. Each result is recorded in the status document, and anything that behaves differently from the fake becomes a fix before the next item.

## Checklist

| # | Item | Format | Owner | Status |
| --- | --- | --- | --- | --- |
| 1 | Knox base URL and topology names | URL, names | | Open |
| 2 | Knox JWT issuer, JWKS URL, audience, token lifetime | text | | Open |
| 3 | CA certificate chain | PEM | | Open |
| 4 | Which services are behind Knox, which are direct | list | | Open |
| 5 | HttpFS or WebHDFS URL, Kerberos or simple, a test path | URL, yes/no, path | | Open |
| 6 | Ozone S3 Gateway URL, credential model, Ozone release | URL, text, version | | Open |
| 7 | S3 key pair for a test account and a test bucket | secret name, bucket | | Open |
| 8 | doAs authorisation for the service principal, keytab delivery | yes/no, path or secret name | | Open |
| 9 | Ranger URL, authentication, Auditor account, scope answer, version | URL, text, secret name, text, version | | Open |
| 10 | Atlas URL, authentication, read-only account, version | URL, text, secret name, version | | Open |
| 11 | Recon URL, authentication, account if needed, Ozone release | URL, text, secret name, version | | Open |
| 12 | CDP region endpoint | hostname | | Open |
| 13 | CDP API key for a machine user with the two roles | secret name | | Open |
| 14 | Environment, Data Hub and Data Lake CRNs | three CRNs | | Open |
| 15 | Workbench version and edition, runtime catalog answer | text | | Open |
| 16 | PostgreSQL: external, or a third application | text | | Open |
| 17 | Project API key permissions and application domain | yes/no, domain | | Open |
| 18 | Network reachability from Workbench pods to each service | list with ports | | Open |
