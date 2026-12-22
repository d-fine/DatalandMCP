"""Test helper: drives the complete OAuth flow of the hosted server the way an MCP connector and a browser do.

Only the call from the proxy to Keycloak's token endpoint is replaced; everything else (registration, consent,
callback, token exchange, token verification) runs through the real HTTP endpoints.
"""

from __future__ import annotations

import base64
import hashlib
import json
import re
import secrets
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from unittest.mock import AsyncMock, MagicMock, patch
from urllib.parse import parse_qs, parse_qsl, urlsplit

from authlib.integrations.httpx_client._compat import httpx2 as http_lib  # httpx2 if installed, otherwise httpx
from fastmcp.server.auth.providers.jwt import JWTVerifier, RSAKeyPair
from starlette.testclient import TestClient

from auth import KeycloakOAuth2Client, build_keycloak_auth
from server import DatalandMCPServer

REALM_URL = "https://dataland.example/keycloak/realms/datalandsecurity"
PUBLIC_BASE_URL = "https://mcp.dataland.example"
CLAUDE_CALLBACK = "https://claude.ai/api/mcp/auth_callback"

MCP_HEADERS = {"Accept": "application/json, text/event-stream", "Content-Type": "application/json"}
INITIALIZE = {
    "jsonrpc": "2.0",
    "id": 1,
    "method": "initialize",
    "params": {"protocolVersion": "2025-06-18", "capabilities": {}, "clientInfo": {"name": "test", "version": "1"}},
}


@dataclass
class PendingLogin:
    client_id: str
    redirect_uri: str
    code_verifier: str
    txn_id: str
    csrf_token: str


@dataclass
class HostedServer:
    client: TestClient
    key_pair: RSAKeyPair
    #: What the mocked Keycloak token endpoint returns for the next code exchange
    keycloak_tokens: dict
    #: The mocked client the proxy uses to call Keycloak's token endpoint (unless keycloak_over_http)
    keycloak_client: AsyncMock
    #: With keycloak_over_http: the form parameters of every request to Keycloak's token endpoint
    keycloak_requests: list[dict]

    def keycloak_token(self, subject: str = "alice", **kwargs) -> str:
        """A Keycloak access token as the realm would issue it."""
        return self.key_pair.create_token(subject=subject, issuer=REALM_URL, **kwargs)

    def register(self, redirect_uri: str = CLAUDE_CALLBACK, *other_redirect_uris: str):
        return self.client.post(
            "/register",
            json={
                "redirect_uris": [redirect_uri, *other_redirect_uris],
                "client_name": "test connector",
                "token_endpoint_auth_method": "none",
                "grant_types": ["authorization_code", "refresh_token"],
                "response_types": ["code"],
            },
        )

    def authorize(self, client_id: str, redirect_uri: str, code_challenge: str, state: str = "client-state"):
        return self.client.get(
            "/authorize",
            params={
                "response_type": "code",
                "client_id": client_id,
                "redirect_uri": redirect_uri,
                "code_challenge": code_challenge,
                "code_challenge_method": "S256",
                "state": state,
            },
            follow_redirects=False,
        )

    def open_consent_page(
        self, redirect_uri: str = CLAUDE_CALLBACK, *other_redirect_uris: str, client_id: str | None = None
    ) -> PendingLogin:
        """Registers a client (unless client_id is given), starts the authorization and opens the consent page in the
        (test) browser."""
        if client_id is None:
            registered = self.register(redirect_uri, *other_redirect_uris)
            assert registered.status_code == 201, registered.text
            client_id = registered.json()["client_id"]

        verifier = secrets.token_urlsafe(48)
        challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()

        authorized = self.authorize(client_id, redirect_uri, challenge)
        assert authorized.status_code in (302, 303, 307), authorized.text
        consent_url = authorized.headers["location"]
        assert urlsplit(consent_url).path == "/consent", consent_url

        consent_page = self.client.get(consent_url, follow_redirects=False)
        assert consent_page.status_code == 200, consent_page.text
        return PendingLogin(
            client_id=client_id,
            redirect_uri=redirect_uri,
            code_verifier=verifier,
            txn_id=_hidden_input(consent_page.text, "txn_id"),
            csrf_token=_hidden_input(consent_page.text, "csrf_token"),
        )

    def approve(self, pending: PendingLogin, headers: dict | None = None):
        """Submits the approval on the consent page."""
        return self.client.post(
            "/consent",
            data={"txn_id": pending.txn_id, "csrf_token": pending.csrf_token, "action": "approve"},
            headers=headers or {},
            follow_redirects=False,
        )

    def log_in_with_client(self, keycloak_access_token: str, client_id: str, redirect_uri: str) -> dict:
        """Like log_in, for an already registered client."""
        return self.log_in(keycloak_access_token, redirect_uri, client_id=client_id)

    def log_in(
        self,
        keycloak_access_token: str,
        redirect_uri: str = CLAUDE_CALLBACK,
        *other_redirect_uris: str,
        client_id: str | None = None,
        refresh_expires_in: int | None = 1800,
    ) -> dict:
        """Runs registration (unless client_id is given), authorization, consent, the Keycloak callback and the token
        exchange. Keycloak answers with the given refresh_expires_in (None: not stated; 0: as for offline tokens).

        Returns the token response the MCP connector receives (plus its client_id).
        """
        pending = self.open_consent_page(redirect_uri, *other_redirect_uris, client_id=client_id)
        client_id, verifier = pending.client_id, pending.code_verifier

        approved = self.approve(pending)
        assert approved.status_code in (302, 303), approved.text
        keycloak_login = urlsplit(approved.headers["location"])
        assert f"{keycloak_login.scheme}://{keycloak_login.netloc}{keycloak_login.path}" == (
            f"{REALM_URL}/protocol/openid-connect/auth"
        )
        keycloak_state = parse_qs(keycloak_login.query)["state"][0]

        self.keycloak_tokens.clear()
        self.keycloak_tokens.update(
            {
                "access_token": keycloak_access_token,
                "refresh_token": "keycloak-refresh-token",
                "expires_in": 300,
                "refresh_expires_in": refresh_expires_in,
                "token_type": "Bearer",
            }
        )
        if refresh_expires_in is None:
            del self.keycloak_tokens["refresh_expires_in"]
        callback = self.client.get(
            "/auth/callback", params={"code": "keycloak-code", "state": keycloak_state}, follow_redirects=False
        )
        assert callback.status_code == 302, callback.text
        back_to_client = urlsplit(callback.headers["location"])
        # pydantic normalizes "http://host:port" to "http://host:port/"
        assert f"{back_to_client.scheme}://{back_to_client.netloc}{back_to_client.path}".rstrip("/") == (
            redirect_uri.rstrip("/")
        )
        code = parse_qs(back_to_client.query)["code"][0]

        token_response = self.client.post(
            "/token",
            data={
                "grant_type": "authorization_code",
                "code": code,
                "redirect_uri": redirect_uri,
                "client_id": client_id,
                "code_verifier": verifier,
            },
        )
        assert token_response.status_code == 200, token_response.text
        tokens = token_response.json()
        tokens["client_id"] = client_id
        return tokens

    def refresh(self, tokens: dict, new_keycloak_access_token: str):
        """Refreshes the connector's token; Keycloak (mocked) answers with the given new access token."""
        self.keycloak_tokens.update(access_token=new_keycloak_access_token, refresh_token="keycloak-refresh-token-2")
        return self.client.post(
            "/token",
            data={
                "grant_type": "refresh_token",
                "refresh_token": tokens["refresh_token"],
                "client_id": tokens["client_id"],
            },
        )

    def call_tool(self, access_token: str, tool: str, arguments: dict) -> dict:
        """Initializes an MCP session with the given bearer token and calls a tool."""
        headers = {**MCP_HEADERS, "Authorization": f"Bearer {access_token}"}
        initialized = self.client.post("/mcp", headers=headers, json=INITIALIZE)
        assert initialized.status_code == 200, initialized.text
        headers["mcp-session-id"] = initialized.headers["mcp-session-id"]
        self.client.post("/mcp", headers=headers, json={"jsonrpc": "2.0", "method": "notifications/initialized"})
        response = self.client.post(
            "/mcp",
            headers=headers,
            json={"jsonrpc": "2.0", "id": 2, "method": "tools/call", "params": {"name": tool, "arguments": arguments}},
        )
        assert response.status_code == 200, response.text
        return rpc_result(response)


def rpc_result(response) -> dict:
    """Both JSON and server-sent-event bodies are possible for streamable-http."""
    if response.headers["content-type"].startswith("text/event-stream"):
        data_line = next(line for line in response.text.splitlines() if line.startswith("data:"))
        return json.loads(data_line[len("data:") :])
    return response.json()


def _hidden_input(html: str, name: str) -> str:
    match = re.search(rf'name="{name}"\s+value="([^"]*)"', html) or re.search(rf'value="([^"]*)"\s+name="{name}"', html)
    assert match, f"hidden input {name} not found on the consent page"
    return match.group(1)


@contextmanager
def hosted_server(
    key_pair: RSAKeyPair | None = None, keycloak_over_http: bool = False, **server_kwargs
) -> Iterator[HostedServer]:
    """The hosted server (requires the keycloak_env fixture), with Keycloak replaced by a local key pair.

    Pass the key pair of a previous instance to simulate a restart of the same deployment. With keycloak_over_http, the
    proxy uses its real HTTP client for Keycloak's token endpoint (KeycloakOAuth2Client, incl. parsing the answers),
    which talks to a simulated token endpoint instead of the network.
    """
    key_pair = key_pair or RSAKeyPair.generate()
    keycloak_tokens: dict = {}
    auth = build_keycloak_auth(token_verifier=JWTVerifier(public_key=key_pair.public_key, issuer=REALM_URL))
    mcp_server = DatalandMCPServer(auth=auth, **server_kwargs)

    fake_keycloak_client = AsyncMock()
    fake_keycloak_client.fetch_token.side_effect = lambda **_: dict(keycloak_tokens)
    fake_keycloak_client.refresh_token.side_effect = lambda *_, **__: dict(keycloak_tokens)
    keycloak_requests: list[dict] = []

    def token_endpoint(request):
        keycloak_requests.append({"url": str(request.url), **dict(parse_qsl(request.content.decode()))})
        return http_lib.Response(200, json=dict(keycloak_tokens))

    if keycloak_over_http:
        transport = http_lib.MockTransport(token_endpoint)
        client_factory = lambda **kwargs: KeycloakOAuth2Client(**kwargs, transport=transport)  # noqa: E731
    else:
        client_factory = MagicMock(return_value=fake_keycloak_client)
    # The only replaced part of the flow: the HTTP client the proxy calls Keycloak's token endpoint with
    with (
        patch("fastmcp.server.auth.oauth_proxy.AsyncOAuth2Client", client_factory),
        TestClient(mcp_server.app.http_app(transport="streamable-http"), base_url=PUBLIC_BASE_URL) as client,
    ):
        yield HostedServer(
            client=client,
            key_pair=key_pair,
            keycloak_tokens=keycloak_tokens,
            keycloak_client=fake_keycloak_client,
            keycloak_requests=keycloak_requests,
        )
