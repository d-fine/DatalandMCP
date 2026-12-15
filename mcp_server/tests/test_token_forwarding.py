"""Tests for the per-user token forwarding (server.py, dataland_client.py, dataland_mcp.py)."""

import asyncio
import json
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest
from fastmcp.server.auth.providers.jwt import JWTVerifier, RSAKeyPair
from starlette.testclient import TestClient

import dataland_client
import dataland_mcp
import server
from auth import build_keycloak_auth
from dataland_client import DatalandClient, build_client_from_token
from server import DatalandMCPServer

REALM_URL = "https://dataland.example/keycloak/realms/datalandsecurity"
EXPECTED_TOOLS = {
    # reports
    "Company_Available_Reports",
    "SFDR_Report",
    "EU_Taxonomy_Financial_Report",
    "EU_Taxonomy_Non_Financial_Report",
    "EU_Taxonomy_Nuclear_Gas_Report",
    "LKSG_Report",
    "PCAF_Report",
    # lookups
    "Search_Companies",
    "Get_Datapoint",
    "List_My_Portfolios",
    "Get_Portfolio_Companies",
    "My_Data_Requests",
    "Dataset_QA_Status",
    "Whoami",
}


def _as_request_of(token: str | None):
    """Pretends that the current request was authenticated with the given access token."""
    access_token = SimpleNamespace(token=token) if token is not None else None
    return patch.object(server, "get_access_token", return_value=access_token)


# --- building the client ---------------------------------------------------------------------------------------------


def test_client_is_built_from_the_given_token():
    client = build_client_from_token("user-token")

    assert client.api_key == "user-token"
    assert client.dataland_url == "https://dataland.com"


def test_every_generated_client_authenticates_with_the_token_as_bearer_token():
    client = DatalandClient("https://dataland.com", "user-token")

    with patch.object(dataland_client.dataland_backend, "Configuration") as configuration, patch.object(
        dataland_client.dataland_backend, "ApiClient"
    ):
        _ = client.backend_client

    configuration.assert_called_once_with(access_token="user-token", host="https://dataland.com/api")


# --- per request client selection ------------------------------------------------------------------------------------


def test_request_uses_the_token_of_the_caller():
    mcp_server = DatalandMCPServer()

    with _as_request_of("alice-token"), patch.object(server, "DatalandMCPUtils") as utils:
        mcp_server._utils_for_request()

    (client,) = utils.call_args.args
    assert client.api_key == "alice-token"


def test_two_callers_get_two_independent_clients():
    mcp_server = DatalandMCPServer()

    with patch.object(server, "DatalandMCPUtils") as utils:
        with _as_request_of("alice-token"):
            mcp_server._utils_for_request()
        with _as_request_of("bob-token"):
            mcp_server._utils_for_request()

    alice_client, bob_client = (call.args[0] for call in utils.call_args_list)
    assert alice_client is not bob_client
    assert (alice_client.api_key, bob_client.api_key) == ("alice-token", "bob-token")


def test_user_token_wins_over_the_fallback_client():
    fallback = DatalandClient("https://dataland.com", "shared-api-key")
    mcp_server = DatalandMCPServer(fallback_client=fallback)

    with _as_request_of("alice-token"), patch.object(server, "DatalandMCPUtils") as utils:
        mcp_server._utils_for_request()

    assert utils.call_args.args[0].api_key == "alice-token"


def test_request_without_token_and_without_fallback_is_refused():
    mcp_server = DatalandMCPServer()

    with _as_request_of(None), patch.object(server, "DatalandMCPUtils") as utils:
        with pytest.raises(RuntimeError, match="No access token"):
            mcp_server._utils_for_request()

    utils.assert_not_called()


def test_fallback_client_is_only_used_without_a_token_in_stdio_mode():
    fallback = DatalandClient("https://dataland.com", "shared-api-key")
    mcp_server = DatalandMCPServer(fallback_client=fallback)

    with _as_request_of(None), patch.object(server, "DatalandMCPUtils") as utils:
        mcp_server._utils_for_request()

    assert utils.call_args.args[0] is fallback


# --- startup wiring --------------------------------------------------------------------------------------------------


@pytest.mark.parametrize("transport", ["streamable-http", "http"])
def test_hosted_mode_requires_oauth_and_never_uses_a_shared_api_key(monkeypatch, transport):
    monkeypatch.setenv("DATALAND_API_KEY", "shared-api-key")
    monkeypatch.setattr("sys.argv", ["dataland_mcp.py", f"--transport={transport}"])

    with patch.object(dataland_mcp, "build_keycloak_auth", return_value="auth") as build_auth, patch.object(
        dataland_mcp, "DatalandMCPServer"
    ) as mcp_server:
        dataland_mcp.main()

    build_auth.assert_called_once()
    mcp_server.assert_called_once_with(auth="auth", fallback_client=None)


def test_hosted_mode_refuses_to_start_without_oauth_configuration(monkeypatch):
    for name in ("KEYCLOAK_BASE_URL", "KEYCLOAK_REALM", "MCP_OAUTH_CLIENT_ID", "MCP_OAUTH_CLIENT_SECRET"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr("sys.argv", ["dataland_mcp.py", "--transport=streamable-http"])

    with patch.object(dataland_mcp, "DatalandMCPServer") as mcp_server:
        with pytest.raises(RuntimeError):
            dataland_mcp.main()

    mcp_server.assert_not_called()


def test_stdio_mode_uses_the_api_key_as_fallback(monkeypatch):
    monkeypatch.setenv("DATALAND_API_KEY", "shared-api-key")
    monkeypatch.setattr("sys.argv", ["dataland_mcp.py", "--transport=stdio"])

    with patch.object(dataland_mcp, "DatalandMCPServer") as mcp_server:
        dataland_mcp.main()

    kwargs = mcp_server.call_args.kwargs
    assert kwargs["auth"] is None
    assert kwargs["fallback_client"].api_key == "shared-api-key"


# --- the tool offering -----------------------------------------------------------------------------------------------


def test_tool_list_is_unchanged():
    tools = asyncio.run(DatalandMCPServer().app.get_tools())

    assert set(tools) == EXPECTED_TOOLS


# --- over HTTP: authentication in front of the tools ----------------------------------------------------------------


@pytest.fixture
def hosted_app(keycloak_env):
    """The hosted server with a verifier that trusts a locally generated key instead of Keycloak's JWKS."""
    key_pair = RSAKeyPair.generate()
    auth = build_keycloak_auth()
    auth._token_validator = JWTVerifier(public_key=key_pair.public_key, issuer=REALM_URL)
    mcp_server = DatalandMCPServer(auth=auth)
    with TestClient(mcp_server.app.http_app(transport="streamable-http")) as client:
        yield SimpleNamespace(client=client, key_pair=key_pair)


MCP_HEADERS = {"Accept": "application/json, text/event-stream", "Content-Type": "application/json"}
INITIALIZE = {
    "jsonrpc": "2.0",
    "id": 1,
    "method": "initialize",
    "params": {"protocolVersion": "2025-06-18", "capabilities": {}, "clientInfo": {"name": "test", "version": "1"}},
}


def _rpc_result(response) -> dict:
    """Both JSON and server-sent-event bodies are possible for streamable-http."""
    if response.headers["content-type"].startswith("text/event-stream"):
        data_line = next(line for line in response.text.splitlines() if line.startswith("data:"))
        return json.loads(data_line[len("data:"):])
    return response.json()


def test_health_is_public(hosted_app):
    response = hosted_app.client.get("/health")

    assert response.status_code == 200
    assert response.json()["status"] == "healthy"


def test_oauth_discovery_metadata_is_public(hosted_app):
    protected_resource = hosted_app.client.get("/.well-known/oauth-protected-resource")
    authorization_server = hosted_app.client.get("/.well-known/oauth-authorization-server")

    assert protected_resource.status_code == 200
    assert protected_resource.json()["resource"] == "https://mcp.dataland.example/mcp"
    assert authorization_server.status_code == 200
    metadata = authorization_server.json()
    assert metadata["registration_endpoint"] == "https://mcp.dataland.example/register"
    assert metadata["token_endpoint"] == "https://mcp.dataland.example/token"
    assert "S256" in metadata["code_challenge_methods_supported"]


def test_mcp_without_token_gets_a_clean_401(hosted_app):
    response = hosted_app.client.post("/mcp", headers=MCP_HEADERS, json=INITIALIZE)

    assert response.status_code == 401
    # Tells the client where to start the OAuth flow, i.e. triggers the re-authentication
    assert "resource_metadata" in response.headers["www-authenticate"]


def test_mcp_with_expired_token_gets_a_clean_401(hosted_app):
    token = hosted_app.key_pair.create_token(issuer=REALM_URL, expires_in_seconds=-10)

    response = hosted_app.client.post(
        "/mcp", headers={**MCP_HEADERS, "Authorization": f"Bearer {token}"}, json=INITIALIZE
    )

    assert response.status_code == 401
    assert "invalid_token" in response.headers["www-authenticate"]


def test_mcp_with_foreign_token_gets_a_clean_401(hosted_app):
    token = RSAKeyPair.generate().create_token(issuer=REALM_URL)

    response = hosted_app.client.post(
        "/mcp", headers={**MCP_HEADERS, "Authorization": f"Bearer {token}"}, json=INITIALIZE
    )

    assert response.status_code == 401


def _call_tool_as(app, token: str, tool: str, arguments: dict) -> dict:
    headers = {**MCP_HEADERS, "Authorization": f"Bearer {token}"}
    initialized = app.client.post("/mcp", headers=headers, json=INITIALIZE)
    assert initialized.status_code == 200, initialized.text
    headers["mcp-session-id"] = initialized.headers["mcp-session-id"]
    app.client.post("/mcp", headers=headers, json={"jsonrpc": "2.0", "method": "notifications/initialized"})
    response = app.client.post(
        "/mcp",
        headers=headers,
        json={"jsonrpc": "2.0", "id": 2, "method": "tools/call", "params": {"name": tool, "arguments": arguments}},
    )
    assert response.status_code == 200, response.text
    return _rpc_result(response)


def test_tool_call_reaches_the_backend_with_the_token_of_the_caller(hosted_app):
    alice = hosted_app.key_pair.create_token(subject="alice", issuer=REALM_URL)
    bob = hosted_app.key_pair.create_token(subject="bob", issuer=REALM_URL)
    tokens_seen_by_the_backend = []

    def fake_utils(client):
        tokens_seen_by_the_backend.append(client.api_key)
        utils = MagicMock()
        utils.get_available_company_reports.return_value = {"reports_for": client.api_key[-8:]}
        return utils

    with patch.object(server, "DatalandMCPUtils", side_effect=fake_utils):
        _call_tool_as(hosted_app, alice, "Company_Available_Reports", {"company_name": "BASF SE"})
        _call_tool_as(hosted_app, bob, "Company_Available_Reports", {"company_name": "BASF SE"})

    assert tokens_seen_by_the_backend == [alice, bob]


# --- target Dataland environment -------------------------------------------------------------------------------------


def test_backend_defaults_to_production(monkeypatch):
    monkeypatch.delenv("DATALAND_BASE_URL", raising=False)

    assert build_client_from_token("user-token").dataland_url == "https://dataland.com"


def test_backend_can_be_pointed_at_another_environment(monkeypatch):
    monkeypatch.setenv("DATALAND_BASE_URL", "https://clone.dataland.com/")

    client = build_client_from_token("user-token")

    assert client.dataland_url == "https://clone.dataland.com"
    assert client.api_key == "user-token"


def test_empty_base_url_means_production(monkeypatch):
    monkeypatch.setenv("DATALAND_BASE_URL", "")

    assert build_client_from_token("user-token").dataland_url == "https://dataland.com"


def test_source_links_point_to_the_configured_environment(monkeypatch):
    from dataland_backend.models.data_type_enum import DataTypeEnum
    from server_utils import DatalandMCPUtils

    monkeypatch.setenv("DATALAND_BASE_URL", "https://clone.dataland.com")

    url = DatalandMCPUtils.construct_data_url("abc", "2024", DataTypeEnum.SFDR)

    assert url.startswith("https://clone.dataland.com/companies/abc/")
