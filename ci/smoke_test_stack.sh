#!/usr/bin/env bash
# Smoke test of the freshly built images: starts the MCP server and the nginx proxy in front of it (with its
# self-signed dummy certificate) and runs the checks of deployment/checks.sh against the proxy, like
# deployment/verify_deployment.sh does against the deployed server.
#
# Usage: ci/smoke_test_stack.sh <mcp image> <proxy image>
set -uo pipefail

mcp_image="${1:?usage: $0 <mcp image> <proxy image>}"
proxy_image="${2:?usage: $0 <mcp image> <proxy image>}"
host="mcp.example"
port="${SMOKE_TEST_PORT:-18443}"
network="mcp-smoke-$$"
mcp_container="mcp-smoke-server-$$"
proxy_container="mcp-smoke-proxy-$$"

cleanup() {
  docker rm -f "$mcp_container" "$proxy_container" > /dev/null 2>&1
  docker network rm "$network" > /dev/null 2>&1
}
trap cleanup EXIT

docker network create "$network" > /dev/null
# The proxy reaches the server as "dataland-mcp", like in docker-compose.yml
docker run -d --name "$mcp_container" --network "$network" --network-alias dataland-mcp \
  -e KEYCLOAK_BASE_URL=https://dataland.example/keycloak \
  -e KEYCLOAK_REALM=datalandsecurity \
  -e MCP_OAUTH_CLIENT_ID=dataland-mcp \
  -e MCP_OAUTH_CLIENT_SECRET=smoke-test-secret \
  -e MCP_PUBLIC_BASE_URL="https://${host}" \
  -e MCP_JWT_SIGNING_KEY=smoke-test-signing-key-0123456789abcdef \
  "$mcp_image" > /dev/null
docker run -d --name "$proxy_container" --network "$network" -p "127.0.0.1:${port}:443" \
  -e PROXY_PRIMARY_URL="$host" \
  -e PROXY_LETSENCRYPT_PATH="/etc/letsencrypt/live/${host}" \
  -e PROXY_LETSENCRYPT_ARGS="-d ${host}" \
  "$proxy_image" > /dev/null

base_url="https://${host}:${port}"
# Dummy certificate, host name resolved to the published port
curl_options=(-k --noproxy "*" --resolve "${host}:${port}:127.0.0.1")
# shellcheck source=deployment/checks.sh
source "$(dirname "$0")/../deployment/checks.sh"

failures=0
deadline=$((SECONDS + 120))
check() { # description, command...
  local description="$1"; shift
  until "$@" > /dev/null 2>&1; do
    if (( SECONDS >= deadline )); then
      echo "FAIL: $description"
      failures=$((failures + 1))
      return 1
    fi
    sleep 2
  done
  echo "PASS: $description"
}
runs_unprivileged() { [[ "$(docker exec "$mcp_container" id -u)" != "0" ]]; }
is_healthy() { [[ "$(docker inspect -f '{{.State.Health.Status}}' "$mcp_container")" == "healthy" ]]; }

check "MCP server is healthy through the proxy" health_is_up
check "OAuth protected-resource metadata is public" discovery_is_public
check "OAuth authorization-server metadata is public" authserver_is_public
check "request without a token gets 401 + WWW-Authenticate" unauthenticated_is_401
check "registration with a foreign redirect URI is rejected" foreign_redirect_is_rejected
check "responses are streamed through the proxy, not buffered" streaming_is_not_buffered
check "the MCP server does not run as root" runs_unprivileged
check "the docker health check of the MCP server passes" is_healthy

if (( failures > 0 )); then
  echo "--- logs of the MCP server"; docker logs --tail 50 "$mcp_container" 2>&1
  echo "--- logs of the proxy"; docker logs --tail 50 "$proxy_container" 2>&1
  exit 1
fi
echo "Smoke test passed."
