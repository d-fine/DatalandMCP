"""Tests for the configuration of the Keycloak OAuth proxy (auth.py).

The security properties of the OAuth flow are tested end to end in test_oauth_security.py.
"""

from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit

import pytest

import auth
from auth import build_keycloak_auth

from .conftest import KEYCLOAK_ENV
from .oauth_flow import CLAUDE_CALLBACK, PUBLIC_BASE_URL, REALM_URL, hosted_server


def test_keycloak_tokens_are_verified_like_the_dataland_backend_does(keycloak_env):
    """The backend checks issuer, signature and expiry. The audience is not checked there, so not here either."""
    with patch.object(auth, "JWTVerifier") as verifier:
        build_keycloak_auth()

    verifier.assert_called_once_with(
        jwks_uri=f"{REALM_URL}/protocol/openid-connect/certs", issuer=REALM_URL, audience=None
    )


def test_trailing_slashes_in_urls_are_ignored(monkeypatch, keycloak_env):
    monkeypatch.setenv("KEYCLOAK_BASE_URL", "https://dataland.example/keycloak/")
    monkeypatch.setenv("MCP_PUBLIC_BASE_URL", "https://mcp.dataland.example/")

    with patch.object(auth, "JWTVerifier") as verifier:
        build_keycloak_auth()

    # A double slash would make the issuer differ from the one Keycloak puts into its tokens
    assert verifier.call_args.kwargs["issuer"] == REALM_URL


def test_login_is_forwarded_to_the_keycloak_realm_with_pkce(keycloak_env):
    with hosted_server() as server:
        pending = server.open_consent_page()
        approved = server.approve(pending)

    login = urlsplit(approved.headers["location"])
    params = parse_qs(login.query)
    assert f"{login.scheme}://{login.netloc}{login.path}" == f"{REALM_URL}/protocol/openid-connect/auth"
    assert params["client_id"] == ["dataland-mcp"]
    assert params["redirect_uri"] == [f"{PUBLIC_BASE_URL}/auth/callback"]
    assert params["code_challenge_method"] == ["S256"]
    assert params["code_challenge"][0]


def test_keycloak_code_is_exchanged_at_the_realm_token_endpoint(keycloak_env):
    with hosted_server() as server:
        server.log_in(server.keycloak_token(), CLAUDE_CALLBACK)
        exchange = server.keycloak_client.fetch_token.call_args.kwargs

    assert exchange["url"] == f"{REALM_URL}/protocol/openid-connect/token"
    assert exchange["redirect_uri"] == f"{PUBLIC_BASE_URL}/auth/callback"
    assert exchange["code_verifier"]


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
