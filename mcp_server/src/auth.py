"""Keycloak OAuth configuration for the Dataland MCP server.

Builds a FastMCP :class:`OAuthProxy` that fronts Dataland's Keycloak. The proxy presents Dynamic Client Registration
+ PKCE to MCP connectors (Claude.ai, ChatGPT) and holds a single confidential Keycloak client.

Tokens:
    The MCP clients never see a Keycloak token. After the Keycloak login, the proxy keeps the Keycloak tokens
    (encrypted, see ``FASTMCP_HOME``) and hands out its own JWTs instead, whose audience is this MCP server
    (``<MCP_PUBLIC_BASE_URL>/mcp``). On every request the proxy maps such a JWT back to the Keycloak access token and
    verifies it (signature, issuer, expiry).

    The verified Keycloak access token of the caller is then used by the tools to call the Dataland backend on behalf
    of the user (per-user authorization). This is a deliberate decision: Dataland has no token exchange for this
    server, and the backend authorizes by the roles in the Keycloak token. It is not the "token passthrough" that the
    MCP authorization spec forbids, because the token the MCP client presents is issued for this server and is never
    forwarded; only the Keycloak token the server obtained itself is.

Redirect URIs:
    Anyone can register a client via ``/register``. Without restrictions, an attacker could register a client with
    their own callback URL and lure a logged-in user to ``/authorize``. Therefore only redirect URIs from an
    allow-list (``MCP_ALLOWED_REDIRECT_URIS``) are registered (others are left out), and the user has to confirm every
    new client on a consent page.
"""

from __future__ import annotations

import logging
import os
from collections.abc import Sequence
from typing import NamedTuple
from urllib.parse import SplitResult, urlsplit

import fastmcp
import fastmcp.server.auth.oauth_proxy as fastmcp_oauth_proxy
from authlib.integrations.httpx_client import AsyncOAuth2Client
from fastmcp.server.auth import OAuthProxy, TokenVerifier
from fastmcp.server.auth.oauth_proxy import ProxyDCRClient
from fastmcp.server.auth.providers.jwt import JWTVerifier
from key_value.aio.protocols import AsyncKeyValue
from key_value.aio.stores.disk import DiskStore
from key_value.aio.wrappers.encryption import FernetEncryptionWrapper
from mcp.server.auth.provider import RegistrationError
from mcp.shared.auth import OAuthClientInformationFull
from pydantic import AnyUrl
from starlette.requests import Request
from starlette.responses import HTMLResponse, RedirectResponse

logger = logging.getLogger("dataland_mcp.auth")

#: Callback URLs of the supported MCP clients, used if MCP_ALLOWED_REDIRECT_URIS is not set.
DEFAULT_ALLOWED_REDIRECT_URIS: tuple[str, ...] = (
    # Claude.ai / Claude Desktop (claude.com is announced as the future host)
    "https://claude.ai/api/mcp/auth_callback",
    "https://claude.com/api/mcp/auth_callback",
    # ChatGPT: the stable redirect and the per-connector redirect
    "https://chatgpt.com/connector_platform_oauth_redirect",
    "https://chatgpt.com/connector/oauth/*",
    # Local clients (Claude Code, MCP Inspector, VS Code on its default port 33418, ...) on any port
    "http://localhost:*",
    "http://127.0.0.1:*",
    # VS Code when the loopback port is taken or it runs remotely (WSL, SSH, Codespaces, vscode.dev). The page passes
    # the code only on to the vscode:// / vscode-insiders:// handler of the user's VS Code or to vscode.dev itself;
    # for any other target (also *.github.dev) it drops the code or answers 400. Checked 2026-12-21.
    "https://vscode.dev/redirect",
)

#: Minimum length of MCP_JWT_SIGNING_KEY (e.g. `openssl rand -hex 32` gives 64 characters)
MIN_JWT_SIGNING_KEY_LENGTH = 32


def _require_env(name: str) -> str:
    """Read a required environment variable or fail fast with a clear message."""
    value = os.getenv(name)
    if not value:
        raise RuntimeError(f"Required environment variable '{name}' is not set.")
    return value


class _RedirectUriPattern(NamedTuple):
    scheme: str
    host: str
    port: int | None
    any_port: bool
    path: str
    path_is_prefix: bool


class RedirectUriPolicy:
    """Decides which redirect URIs MCP clients may register.

    Pattern syntax (deliberately simpler and stricter than glob matching, which would let
    ``http://localhost:*`` match ``http://localhost:1@evil.example/``):

    * ``https://host/path``     exactly this URL
    * ``https://host/path/*``   any path below ``/path/`` on exactly this host
    * ``http://host:*``         any port, any path and any query string on exactly this host (local clients)

    Scheme and host are always compared exactly. URIs with user info, a fragment or dot segments are never allowed,
    and a query string only for ``host:*`` patterns.
    """

    def __init__(self, patterns: Sequence[str]):
        if not patterns:
            raise ValueError("At least one allowed redirect URI is required.")
        self._patterns = [self._parse_pattern(pattern) for pattern in patterns]

    @staticmethod
    def _parse_pattern(pattern: str) -> _RedirectUriPattern:
        any_port = False
        to_parse = pattern
        scheme_and_rest = pattern.split("://", 1)
        if len(scheme_and_rest) == 2:
            authority, slash, path = scheme_and_rest[1].partition("/")
            if authority.endswith(":*"):
                any_port = True
                to_parse = f"{scheme_and_rest[0]}://{authority[:-2]}{slash}{path}"
        parts = urlsplit(to_parse)
        if parts.scheme not in {"http", "https"} or not parts.hostname or parts.username or parts.password:
            raise ValueError(f"Invalid allowed redirect URI pattern '{pattern}'")
        path_is_prefix = parts.path.endswith("/*")
        path = parts.path[:-1] if path_is_prefix else parts.path
        if "*" in parts.hostname or "*" in path or parts.query or parts.fragment:
            raise ValueError(
                f"Invalid allowed redirect URI pattern '{pattern}': '*' is only allowed as port ('host:*') "
                "or as the last path segment ('/path/*')"
            )
        return _RedirectUriPattern(parts.scheme, parts.hostname, parts.port, any_port, path, path_is_prefix)

    @staticmethod
    def _split(uri: str) -> SplitResult | None:
        try:
            parts = urlsplit(uri)
            _ = parts.port  # raises ValueError for an invalid port
        except ValueError:
            return None
        if parts.scheme not in {"http", "https"} or not parts.hostname:
            return None
        if parts.username is not None or parts.password is not None or "@" in parts.netloc:
            return None
        if parts.fragment or "#" in uri or "\\" in uri:
            return None
        # Dot segments (also percent-encoded) could leave the allowed path prefix once the browser normalizes them
        segments = parts.path.lower().replace("%2e", ".").split("/")
        if "." in segments or ".." in segments:
            return None
        return parts

    @staticmethod
    def _path_matches(pattern: _RedirectUriPattern, path: str) -> bool:
        if pattern.path_is_prefix:
            return path.startswith(pattern.path) and len(path) > len(pattern.path)
        return path == pattern.path

    def allows(self, uri: str) -> bool:
        """True if the redirect URI matches one of the allowed patterns."""
        parts = self._split(uri)
        if parts is None:
            return False
        for pattern in self._patterns:
            if parts.scheme != pattern.scheme or parts.hostname != pattern.host:
                continue
            if pattern.any_port:
                # "http://host:*" without a path allows every path
                if not pattern.path or self._path_matches(pattern, parts.path):
                    return True
            elif parts.port == pattern.port and not parts.query and self._path_matches(pattern, parts.path):
                return True
        return False


def allowed_redirect_uris_from_env() -> list[str]:
    """Allowed redirect URI patterns from MCP_ALLOWED_REDIRECT_URIS (comma or whitespace separated).

    Falls back to DEFAULT_ALLOWED_REDIRECT_URIS if the variable is not set or empty.
    """
    configured = os.getenv("MCP_ALLOWED_REDIRECT_URIS", "")
    patterns = [pattern for pattern in configured.replace(",", " ").split() if pattern]
    return patterns or list(DEFAULT_ALLOWED_REDIRECT_URIS)


class KeycloakOAuthProxy(OAuthProxy):
    """OAuthProxy that only registers allowed redirect URIs.

    fastmcp's own ``allowed_client_redirect_uris`` is not sufficient: it only *adds* URIs a client may use besides the
    ones it registered (``None`` even allows every URI), its glob matching lets ``http://localhost:*`` match
    ``http://localhost:1@evil.example/``, and every redirect URI can be registered. Here, only the redirect URIs that
    the policy allows are registered, and fastmcp's extra patterns are switched off, so a client can only ever be
    redirected to one of its registered -- and therefore checked -- redirect URIs.

    Redirect URIs outside the policy are left out of the registration rather than failing it: some clients register
    several URIs at once and use the one that fits where they run. A registration is only rejected if none of its URIs
    is allowed. The registration response lists the URIs that were actually registered (RFC 7591, 3.2.1).
    Only a registration without any allowed redirect URI is rejected.

    The consent page is hardened as well: fastmcp 2.13 only compares the CSRF token of the form with the one stored
    for the transaction, so an attacker who opened the consent page themselves could let a victim's browser submit
    the approval from another site. Here the approval also has to carry the consent cookie that was set in the
    browser that displayed the page (SameSite=Lax, so it is not sent with cross-site POSTs), and cross-site
    submissions are rejected outright.
    """

    def __init__(self, *, redirect_uri_policy: RedirectUriPolicy, **kwargs):
        super().__init__(**kwargs)
        self._redirect_uri_policy = redirect_uri_policy

    def _check_redirect_uris(self, client: OAuthClientInformationFull) -> str | None:
        """Returns the first redirect URI that is not allowed, or None if all are allowed."""
        for uri in client.redirect_uris or []:
            if not self._redirect_uri_policy.allows(str(uri)):
                return str(uri)
        return None

    def _prepare_scopes_for_upstream_refresh(self, scopes: list[str]) -> list[str]:
        # Refresh without a scope parameter: Keycloak then keeps the scopes of the login (incl. offline_access)
        return []

    def _allowed_redirect_uris(self, client: OAuthClientInformationFull) -> tuple[list[AnyUrl], list[str]]:
        """Splits the redirect URIs of a client into the allowed ones and the (string form of the) others."""
        allowed: list[AnyUrl] = []
        dropped: list[str] = []
        for uri in client.redirect_uris or []:
            if self._redirect_uri_policy.allows(str(uri)):
                allowed.append(uri)
            else:
                dropped.append(str(uri))
        return allowed, dropped

    async def register_client(self, client_info: OAuthClientInformationFull) -> None:
        if not client_info.redirect_uris:
            raise RegistrationError(error="invalid_redirect_uri", error_description="redirect_uris is required")
        allowed, dropped = self._allowed_redirect_uris(client_info)
        if not allowed:
            raise RegistrationError(
                error="invalid_redirect_uri",
                error_description="None of the redirect URIs is allowed for this server: " + ", ".join(dropped),
            )
        if dropped:
            logger.info(
                "Client %r registered without the redirect URI(s) that are not allowed: %s",
                client_info.client_name,
                ", ".join(dropped),
            )
            # The same object is returned to the client as registration response, so it shows what was registered
            client_info.redirect_uris = allowed
        await super().register_client(client_info)

    async def _submit_consent(self, request: Request) -> RedirectResponse | HTMLResponse:
        if request.headers.get("sec-fetch-site", "").lower() == "cross-site":
            return _consent_error("The approval was not sent from the consent page.")
        form = await request.form()  # cached by Starlette, the parent reads the same form again
        csrf_token = str(form.get("csrf_token", ""))
        if not csrf_token or csrf_token not in self._decode_list_cookie(request, "MCP_CONSENT_STATE"):
            return _consent_error("The approval was not sent from the consent page shown in this browser.")
        return await super()._submit_consent(request)

    async def get_client(self, client_id: str) -> OAuthClientInformationFull | None:
        client = await super().get_client(client_id)
        if client is None:
            return None
        # Defense in depth: never use a stored client whose redirect URIs are no longer allowed
        # (e.g. registered before the policy was tightened).
        if not client.redirect_uris or self._check_redirect_uris(client) is not None:
            return None
        if isinstance(client, ProxyDCRClient):
            # Only the registered redirect URIs are valid; an empty pattern list makes fastmcp fall back to them.
            client.allowed_redirect_uri_patterns = []
        return client


def _consent_error(message: str) -> HTMLResponse:
    return HTMLResponse(
        f"<h1>Error</h1><p>{message} Please start the connection again from your MCP client.</p>", status_code=403
    )


#: Upper bound for the OAuth state on disk. Client registrations never expire and /register needs no login; once
#: the limit is reached the least recently stored entries are evicted (their users have to log in again).
OAUTH_STATE_MAX_BYTES = 512 * 1024 * 1024


def _oauth_state_store(jwt_signing_key: str) -> AsyncKeyValue:
    """Encrypted disk store of the OAuth state below FASTMCP_HOME.

    Entries that cannot be decrypted (e.g. after MCP_JWT_SIGNING_KEY changed) are treated as missing, so clients get
    "unknown client" / "invalid token" and register and log in again, instead of internal server errors.
    """
    return FernetEncryptionWrapper(
        key_value=DiskStore(directory=fastmcp.settings.home / "oauth-proxy", max_size=OAUTH_STATE_MAX_BYTES),
        source_material=jwt_signing_key,
        salt="dataland-mcp-oauth-state",
        raise_on_decryption_error=False,
    )


#: Scope requested from Keycloak. offline_access gives the connector its own offline session: its refresh token
#: stays valid while it is used at least every offlineSessionIdleTimeout (30 days in the Dataland realm), and is
#: independent of the browser login (a normal session ends after 2 h idle / 10 h, or when the user logs out of
#: Dataland). All Dataland users have the offline_access role (default role), and the client dataland-mcp allows the
#: scope, so this needs no Keycloak change. Users revoke it in the Keycloak account console under "Applications".
KEYCLOAK_SCOPE = "openid offline_access"

#: Lifetime assumed for an upstream refresh token whose lifetime Keycloak does not state. Keycloak answers
#: "refresh_expires_in": 0 for offline tokens when the realm has no maximum offline session lifespan (as Dataland),
#: which fastmcp would read as "expired". Matches offlineSessionIdleTimeout of the Dataland realm (30 days). If it is
#: longer than the realm's value, Keycloak simply rejects the refresh and the user logs in again.
OFFLINE_REFRESH_TOKEN_LIFETIME_SECONDS = 30 * 24 * 60 * 60


def normalize_keycloak_token_response(token: dict) -> dict:
    """Gives a refresh token without a stated lifetime (missing or 0, as Keycloak's offline tokens) the offline
    session lifetime, so that fastmcp keeps it -- and extends it on every refresh, like Keycloak's idle timeout."""
    if token.get("refresh_token"):
        try:
            lifetime = int(token.get("refresh_expires_in") or 0)
        except (TypeError, ValueError):
            lifetime = 0
        if lifetime <= 0:
            token["refresh_expires_in"] = OFFLINE_REFRESH_TOKEN_LIFETIME_SECONDS
    return token


class KeycloakOAuth2Client(AsyncOAuth2Client):
    """The HTTP client fastmcp's OAuth proxy calls Keycloak's token endpoint with, with Keycloak's token responses
    normalized (normalize_keycloak_token_response) for both the code exchange and the refresh."""

    def parse_response_token(self, resp):
        return normalize_keycloak_token_response(super().parse_response_token(resp))


# fastmcp 2.13 creates its client for the token endpoint from this module attribute (code exchange and refresh) and
# offers no other way to post-process Keycloak's answers. Pinned to <2.14, test_auth checks that it is still used.
fastmcp_oauth_proxy.AsyncOAuth2Client = KeycloakOAuth2Client


def build_keycloak_auth(token_verifier: TokenVerifier | None = None) -> KeycloakOAuthProxy:
    """Build a FastMCP OAuthProxy backed by Dataland's Keycloak.

    Args:
        token_verifier: Verifier of the Keycloak access tokens. Defaults to a JWTVerifier that uses the JWKS of the
            realm; tests pass one that trusts a local key.

    Reads configuration from the environment:
        KEYCLOAK_BASE_URL          Base URL Keycloak is served at, e.g. https://dataland.com/keycloak
        KEYCLOAK_REALM             Realm name, e.g. datalandsecurity
        MCP_OAUTH_CLIENT_ID        Confidential Keycloak client id for this server
        MCP_OAUTH_CLIENT_SECRET    Confidential Keycloak client secret
        MCP_PUBLIC_BASE_URL        Public URL of this server, e.g. https://mcp.dataland.com
        MCP_JWT_SIGNING_KEY        Secret (at least 32 characters) that signs the tokens handed out to MCP clients
                                   and encrypts the stored OAuth state. Changing it logs out all users.
        MCP_ALLOWED_REDIRECT_URIS  Optional, see allowed_redirect_uris_from_env
        FASTMCP_HOME               Optional, directory of the (encrypted) OAuth state; must be persistent, otherwise
                                   every restart logs out all users
    """
    keycloak_base_url = _require_env("KEYCLOAK_BASE_URL").rstrip("/")
    realm = _require_env("KEYCLOAK_REALM")
    client_id = _require_env("MCP_OAUTH_CLIENT_ID")
    client_secret = _require_env("MCP_OAUTH_CLIENT_SECRET")
    public_base_url = _require_env("MCP_PUBLIC_BASE_URL").rstrip("/")
    jwt_signing_key = _require_env("MCP_JWT_SIGNING_KEY")
    if len(jwt_signing_key) < MIN_JWT_SIGNING_KEY_LENGTH:
        raise RuntimeError(
            f"MCP_JWT_SIGNING_KEY must be at least {MIN_JWT_SIGNING_KEY_LENGTH} characters long "
            "(e.g. generate it with `openssl rand -hex 32`)."
        )

    realm_url = f"{keycloak_base_url}/realms/{realm}"
    authorization_endpoint = f"{realm_url}/protocol/openid-connect/auth"
    token_endpoint = f"{realm_url}/protocol/openid-connect/token"
    jwks_uri = f"{realm_url}/protocol/openid-connect/certs"

    # Verifies the Keycloak access token behind every request. The Dataland backend validates only issuer +
    # signature + expiry (no audience claim), so we mirror that here. The issuer Keycloak stamps on its tokens is
    # exactly the realm URL. The token the MCP client presents is audience-bound by the proxy itself (see above).
    if token_verifier is None:
        token_verifier = JWTVerifier(
            jwks_uri=jwks_uri,
            issuer=realm_url,
            audience=None,
        )

    return KeycloakOAuthProxy(
        redirect_uri_policy=RedirectUriPolicy(allowed_redirect_uris_from_env()),
        upstream_authorization_endpoint=authorization_endpoint,
        upstream_token_endpoint=token_endpoint,
        upstream_client_id=client_id,
        upstream_client_secret=client_secret,
        token_verifier=token_verifier,
        base_url=public_base_url,
        jwt_signing_key=jwt_signing_key,
        client_storage=_oauth_state_store(jwt_signing_key),
        # Every new client (client id + redirect URI) has to be confirmed by the user once
        require_authorization_consent=True,
        # Always ask Keycloak for an offline session (see KEYCLOAK_SCOPE); replaces the scopes a client asks for
        extra_authorize_params={"scope": KEYCLOAK_SCOPE},
    )
