#!/usr/bin/env bash
# Runs on the OTC VM. Removes everything that belonged to the previous setups so that only the current stack remains:
#   - the Caddy reverse proxy (replaced by nginx)
#   - the LibreChat stack (LibreChat, MongoDB, Meilisearch, pgvector, RAG API; "MCP via d-fine Chat" was dropped)
# Only objects with exactly these names are touched. The script is idempotent and a no-op on a clean host.
set -uo pipefail

remote_path="${1:?usage: $0 <deployment directory>}"

legacy_containers=(caddy LibreChat chat-mongodb chat-meilisearch vectordb rag_api open-webui)
for container in "${legacy_containers[@]}"; do
  if sudo docker inspect "$container" > /dev/null 2>&1; then
    echo "Removing legacy container $container"
    sudo docker rm -f "$container"
  fi
done

# Volumes are named <compose project>_<volume>; the project is the name of the deployment directory (lower-cased)
project="$(basename "$remote_path" | tr '[:upper:]' '[:lower:]')"
for volume in caddy_data caddy_config open-webui pgdata2 mongo_data meili_data librechat_uploads librechat_logs librechat_images; do
  if sudo docker volume inspect "${project}_${volume}" > /dev/null 2>&1; then
    echo "Removing legacy volume ${project}_${volume}"
    sudo docker volume rm "${project}_${volume}"
  fi
done

# Images of the legacy services
sudo docker image ls --format '{{.Repository}}:{{.Tag}}' \
  | grep -E '^(caddy|mongo|getmeili/meilisearch|pgvector/pgvector|ghcr\.io/danny-avila/librechat.*|ghcr\.io/open-webui/open-webui):' \
  | xargs -r sudo docker image rm || true

# Leftover configuration files
rm -f "${remote_path}/.env.librechat" "${remote_path}/librechat.yaml" "${remote_path}/docker-compose.override.yml"
rm -rf "${remote_path}/deployment/Caddyfile"

echo "Legacy services removed."
