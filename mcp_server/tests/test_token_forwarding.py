"""Tests for the per-user Dataland clients: which token reaches the Dataland API (server.py, dataland_client.py,
dataland_mcp.py)."""

import asyncio
import json
import socket
import threading
import time
from unittest.mock import MagicMock, patch

import pytest
import urllib3

import dataland_client
import dataland_mcp
import server
from dataland_client import DatalandClient, build_client_from_token
from server import DatalandMCPServer

from .conftest import call_tool, error_text
from .oauth_flow import INITIALIZE, MCP_HEADERS, REALM_URL, hosted_server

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


# --- building the client ---------------------------------------------------------------------------------------------


def test_client_is_built_from_the_given_token():
    client = build_client_from_token("user-token")

    assert client.api_key == "user-token"
    assert client.dataland_url == "https://dataland.com"


@pytest.mark.parametrize(
    ("api_client", "host"),
    [
        ("backend_client", "https://dataland.com/api"),
        ("users_client", "https://dataland.com/users"),
        ("data_sourcing_client", "https://dataland.com/data-sourcing"),
    ],
)
def test_every_generated_client_authenticates_with_the_token_as_bearer_token(api_client, host):
    configuration = getattr(DatalandClient("https://dataland.com", "user-token"), api_client).configuration

    assert configuration.access_token == "user-token"
    assert configuration.host == host


def test_api_clients_are_created_once_per_client():
    client = DatalandClient("https://dataland.com", "user-token")

    assert client.sfdr_api.api_client is client.lksg_api.api_client is client.backend_client
    assert client.company_api is client.company_api


def test_connections_are_shared_between_users_but_tokens_are_not():
    alice = DatalandClient("https://dataland.com", "alice-token")
    bob = DatalandClient("https://dataland.com", "bob-token")

    assert alice.backend_client.rest_client.pool_manager is bob.backend_client.rest_client.pool_manager
    assert alice.backend_client.configuration.access_token == "alice-token"
    assert bob.backend_client.configuration.access_token == "bob-token"


# --- timeouts --------------------------------------------------------------------------------------------------------


@pytest.fixture
def silent_dataland():
    """A server that accepts connections and reads the requests, but never answers. Counts the requests."""
    received = []
    listener = socket.create_server(("127.0.0.1", 0))
    listener.settimeout(0.2)
    stop = threading.Event()
    connections = []

    def serve():
        while not stop.is_set():
            try:
                connection, _ = listener.accept()
            except TimeoutError:
                continue
            connections.append(connection)
            received.append(connection.recv(65536))

    thread = threading.Thread(target=serve, daemon=True)
    thread.start()
    yield f"http://127.0.0.1:{listener.getsockname()[1]}", received
    stop.set()
    thread.join()
    for connection in connections:
        connection.close()
    listener.close()


def test_calls_to_dataland_time_out_and_are_not_repeated(silent_dataland, monkeypatch):
    url, received = silent_dataland
    monkeypatch.setattr(dataland_client, "REQUEST_TIMEOUT_SECONDS", (1.0, 0.5))
    client = DatalandClient(url, "user-token")
    started = time.monotonic()

    with pytest.raises(urllib3.exceptions.ReadTimeoutError):
        client.company_api.get_companies(search_string="BASF")

    assert time.monotonic() - started < 5
    assert len(received) == 1, "a request that timed out must not be sent again"


def test_explicit_timeout_of_a_call_is_kept():
    rest_client = MagicMock()
    wrapped = dataland_client._RestClientWithTimeout(rest_client)

    wrapped.request("GET", "https://x", _request_timeout=3)
    wrapped.request("GET", "https://x")

    assert [call.kwargs["_request_timeout"] for call in rest_client.request.call_args_list] == [
        3,
        dataland_client.REQUEST_TIMEOUT_SECONDS,
    ]


def test_timeout_becomes_a_short_error_result(monkeypatch):
    mcp_server = DatalandMCPServer(fallback_client=DatalandClient("https://dataland.com", "api-key"))
    utils = MagicMock()
    utils.list_portfolios.side_effect = urllib3.exceptions.ReadTimeoutError(None, "/", "Read timed out.")

    with patch.object(server, "DatalandMCPUtils", return_value=utils):
        result = call_tool(mcp_server, "List_My_Portfolios")

    assert error_text(result).startswith("Dataland did not answer in time.")


# --- target Dataland environment -------------------------------------------------------------------------------------


def test_backend_defaults_to_production():
    assert build_client_from_token("user-token").dataland_url == "https://dataland.com"


def test_backend_can_be_pointed_at_another_environment(monkeypatch):
    monkeypatch.setenv("DATALAND_BASE_URL", "https://clone.dataland.com/")

    client = build_client_from_token("user-token")

    assert client.backend_client.configuration.host == "https://clone.dataland.com/api"
    assert client.api_key == "user-token"


def test_empty_base_url_means_production(monkeypatch):
    monkeypatch.setenv("DATALAND_BASE_URL", "")

    assert build_client_from_token("user-token").dataland_url == "https://dataland.com"


# --- local stdio mode ------------------------------------------------------------------------------------------------


def _recording_utils(seen: list):
    def fake_utils(client):
        seen.append(client.api_key)
        utils = MagicMock()
        utils.get_available_company_reports.return_value = {"companyName": "BASF SE"}
        return utils

    return fake_utils


def test_stdio_mode_calls_dataland_with_the_api_key():
    mcp_server = DatalandMCPServer(fallback_client=DatalandClient("https://dataland.com", "shared-api-key"))
    seen: list = []

    with patch.object(server, "DatalandMCPUtils", side_effect=_recording_utils(seen)):
        result = call_tool(mcp_server, "Company_Available_Reports", {"company_name": "BASF SE"})

    assert not result.is_error
    assert seen == ["shared-api-key"]


def test_request_without_token_and_without_api_key_is_refused():
    with patch.object(server, "DatalandMCPUtils") as utils:
        result = call_tool(DatalandMCPServer(), "Company_Available_Reports", {"company_name": "BASF SE"})

    assert "Not logged in" in error_text(result)
    utils.assert_not_called()


# --- startup wiring --------------------------------------------------------------------------------------------------


@pytest.mark.parametrize("transport", ["streamable-http", "http"])
def test_hosted_mode_requires_oauth_and_never_uses_a_shared_api_key(monkeypatch, transport):
    monkeypatch.setenv("DATALAND_API_KEY", "shared-api-key")
    monkeypatch.setattr("sys.argv", ["dataland_mcp.py", f"--transport={transport}"])

    with (
        patch.object(dataland_mcp, "build_keycloak_auth", return_value="auth") as build_auth,
        patch.object(dataland_mcp, "DatalandMCPServer") as mcp_server,
    ):
        dataland_mcp.main()

    build_auth.assert_called_once()
    mcp_server.assert_called_once_with(auth="auth")


def test_hosted_mode_refuses_to_start_without_oauth_configuration(monkeypatch):
    for name in ("KEYCLOAK_BASE_URL", "KEYCLOAK_REALM", "MCP_OAUTH_CLIENT_ID", "MCP_OAUTH_CLIENT_SECRET"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr("sys.argv", ["dataland_mcp.py", "--transport=streamable-http"])

    with patch.object(dataland_mcp, "DatalandMCPServer") as mcp_server, pytest.raises(RuntimeError):
        dataland_mcp.main()

    mcp_server.assert_not_called()


def test_stdio_mode_uses_the_api_key(monkeypatch):
    monkeypatch.setenv("DATALAND_API_KEY", "shared-api-key")
    monkeypatch.setattr("sys.argv", ["dataland_mcp.py", "--transport=stdio"])

    with patch.object(dataland_mcp, "DatalandMCPServer") as mcp_server:
        dataland_mcp.main()

    assert mcp_server.call_args.kwargs["fallback_client"].api_key == "shared-api-key"


def test_stdio_mode_refuses_to_start_without_api_key(monkeypatch):
    monkeypatch.delenv("DATALAND_API_KEY", raising=False)
    monkeypatch.setattr("sys.argv", ["dataland_mcp.py"])

    with patch.object(dataland_mcp, "DatalandMCPServer") as mcp_server, pytest.raises(SystemExit) as exit_:
        dataland_mcp.main()

    assert "DATALAND_API_KEY" in str(exit_.value.code)
    mcp_server.assert_not_called()


# --- the tool offering -----------------------------------------------------------------------------------------------


def test_tool_list_is_unchanged():
    tools = asyncio.run(DatalandMCPServer().app.get_tools())

    assert set(tools) == EXPECTED_TOOLS


# --- over HTTP: authentication in front of the tools ----------------------------------------------------------------


@pytest.fixture
def hosted_app(keycloak_env):
    """The hosted server with Keycloak replaced by a locally generated key (see oauth_flow.py)."""
    with hosted_server() as hosted:
        yield hosted


def test_health_is_public(hosted_app):
    response = hosted_app.client.get("/health")

    assert response.status_code == 200
    assert response.json()["status"] == "healthy"


def test_oauth_discovery_metadata_is_public(hosted_app):
    protected_resource = hosted_app.client.get("/.well-known/oauth-protected-resource/mcp")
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
    www_authenticate = response.headers["www-authenticate"]
    assert "resource_metadata" in www_authenticate
    assert "/.well-known/oauth-protected-resource/mcp" in www_authenticate


def test_mcp_with_unknown_token_gets_a_clean_401(hosted_app):
    response = hosted_app.client.post(
        "/mcp", headers={**MCP_HEADERS, "Authorization": "Bearer not-a-token"}, json=INITIALIZE
    )

    assert response.status_code == 401
    assert "invalid_token" in response.headers["www-authenticate"]


def test_tool_call_reaches_the_backend_with_the_keycloak_token_of_the_caller(hosted_app):
    alice_keycloak = hosted_app.keycloak_token(subject="alice")
    bob_keycloak = hosted_app.keycloak_token(subject="bob")
    alice = hosted_app.log_in(alice_keycloak)["access_token"]
    bob = hosted_app.log_in(bob_keycloak)["access_token"]
    seen: list = []

    with patch.object(server, "DatalandMCPUtils", side_effect=_recording_utils(seen)):
        hosted_app.call_tool(alice, "Company_Available_Reports", {"company_name": "BASF SE"})
        hosted_app.call_tool(bob, "Company_Available_Reports", {"company_name": "BASF SE"})

    # The Dataland API gets the Keycloak tokens, never the tokens the connectors hold
    assert seen == [alice_keycloak, bob_keycloak]


def test_tool_calls_are_logged_with_a_pseudonym_instead_of_the_user_id(hosted_app, caplog):
    caplog.set_level("INFO")  # the level of the deployment: nothing (also not fastmcp, mcp, ...) may log the user id
    subject = "8f0c1b3e-1111-4222-8333-944455556666"
    access_token = hosted_app.log_in(hosted_app.keycloak_token(subject=subject))["access_token"]

    with patch.object(server, "DatalandMCPUtils", side_effect=_recording_utils([])):
        hosted_app.call_tool(access_token, "Company_Available_Reports", {"company_name": "BASF SE"})
    whoami = json.dumps(hosted_app.call_tool(access_token, "Whoami", {}))

    tool_log = [record.getMessage() for record in caplog.records if record.name == "dataland_mcp.tools"]
    assert any("tool=Company_Available_Reports user=u-" in line for line in tool_log), tool_log
    assert subject not in caplog.text
    pseudonym = tool_log[-1].split("user=")[1].split()[0]
    assert pseudonym in whoami  # the user can tell support how they appear in the logs


def test_whoami_shows_the_keycloak_user(hosted_app):
    keycloak_token = hosted_app.key_pair.create_token(
        subject="user-id-1",
        issuer=REALM_URL,
        additional_claims={"preferred_username": "alice", "realm_access": {"roles": ["ROLE_USER"]}},
    )
    access_token = hosted_app.log_in(keycloak_token)["access_token"]

    result = hosted_app.call_tool(access_token, "Whoami", {})

    text = json.dumps(result)
    assert "alice" in text and "ROLE_USER" in text and "user-id-1" in text
    assert keycloak_token not in text


def test_stream_check_sends_two_events_apart(monkeypatch):
    """The timing through nginx is checked by the stack smoke test (ci/) and verify_deployment.sh."""
    monkeypatch.setattr(server, "STREAM_CHECK_INTERVAL_SECONDS", 0.3)
    response = asyncio.run(DatalandMCPServer._health_stream(MagicMock()))
    arrivals = []

    async def consume():
        async for chunk in response.body_iterator:
            arrivals.append((time.monotonic(), chunk))

    asyncio.run(consume())

    assert response.media_type == "text/event-stream"
    assert [chunk for _, chunk in arrivals] == ["event: tick\ndata: 1\n\n", "event: tick\ndata: 2\n\n"]
    assert arrivals[1][0] - arrivals[0][0] >= 0.25


def test_stream_check_is_public(hosted_app):
    response = hosted_app.client.get("/health/stream")

    assert response.status_code == 200
    assert response.text.count("data:") == 2
