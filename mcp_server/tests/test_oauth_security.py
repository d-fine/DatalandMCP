"""Security properties of the hosted OAuth flow (auth.py).

These tests go through the real HTTP endpoints of the server; only Keycloak is replaced (see oauth_flow.py).
"""

import base64
import json
import time
from urllib.parse import parse_qs, urlsplit

import fastmcp.server.auth.oauth_proxy as fastmcp_oauth_proxy
import pytest
from fastmcp.server.auth.providers.jwt import RSAKeyPair

from auth import (
    DEFAULT_ALLOWED_REDIRECT_URIS,
    KeycloakOAuth2Client,
    RedirectUriPolicy,
    allowed_redirect_uris_from_env,
    build_keycloak_auth,
    normalize_keycloak_token_response,
)

from .oauth_flow import CLAUDE_CALLBACK, INITIALIZE, MCP_HEADERS, PUBLIC_BASE_URL, REALM_URL, hosted_server

# --- redirect URI policy ---------------------------------------------------------------------------------------------

DEFAULT_POLICY = RedirectUriPolicy(DEFAULT_ALLOWED_REDIRECT_URIS)


@pytest.mark.parametrize(
    "uri",
    [
        "https://claude.ai/api/mcp/auth_callback",
        "https://claude.com/api/mcp/auth_callback",
        "https://chatgpt.com/connector_platform_oauth_redirect",
        "https://chatgpt.com/connector/oauth/abc123",
        "http://localhost:6274/oauth/callback",
        "http://localhost/callback",
        "http://127.0.0.1:33418/",
        "http://127.0.0.1:33418",
        "http://127.0.0.1:33418/callback?session=1",
        "https://vscode.dev/redirect",
    ],
)
def test_callbacks_of_supported_clients_are_allowed(uri):
    assert DEFAULT_POLICY.allows(uri)


@pytest.mark.parametrize(
    "uri",
    [
        "https://evil.example/callback",
        "https://claude.ai.evil.example/api/mcp/auth_callback",
        "https://evil.example/https://claude.ai/api/mcp/auth_callback",
        "https://claude.ai/api/mcp/auth_callback/../../evil",
        "https://claude.ai/api/mcp/other",
        "https://claude.ai:8443/api/mcp/auth_callback",
        "http://claude.ai/api/mcp/auth_callback",
        "https://chatgpt.com/connector/oauth/",
        "https://chatgpt.com/connector/oauth/../../evil",
        "https://chatgpt.com/connector/oauth/%2e%2e/evil",
        "https://chatgpt.com/connector/other",
        "https://vscode.dev/redirect/other",
        "https://vscode.dev/redirect?state=https://evil.example/",
        "https://insiders.vscode.dev/redirect",
        "https://github.dev/redirect",
        # glob matching would accept these: user info makes evil.example the real host
        "http://localhost:1@evil.example/callback",
        "http://localhost@evil.example/callback",
        "http://localhost:80\\@evil.example/callback",
        "https://localhost:8080/callback",
        "http://localhost.evil.example/callback",
        "http://127.0.0.1.evil.example/callback",
        "https://claude.ai/api/mcp/auth_callback#fragment",
        # a query string on a third-party callback would end up next to the code and state the server appends
        "https://claude.ai/api/mcp/auth_callback?state=attacker",
        "javascript:alert(1)",
        "http://localhost:notaport/",
        "",
    ],
)
def test_other_redirect_uris_are_rejected(uri):
    assert not DEFAULT_POLICY.allows(uri)


def test_allowed_redirect_uris_can_be_configured(monkeypatch):
    monkeypatch.setenv("MCP_ALLOWED_REDIRECT_URIS", "https://client.example/cb, http://localhost:*")

    assert allowed_redirect_uris_from_env() == ["https://client.example/cb", "http://localhost:*"]


def test_without_configuration_the_defaults_are_used(monkeypatch):
    monkeypatch.setenv("MCP_ALLOWED_REDIRECT_URIS", " ")

    assert allowed_redirect_uris_from_env() == list(DEFAULT_ALLOWED_REDIRECT_URIS)


@pytest.mark.parametrize(
    "pattern",
    [
        "https://*.example/cb",
        "https://client.example/*/cb",
        "https://client.example/cb*",
        "https://client.example/cb?x=1",
        "ftp://client.example/",
        "not a url",
        "*",
    ],
)
def test_invalid_patterns_fail_at_startup(pattern):
    with pytest.raises(ValueError):
        RedirectUriPolicy([pattern])


# --- registration and authorization ---------------------------------------------------------------------------------


def test_client_with_a_foreign_redirect_uri_cannot_register(keycloak_env):
    with hosted_server() as server:
        response = server.register("https://evil.example/callback")

    assert response.status_code == 400
    assert response.json()["error"] == "invalid_redirect_uri"


VSCODE_LOOPBACK = "http://127.0.0.1:33418"
VSCODE_WEB = "https://vscode.dev/redirect"


def test_vscode_is_registered_with_both_its_redirect_uris(keycloak_env):
    """VS Code registers its loopback callback and https://vscode.dev/redirect; it uses the latter when the port is
    taken or it runs remotely (WSL, SSH, Codespaces)."""
    with hosted_server() as server:
        response = server.register(VSCODE_LOOPBACK, VSCODE_WEB)

    assert response.status_code == 201, response.text
    assert [uri.rstrip("/") for uri in response.json()["redirect_uris"]] == [VSCODE_LOOPBACK, VSCODE_WEB]


@pytest.mark.parametrize("redirect_uri", [VSCODE_LOOPBACK, VSCODE_WEB])
def test_vscode_can_log_in_through_either_redirect_uri(keycloak_env, redirect_uri):
    with hosted_server() as server:
        client_id = server.register(VSCODE_LOOPBACK, VSCODE_WEB).json()["client_id"]
        tokens = server.log_in_with_client(server.keycloak_token(), client_id, redirect_uri)

    assert tokens["access_token"]


def test_client_with_allowed_and_other_redirect_uris_is_registered_with_the_allowed_ones_only(keycloak_env):
    with hosted_server() as server:
        response = server.register(VSCODE_LOOPBACK, "https://evil.example/callback")

    assert response.status_code == 201, response.text
    assert [uri.rstrip("/") for uri in response.json()["redirect_uris"]] == [VSCODE_LOOPBACK]


def test_left_out_redirect_uri_cannot_be_used(keycloak_env):
    with hosted_server() as server:
        client_id = server.register(VSCODE_LOOPBACK, "https://evil.example/callback").json()["client_id"]

        response = server.authorize(client_id, "https://evil.example/callback", "x" * 43)

    assert response.status_code == 400
    assert "evil.example" not in response.headers.get("location", "")


def test_registration_without_any_allowed_redirect_uri_names_the_rejected_ones(keycloak_env):
    with hosted_server() as server:
        response = server.register("https://evil.example/a", "https://evil.example/b")

    assert response.status_code == 400
    assert response.json()["error"] == "invalid_redirect_uri"
    assert "https://evil.example/a" in response.json()["error_description"]


def test_registration_with_glob_bypass_is_rejected(keycloak_env):
    with hosted_server() as server:
        response = server.register("http://localhost:1@evil.example/callback")

    assert response.status_code == 400


def test_registered_client_cannot_be_redirected_elsewhere(keycloak_env):
    with hosted_server() as server:
        client_id = server.register(CLAUDE_CALLBACK).json()["client_id"]

        response = server.authorize(client_id, "https://evil.example/callback", "x" * 43)

    # An invalid redirect URI must never be redirected to
    assert response.status_code == 400
    assert "evil.example" not in response.headers.get("location", "")


def test_user_has_to_consent_before_the_keycloak_login(keycloak_env):
    with hosted_server() as server:
        client_id = server.register(CLAUDE_CALLBACK).json()["client_id"]

        response = server.authorize(client_id, CLAUDE_CALLBACK, "x" * 43)

    assert response.status_code in (302, 303, 307)
    assert response.headers["location"].startswith(f"{PUBLIC_BASE_URL}/consent")


def test_consent_cannot_be_approved_from_another_browser(keycloak_env):
    """The attacker opens the consent page and lets the victim's browser submit the approval."""
    with hosted_server() as server:
        pending = server.open_consent_page()
        server.client.cookies.clear()  # the victim's browser does not have the attacker's consent cookie

        response = server.approve(pending)

    assert response.status_code == 403
    assert "location" not in response.headers


def test_consent_cannot_be_approved_cross_site(keycloak_env):
    with hosted_server() as server:
        pending = server.open_consent_page()

        response = server.approve(pending, headers={"Sec-Fetch-Site": "cross-site"})

    assert response.status_code == 403


def test_stored_client_is_unusable_once_its_redirect_uri_is_no_longer_allowed(monkeypatch, keycloak_env):
    chatgpt_callback = "https://chatgpt.com/connector_platform_oauth_redirect"
    with hosted_server() as server:
        client_id = server.register(chatgpt_callback).json()["client_id"]

    monkeypatch.setenv("MCP_ALLOWED_REDIRECT_URIS", CLAUDE_CALLBACK)
    with hosted_server() as server:
        response = server.authorize(client_id, chatgpt_callback, "x" * 43)

    assert response.status_code == 400
    assert "chatgpt.com" not in response.headers.get("location", "")


# --- tokens ---------------------------------------------------------------------------------------------------------


def _claims(jwt: str) -> dict:
    payload = jwt.split(".")[1]
    return json.loads(base64.urlsafe_b64decode(payload + "=" * (-len(payload) % 4)))


def test_connector_never_receives_the_keycloak_tokens(keycloak_env):
    with hosted_server() as server:
        keycloak_token = server.keycloak_token()

        tokens = server.log_in(keycloak_token)

    serialized = json.dumps(tokens)
    assert keycloak_token not in serialized
    assert "keycloak-refresh-token" not in serialized
    assert tokens["access_token"] and tokens["refresh_token"]


def test_tokens_of_the_connector_are_bound_to_this_server(keycloak_env):
    with hosted_server() as server:
        tokens = server.log_in(server.keycloak_token())

    claims = _claims(tokens["access_token"])
    assert claims["aud"] == f"{PUBLIC_BASE_URL}/mcp"
    assert claims["iss"].rstrip("/") == PUBLIC_BASE_URL


def test_token_of_the_connector_opens_an_mcp_session(keycloak_env):
    with hosted_server() as server:
        tokens = server.log_in(server.keycloak_token())

        response = server.client.post(
            "/mcp", headers={**MCP_HEADERS, "Authorization": f"Bearer {tokens['access_token']}"}, json=INITIALIZE
        )

    assert response.status_code == 200


def test_keycloak_token_presented_directly_is_rejected(keycloak_env):
    """No token passthrough: a valid Keycloak token was not issued for this server and must not be accepted."""
    with hosted_server() as server:
        response = server.client.post(
            "/mcp",
            headers={**MCP_HEADERS, "Authorization": f"Bearer {server.keycloak_token()}"},
            json=INITIALIZE,
        )

    assert response.status_code == 401


def test_session_ends_when_the_keycloak_token_is_no_longer_valid(keycloak_env):
    with hosted_server() as server:
        tokens = server.log_in(server.keycloak_token(expires_in_seconds=-10))

        response = server.client.post(
            "/mcp", headers={**MCP_HEADERS, "Authorization": f"Bearer {tokens['access_token']}"}, json=INITIALIZE
        )

    assert response.status_code == 401


def test_refresh_renews_the_keycloak_token_without_handing_it_out(keycloak_env):
    with hosted_server() as server:
        tokens = server.log_in(server.keycloak_token(expires_in_seconds=-10))
        new_keycloak_token = server.keycloak_token()

        refreshed = server.refresh(tokens, new_keycloak_token)
        assert refreshed.status_code == 200, refreshed.text
        response = server.client.post(
            "/mcp",
            headers={**MCP_HEADERS, "Authorization": f"Bearer {refreshed.json()['access_token']}"},
            json=INITIALIZE,
        )

    assert response.status_code == 200
    assert new_keycloak_token not in refreshed.text
    assert "keycloak-refresh-token" not in refreshed.text


def test_session_with_a_keycloak_token_of_a_foreign_signer_is_rejected(keycloak_env):
    with hosted_server() as server:
        forged = RSAKeyPair.generate().create_token(subject="mallory", issuer=REALM_URL)
        tokens = server.log_in(forged)

        response = server.client.post(
            "/mcp", headers={**MCP_HEADERS, "Authorization": f"Bearer {tokens['access_token']}"}, json=INITIALIZE
        )

    assert response.status_code == 401


def test_session_with_a_keycloak_token_of_another_issuer_is_rejected(keycloak_env):
    with hosted_server() as server:
        tokens = server.log_in(server.key_pair.create_token(issuer="https://evil.example/realms/datalandsecurity"))

        response = server.client.post(
            "/mcp", headers={**MCP_HEADERS, "Authorization": f"Bearer {tokens['access_token']}"}, json=INITIALIZE
        )

    assert response.status_code == 401


# --- offline session (long-lived connector login) -------------------------------------------------------------------


def test_login_asks_keycloak_for_an_offline_session(keycloak_env):
    with hosted_server() as server:
        approved = server.approve(server.open_consent_page())

    assert parse_qs(urlsplit(approved.headers["location"]).query)["scope"] == ["openid offline_access"]


def _authorized_client(server, tokens):
    return {**MCP_HEADERS, "Authorization": f"Bearer {tokens['access_token']}"}


@pytest.mark.parametrize("stated_lifetime", [0, None], ids=["offline token (0)", "not stated"])
def test_offline_session_without_stated_lifetime_is_kept_and_refreshed(keycloak_env, stated_lifetime):
    """Keycloak answers "refresh_expires_in": 0 for offline tokens of the Dataland realm (no maximum lifespan)."""
    thirty_days = 30 * 24 * 60 * 60
    with hosted_server(keycloak_over_http=True) as server:
        tokens = server.log_in(server.keycloak_token(), refresh_expires_in=stated_lifetime)
        assert tokens.get("refresh_token"), "the connector must get a refresh token"
        first_refresh_expiry = _claims(tokens["refresh_token"])["exp"]

        refreshed = server.refresh(tokens, server.keycloak_token())
        assert refreshed.status_code == 200, refreshed.text
        refreshed_tokens = {**refreshed.json(), "client_id": tokens["client_id"]}
        again = server.refresh(refreshed_tokens, server.keycloak_token())
        assert again.status_code == 200, again.text
        session = server.client.post("/mcp", headers=_authorized_client(server, again.json()), json=INITIALIZE)

    assert first_refresh_expiry >= time.time() + thirty_days - 60
    # The lifetime is extended on every refresh, like Keycloak's idle timeout
    assert _claims(again.json()["refresh_token"])["exp"] >= first_refresh_expiry
    assert session.status_code == 200
    refreshes = [request for request in server.keycloak_requests if request["grant_type"] == "refresh_token"]
    assert len(refreshes) == 2
    # Without a scope parameter Keycloak keeps the scopes of the login, incl. offline_access
    assert all("scope" not in request for request in refreshes)


def test_stated_refresh_lifetime_of_keycloak_is_kept(keycloak_env):
    with hosted_server(keycloak_over_http=True) as server:
        tokens = server.log_in(server.keycloak_token(), refresh_expires_in=1800)

    assert _claims(tokens["refresh_token"])["exp"] <= time.time() + 1800 + 5


@pytest.mark.parametrize(
    ("token", "expected"),
    [
        ({"refresh_token": "r", "refresh_expires_in": 0}, 30 * 24 * 60 * 60),
        ({"refresh_token": "r"}, 30 * 24 * 60 * 60),
        ({"refresh_token": "r", "refresh_expires_in": "not a number"}, 30 * 24 * 60 * 60),
        ({"refresh_token": "r", "refresh_expires_in": 1800}, 1800),
        ({"access_token": "a"}, None),
    ],
)
def test_normalization_of_keycloak_token_responses(token, expected):
    assert normalize_keycloak_token_response(dict(token)).get("refresh_expires_in") == expected


def test_fastmcp_uses_the_normalizing_client_for_keycloak():
    """fastmcp 2.13 creates the client from this module attribute; if that changes, offline sessions break."""
    assert fastmcp_oauth_proxy.AsyncOAuth2Client is KeycloakOAuth2Client


# --- persistence ----------------------------------------------------------------------------------------------------


def test_logins_survive_a_restart(keycloak_env):
    with hosted_server() as server:
        keycloak_token = server.keycloak_token()
        key_pair = server.key_pair
        tokens = server.log_in(keycloak_token)

    with hosted_server(key_pair=key_pair) as restarted:
        response = restarted.client.post(
            "/mcp", headers={**MCP_HEADERS, "Authorization": f"Bearer {tokens['access_token']}"}, json=INITIALIZE
        )

    assert response.status_code == 200


def test_after_a_key_change_users_log_in_again_instead_of_getting_errors(monkeypatch, keycloak_env):
    with hosted_server() as server:
        key_pair = server.key_pair
        tokens = server.log_in(server.keycloak_token())

    monkeypatch.setenv("MCP_JWT_SIGNING_KEY", "another-signing-key-0123456789abcdef0123456789")
    with hosted_server(key_pair=key_pair) as restarted:
        old_token = restarted.client.post(
            "/mcp", headers={**MCP_HEADERS, "Authorization": f"Bearer {tokens['access_token']}"}, json=INITIALIZE
        )
        old_client = restarted.authorize(tokens["client_id"], CLAUDE_CALLBACK, "x" * 43)
        refresh = restarted.client.post(
            "/token",
            data={
                "grant_type": "refresh_token",
                "refresh_token": tokens["refresh_token"],
                "client_id": tokens["client_id"],
            },
        )

    assert old_token.status_code == 401
    assert old_client.status_code == 400  # unknown client: the connector registers again
    assert refresh.status_code in (400, 401)


# --- configuration --------------------------------------------------------------------------------------------------


def test_short_signing_key_is_refused(monkeypatch, keycloak_env):
    monkeypatch.setenv("MCP_JWT_SIGNING_KEY", "too-short")

    with pytest.raises(RuntimeError, match="MCP_JWT_SIGNING_KEY"):
        build_keycloak_auth()


def test_signing_key_is_not_part_of_the_error_message(monkeypatch, keycloak_env):
    monkeypatch.setenv("MCP_JWT_SIGNING_KEY", "too-short")

    with pytest.raises(RuntimeError) as error:
        build_keycloak_auth()

    assert "too-short" not in str(error.value)
