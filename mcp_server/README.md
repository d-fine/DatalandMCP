# Dataland MCP Server

This directory contains a Model Context Protocol (MCP) server that provides tools for interacting
with Dataland APIs. In production it is hosted at `https://mcp.dataland.com/mcp` behind an nginx
reverse proxy (TLS via Let's Encrypt) and protected by Keycloak OAuth. See the
[repository README](../README.md) for end-user connector instructions and for operations (deployment, logging).

## Running with Docker

The MCP server is containerized. The `docker-compose.yml` at the repository root runs the following services:

- **`dataland-mcp`** — the MCP server, listening on port `8001` (exposed only inside the Docker
  network, not published to the host).
- **`proxy`** — the nginx reverse proxy (`inbound-proxy/`), terminating TLS and forwarding
  `mcp.dataland.com` to `dataland-mcp:8001`. It publishes ports `80` and `443`.
- **`alloy`**, **`loki`**, **`grafana`** — the logging stack; alloy reads the container logs through
  **`docker-socket-proxy`**, the only service with the docker socket. Grafana is only reachable through the **`admin-proxy`**
  (nginx), which is bound to `127.0.0.1:6789` on the VM, exactly like in Dataland.

### Starting the stack

From the repository root, with a `.env` file present (see `.env.example`; it must be mode 600). The images are
built and pushed by CI and tagged with the git sha, which is the `DATALAND_MCP_TAG`:

```bash
docker compose up -d        # start in the background
docker compose down         # stop
```

All services use `restart: unless-stopped`.

### The image

`Dockerfile` is a multi-stage build:
1. `clients` generates the Dataland API clients from the OpenAPI specs of the build argument `DATALAND_BASE_URL`
   (with a checksum-verified openapi-generator),
2. `build` installs the locked dependencies (`pdm.lock`),
3. `test` runs ruff, mypy and pytest against the generated clients (used by CI),
4. the runtime stage (`python:3.12-slim`) contains only the virtualenv and the sources, runs as the unprivileged
   user `mcp` and starts the server over streamable-http on port `8001` within seconds.

Unauthenticated endpoints: `/health` (used by the container health check) and `/health/stream` (two server-sent
events two seconds apart, used to check that the proxy does not buffer streams). The encrypted OAuth state lives in
the volume at `/data/fastmcp`.

### Required environment variables

In hosted (streamable-http) mode the server needs the Keycloak OAuth configuration:

| Variable | Example | Purpose |
|:---------|:--------|:--------|
| `KEYCLOAK_BASE_URL` | `https://dataland.com/keycloak` | Base URL Keycloak is served at |
| `KEYCLOAK_REALM` | `datalandsecurity` | Keycloak realm |
| `MCP_OAUTH_CLIENT_ID` | `dataland-mcp` | Confidential Keycloak client id |
| `MCP_OAUTH_CLIENT_SECRET` | _(secret)_ | Confidential Keycloak client secret |
| `MCP_PUBLIC_BASE_URL` | `https://mcp.dataland.com` | Public URL of this server |
| `MCP_JWT_SIGNING_KEY` | _(secret, ≥ 32 characters)_ | Signs the tokens handed out to MCP clients and encrypts the stored OAuth state |
| `MCP_ALLOWED_REDIRECT_URIS` | `https://client.example/callback,http://localhost:*` | Redirect URIs clients may register, comma separated (optional; default: Claude.ai, ChatGPT, VS Code, `http://localhost:*`, `http://127.0.0.1:*`, see `DEFAULT_ALLOWED_REDIRECT_URIS` in `src/auth.py`) |
| `FASTMCP_HOME` | `/data/fastmcp` | Directory of the encrypted OAuth state; must be persistent (optional) |
| `DATALAND_BASE_URL` | `https://dataland.com` | Dataland environment whose backend is called (optional; must match the Keycloak of `KEYCLOAK_BASE_URL`) |

For local development over `stdio`, set `DATALAND_API_KEY` instead; all calls then use this key. `LOG_LEVEL`
(default `INFO`) sets the log level. Do not use `DEBUG` in the deployment: the MCP libraries then log whole requests and
responses, including personal data of the users.

### Alternative: direct Docker commands (server only, without proxy and logging)

```bash
# Build the image (clients for production; use --build-arg DATALAND_BASE_URL=... for another environment)
docker build -t dataland-mcp ./mcp_server

# Run the container (provide the OAuth env via --env-file)
docker run --env-file .env -v dataland-mcp-oauth:/data/fastmcp --name dataland-mcp-server dataland-mcp
```
