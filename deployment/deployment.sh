#!/usr/bin/env bash
set -euo pipefail

MCP_PUBLIC_BASE_URL="https://mcp.dataland.com"

usage() {
  cat <<'USAGE'
Usage: deployment.sh \
  --host HOST --user USER --tag DATALAND_MCP_TAG \
  --keycloak-base-url URL --keycloak-realm REALM \
  --client-id CLIENT_ID --client-secret CLIENT_SECRET \
  [--public-base-url URL]   # defaults to https://mcp.dataland.com
USAGE
}

while [[ $# -gt 0 ]]; do
  case "$1" in
    --host) HOST="$2"; shift 2 ;;
    --user) USER="$2"; shift 2 ;;
    --tag) DATALAND_MCP_TAG="$2"; shift 2 ;;
    --keycloak-base-url) KEYCLOAK_BASE_URL="$2"; shift 2 ;;
    --keycloak-realm) KEYCLOAK_REALM="$2"; shift 2 ;;
    --client-id) MCP_OAUTH_CLIENT_ID="$2"; shift 2 ;;
    --client-secret) MCP_OAUTH_CLIENT_SECRET="$2"; shift 2 ;;
    --public-base-url) MCP_PUBLIC_BASE_URL="$2"; shift 2 ;;
    --help) usage; exit 0 ;;
    *)
      echo "Unknown option: $1" >&2
      usage >&2
      exit 1
      ;;
  esac
done

REMOTE_PATH="/home/${USER}/DatalandMCP"

echo "Deploying DatalandMCP to ${USER}@${HOST}..."

# Create the directory layout if it doesn't exist (Caddyfile lives under deployment/).
ssh "${USER}@${HOST}" "mkdir -p ${REMOTE_PATH}/deployment"

# Write the .env file. The here-doc is expanded locally and streamed over ssh, so secrets are
# never passed as remote command-line arguments.
ssh "${USER}@${HOST}" "cat > ${REMOTE_PATH}/.env" <<EOF
DATALAND_MCP_TAG=${DATALAND_MCP_TAG}
KEYCLOAK_BASE_URL=${KEYCLOAK_BASE_URL}
KEYCLOAK_REALM=${KEYCLOAK_REALM}
MCP_OAUTH_CLIENT_ID=${MCP_OAUTH_CLIENT_ID}
MCP_OAUTH_CLIENT_SECRET=${MCP_OAUTH_CLIENT_SECRET}
MCP_PUBLIC_BASE_URL=${MCP_PUBLIC_BASE_URL}
EOF
ssh "${USER}@${HOST}" "chmod 600 ${REMOTE_PATH}/.env"

# Copy the compose file and the Caddy reverse-proxy configuration.
scp docker-compose.yml "${USER}@${HOST}:${REMOTE_PATH}/docker-compose.yml"
scp deployment/Caddyfile "${USER}@${HOST}:${REMOTE_PATH}/deployment/Caddyfile"

# Change to working directory and start the stack (dataland-mcp + caddy).
ssh "${USER}@${HOST}" "cd ${REMOTE_PATH} && sudo docker compose up -d"
