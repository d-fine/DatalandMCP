"""Entry point of the Dataland MCP server."""

import argparse
import logging
import os
import sys
import warnings

from authlib.deprecate import AuthlibDeprecationWarning

# fastmcp 2.13 still uses deprecated authlib modules; authlib forces these warnings on, they are not actionable here
warnings.filterwarnings("ignore", category=AuthlibDeprecationWarning)

from auth import build_keycloak_auth  # noqa: E402
from dataland_client import build_client_from_token  # noqa: E402
from server import DatalandMCPServer  # noqa: E402

HOSTED_TRANSPORTS = {"http", "streamable-http"}


def configure_logging() -> None:
    """One logfmt-like line per event on stderr (stdout is the protocol channel in stdio mode)."""
    logging.basicConfig(
        level=os.getenv("LOG_LEVEL", "INFO").upper(),
        format="%(asctime)s level=%(levelname)s logger=%(name)s %(message)s",
        stream=sys.stderr,
    )


def main() -> None:
    parser = argparse.ArgumentParser(description="Run the Dataland MCP server")
    parser.add_argument("--transport", choices=["stdio", "streamable-http", "http"], default="stdio")
    parser.add_argument("--host", default="127.0.0.1", help="Only for streamable-http")
    parser.add_argument("--port", type=int, default=8001, help="Only for streamable-http")
    args = parser.parse_args()
    configure_logging()

    if args.transport in HOSTED_TRANSPORTS:
        # Hosted mode: per-user authorization via Keycloak OAuth; every tool call uses the caller's token.
        mcp_server = DatalandMCPServer(auth=build_keycloak_auth())
    else:
        # Local stdio mode: all calls use the API key of the developer.
        api_key = os.getenv("DATALAND_API_KEY")
        if not api_key:
            sys.exit(
                "DATALAND_API_KEY is not set. The stdio mode calls Dataland with this API key "
                "(see https://github.com/d-fine/Dataland/wiki/Use-the-API)."
            )
        mcp_server = DatalandMCPServer(fallback_client=build_client_from_token(api_key))
    mcp_server.run(args.transport, args.host, args.port)


if __name__ == "__main__":
    main()
