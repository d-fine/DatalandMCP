"""Tests for auth.py (Keycloak OAuthProxy configuration)."""

import pytest
from fastmcp.server.auth import OAuthProxy
from fastmcp.server.auth.providers.jwt import JWTVerifier

from auth import build_keycloak_auth

from .conftest import KEYCLOAK_ENV

REALM_URL = "https://dataland.example/keycloak/realms/datalandsecurity"


def test_builds_oauth_proxy_against_keycloak_realm(keycloak_env):
    auth = build_keycloak_auth()

    assert isinstance(auth, OAuthProxy)
    assert auth._upstream_authorization_endpoint == f"{REALM_URL}/protocol/openid-connect/auth"
    assert auth._upstream_token_endpoint == f"{REALM_URL}/protocol/openid-connect/token"
    assert auth._upstream_client_id == "dataland-mcp"
    assert auth._upstream_client_secret.get_secret_value() == "super-secret-value"


def test_redirect_uri_is_the_callback_registered_in_keycloak(keycloak_env):
    auth = build_keycloak_auth()

    assert auth._redirect_path == "/auth/callback"
    assert str(auth.base_url).rstrip("/") == "https://mcp.dataland.example"


def test_pkce_is_forwarded_to_keycloak(keycloak_env):
    assert build_keycloak_auth()._forward_pkce is True


def test_tokens_are_verified_like_the_dataland_backend_does(keycloak_env):
    """The backend checks issuer, signature and expiry. The audience is not checked there, so not here either."""
    verifier = build_keycloak_auth()._token_validator

    assert isinstance(verifier, JWTVerifier)
    assert verifier.jwks_uri == f"{REALM_URL}/protocol/openid-connect/certs"
    assert verifier.issuer == REALM_URL
    assert verifier.audience is None


def test_trailing_slashes_in_urls_are_ignored(monkeypatch, keycloak_env):
    monkeypatch.setenv("KEYCLOAK_BASE_URL", "https://dataland.example/keycloak/")
    monkeypatch.setenv("MCP_PUBLIC_BASE_URL", "https://mcp.dataland.example/")

    auth = build_keycloak_auth()

    # A double slash would make the issuer differ from the one Keycloak puts into its tokens
    assert auth._token_validator.issuer == REALM_URL
    assert "//realms" not in auth._upstream_token_endpoint


@pytest.mark.parametrize("missing", sorted(KEYCLOAK_ENV))
def test_missing_configuration_fails_fast_and_names_the_variable(monkeypatch, keycloak_env, missing):
    monkeypatch.delenv(missing)

    with pytest.raises(RuntimeError, match=missing):
        build_keycloak_auth()


@pytest.mark.parametrize("empty", sorted(KEYCLOAK_ENV))
def test_empty_configuration_is_treated_as_missing(monkeypatch, keycloak_env, empty):
    monkeypatch.setenv(empty, "")

    with pytest.raises(RuntimeError, match=empty):
        build_keycloak_auth()


def test_the_client_secret_is_not_part_of_the_error_message(monkeypatch, keycloak_env):
    monkeypatch.delenv("KEYCLOAK_REALM")

    with pytest.raises(RuntimeError) as error:
        build_keycloak_auth()

    assert "super-secret-value" not in str(error.value)
