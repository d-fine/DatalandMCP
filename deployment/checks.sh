#!/usr/bin/env bash
# Checks of the public endpoints of the stack, shared by deployment/verify_deployment.sh (deployed server) and
# ci/smoke_test_stack.sh (proxy + MCP server started from the freshly built images in CI).
#
# Expects the variable base_url (e.g. https://mcp.dataland.com) and optionally the array curl_options with extra
# curl arguments. Every check returns 0 on success and prints nothing.
# Capture the output first and grep afterwards: "cmd | grep -q" under pipefail fails spuriously with SIGPIPE.

: "${base_url:?base_url is not set}"
if ! declare -p curl_options > /dev/null 2>&1; then
  curl_options=()
fi

mcp_curl() { curl -sS --max-time 20 "${curl_options[@]}" "$@"; }
fetch() { mcp_curl -f "$base_url$1"; }

health_is_up() { local out; out="$(fetch /health)" && grep -q healthy <<< "$out"; }

discovery_is_public() {
  local out
  out="$(fetch /.well-known/oauth-protected-resource/mcp)" && grep -q '"resource"' <<< "$out"
}

authserver_is_public() {
  local out
  out="$(fetch /.well-known/oauth-authorization-server)" && grep -q '"registration_endpoint"' <<< "$out"
}

unauthenticated_is_401() {
  local headers
  headers="$(mcp_curl -o /dev/null -D - -X POST "$base_url/mcp" \
    -H 'Content-Type: application/json' -H 'Accept: application/json, text/event-stream' -d '{}')" || return 1
  grep -qE '^HTTP/[0-9.]+ 401' <<< "$headers" && grep -qi '^www-authenticate:.*resource_metadata' <<< "$headers"
}

# A client with a callback URL outside the allow-list must not be able to register (protects against token theft)
foreign_redirect_is_rejected() {
  local out
  out="$(mcp_curl -w '\n%{http_code}' -X POST "$base_url/register" \
    -H 'Content-Type: application/json' \
    -d '{"redirect_uris":["https://attacker.invalid/callback"],"token_endpoint_auth_method":"none"}')" || return 1
  [[ "${out##*$'\n'}" == "400" ]] && grep -q '"invalid_redirect_uri"' <<< "$out"
}

# The MCP server sends two events two seconds apart (/health/stream). Through a buffering proxy both would arrive at
# the same time; streamable-http needs them as they are sent. --compressed: clients ask for gzip, which must not
# make nginx buffer either.
streaming_is_not_buffered() {
  local line first="" last=""
  while IFS= read -r line; do
    [[ "$line" == data:* ]] || continue
    [[ -n "$first" ]] || first="$EPOCHREALTIME"
    last="$EPOCHREALTIME"
  done < <(mcp_curl -fN --compressed "$base_url/health/stream")
  [[ -n "$first" ]] && awk -v first="$first" -v last="$last" 'BEGIN { exit !(last - first >= 1.5) }'
}
