# Dataland MCP Server

This directory contains a Model Context Protocol (MCP) server that provides tools for interacting
with Dataland APIs. In production it is hosted at `https://mcp.dataland.com/mcp` behind a Caddy
reverse proxy (TLS via Let's Encrypt) and protected by Keycloak OAuth. See the
[repository README](../README.md) for end-user connector instructions.

## Running with Docker

The MCP server is containerized. The `docker-compose.yml` at the repository root runs two services:

- **`dataland-mcp`** — the MCP server, listening on port `8001` (exposed only inside the Docker
  network, not published to the host).
- **`caddy`** — the reverse proxy, terminating TLS and forwarding `mcp.dataland.com` to
  `dataland-mcp:8001`. It publishes ports `80` and `443`.

### Starting the stack

From the repository root, with a `.env` file present (see `.env.example`):

```bash
docker compose up -d        # start in the background
docker compose up --build   # rebuild and start
docker compose down         # stop
```

The Caddy proxy expects a `Caddyfile` next to `docker-compose.yml`; the deployment script copies
`deployment/Caddyfile` into place automatically (see `deployment/deployment.sh`).

### Container behavior

On startup the `dataland-mcp` container automatically:
1. Generates the latest Dataland API clients.
2. Installs Python dependencies.
3. Runs the MCP server over the streamable-http transport on port `8001`.

A health endpoint is served (unauthenticated) at `/health` and is used by the container healthcheck.

### Required environment variables

In hosted (streamable-http) mode the server needs the Keycloak OAuth configuration:

| Variable | Example | Purpose |
|:---------|:--------|:--------|
| `KEYCLOAK_BASE_URL` | `https://dataland.com/keycloak` | Base URL Keycloak is served at |
| `KEYCLOAK_REALM` | `datalandsecurity` | Keycloak realm |
| `MCP_OAUTH_CLIENT_ID` | `dataland-mcp` | Confidential Keycloak client id |
| `MCP_OAUTH_CLIENT_SECRET` | _(secret)_ | Confidential Keycloak client secret |
| `MCP_PUBLIC_BASE_URL` | `https://mcp.dataland.com` | Public URL of this server |

For local development over `stdio`, set `DATALAND_API_KEY` instead; it is used as a shared fallback
when no per-user OAuth token is present.

### Alternative: direct Docker commands

```bash
# Build the image
docker build -t dataland-mcp ./mcp_server

# Run the container (provide the OAuth env via --env-file)
docker run --env-file .env --name dataland-mcp-server dataland-mcp
```
