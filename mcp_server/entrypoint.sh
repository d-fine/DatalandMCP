#!/bin/bash
set -e

# Always generate API clients to ensure we have the latest API definitions
echo "Generating Dataland API clients..."
./bin/generate_dataland_api_clients.sh
echo "Installing dependencies..."
pdm install --prod

echo "Starting up DatalandMCP..."
source .venv/bin/activate

echo "Launching MCP Server via streamable-http..."
exec python src/dataland_mcp.py --transport="streamable-http" --port 8001 --host 0.0.0.0
