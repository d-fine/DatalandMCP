#!/usr/bin/env bash
# Smoke test of the logging stack with the freshly built images: starts docker-socket-proxy, alloy and loki like
# docker-compose.yml does, plus a container that writes log lines, and checks
#   - that the log lines arrive in loki (i.e. alloy gets everything it needs through the socket proxy),
#   - that the socket proxy refuses everything else of the Docker API,
#   - that loki deletes old logs (compactor retention enabled).
#
# Usage: ci/smoke_test_logging.sh <docker-socket-proxy image> <alloy image> <loki image>
set -uo pipefail

proxy_image="${1:?usage: $0 <docker-socket-proxy image> <alloy image> <loki image>}"
alloy_image="${2:?usage: $0 <docker-socket-proxy image> <alloy image> <loki image>}"
loki_image="${3:?usage: $0 <docker-socket-proxy image> <alloy image> <loki image>}"
id="$$"
loki_network="logging-smoke-loki-$id"
api_network="logging-smoke-api-$id"
app="logging-smoke-app-$id"
containers=("logging-smoke-loki-$id" "logging-smoke-alloy-$id" "logging-smoke-proxy-$id" "$app")
loki_data="$(mktemp -d)"
health_log="$(mktemp -d)"

cleanup() {
  docker rm -f "${containers[@]}" > /dev/null 2>&1
  docker network rm "$loki_network" "$api_network" > /dev/null 2>&1
  rm -rf "$loki_data" "$health_log" 2> /dev/null || sudo rm -rf "$loki_data" "$health_log" 2> /dev/null
}
trap cleanup EXIT

chmod 777 "$loki_data"
docker network create "$loki_network" > /dev/null
docker network create --internal "$api_network" > /dev/null
docker run -d --name "logging-smoke-loki-$id" --network "$loki_network" --network-alias loki \
  -v "$loki_data:/loki" "$loki_image" > /dev/null
docker run -d --name "logging-smoke-proxy-$id" --network "$api_network" --network-alias docker-socket-proxy \
  -v /var/run/docker.sock:/var/run/docker.sock "$proxy_image" > /dev/null
docker run -d --name "logging-smoke-alloy-$id" --hostname alloy --network "$loki_network" --network-alias alloy \
  -v "$health_log:/var/log/health-check-log:ro" "$alloy_image" > /dev/null
docker network connect "$api_network" "logging-smoke-alloy-$id"
marker="logging-smoke-marker-$id"
docker run -d --name "$app" busybox:1.37-musl@sha256:ab3c17bffe320906cb217e1ef8d840a2c188a4a133b53216f6f10acb6360981d \
  sh -c "while true; do echo 'level=info $marker'; sleep 2; done" > /dev/null

failures=0
deadline=$((SECONDS + 180))
check() { # description, command...
  local description="$1"; shift
  until "$@" > /dev/null 2>&1; do
    if (( SECONDS >= deadline )); then
      echo "FAIL: $description"
      failures=$((failures + 1))
      return 1
    fi
    sleep 5
  done
  echo "PASS: $description"
}
loki_get() { docker exec "logging-smoke-loki-$id" /bin/busybox wget -q -O - "http://localhost:3100$1"; }
logs_arrived() {
  local out
  out="$(loki_get "/loki/api/v1/query_range?query=%7Bcontainer%3D%22${app}%22%7D&limit=5")" && grep -q "$marker" <<< "$out"
}
retention_enabled() {
  local out
  out="$(loki_get /config)" && grep -q "retention_enabled: true" <<< "$out" && grep -q "retention_period: 1y" <<< "$out"
}
# Requests to the socket proxy from inside its container (the nginx image has curl)
proxy_status() { # method path
  docker exec "logging-smoke-proxy-$id" curl -s -o /dev/null -w '%{http_code}' -X "$1" --path-as-is \
    "http://localhost:2375$2"
}

check "loki received the logs of a container (alloy reads them through docker-socket-proxy)" logs_arrived
check "loki deletes logs after 1 year (compactor retention enabled)" retention_enabled

app_id="$(docker inspect -f '{{.Id}}' "$app")"
while read -r expected method path; do
  [[ -n "$expected" ]] || continue
  actual="$(proxy_status "$method" "$path")"
  if [[ "$actual" == "$expected" ]]; then
    echo "PASS: docker-socket-proxy $method $path -> $actual"
  else
    echo "FAIL: docker-socket-proxy $method $path -> $actual (expected $expected)"
    failures=$((failures + 1))
  fi
done <<EOF
200 GET /v1.43/containers/json
200 GET /v1.43/containers/$app_id/json
403 POST /v1.43/containers/create
403 POST /v1.43/containers/$app_id/exec
403 POST /v1.43/containers/$app_id/stop
403 DELETE /v1.43/containers/$app_id
403 GET /v1.43/containers/$app_id/archive?path=/etc/passwd
403 GET /v1.43/containers/$app_id/export
403 GET /v1.43/images/json
403 GET /v1.43/info
403 GET /v1.43/volumes
403 GET /v1.43/containers/$app_id/logs/../../../images/json
403 GET /v1.43/containers/json/../../info
403 GET /v1.43/containers/%2e%2e/info
EOF
if [[ "$(docker inspect -f '{{.State.Running}}' "$app")" == "true" ]]; then
  echo "PASS: the test container was not touched"
else
  echo "FAIL: the test container was stopped or removed"
  failures=$((failures + 1))
fi

if (( failures > 0 )); then
  for container in "logging-smoke-proxy-$id" "logging-smoke-alloy-$id" "logging-smoke-loki-$id"; do
    echo "--- last 30 log lines of $container"
    docker logs --tail 30 "$container" 2>&1
  done
  exit 1
fi
echo "Logging smoke test passed."
