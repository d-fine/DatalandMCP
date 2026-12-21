"""Shared test setup.

The tests use the generated Dataland API clients (bin/generate_dataland_api_clients.sh); in CI they run in the
`test` stage of the Dockerfile, right after the clients were generated from the API of Dataland.
"""

import asyncio
from typing import Any

import fastmcp
import pytest
from fastmcp import Client

import server_utils

KEYCLOAK_ENV = {
    "KEYCLOAK_BASE_URL": "https://dataland.example/keycloak",
    "KEYCLOAK_REALM": "datalandsecurity",
    "MCP_OAUTH_CLIENT_ID": "dataland-mcp",
    "MCP_OAUTH_CLIENT_SECRET": "super-secret-value",
    "MCP_PUBLIC_BASE_URL": "https://mcp.dataland.example",
    "MCP_JWT_SIGNING_KEY": "test-signing-key-0123456789abcdef0123456789",
}


@pytest.fixture(autouse=True)
def _production_environment(monkeypatch):
    """Tests run against the default Dataland environment unless they configure another one."""
    monkeypatch.delenv("DATALAND_BASE_URL", raising=False)
    # The key of the log pseudonyms is derived from MCP_JWT_SIGNING_KEY of the test
    server_utils._pseudonym_key.cache_clear()


@pytest.fixture
def keycloak_env(monkeypatch, tmp_path):
    """Sets the complete OAuth configuration the hosted server needs.

    The OAuth proxy keeps its state on disk below fastmcp's home directory; every test gets a fresh one.
    """
    for name, value in KEYCLOAK_ENV.items():
        monkeypatch.setenv(name, value)
    monkeypatch.delenv("MCP_ALLOWED_REDIRECT_URIS", raising=False)
    monkeypatch.setattr(fastmcp.settings, "home", tmp_path / "fastmcp")
    return dict(KEYCLOAK_ENV)


def call_tool(mcp_server, name: str, arguments: dict[str, Any] | None = None):
    """Calls a tool like an MCP client does (in memory, without authentication) and returns the result."""

    async def call():
        async with Client(mcp_server.app) as client:
            return await client.call_tool(name, arguments or {}, raise_on_error=False)

    return asyncio.run(call())


def error_text(result) -> str:
    assert result.is_error, f"expected an error result, got {result}"
    return result.content[0].text
