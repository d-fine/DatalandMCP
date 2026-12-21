#!/usr/bin/env bash
# Deploys the DatalandMCP stack (proxy, MCP server, alloy, loki, grafana) to the OTC VM.
#
# All configuration -- including every secret -- is read from environment variables. Nothing secret is ever
# passed as a command line argument (those show up in process lists) or echoed. The remote .env file is created
# with mode 600 and its content is streamed over ssh's stdin.
#
# Required environment variables:
#   OTC_HOST, OTC_USER            target VM
#   DATALAND_MCP_TAG              image tag of the stack to deploy (git sha)
#   KEYCLOAK_BASE_URL, KEYCLOAK_REALM, MCP_OAUTH_CLIENT_ID, MCP_OAUTH_CLIENT_SECRET, MCP_PUBLIC_BASE_URL
#   MCP_JWT_SIGNING_KEY           signs the tokens handed out to MCP clients (at least 32 characters)
#   DATALAND_BASE_URL             Dataland environment to call, e.g. https://dataland.com or https://clone.dataland.com
#   GRAFANA_ADMIN, GRAFANA_PASSWORD
#   LETSENCRYPT_EMAIL             contact address for the Let's Encrypt certificate of the public host name
# Optional: LOGGING_OPTIONS_MAX_SIZE, LOGGING_OPTIONS_MAX_FILE, LOKI_USER
#   MCP_ALLOWED_REDIRECT_URIS     redirect URIs MCP clients may register (default: see mcp_server/src/auth.py)
#   GHCR_TOKEN                    token with read access to the ghcr.io packages (only needed if they are private)
set -euo pipefail
# Make sure a surrounding `bash -x` / `set -x` can never print secrets
set +x

required_vars=(
  OTC_HOST OTC_USER DATALAND_MCP_TAG
  KEYCLOAK_BASE_URL KEYCLOAK_REALM MCP_OAUTH_CLIENT_ID MCP_OAUTH_CLIENT_SECRET MCP_PUBLIC_BASE_URL MCP_JWT_SIGNING_KEY
  GRAFANA_ADMIN GRAFANA_PASSWORD LETSENCRYPT_EMAIL
)
# Dataland environment the server talks to; production unless configured otherwise
export DATALAND_BASE_URL="${DATALAND_BASE_URL:-https://dataland.com}"

for var in "${required_vars[@]}"; do
  if [[ -z "${!var:-}" ]]; then
    echo "Required environment variable $var is not set." >&2
    exit 1
  fi
done

# The backend only accepts tokens of its own Keycloak, which Dataland serves at <DATALAND_BASE_URL>/keycloak
if [[ "${KEYCLOAK_BASE_URL%/}" != "${DATALAND_BASE_URL%/}/keycloak" && -z "${ALLOW_FOREIGN_KEYCLOAK:-}" ]]; then
  echo "KEYCLOAK_BASE_URL (${KEYCLOAK_BASE_URL}) does not belong to DATALAND_BASE_URL (${DATALAND_BASE_URL})." >&2
  echo "Set both to the same Dataland environment (or ALLOW_FOREIGN_KEYCLOAK=1 if that is intended)." >&2
  exit 1
fi

if (( ${#MCP_JWT_SIGNING_KEY} < 32 )); then
  echo "MCP_JWT_SIGNING_KEY must be at least 32 characters long (e.g. openssl rand -hex 32)." >&2
  exit 1
fi

# The proxy answers for the host name of the public URL and gets its certificate for it
PROXY_PRIMARY_URL="${MCP_PUBLIC_BASE_URL#*://}"
export PROXY_PRIMARY_URL="${PROXY_PRIMARY_URL%%/*}"
export PROXY_LETSENCRYPT_PATH="/etc/letsencrypt/live/${PROXY_PRIMARY_URL}"
export PROXY_LETSENCRYPT_ARGS="-d ${PROXY_PRIMARY_URL} --email ${LETSENCRYPT_EMAIL}"

REMOTE_USER="$OTC_USER"
REMOTE_HOST="$OTC_HOST"
REMOTE_PATH="/home/${REMOTE_USER}/DatalandMCP"
LOKI_VOLUME="${REMOTE_PATH}/loki-data"
SSH_TARGET="${REMOTE_USER}@${REMOTE_HOST}"

# Writes KEY='value' for the compose .env file. Single quotes make docker compose take the value literally
# (no $-interpolation); therefore values must not contain single quotes or line breaks.
env_line() {
  local key="$1" value="${!1}"
  if [[ "$value" == *"'"* || "$value" == *$'\n'* ]]; then
    echo "Value of $key contains a single quote or a line break, which is not supported." >&2
    exit 1
  fi
  printf "%s='%s'\n" "$key" "$value"
}

echo "Deploying DatalandMCP ${DATALAND_MCP_TAG} to the OTC VM..."

ssh "$SSH_TARGET" "mkdir -p '${REMOTE_PATH}'"

# Write the .env file. umask 077 makes the file mode 600 from the very first byte; the file is written to a
# temporary name and moved into place atomically.
{
  env_line DATALAND_MCP_TAG
  env_line KEYCLOAK_BASE_URL
  env_line KEYCLOAK_REALM
  env_line MCP_OAUTH_CLIENT_ID
  env_line MCP_OAUTH_CLIENT_SECRET
  env_line MCP_PUBLIC_BASE_URL
  env_line MCP_JWT_SIGNING_KEY
  env_line DATALAND_BASE_URL
  env_line GRAFANA_ADMIN
  env_line GRAFANA_PASSWORD
  env_line PROXY_PRIMARY_URL
  env_line PROXY_LETSENCRYPT_PATH
  env_line PROXY_LETSENCRYPT_ARGS
  printf "LOKI_VOLUME='%s'\n" "$LOKI_VOLUME"
  for optional_var in MCP_ALLOWED_REDIRECT_URIS LOKI_USER LOGGING_OPTIONS_MAX_SIZE LOGGING_OPTIONS_MAX_FILE; do
    if [[ -n "${!optional_var:-}" ]]; then
      env_line "$optional_var"
    fi
  done
} | ssh "$SSH_TARGET" "umask 077 && cat > '${REMOTE_PATH}/.env.new' && chmod 600 '${REMOTE_PATH}/.env.new' && mv '${REMOTE_PATH}/.env.new' '${REMOTE_PATH}/.env'"

scp docker-compose.yml "${SSH_TARGET}:${REMOTE_PATH}/docker-compose.yml"
rsync -a --mkpath health-check/ "${SSH_TARGET}:/tmp/health-check/"
scp deployment/configure_container_health_check.sh "${SSH_TARGET}:/tmp/health-check/configure_container_health_check.sh"
scp deployment/cleanup_legacy_services.sh "${SSH_TARGET}:/tmp/health-check/cleanup_legacy_services.sh"

# Remove the leftovers of the previous (LibreChat / Caddy) setup, then (re)start the stack
ssh "$SSH_TARGET" "bash /tmp/health-check/cleanup_legacy_services.sh '${REMOTE_PATH}'"

# Directory for the Loki container (incl. the health check log directory read by alloy), owned like in Dataland
ssh "$SSH_TARGET" "if [ ! -d '${LOKI_VOLUME}' ]; then sudo mkdir -p '${LOKI_VOLUME}' && sudo chmod a+w '${LOKI_VOLUME}'; fi"

if [[ -n "${GHCR_TOKEN:-}" ]]; then
  # The token goes over stdin, never over the command line
  printf '%s' "$GHCR_TOKEN" | ssh "$SSH_TARGET" "sudo docker login ghcr.io -u '${GHCR_USER:-github-actions}' --password-stdin"
fi

echo "Starting docker compose stack."
ssh "$SSH_TARGET" "cd '${REMOTE_PATH}' && sudo docker compose pull && sudo docker compose up -d --remove-orphans"

if [[ -n "${GHCR_TOKEN:-}" ]]; then
  ssh "$SSH_TARGET" "sudo docker logout ghcr.io" || true
fi

echo "Configure and (re-)start the health check of the docker containers"
ssh "$SSH_TARGET" "chmod +x /tmp/health-check/configure_container_health_check.sh && /tmp/health-check/configure_container_health_check.sh '${LOKI_VOLUME}'"

echo "Deployment finished."
