"""Tests for the lookups behind the additional MCP tools (server_utils.py / server.py)."""

import asyncio
import inspect
from types import SimpleNamespace as NS
from unittest.mock import MagicMock, patch

import pytest

import dataland_client
import server
from dataland_backend.models.data_type_enum import DataTypeEnum
from dataland_backend.models.qa_status import QaStatus
from dataland_client import DatalandClient
from server import DatalandMCPServer
from server_utils import DatalandMCPUtils

from .conftest import USING_REAL_CLIENTS

COMPANY = NS(
    company_id="company-1", company_name="BASF SE", headquarters="Ludwigshafen", country_code="DE", sector="Chemicals", lei=None
)


@pytest.fixture
def client():
    """A client whose API objects are mocks; individual tests set the return values they need."""
    fake = MagicMock(name="DatalandClient")
    fake.dataland_url = "https://dataland.com"
    fake.company_api.get_companies.return_value = [COMPANY]
    return fake


@pytest.fixture
def utils(client, monkeypatch):
    monkeypatch.delenv("DATALAND_BASE_URL", raising=False)
    return DatalandMCPUtils(client)


# --- frameworks ------------------------------------------------------------------------------------------------------


@pytest.mark.parametrize("written", ["sfdr", "SFDR", " Sfdr ", "eutaxonomy-financials", "EUTAXONOMY_FINANCIALS"])
def test_framework_names_are_parsed_leniently(written):
    assert isinstance(DatalandMCPUtils.parse_framework(written), DataTypeEnum)


def test_unknown_framework_error_lists_the_valid_ones():
    with pytest.raises(ValueError) as error:
        DatalandMCPUtils.parse_framework("esrs")

    assert "esrs" in str(error.value)
    assert "sfdr" in str(error.value) and "lksg" in str(error.value) and "pcaf" in str(error.value)


@pytest.mark.parametrize(
    ("data_type", "api", "method"),
    [(DataTypeEnum.LKSG, "lksg_api", "get_all_company_lksg_data"), (DataTypeEnum.PCAF, "pcaf_api", "get_all_company_pcaf_data")],
)
def test_lksg_and_pcaf_reports_are_retrieved_like_the_other_frameworks(utils, client, data_type, api, method):
    getattr(getattr(client, api), method).return_value = {"x": 1}

    result = utils.get_report_data("BASF SE", "2024", data_type)

    getattr(getattr(client, api), method).assert_called_once_with(company_id="company-1", reporting_period="2024")
    assert result["report_data"] == {"x": 1}
    assert result["data_url"].startswith("https://dataland.com/companies/company-1/frameworks/")


# --- Search_Companies ------------------------------------------------------------------------------------------------


def _basic_company(i):
    return NS(company_id=f"id-{i}", company_name=f"Company {i}", headquarters="Berlin", country_code="DE", sector="Energy", lei=None)


def test_search_returns_all_matches_with_links(utils, client):
    client.company_api.get_companies.return_value = [_basic_company(1), _basic_company(2)]

    result = utils.search_companies("Comp")

    assert [c["companyId"] for c in result] == ["id-1", "id-2"]
    assert result[0] == {
        "companyId": "id-1",
        "companyName": "Company 1",
        "headquarters": "Berlin",
        "countryCode": "DE",
        "sector": "Energy",
        "lei": None,
        "companyUrl": "https://dataland.com/companies/id-1",
    }


def test_search_passes_the_filters_on(utils, client):
    utils.search_companies("BASF", country_code="de", sector="Chemicals", framework="LKSG", limit=5)

    kwargs = client.company_api.get_companies.call_args.kwargs
    assert kwargs["search_string"] == "BASF"
    assert kwargs["country_codes"] == ["DE"]
    assert kwargs["sectors"] == ["Chemicals"]
    assert kwargs["data_types"] == [DataTypeEnum.LKSG]
    assert kwargs["chunk_size"] == 5


@pytest.mark.parametrize(("asked", "sent"), [(1000, 50), (0, 1), (-3, 1), (10, 10)])
def test_search_limit_is_clamped(utils, client, asked, sent):
    utils.search_companies("x", limit=asked)

    assert client.company_api.get_companies.call_args.kwargs["chunk_size"] == sent


def test_search_without_filters_sends_no_filters(utils, client):
    utils.search_companies("x")

    kwargs = client.company_api.get_companies.call_args.kwargs
    assert kwargs["country_codes"] is None and kwargs["sectors"] is None and kwargs["data_types"] is None


def test_search_without_result_raises(utils, client):
    client.company_api.get_companies.return_value = []

    with pytest.raises(ValueError, match="No company found"):
        utils.search_companies("nothing")


def test_search_with_unknown_framework_raises_before_calling_the_backend(utils, client):
    with pytest.raises(ValueError, match="Unknown framework"):
        utils.search_companies("x", framework="nope")

    client.company_api.get_companies.assert_not_called()


# --- Get_Datapoint ---------------------------------------------------------------------------------------------------


@pytest.fixture
def datapoints(client):
    client.meta_api.get_list_of_data_meta_info.return_value = [NS(data_id="data-1")]
    client.meta_api.get_contained_data_points.return_value = {
        "extendedEnumScope1GhgEmissions": "dp-1",
        "extendedDecimalScope2GhgEmissions": "dp-2",
    }
    client.datapoint_api.get_data_point.return_value = NS(data_point='{"value": 12.5, "quality": "Audited"}')
    return client


def test_datapoint_lists_the_available_types_without_a_type(utils, datapoints):
    result = utils.get_datapoint("BASF SE", "sfdr", "2024")

    assert result["availableDataPointTypes"] == ["extendedDecimalScope2GhgEmissions", "extendedEnumScope1GhgEmissions"]
    assert result["dataUrl"].endswith("/frameworks/sfdr/reportingPeriods/2024")
    datapoints.datapoint_api.get_data_point.assert_not_called()


def test_datapoint_is_returned_parsed_and_case_insensitive(utils, datapoints):
    result = utils.get_datapoint("BASF SE", "sfdr", "2024", "EXTENDEDENUMSCOPE1GHGEMISSIONS")

    assert result["dataPointType"] == "extendedEnumScope1GhgEmissions"
    assert result["dataPoint"] == {"value": 12.5, "quality": "Audited"}
    datapoints.datapoint_api.get_data_point.assert_called_once_with(data_point_id="dp-1")


def test_datapoint_only_looks_at_active_accepted_datasets(utils, datapoints):
    utils.get_datapoint("BASF SE", "sfdr", "2024")

    kwargs = datapoints.meta_api.get_list_of_data_meta_info.call_args.kwargs
    assert kwargs["show_only_active"] is True
    assert kwargs["qa_status"] == QaStatus.ACCEPTED
    assert kwargs["reporting_period"] == "2024" and kwargs["data_type"] == DataTypeEnum.SFDR


def test_datapoint_that_is_not_json_is_returned_as_text(utils, datapoints):
    datapoints.datapoint_api.get_data_point.return_value = NS(data_point="plain text")

    assert utils.get_datapoint("BASF SE", "sfdr", "2024", "extendedEnumScope1GhgEmissions")["dataPoint"] == "plain text"


def test_unknown_datapoint_type_suggests_similar_ones(utils, datapoints):
    with pytest.raises(ValueError, match="Did you mean: extendedDecimalScope2GhgEmissions"):
        utils.get_datapoint("BASF SE", "sfdr", "2024", "scope2")


def test_datapoint_without_dataset_raises(utils, datapoints):
    datapoints.meta_api.get_list_of_data_meta_info.return_value = []

    with pytest.raises(ValueError, match="No sfdr dataset found"):
        utils.get_datapoint("BASF SE", "sfdr", "2024")


def test_dataset_that_is_not_stored_as_datapoints_says_so(utils, datapoints):
    datapoints.meta_api.get_contained_data_points.return_value = {}

    with pytest.raises(ValueError, match="not stored as individual data points"):
        utils.get_datapoint("BASF SE", "lksg", "2024")


# --- portfolios ------------------------------------------------------------------------------------------------------


def _portfolio(portfolio_id, name, companies=2):
    return NS(
        portfolio_id=portfolio_id,
        portfolio_name=name,
        identifiers=[f"lei-{i}" for i in range(companies)],
        is_monitored=True,
        monitored_frameworks=["sfdr"],
    )


@pytest.fixture
def portfolios(client):
    client.portfolio_api.get_all_portfolios_for_current_user.return_value = [
        _portfolio("p-1", "Energy"),
        _portfolio("p-2", "Banks", companies=5),
    ]
    client.portfolio_api.get_all_shared_portfolio_names_for_current_user.return_value = [
        NS(portfolio_id="p-3", portfolio_name="Colleague's list")
    ]
    client.portfolio_api.get_enriched_portfolio.return_value = NS(
        portfolio_id="p-1",
        portfolio_name="Energy",
        entries=[
            NS(
                company_id="c-1",
                company_name="RWE AG",
                sector="Utilities",
                country_code="DE",
                framework_hyphenated_names_to_data_ref={"sfdr": "ref-1", "lksg": "ref-2"},
                available_reporting_periods={"sfdr": "2023, 2024"},
            )
        ],
    )
    return client


def test_portfolio_listing_contains_own_and_shared_portfolios(utils, portfolios):
    result = utils.list_portfolios()

    assert [(p["portfolioName"], p["ownership"]) for p in result] == [
        ("Energy", "own"),
        ("Banks", "own"),
        ("Colleague's list", "shared with you"),
    ]
    assert result[1]["numberOfCompanies"] == 5
    assert result[0]["monitoredFrameworks"] == ["sfdr"]


def test_portfolio_listing_of_a_user_without_portfolios_is_empty(utils, portfolios):
    portfolios.portfolio_api.get_all_portfolios_for_current_user.return_value = []
    portfolios.portfolio_api.get_all_shared_portfolio_names_for_current_user.return_value = []

    assert utils.list_portfolios() == []


@pytest.mark.parametrize("reference", ["Energy", "energy", " ENERGY ", "p-1"])
def test_portfolio_is_found_by_name_or_id(utils, portfolios, reference):
    result = utils.get_portfolio_companies(reference)

    portfolios.portfolio_api.get_enriched_portfolio.assert_called_once_with(portfolio_id="p-1")
    assert result["portfolioName"] == "Energy"
    assert result["companies"] == [
        {
            "companyId": "c-1",
            "companyName": "RWE AG",
            "sector": "Utilities",
            "countryCode": "DE",
            "companyUrl": "https://dataland.com/companies/c-1",
            "availableFrameworks": ["lksg", "sfdr"],
            "availableReportingPeriods": {"sfdr": "2023, 2024"},
        }
    ]


def test_unknown_portfolio_lists_the_available_ones(utils, portfolios):
    with pytest.raises(ValueError, match="Available portfolios: Banks, Colleague's list, Energy"):
        utils.get_portfolio_companies("Nope")

    portfolios.portfolio_api.get_enriched_portfolio.assert_not_called()


def test_ambiguous_portfolio_name_asks_for_the_id(utils, portfolios):
    portfolios.portfolio_api.get_all_shared_portfolio_names_for_current_user.return_value = [
        NS(portfolio_id="p-9", portfolio_name="energy")
    ]

    with pytest.raises(ValueError, match="p-1, p-9"):
        utils.get_portfolio_companies("Energy")


# --- My_Data_Requests ------------------------------------------------------------------------------------------------


def _request(request_id, state, modified, company="RWE AG"):
    return NS(
        id=request_id,
        company_id="c-1",
        company_name=company,
        data_type="sfdr",
        reporting_period="2024",
        state=NS(value=state),
        request_priority=NS(value="Baseline"),
        creation_timestamp=1_700_000_000_000,
        last_modified_date=modified,
    )


@pytest.fixture
def requests_(client):
    client.request_api.get_requests_for_requesting_user.return_value = [
        _request("r-1", "Open", 1_700_000_100_000),
        _request("r-2", "Processed", 1_700_000_300_000),
        _request("r-3", "Open", 1_700_000_200_000),
    ]
    return client


def test_requests_are_listed_most_recently_changed_first(utils, requests_):
    result = utils.list_data_requests()

    assert [r["requestId"] for r in result] == ["r-2", "r-3", "r-1"]
    assert result[0]["state"] == "Processed" and result[0]["priority"] == "Baseline"
    assert result[0]["createdAt"] == "2023-11-14T22:13:20+00:00"
    assert result[0]["framework"] == "sfdr" and result[0]["reportingPeriod"] == "2024"


def test_requests_can_be_filtered_by_state_case_insensitively(utils, requests_):
    result = utils.list_data_requests(state="open")

    assert [r["requestId"] for r in result] == ["r-3", "r-1"]


def test_no_requests_raises_a_readable_error(utils, requests_):
    requests_.request_api.get_requests_for_requesting_user.return_value = []

    with pytest.raises(ValueError, match="No data requests found"):
        utils.list_data_requests()


def test_no_request_in_the_state_names_the_state(utils, requests_):
    with pytest.raises(ValueError, match="in state 'Withdrawn'"):
        utils.list_data_requests(state="Withdrawn")


def test_requests_api_is_reported_unavailable_when_its_client_was_not_generated(monkeypatch):
    monkeypatch.setattr(dataland_client, "dataland_data_sourcing", None)

    with pytest.raises(RuntimeError, match="not available on this Dataland environment"):
        _ = DatalandClient("https://dataland.com", "token").request_api


# --- Dataset_QA_Status -----------------------------------------------------------------------------------------------


def _dataset(data_type, period, qa_status, active, uploaded=1_700_000_000_000):
    return NS(
        data_type=NS(value=data_type),
        reporting_period=period,
        qa_status=NS(value=qa_status),
        currently_active=active,
        upload_time=uploaded,
    )


def test_status_shows_pending_and_rejected_datasets_too(utils, client):
    client.meta_api.get_list_of_data_meta_info.return_value = [
        _dataset("sfdr", "2024", "Pending", False),
        _dataset("sfdr", "2023", "Accepted", True),
        _dataset("lksg", "2024", "Rejected", False),
    ]

    result = utils.get_dataset_status("BASF SE")

    assert [(r["framework"], r["reportingPeriod"], r["qaStatus"], r["isActive"]) for r in result] == [
        ("lksg", "2024", "Rejected", False),
        ("sfdr", "2023", "Accepted", True),
        ("sfdr", "2024", "Pending", False),
    ]


def test_status_does_not_filter_on_qa_status_or_activity(utils, client):
    client.meta_api.get_list_of_data_meta_info.return_value = [_dataset("sfdr", "2024", "Pending", False)]

    utils.get_dataset_status("BASF SE")

    assert client.meta_api.get_list_of_data_meta_info.call_args.kwargs == {"company_id": "company-1"}


def test_status_without_datasets_raises(utils, client):
    client.meta_api.get_list_of_data_meta_info.return_value = []

    with pytest.raises(ValueError, match="No datasets visible to you"):
        utils.get_dataset_status("BASF SE")


# --- source links follow the configured environment ----------------------------------------------------------------


def test_company_links_follow_the_configured_environment(monkeypatch):
    monkeypatch.setenv("DATALAND_BASE_URL", "https://clone.dataland.com")

    assert DatalandMCPUtils.construct_company_url("abc") == "https://clone.dataland.com/companies/abc"


# --- the MCP tools ---------------------------------------------------------------------------------------------------

NEW_TOOLS = {
    "LKSG_Report",
    "PCAF_Report",
    "Search_Companies",
    "Get_Datapoint",
    "List_My_Portfolios",
    "Get_Portfolio_Companies",
    "My_Data_Requests",
    "Dataset_QA_Status",
}


def _call(tool_name: str, **arguments):
    """Calls a tool like an MCP client does and returns its parsed result."""
    app = DatalandMCPServer().app
    result = asyncio.run(app._tool_manager.call_tool(tool_name, arguments))
    return result.structured_content if getattr(result, "structured_content", None) is not None else result


def test_all_new_tools_are_registered_with_descriptions():
    tools = asyncio.run(DatalandMCPServer().app.get_tools())

    assert NEW_TOOLS <= set(tools)
    for name in NEW_TOOLS:
        assert len(tools[name].description) > 60, f"{name} needs a description the model can work with"


@pytest.mark.parametrize(
    ("tool", "arguments", "required"),
    [
        ("Search_Companies", {}, ["search_string"]),
        ("Get_Datapoint", {}, ["company_name", "framework", "reporting_period"]),
        ("Get_Portfolio_Companies", {}, ["portfolio"]),
        ("Dataset_QA_Status", {}, ["company_name"]),
        ("LKSG_Report", {}, ["company_name", "reporting_period"]),
        ("PCAF_Report", {}, ["company_name", "reporting_period"]),
        ("List_My_Portfolios", {}, []),
        ("My_Data_Requests", {}, []),
    ],
)
def test_tool_parameters(tool, arguments, required):
    tools = asyncio.run(DatalandMCPServer().app.get_tools())

    assert sorted(tools[tool].parameters.get("required", [])) == sorted(required)


@pytest.mark.parametrize(
    ("tool", "arguments", "method"),
    [
        ("Search_Companies", {"search_string": "BASF"}, "search_companies"),
        ("Get_Datapoint", {"company_name": "BASF", "framework": "sfdr", "reporting_period": "2024"}, "get_datapoint"),
        ("List_My_Portfolios", {}, "list_portfolios"),
        ("Get_Portfolio_Companies", {"portfolio": "Energy"}, "get_portfolio_companies"),
        ("My_Data_Requests", {}, "list_data_requests"),
        ("Dataset_QA_Status", {"company_name": "BASF"}, "get_dataset_status"),
    ],
)
def test_tools_return_what_the_lookup_returns_or_its_error_text(tool, arguments, method):
    app = DatalandMCPServer()
    fn = {t.name: t for t in asyncio.run(app.app.get_tools()).values()}[tool].fn

    with patch.object(server, "get_access_token", return_value=NS(token="t")), patch.object(
        server, "DatalandMCPUtils"
    ) as utils_class:
        getattr(utils_class.return_value, method).return_value = ["ok"]
        assert fn(**arguments) == ["ok"]

        getattr(utils_class.return_value, method).side_effect = ValueError("nothing found")
        assert fn(**arguments) == "nothing found"


# --- the generated clients really provide what the lookups call ---------------------------------------------------

needs_real_clients = pytest.mark.skipif(
    not USING_REAL_CLIENTS, reason="needs the generated Dataland clients (run bin/generate_dataland_api_clients.sh)"
)


def _accepts(callable_, *names):
    parameters = inspect.signature(callable_).parameters
    missing = [name for name in names if name not in parameters]
    assert not missing, f"{callable_.__qualname__} has no parameter(s) {missing}"


@needs_real_clients
def test_generated_apis_have_the_methods_and_parameters_that_are_used():
    import dataland_backend
    import dataland_users

    _accepts(
        dataland_backend.CompanyDataControllerApi.get_companies,
        "search_string", "country_codes", "sectors", "data_types", "chunk_size", "chunk_index",
    )
    _accepts(
        dataland_backend.MetaDataControllerApi.get_list_of_data_meta_info,
        "company_id", "data_type", "reporting_period", "show_only_active", "qa_status",
    )
    _accepts(dataland_backend.MetaDataControllerApi.get_contained_data_points, "data_id")
    _accepts(dataland_backend.DataPointControllerApi.get_data_point, "data_point_id")
    _accepts(dataland_backend.LksgDataControllerApi.get_all_company_lksg_data, "company_id", "reporting_period")
    _accepts(dataland_backend.PcafDataControllerApi.get_all_company_pcaf_data, "company_id", "reporting_period")
    portfolio_api = dataland_users.PortfolioControllerApi
    _accepts(portfolio_api.get_all_portfolios_for_current_user)
    _accepts(portfolio_api.get_all_shared_portfolio_names_for_current_user)
    _accepts(portfolio_api.get_enriched_portfolio, "portfolio_id")


@needs_real_clients
def test_generated_models_have_the_fields_that_are_read():
    import dataland_backend
    import dataland_users

    def fields(model):
        return set(model.model_fields)

    assert {"company_id", "company_name", "headquarters", "country_code", "sector", "lei"} <= fields(
        dataland_backend.BasicCompanyInformation
    )
    assert {"data_id", "data_type", "reporting_period", "qa_status", "currently_active", "upload_time"} <= fields(
        dataland_backend.DataMetaInformation
    )
    assert "data_point" in fields(dataland_backend.UploadedDataPoint)
    assert {"portfolio_id", "portfolio_name", "identifiers", "is_monitored", "monitored_frameworks"} <= fields(
        dataland_users.BasePortfolio
    )
    assert {"portfolio_id", "portfolio_name"} <= fields(dataland_users.BasePortfolioName)
    assert {"portfolio_id", "portfolio_name", "entries"} <= fields(dataland_users.EnrichedPortfolio)
    assert {
        "company_id", "company_name", "sector", "country_code",
        "framework_hyphenated_names_to_data_ref", "available_reporting_periods",
    } <= fields(dataland_users.EnrichedPortfolioEntry)


@needs_real_clients
def test_generated_data_sourcing_client_has_what_the_requests_tool_reads():
    data_sourcing = pytest.importorskip("dataland_data_sourcing", reason="optional client not generated")

    _accepts(data_sourcing.EnhancedRequestControllerApi.get_requests_for_requesting_user)
    assert {
        "id", "company_id", "company_name", "data_type", "reporting_period", "state", "request_priority",
        "creation_timestamp", "last_modified_date",
    } <= set(data_sourcing.DataSourcingEnhancedRequest.model_fields)


@needs_real_clients
def test_every_api_call_in_server_utils_exists_in_the_generated_clients():
    """Reads the calls straight from the source, so a typo in a method name cannot slip through."""
    import re
    from pathlib import Path

    source = (Path(__file__).parent.parent / "src" / "server_utils.py").read_text()
    calls = set(re.findall(r"self\.client\.(\w+_api)\.(\w+)", source))
    assert len(calls) >= 12, "the pattern no longer finds the API calls"

    real_client = DatalandClient("https://dataland.com", "token")
    for api_name, method in sorted(calls):
        try:
            api = getattr(real_client, api_name)
        except RuntimeError:
            pytest.skip("optional data sourcing client not generated")
        assert hasattr(api, method), f"{api_name} has no method {method}"


# --- Whoami ----------------------------------------------------------------------------------------------------------

KEYCLOAK_CLAIMS = {
    "sub": "user-123",
    "preferred_username": "alice",
    "name": "Alice Example",
    "email": "alice@example.com",
    "iss": "https://clone.dataland.com/keycloak/realms/datalandsecurity",
    "realm_access": {"roles": ["ROLE_USER", "ROLE_ADMIN", "offline_access"]},
}


def test_whoami_describes_the_caller_from_the_token_claims(monkeypatch):
    monkeypatch.setenv("DATALAND_BASE_URL", "https://clone.dataland.com")
    token = NS(token="SECRET-TOKEN", claims=KEYCLOAK_CLAIMS, expires_at=1_700_000_000)

    result = DatalandMCPUtils.describe_caller(token)

    assert result == {
        "username": "alice",
        "name": "Alice Example",
        "email": "alice@example.com",
        "userId": "user-123",
        "roles": ["ROLE_ADMIN", "ROLE_USER", "offline_access"],
        "tokenIssuer": "https://clone.dataland.com/keycloak/realms/datalandsecurity",
        "tokenExpiresAt": "2023-11-14T22:13:20+00:00",
        "datalandUrl": "https://clone.dataland.com",
    }


def test_whoami_never_leaks_the_token():
    token = NS(token="SECRET-TOKEN", claims=KEYCLOAK_CLAIMS, expires_at=1_700_000_000)

    assert "SECRET-TOKEN" not in str(DatalandMCPUtils.describe_caller(token))


def test_two_users_get_different_answers():
    alice = NS(token="a", claims=KEYCLOAK_CLAIMS, expires_at=1)
    bob_claims = {**KEYCLOAK_CLAIMS, "sub": "user-456", "preferred_username": "bob", "realm_access": {"roles": ["ROLE_USER"]}}
    bob = NS(token="b", claims=bob_claims, expires_at=1)

    assert DatalandMCPUtils.describe_caller(alice)["roles"] != DatalandMCPUtils.describe_caller(bob)["roles"]
    assert DatalandMCPUtils.describe_caller(bob)["username"] == "bob"


@pytest.mark.parametrize("claims", [{}, {"realm_access": None}, {"realm_access": {}}, {"realm_access": {"roles": None}}])
def test_whoami_copes_with_missing_claims(claims):
    result = DatalandMCPUtils.describe_caller(NS(token="t", claims=claims, expires_at=None))

    assert result["roles"] == []
    assert result["username"] is None and result["tokenExpiresAt"] is None


def test_whoami_without_login_says_so():
    with pytest.raises(ValueError, match="Not logged in"):
        DatalandMCPUtils.describe_caller(None)


def test_whoami_tool_reads_the_token_of_the_current_request():
    fn = {t.name: t for t in asyncio.run(DatalandMCPServer().app.get_tools()).values()}["Whoami"].fn

    with patch.object(server, "get_access_token", return_value=NS(token="t", claims=KEYCLOAK_CLAIMS, expires_at=1)):
        assert fn()["username"] == "alice"
    with patch.object(server, "get_access_token", return_value=None):
        assert "Not logged in" in fn()


def test_whoami_is_a_registered_tool_without_parameters():
    tools = asyncio.run(DatalandMCPServer().app.get_tools())

    assert "Whoami" in tools
    assert tools["Whoami"].parameters.get("required", []) == []
    assert len(tools["Whoami"].description) > 60
