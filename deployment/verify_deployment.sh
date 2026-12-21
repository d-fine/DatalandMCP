#!/usr/bin/env bash
# Verifies a finished deployment from the CI runner. Nothing sensitive is printed: the public URL comes from a
# secret and is therefore masked by GitHub anyway, the checks only print what they check and whether it passed.
#
# Required environment variables: MCP_PUBLIC_BASE_URL, OTC_HOST, OTC_USER
# Optional: WAIT_SECONDS (total time for ALL checks together, default 300; includes the Let's Encrypt certificate
#           request of a fresh proxy)
set -uo pipefail
set +x

base_url="${MCP_PUBLIC_BASE_URL%/}"
wait_seconds="${WAIT_SECONDS:-300}"
ssh_target="${OTC_USER}@${OTC_HOST}"
failures=0

pass() { echo "PASS: $1"; }
fail() { echo "FAIL: $1"; failures=$((failures + 1)); }

# One shared deadline for all checks: if the deployment is broken the script fails after WAIT_SECONDS in total,
# not after WAIT_SECONDS per check.
deadline=$((SECONDS + wait_seconds))

wait_for() { # description, command...
  local description="$1"; shift
  until "$@" > /dev/null 2>&1; do
    if (( SECONDS >= deadline )); then fail "$description"; return 1; fi
    sleep 10
  done
  pass "$description"
}

# Printed when checks failed. Contains no secrets: only container states, the tail of the proxy / MCP logs
# (access logs never contain tokens or query strings) and the TLS certificate the public URL presents.
print_diagnostics() {
  local host="${base_url#*://}"
  echo
  echo "================ DIAGNOSTICS ================"
  echo "--- TLS certificate presented by the public URL"
  echo | timeout 15 openssl s_client -connect "${host}:443" -servername "$host" 2>/dev/null \
    | openssl x509 -noout -subject -issuer -dates 2>&1 | sed 's/^/    /' || echo "    (no TLS connection)"
  echo "--- GET /health (verbose, TLS verified)"
  curl -sS -v --max-time 15 -o /dev/null "$base_url/health" 2>&1 | grep -E '^(\*|<) ' | head -25 | sed 's/^/    /'
  echo "--- http://<host>/ on port 80"
  curl -sS --max-time 15 -o /dev/null -w '    status %{http_code}, redirect %{redirect_url}\n' "http://${host}/health" 2>&1
  echo "--- containers on the VM"
  remote "sudo docker ps -a --format 'table {{.Names}}\t{{.Image}}\t{{.Status}}\t{{.Ports}}'" 2>&1 | sed 's/^/    /'
  echo "--- what listens on 80/443 on the VM"
  remote "sudo ss -ltnp | grep -E ':(80|443)\b'" 2>&1 | sed 's/^/    /'
  local name
  for name in proxy dataland-mcp; do
    echo "--- last 40 log lines of $name"
    remote "sudo docker logs --tail 40 $name 2>&1" 2>&1 | sed 's/^/    /'
  done
  echo "============================================="
}

# Capture the output first and grep afterwards: "cmd | grep -q" under pipefail fails spuriously with SIGPIPE.
# curl without -k: this also proves the certificate is valid (the proxy starts with a self-signed dummy certificate)
fetch() { curl -fsS --max-time 10 "$base_url$1"; }
health_is_up()          { local out; out="$(fetch /health)" && grep -q healthy <<< "$out"; }
discovery_is_public()   { local out; out="$(fetch /.well-known/oauth-protected-resource/mcp)" && grep -q '"resource"' <<< "$out"; }
authserver_is_public()  { local out; out="$(fetch /.well-known/oauth-authorization-server)" && grep -q '"registration_endpoint"' <<< "$out"; }
unauthenticated_is_401() {
  local headers
  headers="$(curl -sS --max-time 10 -o /dev/null -D - -X POST "$base_url/mcp" \
    -H 'Content-Type: application/json' -H 'Accept: application/json, text/event-stream' -d '{}')" || return 1
  grep -qE '^HTTP/[0-9.]+ 401' <<< "$headers" && grep -qi '^www-authenticate:' <<< "$headers"
}
# A client with a callback URL outside the allow-list must not be able to register (protects against token theft)
foreign_redirect_is_rejected() {
  local out
  out="$(curl -sS --max-time 10 -w '\n%{http_code}' -X POST "$base_url/register" \
    -H 'Content-Type: application/json' \
    -d '{"redirect_uris":["https://attacker.invalid/callback"],"token_endpoint_auth_method":"none"}')" || return 1
  [[ "${out##*$'\n'}" == "400" ]] && grep -q '"invalid_redirect_uri"' <<< "$out"
}
http_redirects_to_https() {
  local out
  out="$(curl -sS --max-time 10 -o /dev/null -w '%{http_code} %{redirect_url}' "http://${base_url#*://}/health")" \
    && grep -qE '^301 https://' <<< "$out"
}
remote() { ssh "$ssh_target" "$@"; }
containers_are_running() {
  local name state
  for name in proxy dataland-mcp loki alloy grafana admin-proxy; do
    state="$(remote "sudo docker inspect -f '{{.State.Running}}' $name")" || return 1
    [[ "$state" == "true" ]] || return 1
  done
}
loki_has_logs_of() { # container
  local out
  out="$(remote "sudo docker exec alloy curl -fsS http://loki:3100/loki/api/v1/label/container/values")" \
    && grep -q "\"$1\"" <<< "$out"
}
grafana_via_admin_proxy() {
  local out
  out="$(remote "curl -fsS http://localhost:6789/grafana/api/health")" \
    && grep -q '"database": *"ok"' <<< "$out"
}
grafana_is_up() {
  local out
  out="$(remote "sudo docker exec grafana curl -fsS http://localhost:3000/api/health")" \
    && grep -q '"database": *"ok"' <<< "$out"
}

wait_for "MCP server is healthy at <public url>/health over valid TLS" health_is_up
wait_for "OAuth protected-resource metadata is publicly served" discovery_is_public
wait_for "OAuth authorization-server metadata is publicly served" authserver_is_public
wait_for "request without a token gets 401 + WWW-Authenticate" unauthenticated_is_401
wait_for "registration with a foreign redirect URI is rejected" foreign_redirect_is_rejected
wait_for "plain HTTP is redirected to HTTPS" http_redirects_to_https
wait_for "all containers are running" containers_are_running
wait_for "grafana is up" grafana_is_up
wait_for "grafana is reachable through the admin proxy on the VM (port 6789, /grafana)" grafana_via_admin_proxy
# Logging stack: logs of the proxy (JSON access log) and of the MCP server must arrive in Loki
wait_for "loki received the logs of the proxy" loki_has_logs_of proxy
wait_for "loki received the logs of the MCP server" loki_has_logs_of dataland-mcp

if (( failures > 0 )); then
  echo "$failures check(s) failed."
  print_diagnostics
  exit 1
fi
echo "All checks passed."
