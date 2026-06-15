#!/usr/bin/env bash
set -euo pipefail

while [[ $# -gt 0 ]]; do
  case "$1" in
    --help)
      echo "Usage: $0   # builds the image tag from the current branch and starts the stack"
      exit 0
      ;;
    *)
      echo "Unknown option: $1" >&2
      echo "Usage: $0" >&2
      exit 1
      ;;
  esac
done

BRANCH=$(git rev-parse --abbrev-ref HEAD)
TAG=$(git rev-parse origin/${BRANCH})

echo "Using image tag ${TAG}"
export DATALAND_MCP_TAG=${TAG}

docker compose up -d
