"""Tests for the lookups behind the MCP tools (server_utils.py) and for how the tools report results and errors
(server.py)."""

import asyncio
import hashlib
import inspect
import json
import re
import threading
from pathlib import Path
from types import SimpleNamespace as NS
from unittest.mock import MagicMock, patch

import dataland_backend
import dataland_data_sourcing
import dataland_users
import pytest
import urllib3
from dataland_backend.models.data_type_enum import DataTypeEnum
from dataland_backend.models.qa_status import QaStatus
from fastmcp import Client
from fastmcp.exceptions import ToolError

import server
import server_utils
from dataland_client import DatalandClient
from server import REPORT_TOOLS, DatalandMCPServer
from server_utils import DatalandMCPUtils, construct_company_url, describe_caller, log_pseudonym, parse_framework

from .conftest import call_tool, error_text

COMPANY_ID = "6c8e3e6a-1f0e-4a6e-9a3b-2f6a7e0d1c11"
BASF = NS(
    company_id=COMPANY_ID,
    company_name="BASF SE",
    headquarters="Ludwigshafen",
    country_code="DE",
    sector="Chemicals",
    lei="529900PM64WH8AF1E917",
)


def _company(name, company_id="id-x", lei=None, country="DE"):
    return NS(
        company_id=company_id, company_name=name, headquarters="Berlin", country_code=country, sector="Energy", lei=lei
    )


@pytest.fixture
def client():
    """A client whose API objects are mocks; individual tests set the return values they need."""
    fake = MagicMock(name="DatalandClient")
    fake.company_api.get_companies.return_value = [BASF]
    return fake


@pytest.fixture
def utils(client):
    return DatalandMCPUtils(client)


# --- frameworks ------------------------------------------------------------------------------------------------------


@pytest.mark.parametrize("written", ["sfdr", "SFDR", " Sfdr ", "eutaxonomy-financials", "EUTAXONOMY_FINANCIALS"])
def test_framework_names_are_parsed_leniently(written):
    assert isinstance(parse_framework(written), DataTypeEnum)


def test_unknown_framework_error_lists_the_valid_ones():
    with pytest.raises(ToolError) as error:
        parse_framework("esrs")

    assert "esrs" in str(error.value)
    assert "sfdr" in str(error.value) and "lksg" in str(error.value) and "pcaf" in str(error.value)


# --- resolving the company -------------------------------------------------------------------------------------------


def test_exact_name_wins_over_other_matches(utils, client):
    client.company_api.get_companies.return_value = [
        _company("BASF Coatings GmbH", "id-1"),
        _company("BASF SE", "id-2"),
    ]

    assert utils.find_company("basf se").company_id == "id-2"


def test_exact_lei_wins(utils, client):
    client.company_api.get_companies.return_value = [_company("A", "id-1"), _company("B", "id-2", lei="LEI123")]

    assert utils.find_company("lei123").company_name == "B"


def test_single_search_result_is_used(utils, client):
    client.company_api.get_companies.return_value = [_company("BASF Coatings GmbH", "id-1")]

    company = utils.find_company("BASF Coat")

    assert (company.company_id, company.company_name) == ("id-1", "BASF Coatings GmbH")


def test_ambiguous_name_lists_the_candidates_instead_of_picking_the_first(utils, client):
    client.company_api.get_companies.return_value = [
        _company("BASF Coatings GmbH", "id-1"),
        _company("BASF SE", "id-2"),
    ]

    with pytest.raises(ToolError) as error:
        utils.find_company("BASF")

    message = str(error.value)
    assert "BASF Coatings GmbH (id id-1, DE)" in message and "BASF SE (id id-2, DE)" in message
    assert "exact company name or the company id" in message


def test_two_companies_with_the_same_name_are_ambiguous(utils, client):
    client.company_api.get_companies.return_value = [
        _company("Acme AG", "id-1", country="DE"),
        _company("Acme AG", "id-2", country="CH"),
    ]

    with pytest.raises(ToolError, match=r"id-1.*id-2"):
        utils.find_company("Acme AG")


def test_company_id_is_used_directly(utils, client):
    client.company_api.get_company_info.return_value = NS(company_name="BASF SE")

    company = utils.find_company(COMPANY_ID)

    assert (company.company_id, company.company_name) == (COMPANY_ID, "BASF SE")
    client.company_api.get_companies.assert_not_called()


def test_unknown_company_says_so(utils, client):
    client.company_api.get_companies.return_value = []

    with pytest.raises(ToolError, match=r"No company found for 'Nope'.*Search_Companies"):
        utils.find_company("Nope")


def test_too_short_company_name_is_rejected_before_calling_dataland(utils, client):
    with pytest.raises(ToolError, match="at least 3 characters"):
        utils.find_company(" X ")

    client.company_api.get_companies.assert_not_called()


# --- available reports -----------------------------------------------------------------------------------------------


def test_available_reports_name_the_company_and_list_each_report_once(utils, client):
    client.meta_api.get_list_of_data_meta_info.return_value = [
        NS(data_type=DataTypeEnum.SFDR, reporting_period="2024"),
        NS(data_type=DataTypeEnum.SFDR, reporting_period="2023"),
        NS(data_type=DataTypeEnum.LKSG, reporting_period="2024"),
        NS(data_type=DataTypeEnum.SFDR, reporting_period="2024"),
    ]

    result = utils.get_available_company_reports("BASF SE")

    assert result["companyName"] == "BASF SE" and result["companyId"] == COMPANY_ID
    assert result["availableReports"] == [
        {"framework": "lksg", "reportingPeriod": "2024"},
        {"framework": "sfdr", "reportingPeriod": "2023"},
        {"framework": "sfdr", "reportingPeriod": "2024"},
    ]
    kwargs = client.meta_api.get_list_of_data_meta_info.call_args.kwargs
    assert kwargs == {"company_id": COMPANY_ID, "show_only_active": True, "qa_status": QaStatus.ACCEPTED}


def test_company_without_data_says_so(utils, client):
    client.meta_api.get_list_of_data_meta_info.return_value = []

    with pytest.raises(ToolError, match="no accepted data for BASF SE"):
        utils.get_available_company_reports("BASF SE")


# --- reports ---------------------------------------------------------------------------------------------------------

REPORT_APIS = {
    DataTypeEnum.SFDR: ("sfdr_api", "get_all_company_sfdr_data"),
    DataTypeEnum.EUTAXONOMY_MINUS_FINANCIALS: ("eu_taxonomy_fin_api", "get_all_company_eutaxonomy_financials_data"),
    DataTypeEnum.EUTAXONOMY_MINUS_NON_MINUS_FINANCIALS: (
        "eu_taxonomy_nf_api",
        "get_all_company_eutaxonomy_non_financials_data",
    ),
    DataTypeEnum.NUCLEAR_MINUS_AND_MINUS_GAS: ("eu_taxonomy_nuclear_gas_api", "get_all_company_nuclear_and_gas_data"),
    DataTypeEnum.LKSG: ("lksg_api", "get_all_company_lksg_data"),
    DataTypeEnum.PCAF: ("pcaf_api", "get_all_company_pcaf_data"),
}


@pytest.mark.parametrize("data_type", list(REPORT_APIS))
def test_every_report_is_retrieved_for_the_resolved_company(utils, client, data_type):
    api, method = REPORT_APIS[data_type]
    getattr(getattr(client, api), method).return_value = [NS(to_dict=lambda: {"data": {"x": 1}})]

    result = utils.get_report_data("BASF SE", " 2024 ", data_type)

    getattr(getattr(client, api), method).assert_called_once_with(company_id=COMPANY_ID, reporting_period="2024")
    assert result["companyName"] == "BASF SE"
    assert result["framework"] == data_type.value and result["reportingPeriod"] == "2024"
    assert result["reportData"] == [{"data": {"x": 1}}]
    assert result["dataUrl"] == (
        f"https://dataland.com/companies/{COMPANY_ID}/frameworks/{data_type.value}/reportingPeriods/2024"
    )


def test_report_drops_empty_fields_of_the_generated_models(utils, client):
    dataset = dataland_backend.CompanyAssociatedDataSfdrData.model_construct(
        company_id=COMPANY_ID, reporting_period="2024", data=None
    )
    client.sfdr_api.get_all_company_sfdr_data.return_value = [dataset]

    result = utils.get_report_data("BASF SE", "2024", DataTypeEnum.SFDR)

    assert "data" not in result["reportData"][0]
    assert None not in result["reportData"][0].values()


def test_missing_report_points_to_the_available_reports(utils, client):
    client.sfdr_api.get_all_company_sfdr_data.return_value = []

    with pytest.raises(ToolError, match=r"no sfdr data for BASF SE and the reporting period 2019.*Company_Available"):
        utils.get_report_data("BASF SE", "2019", DataTypeEnum.SFDR)


def test_too_large_report_is_refused_with_a_way_out(utils, client, monkeypatch):
    monkeypatch.setattr(server_utils, "MAX_REPORT_CHARACTERS", 1000)
    client.sfdr_api.get_all_company_sfdr_data.return_value = [{"data": "x" * 2000}]

    with pytest.raises(ToolError) as error:
        utils.get_report_data("BASF SE", "2024", DataTypeEnum.SFDR)

    assert "too large" in str(error.value) and "Get_Datapoint" in str(error.value)
    assert f"https://dataland.com/companies/{COMPANY_ID}/frameworks/sfdr/reportingPeriods/2024" in str(error.value)


# --- Search_Companies ------------------------------------------------------------------------------------------------


def test_search_returns_all_matches_with_links(utils, client):
    client.company_api.get_companies.return_value = [_company("Company 1", "id-1"), _company("Company 2", "id-2")]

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
    utils.search_companies("xyz", limit=asked)

    assert client.company_api.get_companies.call_args.kwargs["chunk_size"] == sent


def test_search_without_filters_sends_no_filters(utils, client):
    utils.search_companies("xyz")

    kwargs = client.company_api.get_companies.call_args.kwargs
    assert kwargs["country_codes"] is None and kwargs["sectors"] is None and kwargs["data_types"] is None


def test_search_without_result_raises(utils, client):
    client.company_api.get_companies.return_value = []

    with pytest.raises(ToolError, match="No company found"):
        utils.search_companies("nothing")


def test_search_with_unknown_framework_raises_before_calling_the_backend(utils, client):
    with pytest.raises(ToolError, match="Unknown framework"):
        utils.search_companies("xyz", framework="nope")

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
    assert result["companyName"] == "BASF SE"
    datapoints.datapoint_api.get_data_point.assert_not_called()


def test_datapoint_is_returned_parsed_and_case_insensitive(utils, datapoints):
    result = utils.get_datapoint("BASF SE", "sfdr", "2024", "EXTENDEDENUMSCOPE1GHGEMISSIONS")

    assert result["dataPointType"] == "extendedEnumScope1GhgEmissions"
    assert result["dataPoint"] == {"value": 12.5, "quality": "Audited"}
    assert result["companyName"] == "BASF SE"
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
    with pytest.raises(ToolError, match="Did you mean: extendedDecimalScope2GhgEmissions"):
        utils.get_datapoint("BASF SE", "sfdr", "2024", "scope2")


def test_datapoint_without_dataset_raises(utils, datapoints):
    datapoints.meta_api.get_list_of_data_meta_info.return_value = []

    with pytest.raises(ToolError, match="no sfdr dataset for BASF SE"):
        utils.get_datapoint("BASF SE", "sfdr", "2024")


def test_dataset_that_is_not_stored_as_datapoints_says_so(utils, datapoints):
    datapoints.meta_api.get_contained_data_points.return_value = {}

    with pytest.raises(ToolError, match="not stored as individual data points"):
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
    with pytest.raises(ToolError, match="Available portfolios: Banks, Colleague's list, Energy"):
        utils.get_portfolio_companies("Nope")

    portfolios.portfolio_api.get_enriched_portfolio.assert_not_called()


def test_ambiguous_portfolio_name_asks_for_the_id(utils, portfolios):
    portfolios.portfolio_api.get_all_shared_portfolio_names_for_current_user.return_value = [
        NS(portfolio_id="p-9", portfolio_name="energy")
    ]

    with pytest.raises(ToolError, match="p-1, p-9"):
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

    with pytest.raises(ToolError, match="No data requests found"):
        utils.list_data_requests()


def test_no_request_in_the_state_names_the_state(utils, requests_):
    with pytest.raises(ToolError, match="in state 'Withdrawn'"):
        utils.list_data_requests(state="Withdrawn")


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

    assert result["companyName"] == "BASF SE"
    assert [(r["framework"], r["reportingPeriod"], r["qaStatus"], r["isActive"]) for r in result["datasets"]] == [
        ("lksg", "2024", "Rejected", False),
        ("sfdr", "2023", "Accepted", True),
        ("sfdr", "2024", "Pending", False),
    ]


def test_status_does_not_filter_on_qa_status_or_activity(utils, client):
    client.meta_api.get_list_of_data_meta_info.return_value = [_dataset("sfdr", "2024", "Pending", False)]

    utils.get_dataset_status("BASF SE")

    assert client.meta_api.get_list_of_data_meta_info.call_args.kwargs == {"company_id": COMPANY_ID}


def test_status_without_datasets_raises(utils, client):
    client.meta_api.get_list_of_data_meta_info.return_value = []

    with pytest.raises(ToolError, match="No datasets of BASF SE are visible to you"):
        utils.get_dataset_status("BASF SE")


def test_company_links_follow_the_configured_environment(monkeypatch):
    monkeypatch.setenv("DATALAND_BASE_URL", "https://clone.dataland.com")

    assert construct_company_url("abc") == "https://clone.dataland.com/companies/abc"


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

    assert describe_caller(token) == {
        "username": "alice",
        "name": "Alice Example",
        "email": "alice@example.com",
        "userId": "user-123",
        "roles": ["ROLE_ADMIN", "ROLE_USER", "offline_access"],
        "tokenIssuer": "https://clone.dataland.com/keycloak/realms/datalandsecurity",
        "tokenExpiresAt": "2023-11-14T22:13:20+00:00",
        "datalandUrl": "https://clone.dataland.com",
        "logPseudonym": log_pseudonym(token),
    }


# --- log pseudonyms --------------------------------------------------------------------------------------------------


def _token_of(subject):
    return NS(token="t", claims={"sub": subject}, expires_at=None)


def test_log_pseudonym_is_stable_per_user_and_differs_between_users(monkeypatch):
    monkeypatch.setenv("MCP_JWT_SIGNING_KEY", "k" * 40)

    alice = log_pseudonym(_token_of("alice-id"))

    assert re.fullmatch(r"u-[0-9a-f]{16}", alice)
    assert log_pseudonym(_token_of("alice-id")) == alice
    assert log_pseudonym(_token_of("bob-id")) != alice


def test_log_pseudonym_cannot_be_computed_from_the_user_id_alone(monkeypatch):
    """Whoever knows all user ids (e.g. from Keycloak) but not the key cannot map the logs to users."""
    subject = "8f0c1b3e-1111-4222-8333-944455556666"
    monkeypatch.setenv("MCP_JWT_SIGNING_KEY", "k" * 40)
    with_key = log_pseudonym(_token_of(subject))
    server_utils._pseudonym_key.cache_clear()
    monkeypatch.setenv("MCP_JWT_SIGNING_KEY", "other" * 8)

    assert log_pseudonym(_token_of(subject)) != with_key
    assert with_key[2:] not in hashlib.sha256(subject.encode()).hexdigest()


@pytest.mark.parametrize(("token", "expected"), [(None, "local"), (NS(token="t", claims={}), "unknown")])
def test_log_pseudonym_without_user(token, expected):
    assert log_pseudonym(token) == expected


def test_whoami_never_leaks_the_token():
    token = NS(token="SECRET-TOKEN", claims=KEYCLOAK_CLAIMS, expires_at=1_700_000_000)

    assert "SECRET-TOKEN" not in str(describe_caller(token))


@pytest.mark.parametrize(
    "claims", [{}, {"realm_access": None}, {"realm_access": {}}, {"realm_access": {"roles": None}}]
)
def test_whoami_copes_with_missing_claims(claims):
    result = describe_caller(NS(token="t", claims=claims, expires_at=None))

    assert result["roles"] == []
    assert result["username"] is None and result["tokenExpiresAt"] is None


def test_whoami_in_local_mode_says_that_nobody_is_logged_in():
    result = call_tool(DatalandMCPServer(fallback_client=DatalandClient("https://dataland.com", "key")), "Whoami")

    assert "Not logged in" in error_text(result)


# --- the MCP tools: registration ------------------------------------------------------------------------------------


def _tools():
    return asyncio.run(DatalandMCPServer().app.get_tools())


def test_every_tool_has_a_description_the_model_can_work_with():
    for name, tool in _tools().items():
        assert len(tool.description) > 80, name
        assert "Exception" not in tool.description, name
        assert tool.annotations.readOnlyHint is True, name


@pytest.mark.parametrize("report", REPORT_TOOLS, ids=lambda report: report.name)
def test_report_tool_descriptions_describe_their_own_framework(report):
    description = _tools()[report.name].description

    other_frameworks = {"SFDR", "LkSG", "PCAF"} - {
        word for word in ("SFDR", "LkSG", "PCAF") if word in report.framework
    }
    assert not any(word in description for word in other_frameworks), description


@pytest.mark.parametrize(
    ("tool", "required"),
    [
        ("Company_Available_Reports", ["company_name"]),
        *[(report.name, ["company_name", "reporting_period"]) for report in REPORT_TOOLS],
        ("Search_Companies", ["search_string"]),
        ("Get_Datapoint", ["company_name", "framework", "reporting_period"]),
        ("Get_Portfolio_Companies", ["portfolio"]),
        ("Dataset_QA_Status", ["company_name"]),
        ("List_My_Portfolios", []),
        ("My_Data_Requests", []),
        ("Whoami", []),
    ],
)
def test_tool_parameters(tool, required):
    parameters = _tools()[tool].parameters

    assert sorted(parameters.get("required", [])) == sorted(required)
    for name, schema in parameters.get("properties", {}).items():
        assert schema.get("description"), f"{tool}.{name} has no description"


# --- the MCP tools: results and errors ------------------------------------------------------------------------------


@pytest.fixture
def local_server():
    return DatalandMCPServer(fallback_client=DatalandClient("https://dataland.com", "api-key"))


def _with_lookup(method: str, **behaviour):
    """Replaces the lookups of the tools by a mock whose `method` behaves as given."""
    utils = MagicMock()
    getattr(utils, method).configure_mock(**behaviour)
    return patch.object(server, "DatalandMCPUtils", return_value=utils)


@pytest.mark.parametrize(
    ("tool", "arguments", "method"),
    [
        ("Company_Available_Reports", {"company_name": "BASF SE"}, "get_available_company_reports"),
        *[
            (report.name, {"company_name": "BASF SE", "reporting_period": "2024"}, "get_report_data")
            for report in REPORT_TOOLS
        ],
        ("Search_Companies", {"search_string": "BASF"}, "search_companies"),
        ("Get_Datapoint", {"company_name": "BASF", "framework": "sfdr", "reporting_period": "2024"}, "get_datapoint"),
        ("List_My_Portfolios", {}, "list_portfolios"),
        ("Get_Portfolio_Companies", {"portfolio": "Energy"}, "get_portfolio_companies"),
        ("My_Data_Requests", {}, "list_data_requests"),
        ("Dataset_QA_Status", {"company_name": "BASF"}, "get_dataset_status"),
    ],
)
def test_tools_return_the_result_of_their_lookup_or_an_error_result(local_server, tool, arguments, method):
    result_value = (
        {"companyName": "BASF SE"}
        if method not in {"search_companies", "list_portfolios", "list_data_requests"}
        else [{"companyName": "BASF SE"}]
    )
    with _with_lookup(method, return_value=result_value):
        result = call_tool(local_server, tool, arguments)
    assert not result.is_error
    assert "BASF SE" in result.content[0].text

    with _with_lookup(method, side_effect=ToolError("nothing found")):
        result = call_tool(local_server, tool, arguments)
    assert error_text(result) == "nothing found"


@pytest.mark.parametrize("report", REPORT_TOOLS, ids=lambda report: report.name)
def test_report_tools_ask_for_their_own_framework(local_server, report):
    with _with_lookup("get_report_data", return_value={}) as utils_class:
        call_tool(local_server, report.name, {"company_name": "BASF SE", "reporting_period": "2024"})

    utils_class.return_value.get_report_data.assert_called_once_with("BASF SE", "2024", report.data_type)


def _api_exception(package, status, reason, body):
    error = package.ApiException(status=status, reason=reason, body=body)
    error.headers = {"Set-Cookie": "SESSION=secret", "X-Internal": "trace-123"}
    return error


@pytest.mark.parametrize(
    ("status", "reason", "body", "expected"),
    [
        (
            404,
            "Not Found",
            '{"errors":[{"summary":"x","message":"Company abc not found."}]}',
            "Dataland did not find the requested data (404 Not Found). Company abc not found.",
        ),
        (403, "Forbidden", "", "You are not allowed to access this data on Dataland (403 Forbidden)."),
        (
            401,
            "Unauthorized",
            '{"errors":[{"message":"token expired"}]}',
            "Dataland did not accept the login (401 Unauthorized). Reconnect the Dataland connector and try again.",
        ),
        (400, "Bad Request", "not json", "Dataland rejected the request (400 Bad Request)."),
        (
            503,
            "Service Unavailable",
            "<html>stack trace</html>",
            "Dataland had an internal error (503). Try again later.",
        ),
    ],
)
def test_dataland_api_errors_become_short_error_results(local_server, status, reason, body, expected):
    for package in (dataland_backend, dataland_users, dataland_data_sourcing):
        with _with_lookup("list_portfolios", side_effect=_api_exception(package, status, reason, body)):
            result = call_tool(local_server, "List_My_Portfolios")

        message = error_text(result)
        assert message == expected
        assert "secret" not in message and "trace-123" not in message and "stack trace" not in message


def test_unreachable_dataland_is_reported_as_such(local_server):
    with _with_lookup("list_portfolios", side_effect=urllib3.exceptions.MaxRetryError(None, "/", "refused")):
        result = call_tool(local_server, "List_My_Portfolios")

    assert error_text(result) == "Dataland cannot be reached right now. Try again later."


def test_details_of_unexpected_errors_are_not_shown_to_the_model(local_server, caplog):
    with _with_lookup("list_portfolios", side_effect=KeyError("internal detail")):
        result = call_tool(local_server, "List_My_Portfolios")

    assert "internal detail" not in error_text(result)
    assert "List_My_Portfolios" in error_text(result)
    assert "internal detail" in caplog.text  # but they are logged


def test_every_tool_call_is_logged(local_server, caplog):
    caplog.set_level("INFO", logger="dataland_mcp.tools")

    with _with_lookup("list_portfolios", return_value=[]):
        call_tool(local_server, "List_My_Portfolios")
    with _with_lookup("list_portfolios", side_effect=ToolError("none")):
        call_tool(local_server, "List_My_Portfolios")

    assert re.search(r"tool=List_My_Portfolios user=local outcome=ok duration_ms=\d+", caplog.text)
    assert "tool=List_My_Portfolios user=local outcome=rejected" in caplog.text


def test_blocking_lookups_of_different_calls_run_concurrently(local_server):
    """Calls to Dataland block; they must not block the server (and thereby all other users)."""
    both_running = threading.Barrier(2, timeout=5)

    def lookup():
        both_running.wait()  # fails with BrokenBarrierError if the second call cannot start meanwhile
        return []

    async def two_calls():
        async with Client(local_server.app) as client:
            return await asyncio.gather(
                client.call_tool("List_My_Portfolios", {}, raise_on_error=False),
                client.call_tool("List_My_Portfolios", {}, raise_on_error=False),
            )

    with _with_lookup("list_portfolios", side_effect=lookup):
        results = asyncio.run(two_calls())

    assert not any(result.is_error for result in results)


# --- the generated clients really provide what the lookups call ---------------------------------------------------


def _accepts(callable_, *names):
    parameters = inspect.signature(callable_).parameters
    missing = [name for name in names if name not in parameters]
    assert not missing, f"{callable_.__qualname__} has no parameter(s) {missing}"


def test_generated_apis_have_the_methods_and_parameters_that_are_used():
    company_api = dataland_backend.CompanyDataControllerApi
    _accepts(
        company_api.get_companies,
        "search_string",
        "country_codes",
        "sectors",
        "data_types",
        "chunk_size",
        "chunk_index",
    )
    _accepts(company_api.get_company_info, "company_id")
    _accepts(
        dataland_backend.MetaDataControllerApi.get_list_of_data_meta_info,
        "company_id",
        "data_type",
        "reporting_period",
        "show_only_active",
        "qa_status",
    )
    _accepts(dataland_backend.MetaDataControllerApi.get_contained_data_points, "data_id")
    _accepts(dataland_backend.DataPointControllerApi.get_data_point, "data_point_id")
    for api, method in REPORT_APIS.values():
        _accepts(
            getattr(getattr(DatalandClient("https://dataland.com", "t"), api), method), "company_id", "reporting_period"
        )
    portfolio_api = dataland_users.PortfolioControllerApi
    _accepts(portfolio_api.get_all_portfolios_for_current_user)
    _accepts(portfolio_api.get_all_shared_portfolio_names_for_current_user)
    _accepts(portfolio_api.get_enriched_portfolio, "portfolio_id")
    _accepts(dataland_data_sourcing.EnhancedRequestControllerApi.get_requests_for_requesting_user)


def test_generated_models_have_the_fields_that_are_read():
    def fields(model):
        return set(model.model_fields)

    assert {"company_id", "company_name", "headquarters", "country_code", "sector", "lei"} <= fields(
        dataland_backend.BasicCompanyInformation
    )
    assert "company_name" in fields(dataland_backend.CompanyInformation)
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
        "company_id",
        "company_name",
        "sector",
        "country_code",
        "framework_hyphenated_names_to_data_ref",
        "available_reporting_periods",
    } <= fields(dataland_users.EnrichedPortfolioEntry)
    assert {
        "id",
        "company_id",
        "company_name",
        "data_type",
        "reporting_period",
        "state",
        "request_priority",
        "creation_timestamp",
        "last_modified_date",
    } <= fields(dataland_data_sourcing.DataSourcingEnhancedRequest)


def test_every_api_call_in_server_utils_exists_in_the_generated_clients():
    """Reads the calls straight from the source, so a typo in a method name cannot slip through."""
    source = (Path(__file__).parent.parent / "src" / "server_utils.py").read_text()
    calls = set(re.findall(r"self\.client\.(\w+_api)\.(\w+)", source))
    assert len(calls) >= 14, "the pattern no longer finds the API calls"

    real_client = DatalandClient("https://dataland.com", "token")
    for api_name, method in sorted(calls):
        assert hasattr(getattr(real_client, api_name), method), f"{api_name} has no method {method}"


def test_reports_of_the_generated_clients_are_serialized_without_empty_fields():
    dataset = dataland_backend.DataAndMetaInformationSfdrData.model_construct(
        meta_info=None, data=dataland_backend.SfdrData.model_construct()
    )

    assert json.dumps(server_utils._as_json_data([dataset])) == '[{"data": {}}]'
