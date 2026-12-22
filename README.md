# DatalandMCP

This repository contains a Model Context Protocol (MCP) server that lets LLM clients access data
from [Dataland](https://dataland.com). It is hosted at **`https://mcp.dataland.com/mcp`** and
protected by OAuth: on first connect, your MCP client redirects you to Dataland's Keycloak to log
in, and the server then acts on your behalf using your own Dataland permissions (per-user
authorization).

## Table of Contents
- [Using the hosted server](#using-the-hosted-server)
  - [Add the connector in Claude.ai](#add-the-connector-in-claudeai)
  - [Add the connector in ChatGPT](#add-the-connector-in-chatgpt)
  - [Available tools](#available-tools)
- [Operations](#operations)
  - [Architecture](#architecture)
  - [Security](#security)
  - [Deployment (CD)](#deployment-cd)
  - [Logging](#logging)
  - [Known limitations](#known-limitations)
- [Development Setup](#development-setup)
  - [Prerequisites for Development](#prerequisites-for-development)
  - [Dataland Client](#dataland-client)
  - [Running the server locally](#running-the-server-locally)
  - [Using the server from coding assistants](#using-the-server-from-coding-assistants)
- [Troubleshooting](#troubleshooting)

## Using the hosted server

The server is reachable at `https://mcp.dataland.com/mcp` and speaks the streamable-http MCP
transport. You do **not** need an API key or any local setup — you authenticate interactively
through Dataland's login. You only need a Dataland account (create one at https://dataland.com).

The first time a client connects, it performs the OAuth handshake automatically:

1. The client discovers the server's OAuth metadata at
   `https://mcp.dataland.com/.well-known/oauth-protected-resource/mcp` and registers itself dynamically.
2. The server shows a consent page naming the client and where it will send you back to. Only approve it if you
   just started the connection yourself.
3. You are redirected to Dataland's Keycloak login page.
4. After you log in, the client receives a token of the MCP server and the connection is established.
5. Every tool call is executed with **your** Dataland permissions. Tokens are refreshed silently,
   so you stay connected without logging in again for each session.

### Add the connector in Claude.ai

1. In Claude.ai, go to **Settings → Connectors → Add custom connector**.
2. Enter the URL `https://mcp.dataland.com/mcp` and save.
3. Click **Connect** on the new connector and complete the Dataland/Keycloak login when prompted.
4. The Dataland tools (see below) become available in your chats.

### Add the connector in ChatGPT

1. Enable connectors/Developer mode (depending on your plan) and choose **Add custom connector / MCP server**.
2. Enter the URL `https://mcp.dataland.com/mcp`.
3. Authenticate via the Dataland/Keycloak login when prompted.

### Available tools

All tools run under **your own Dataland account**: what you get depends on your permissions, and portfolios
and data requests are always your own.

**Reports** (company name + reporting period)

| Tool | Description |
|:-----|:------------|
| `Company_Available_Reports` | Lists the available frameworks and reporting periods for a company. |
| `SFDR_Report` | Retrieves SFDR data for a company and reporting period. |
| `EU_Taxonomy_Financial_Report` | Retrieves EU Taxonomy data for a financial company. |
| `EU_Taxonomy_Non_Financial_Report` | Retrieves EU Taxonomy data for a non-financial company. |
| `EU_Taxonomy_Nuclear_Gas_Report` | Retrieves EU Nuclear & Gas Taxonomy data for a company. |
| `LKSG_Report` | Retrieves LkSG (Supply Chain Due Diligence Act) data for a company and reporting period. |
| `PCAF_Report` | Retrieves PCAF (financed emissions) data for a company and reporting period. |

**Lookups**

| Tool | Description |
|:-----|:------------|
| `Search_Companies` | Finds companies by name or identifier (LEI, ISIN) and returns **all** matches. Optional filters: country, sector, framework, limit (max. 50). |
| `Get_Datapoint` | Retrieves one KPI instead of a whole report. Without `data_point_type` it lists the available types. Only for datasets stored as individual data points. |
| `List_My_Portfolios` | Lists your portfolios and the ones shared with you. |
| `Get_Portfolio_Companies` | Lists the companies of a portfolio (by name or id) with the frameworks and reporting periods available for each. |
| `My_Data_Requests` | Lists the data requests you made, newest change first. Optional state filter (e.g. `Open`). |
| `Dataset_QA_Status` | Shows the datasets of a company visible to you with their QA status (Pending / Accepted / Rejected). The report tools only return accepted data. |
| `Whoami` | Shows which Dataland user you are logged in as: username, name, email, roles, when the login expires, which Dataland environment is queried and the pseudonym of the user in the server logs. Never shows the token. |

Example prompts: *"Which portfolios do I have, and which of the companies in 'Energy' have SFDR data for 2024?"*,
*"Show me the Scope 1 emissions of BASF SE for 2024"*, *"Are there any of my data requests still open?"*, *"Who am I logged in as and what roles do I have?"*

Tools that take a company accept its name, LEI or Dataland company id. An exact match of the name or LEI wins; if a
name matches several companies, the tool lists them instead of guessing, and every result names the company it is
about. Reports larger than about 150,000 characters are not returned as a whole; the tool then points to
`Get_Datapoint` and to the report on Dataland.

## Operations

### Architecture

```
Claude.ai / ChatGPT / coding assistants
          |  https://mcp.dataland.com   (TLS, Let's Encrypt)
          v
   proxy (nginx)  ──────►  dataland-mcp (FastMCP, streamable-http, :8001)  ──►  Dataland backend (user's own token)
                                   |  OAuth proxy                                ▲
                                   └────────────►  Keycloak (https://dataland.com/keycloak, realm datalandsecurity)

   container logs ──► docker-socket-proxy ──► alloy ──► loki ──► admin-proxy (127.0.0.1:6789 only) ──► grafana
```

- **nginx** (`inbound-proxy/`, modelled on `dataland-inbound-proxy` of the Dataland repository) terminates TLS
  (certbot / Let's Encrypt), disables buffering and uses a one hour read timeout so that streamable-http
  streams work, rate-limits the OAuth endpoints (see [Security](#security)) and writes one JSON access log line per
  request to stdout. The query string is deliberately not logged (it carries the OAuth code).
- **dataland-mcp** runs the OAuth proxy (see [Security](#security)) and calls the backend with the Keycloak access
  token of the logged-in user. There is **no shared API key** in hosted mode. The image contains the Dataland API
  clients, generated at build time (see [Deployment](#deployment-cd)); it runs as an unprivileged user and is limited
  to 1 GB of memory. Every tool call is logged (tool, pseudonymous user, outcome, duration; never tokens or results).
- **alloy → loki → grafana** is the logging stack, modelled on the one of the Dataland repository (see
  [Logging](#logging)).

### Security

- **Tokens.** The MCP clients never receive a Keycloak token. After the Keycloak login the server keeps the Keycloak
  tokens encrypted (volume `mcp_oauth_state`, key derived from `MCP_JWT_SIGNING_KEY`) and hands out its own tokens,
  whose audience is `<MCP_PUBLIC_BASE_URL>/mcp`. A Keycloak token presented directly to `/mcp` is rejected.
- **Calls to the backend.** On each request the server maps its token back to the Keycloak access token, verifies it
  (issuer, signature, expiry – like the Dataland backend, which does not check an audience) and calls the backend
  with it, so every tool runs with the permissions of the user. This is a deliberate decision: Dataland offers no
  token exchange for this server. It is not the "token passthrough" the MCP authorization spec forbids, because the
  token the client presents is issued for this server and is never forwarded.
- **Offline sessions.** The stored Keycloak refresh tokens are offline tokens, valid for up to 30 days without use.
  They are encrypted with a key derived from `MCP_JWT_SIGNING_KEY`, so the volume alone is worthless; volume and key
  together would give access to the Dataland accounts of all connected users until the tokens are revoked (Keycloak
  admin console: Sessions / the user's offline sessions of `dataland-mcp`).
- **Client registration.** Anyone can register a client (`/register`, dynamic client registration), but only with a
  redirect URI from the allow-list `MCP_ALLOWED_REDIRECT_URIS` (default: Claude.ai, ChatGPT, VS Code
  (`https://vscode.dev/redirect`), `http://localhost:*`, `http://127.0.0.1:*`; see `mcp_server/src/auth.py`).
  Otherwise an attacker could register their own callback and receive the login of a user who follows their link.
  Redirect URIs outside the allow-list are left out of the registration (clients register several and use the one
  that fits); a registration without any allowed one is rejected. Only `http`/`https` callbacks are supported (no
  custom schemes such as `vscode://`). Every new client additionally needs the user's consent on a page of the
  server; the approval only counts if it comes from the browser that displayed the page.
- **Docker socket.** Only `docker-socket-proxy` has the docker socket. Mounting it read-only would not help (the
  Docker API stays fully usable, i.e. root on the host), so the proxy passes on only the read requests alloy needs:
  list containers and networks, inspect a container, read its logs. Everything else (exec, create, stop, file access,
  images, ...) gets `403`. Inspecting a container shows its environment variables, so a compromised alloy could read
  the secrets of the containers, but it cannot take over the host.
- **Rate limits.** nginx limits `/register`, `/authorize`, `/consent`, `/auth/callback` and `/token` per client IP
  (`inbound-proxy/config/nginx.conf`) and answers `429` above that. The OAuth state on disk is capped at 512 MB;
  above that the oldest entries are evicted.

### Deployment (CD)

`.github/workflows/CI.yml` runs on every push. It
- builds the `test` stage of `mcp_server/Dockerfile`: generates the Dataland API clients from the OpenAPI specs of
  `DATALAND_BASE_URL` (fresh in every run, so changes of the Dataland API show up in CI and not in production) and
  runs ruff, mypy and pytest against them,
- runs shellcheck, the certificate tests of the proxy and validates the compose file,
- starts the MCP image behind the proxy image and checks health, OAuth discovery, the 401, the redirect allow-list and
  that responses are streamed, not buffered (`ci/smoke_test_stack.sh`),
- starts docker-socket-proxy, alloy and loki and checks that container logs arrive in loki, that the socket proxy
  refuses everything else and that loki's retention is on (`ci/smoke_test_logging.sh`),
- builds all seven images, using the GitHub Actions build cache. Images are only **pushed** from `main`.

`.github/workflows/CD.yml` runs on every push to `main` (and manually). It runs the CI workflow, deploys the stack with
`deployment/deployment.sh` and then runs `deployment/verify_deployment.sh` (the checks of the smoke test against the
public URL with valid TLS, plus containers, Grafana and Loki received logs).

GitHub **secrets**: `OTC_SSH_PRIVATE_KEY`, `OTC_HOST`, `MCP_OAUTH_CLIENT_SECRET`, `MCP_JWT_SIGNING_KEY` (at least 32
characters, e.g. `openssl rand -hex 32`; changing it logs out all users), `GRAFANA_PASSWORD`.
GitHub **variables** (not secret, therefore readable in the logs): `OTC_USER`, `KEYCLOAK_BASE_URL`, `KEYCLOAK_REALM`,
`MCP_OAUTH_CLIENT_ID`, `MCP_PUBLIC_BASE_URL`, `OTC_HOST_KEYS` (the server's SSH host keys, i.e. the output of
`ssh-keyscan <host>`, compared against the fingerprints shown in the OTC console), `GRAFANA_ADMIN`,
`LETSENCRYPT_EMAIL`, and optionally `DATALAND_BASE_URL` (default `https://dataland.com`) and
`MCP_ALLOWED_REDIRECT_URIS` (default see [Security](#security)). Until they are moved, the CD workflow still reads
`OTC_USER`, `KEYCLOAK_BASE_URL`, `KEYCLOAK_REALM`, `MCP_OAUTH_CLIENT_ID` and `MCP_PUBLIC_BASE_URL` from secrets of the
same name.

Secrets only live in GitHub secrets and in the server's `.env` (mode 600). They are passed to the scripts as
environment variables, never as command line arguments, and are never echoed.

Server prerequisites: Ubuntu VM with Docker (compose plugin), `rsync` and `logrotate`, a user with passwordless
`sudo`, ports 80 and 443 open (80 is needed for the Let's Encrypt challenge), DNS `mcp.dataland.com` pointing to
the VM.

The Keycloak client must be a **confidential** client with the standard flow and PKCE (`S256`) and the redirect URI
`https://mcp.dataland.com/auth/callback`. The realm roles must be part of the access token.

### Logging

Alloy collects the docker logs of all containers (through `docker-socket-proxy`, see [Security](#security)) and the
output of the host's container health check (`health-check/`, a systemd service installed by the deployment),
normalizes `level`/`status`, and pushes everything to Loki. Loki's compactor deletes logs after 1 year
(`retention_period` with `retention_enabled` in `loki/config/loki-config.yaml`). Other host logs (`/var/log`, e.g. `auth.log`) are
deliberately not collected. Because the nginx access log is JSON, its `level` (info / warn for 4xx / error for 5xx)
and `status` end up as Loki labels.

The health check only records the health of the containers; Docker does not restart unhealthy containers.

Because the logs are kept for a year, the MCP server never logs Keycloak user ids, names or email addresses. A tool call
is logged with a pseudonym (`user=u-…`, a keyed hash of the user id, see `log_pseudonym` in
`mcp_server/src/server_utils.py`). It stays the same for a user, so their calls can be followed, but it can only be
linked to an account with `MCP_JWT_SIGNING_KEY`. A user can look up their own pseudonym with the `Whoami` tool
(`logPseudonym`), e.g. when asking for support. The nginx access log contains the client IP address, as in Dataland.

Grafana is **not** exposed to the internet. Like in Dataland it is reachable through the admin proxy on port 6789 of
the VM, which only listens on `127.0.0.1`. Open an SSH tunnel and browse to it, then log in with `GRAFANA_ADMIN` /
`GRAFANA_PASSWORD`:

```bash
ssh -L 6789:localhost:6789 ubuntu@<host>      # keep it open, then browse to http://dataland-admin:6789/grafana
```

`dataland-admin` has to resolve to your own machine, the same entry that is needed for Dataland:
`127.0.0.1 dataland-admin` in `/etc/hosts` (on Windows `C:\Windows\System32\drivers\etc\hosts`). The tunnel uses local
port 6789 like the Dataland one, so only one of the two can be open at a time. Grafana redirects to its configured
address (`http://dataland-admin:6789/grafana/`), so do not map it to another local port.

The Loki datasource and the "Error Logs" dashboard are provisioned. Useful queries (Explore → Loki):

```logql
{container="proxy"}                              # nginx access log (JSON)
{container="proxy", level="error"}               # 5xx responses
{container="dataland-mcp", level="error"}       # MCP server errors
{container="dataland-mcp"} |= "tool="            # tool calls (tool, user pseudonym, outcome, duration)
{job="health_check", level="error"}              # unhealthy containers
```

Alerting (Slack) is intentionally not part of this stack yet.

Loki throttles writes once the disk of the VM is more than 90 % full (WAL disk guard). Keep an eye on the disk usage
of the VM; logs are silently not ingested above that.

### Pointing the server at another Dataland environment

By default the server calls `https://dataland.com`. To run it against e.g. the clone server, set the GitHub variables
`DATALAND_BASE_URL=https://clone.dataland.com` and `KEYCLOAK_BASE_URL=https://clone.dataland.com/keycloak`. The one
variable `DATALAND_BASE_URL` decides
- which API the clients in the image are generated for (CI),
- which backend the server calls and where the source links point to (deployment).

`KEYCLOAK_BASE_URL` must belong to the same environment, because the backend only accepts tokens of its own Keycloak;
the deployment refuses to start otherwise. The Keycloak client `dataland-mcp` of that environment needs
`<MCP_PUBLIC_BASE_URL>/auth/callback` as redirect URI.

### Known limitations

- OAuth state (registered clients, Keycloak tokens) is stored encrypted in the volume `mcp_oauth_state` and survives
  restarts. Deleting the volume or changing `MCP_JWT_SIGNING_KEY` logs out all users; connectors then have to
  re-authenticate once. Pending authorizations and tokens expire on their own; client registrations are kept.
- The API clients are generated when the image is built. A change of the Dataland API that breaks them is caught by
  the next CI run (which always regenerates them), not at runtime.
- Keycloak access tokens live 10 minutes; the client refreshes its token at the server, which refreshes the Keycloak
  token behind it. The server asks Keycloak for an **offline session** (`offline_access`), so the connector stays
  logged in as long as it is used at least every 30 days (`offlineSessionIdleTimeout` of the realm), independent of the
  browser login: logging out of Dataland does not disconnect it. Users disconnect it in the Keycloak account console
  (`<Dataland>/keycloak/realms/datalandsecurity/account`, "Applications"), or by removing the connector.

## Development Setup

For development you run the MCP server locally without the hosted OAuth layer. The simplest mode
authenticates with a static Dataland API key over the `stdio` transport — convenient for testing
the tools from an MCP client such as Claude Desktop or the MCP Inspector.

### Prerequisites for Development
- Have Python 3.12 installed.
- Have [PDM installed](https://pdm-project.org/latest/) (on Windows, open Command Prompt, run the
  command below, then restart your PC):
  ```powershell
  powershell -ExecutionPolicy ByPass -c "irm https://pdm-project.org/install-pdm.py | py -"
  ```
- Have Java 11 or newer and `curl` installed (used by the API client generator).
- Have an editor such as [Visual Studio Code](https://code.visualstudio.com/Download) or
  [PyCharm Community Edition](https://www.jetbrains.com/pycharm/).

Clone this repository via `git clone`.

### Dataland Client
From the `mcp_server` directory (on Windows in Git Bash or WSL):

```bash
./bin/generate_dataland_api_clients.sh   # into ./clients; DATALAND_BASE_URL selects the environment
pdm install                              # locked dependencies incl. the test tools, into ./.venv
```

For local runs you need a Dataland API key (create one as described
[here](https://github.com/d-fine/Dataland/wiki/Use-the-API)) in the environment variable `DATALAND_API_KEY`.

### Running the server locally

From the `mcp_server` directory:

```bash
# stdio transport (all calls use DATALAND_API_KEY; refuses to start without it) — ideal for Claude Desktop / MCP Inspector
.venv/bin/python src/dataland_mcp.py --transport stdio

# streamable-http transport — exercises the hosted OAuth path and therefore requires the
# Keycloak environment variables (see .env.example) to be set
.venv/bin/python src/dataland_mcp.py --transport streamable-http --port 8001 --host 127.0.0.1
```

In `streamable-http` mode the server requires the OAuth configuration
(`KEYCLOAK_BASE_URL`, `KEYCLOAK_REALM`, `MCP_OAUTH_CLIENT_ID`, `MCP_OAUTH_CLIENT_SECRET`,
`MCP_PUBLIC_BASE_URL`, `MCP_JWT_SIGNING_KEY`). To validate the full connector flow against a public client like Claude.ai,
expose the local server through a tunnel with a stable hostname (e.g. Cloudflare Tunnel or ngrok),
set `MCP_PUBLIC_BASE_URL` to the tunnel URL, and register `<tunnel>/auth/callback` as a redirect URI
in your dev Keycloak client. See `mcp_server/README.md` for container details.

### Running the tests

The tests (`mcp_server/tests/`) cover the OAuth flow end to end (only Keycloak is replaced), the token forwarding,
all tools and their error handling, and check that the generated clients provide every method and field the tools
use. They need the generated clients (see [Dataland Client](#dataland-client)):

```bash
cd mcp_server
.venv/bin/ruff check src tests && .venv/bin/ruff format --check src tests   # lint, formatting
.venv/bin/mypy                                                              # type check
.venv/bin/pytest
```

CI runs exactly these commands in the `test` stage of the Dockerfile
(`docker build --target test --build-arg DATALAND_BASE_URL=... mcp_server`).

### Using the server from coding assistants

Once the [dev setup](#dataland-client) is complete (so `mcp_server/.venv` exists with the generated
Dataland clients) and you have a `DATALAND_API_KEY`, you can wire the local server into a coding
assistant over the `stdio` transport. In this mode the server authenticates with your API key, so
every tool call runs with your Dataland permissions — no OAuth/tunnel needed.

All three tools below launch the **same** command, the project virtualenv's Python running the
server script. Both paths are absolute, so the command works from any directory. Replace
`/ABS/DatalandMCP` with the absolute path to your clone and `YOUR_DATALAND_API_KEY` with your key:

```
/ABS/DatalandMCP/mcp_server/.venv/bin/python /ABS/DatalandMCP/mcp_server/src/dataland_mcp.py --transport stdio
```

> **Windows:** use `\.venv\Scripts\python.exe` instead of `/.venv/bin/python`, and Windows-style
> absolute paths (escape backslashes in JSON/TOML, e.g. `C:\\Dev\\DatalandMCP\\mcp_server\\...`).

#### Claude Code

```bash
claude mcp add --env DATALAND_API_KEY=YOUR_DATALAND_API_KEY --transport stdio dataland \
  -- /ABS/DatalandMCP/mcp_server/.venv/bin/python /ABS/DatalandMCP/mcp_server/src/dataland_mcp.py --transport stdio
```

Everything after `--` is the launch command. The equivalent `.mcp.json` entry (project scope):

```json
{
  "mcpServers": {
    "dataland": {
      "command": "/ABS/DatalandMCP/mcp_server/.venv/bin/python",
      "args": ["/ABS/DatalandMCP/mcp_server/src/dataland_mcp.py", "--transport", "stdio"],
      "env": { "DATALAND_API_KEY": "YOUR_DATALAND_API_KEY" }
    }
  }
}
```

#### OpenCode

Add to `opencode.json` (project root) or `~/.config/opencode/opencode.json`:

```json
{
  "$schema": "https://opencode.ai/config.json",
  "mcp": {
    "dataland": {
      "type": "local",
      "command": ["/ABS/DatalandMCP/mcp_server/.venv/bin/python", "/ABS/DatalandMCP/mcp_server/src/dataland_mcp.py", "--transport", "stdio"],
      "enabled": true,
      "environment": { "DATALAND_API_KEY": "YOUR_DATALAND_API_KEY" }
    }
  }
}
```

#### OpenAI Codex CLI

Add to `~/.codex/config.toml`:

```toml
[mcp_servers.dataland]
command = "/ABS/DatalandMCP/mcp_server/.venv/bin/python"
args = ["/ABS/DatalandMCP/mcp_server/src/dataland_mcp.py", "--transport", "stdio"]
env = { DATALAND_API_KEY = "YOUR_DATALAND_API_KEY" }
```

> **Tip — use the hosted server instead:** to skip the local build entirely, point a tool at the
> deployed endpoint and let the Keycloak login handle authentication (no API key). For example, in
> Claude Code: `claude mcp add --transport http dataland https://mcp.dataland.com/mcp`; in OpenCode,
> use `"type": "remote", "url": "https://mcp.dataland.com/mcp"`.

## Troubleshooting

### WSL Segmentation Errors (Windows Users)

If you run on Windows with WSL and hit segmentation faults during `pdm install`, this is likely due
to insufficient RAM allocation. Create a `.wslconfig` file in your Windows user directory
(`C:\Users\[username]\.wslconfig`) with:

```ini
[wsl2]
memory=8GB
processors=4
swap=2GB
```

Adjust the memory allocation to your system. After creating the file, restart WSL with
`wsl --shutdown` in PowerShell and reopen your WSL terminal.
