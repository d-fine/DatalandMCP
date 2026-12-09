"""Keycloak OAuth configuration for the Dataland MCP server.

Builds a FastMCP :class:`OAuthProxy` that fronts Dataland's Keycloak. The proxy presents
Dynamic Client Registration + PKCE to MCP connectors (Claude.ai, ChatGPT), holds a single
confidential Keycloak client, and serves ``/.well-known/oauth-protected-resource`` plus the
``/auth/callback`` redirect endpoint. The Keycloak access token it obtains is forwarded
unchanged to the Dataland backend (per-user authorization).
"""

from __future__ import annotations

import os

from fastmcp.server.auth import OAuthProxy
from fastmcp.server.auth.providers.jwt import JWTVerifier


def _require_env(name: str) -> str:
    """Read a required environment variable or fail fast with a clear message."""
    value = os.getenv(name)
    if not value:
        raise RuntimeError(f"Required environment variable '{name}' is not set.")
    return value


def build_keycloak_auth() -> OAuthProxy:
    """Build a FastMCP OAuthProxy backed by Dataland's Keycloak.

    Reads configuration from the environment:
        KEYCLOAK_BASE_URL        Base URL Keycloak is served at, e.g. https://dataland.com/keycloak
        KEYCLOAK_REALM           Realm name, e.g. datalandsecurity
        MCP_OAUTH_CLIENT_ID      Confidential Keycloak client id for this server
        MCP_OAUTH_CLIENT_SECRET  Confidential Keycloak client secret
        MCP_PUBLIC_BASE_URL      Public URL of this server, e.g. https://mcp.dataland.com
    """
    keycloak_base_url = _require_env("KEYCLOAK_BASE_URL").rstrip("/")
    realm = _require_env("KEYCLOAK_REALM")
    client_id = _require_env("MCP_OAUTH_CLIENT_ID")
    client_secret = _require_env("MCP_OAUTH_CLIENT_SECRET")
    public_base_url = _require_env("MCP_PUBLIC_BASE_URL").rstrip("/")

    realm_url = f"{keycloak_base_url}/realms/{realm}"
    authorization_endpoint = f"{realm_url}/protocol/openid-connect/auth"
    token_endpoint = f"{realm_url}/protocol/openid-connect/token"
    jwks_uri = f"{realm_url}/protocol/openid-connect/certs"

    # The Dataland backend validates only issuer + signature + expiry (no audience claim),
    # so we mirror that here and do not enforce an audience. The issuer Keycloak stamps on
    # its tokens is exactly the realm URL.
    token_verifier = JWTVerifier(
        jwks_uri=jwks_uri,
        issuer=realm_url,
        audience=None,
    )

    return OAuthProxy(
        upstream_authorization_endpoint=authorization_endpoint,
        upstream_token_endpoint=token_endpoint,
        upstream_client_id=client_id,
        upstream_client_secret=client_secret,
        token_verifier=token_verifier,
        base_url=public_base_url,
    )
