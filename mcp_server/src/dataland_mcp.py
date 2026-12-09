"""This is the main module that runs the Dataland MCP server."""

__version__ = "0.0.1"

import argparse
import os

from auth import build_keycloak_auth
from server import DatalandMCPServer
from dataland_client import PRODUCTION_INSTANCE, build_client_from_token


def main() -> None:
    # Pass arguments to define transport type (e.g. stdio, streamable-http), etc.
    parser = argparse.ArgumentParser(description="Run Dataland MCP server")
    parser.add_argument(
        "--transport",
        dest="transport",
        choices=["stdio", "streamable-http", "http"],
        default="stdio"
    )
    parser.add_argument("--host", dest="host", default=None)
    parser.add_argument("--port", dest="port", type=int, default=None)
    args = parser.parse_args()

    transport = (args.transport or "stdio").strip().lower()

    auth = None
    fallback_client = None
    if transport in {"http", "streamable-http"}:
        # Hosted mode: per-user authorization via Keycloak OAuth. Each tool call forwards the
        # caller's access token to the Dataland backend.
        auth = build_keycloak_auth()
    else:
        # Local/dev stdio mode: fall back to a shared API key if one is configured.
        api_key = os.getenv(PRODUCTION_INSTANCE.api_key_env)
        if api_key:
            fallback_client = build_client_from_token(api_key)

    dataland_mcp = DatalandMCPServer(auth=auth, fallback_client=fallback_client)
    dataland_mcp.run(transport, args.host, args.port)


if __name__ == "__main__":
    main()
