"""The lookups behind the MCP tools. They all run with the client of the calling user, i.e. their results depend on the
user's permissions on Dataland.

Errors meant for the model (company not found, ambiguous name, ...) are raised as ToolError with a message that tells
the model what to do next.
"""

from __future__ import annotations

import functools
import hashlib
import hmac
import json
import os
import re
import secrets
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

from dataland_backend.models.data_type_enum import DataTypeEnum
from dataland_backend.models.qa_status import QaStatus
from fastmcp.exceptions import ToolError

from dataland_client import DatalandClient, get_dataland_base_url

#: Maximum size of a report returned as a whole (characters of JSON, roughly 3-4 characters per token)
MAX_REPORT_CHARACTERS = 150_000
#: Maximum number of companies Search_Companies returns
MAX_SEARCH_RESULTS = 50
#: Number of search results looked at to resolve a company name
COMPANY_CANDIDATES = 10
#: Minimum length of a search string (enforced by the Dataland backend)
MIN_SEARCH_LENGTH = 3

_UUID = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$", re.IGNORECASE)


@dataclass(frozen=True)
class Company:
    """A company as resolved from the name (or id) the model passed."""

    company_id: str
    company_name: str

    def as_dict(self) -> dict[str, str]:
        return {
            "companyId": self.company_id,
            "companyName": self.company_name,
            "companyUrl": construct_company_url(self.company_id),
        }


def construct_company_url(company_id: str) -> str:
    """Link to the company page on Dataland."""
    return f"{get_dataland_base_url()}/companies/{company_id}"


def construct_data_url(company_id: str, reporting_period: str, data_type: DataTypeEnum) -> str:
    """Link to a dataset on the Dataland website; to be cited as the source of the data."""
    return (
        f"{get_dataland_base_url()}/companies/{company_id}/frameworks/{data_type.value}"
        f"/reportingPeriods/{reporting_period}"
    )


def parse_framework(framework: str) -> DataTypeEnum:
    """Converts a framework name as written by a user or a model into a DataTypeEnum.

    :param framework: e.g. "sfdr", "eutaxonomy-financials", "lksg" (case-insensitive, "_" instead of "-" is accepted)
    :raises ToolError: If the framework is unknown. The message lists the valid values.
    """
    normalized = (framework or "").strip().lower().replace("_", "-")
    for data_type in DataTypeEnum:
        if data_type.value == normalized:
            return data_type
    valid = ", ".join(sorted(data_type.value for data_type in DataTypeEnum))
    raise ToolError(f"Unknown framework '{framework}'. Valid frameworks are: {valid}")


def _normalize_name(name: str | None) -> str:
    return " ".join((name or "").casefold().split())


def _enum_value(value: Any) -> Any:
    return getattr(value, "value", value)


def _iso_time(epoch_milliseconds: int | None) -> str | None:
    if epoch_milliseconds is None:
        return None
    return datetime.fromtimestamp(epoch_milliseconds / 1000, tz=UTC).isoformat()


def _as_json_data(value: Any) -> Any:
    """Generated models as plain JSON data, without the (many) empty fields."""
    if isinstance(value, list):
        return [_as_json_data(item) for item in value]
    to_dict = getattr(value, "to_dict", None)
    return to_dict() if callable(to_dict) else value


@functools.cache
def _pseudonym_key() -> bytes:
    """Key of the log pseudonyms, derived from MCP_JWT_SIGNING_KEY (random per process if that is not set)."""
    secret = os.getenv("MCP_JWT_SIGNING_KEY") or secrets.token_hex(32)
    return hmac.new(secret.encode(), b"dataland-mcp log pseudonyms", hashlib.sha256).digest()


def log_pseudonym(access_token: Any) -> str:
    """How the caller appears in the logs: a keyed hash of the Keycloak user id instead of the id itself.

    The same user always gets the same pseudonym (as long as MCP_JWT_SIGNING_KEY is not changed), so the logs of one
    user can still be followed. Without the key, the pseudonym cannot be linked to a Dataland account, not even by
    someone who knows all user ids. Users can look up their own pseudonym with the Whoami tool, e.g. for support.

    :return: "local" in stdio mode (no user token), otherwise "u-" plus 16 hex characters.
    """
    if access_token is None:
        return "local"
    subject = (getattr(access_token, "claims", None) or {}).get("sub")
    if not subject:
        return "unknown"
    return "u-" + hmac.new(_pseudonym_key(), str(subject).encode(), hashlib.sha256).hexdigest()[:16]


def describe_caller(access_token: Any) -> dict[str, Any]:
    """Describes the logged-in user from the claims of the verified Keycloak access token.

    The token itself is never part of the result.

    :param access_token: The verified access token of the current request, or None if there is none.
    :raises ToolError: If there is no access token (local stdio mode with a shared API key).
    """
    if access_token is None:
        raise ToolError(
            "Not logged in: this request has no user token (the server runs in local mode with a shared API key)."
        )
    claims = getattr(access_token, "claims", None) or {}
    realm_access = claims.get("realm_access")
    roles = (realm_access.get("roles") if isinstance(realm_access, dict) else None) or []
    expires_at = getattr(access_token, "expires_at", None) or claims.get("exp")
    return {
        "username": claims.get("preferred_username"),
        "name": claims.get("name"),
        "email": claims.get("email"),
        "userId": claims.get("sub"),
        "roles": sorted(role for role in roles if isinstance(role, str)),
        "tokenIssuer": claims.get("iss"),
        "tokenExpiresAt": datetime.fromtimestamp(int(expires_at), tz=UTC).isoformat() if expires_at else None,
        "datalandUrl": get_dataland_base_url(),
        # How this user's tool calls appear in the server logs (for support)
        "logPseudonym": log_pseudonym(access_token),
    }


class DatalandMCPUtils:
    """The lookups of the tools, executed with the Dataland client of the calling user."""

    def __init__(self, client: DatalandClient):
        self.client = client

    def _report_getter(self, data_type: DataTypeEnum) -> Callable[..., Any]:
        getters: dict[DataTypeEnum, Callable[[], Callable[..., Any]]] = {
            DataTypeEnum.SFDR: lambda: self.client.sfdr_api.get_all_company_sfdr_data,
            DataTypeEnum.EUTAXONOMY_MINUS_FINANCIALS: (
                lambda: self.client.eu_taxonomy_fin_api.get_all_company_eutaxonomy_financials_data
            ),
            DataTypeEnum.EUTAXONOMY_MINUS_NON_MINUS_FINANCIALS: (
                lambda: self.client.eu_taxonomy_nf_api.get_all_company_eutaxonomy_non_financials_data
            ),
            DataTypeEnum.NUCLEAR_MINUS_AND_MINUS_GAS: (
                lambda: self.client.eu_taxonomy_nuclear_gas_api.get_all_company_nuclear_and_gas_data
            ),
            DataTypeEnum.LKSG: lambda: self.client.lksg_api.get_all_company_lksg_data,
            DataTypeEnum.PCAF: lambda: self.client.pcaf_api.get_all_company_pcaf_data,
        }
        if data_type not in getters:
            raise ToolError(f"Reports of the framework '{data_type.value}' are not supported by this server.")
        return getters[data_type]()

    # --- companies -------------------------------------------------------------------------------------------------

    def find_company(self, company: str) -> Company:
        """Resolves a company name, LEI or Dataland company id to exactly one company.

        Exact matches (case-insensitive) of the name or the LEI win. If the search finds exactly one company, it is
        used. Otherwise the candidates are listed, so the model can ask the user or call again with the exact name.

        :raises ToolError: If no company or more than one company matches.
        """
        wanted = (company or "").strip()
        if _UUID.match(wanted):
            info = self.client.company_api.get_company_info(company_id=wanted)
            return Company(company_id=wanted, company_name=info.company_name)
        if len(wanted) < MIN_SEARCH_LENGTH:
            raise ToolError(f"The company name must have at least {MIN_SEARCH_LENGTH} characters.")

        candidates = self.client.company_api.get_companies(
            search_string=wanted, chunk_size=COMPANY_CANDIDATES, chunk_index=0
        )
        if not candidates:
            raise ToolError(
                f"No company found for '{wanted}' on Dataland. Check the spelling or use Search_Companies with a "
                "part of the name."
            )
        normalized = _normalize_name(wanted)
        exact = [
            candidate
            for candidate in candidates
            if _normalize_name(candidate.company_name) == normalized or _normalize_name(candidate.lei) == normalized
        ]
        matches = exact or candidates
        if len(matches) == 1:
            return Company(company_id=matches[0].company_id, company_name=matches[0].company_name)

        listed = "; ".join(
            f"{candidate.company_name} (id {candidate.company_id}, {candidate.country_code})" for candidate in matches
        )
        raise ToolError(
            f"'{wanted}' matches more than one company on Dataland: {listed}. Ask the user which one is meant, or call "
            "the tool again with the exact company name or the company id."
        )

    def search_companies(
        self,
        search_string: str,
        country_code: str | None = None,
        sector: str | None = None,
        framework: str | None = None,
        limit: int = 10,
    ) -> list[dict[str, Any]]:
        """Searches companies by name, LEI or other identifier and returns all matches (not just the first one).

        :raises ToolError: If nothing was found.
        """
        if len((search_string or "").strip()) < MIN_SEARCH_LENGTH:
            raise ToolError(f"The search string must have at least {MIN_SEARCH_LENGTH} characters.")
        limit = max(1, min(int(limit), MAX_SEARCH_RESULTS))
        data_types = [parse_framework(framework)] if framework else None
        companies = self.client.company_api.get_companies(
            search_string=search_string.strip(),
            country_codes=[country_code.strip().upper()] if country_code else None,
            sectors=[sector] if sector else None,
            data_types=data_types,
            chunk_size=limit,
            chunk_index=0,
        )
        if not companies:
            raise ToolError(f"No company found for '{search_string}' with the given filters on Dataland.")
        return [
            {
                "companyId": company.company_id,
                "companyName": company.company_name,
                "headquarters": company.headquarters,
                "countryCode": company.country_code,
                "sector": company.sector,
                "lei": company.lei,
                "companyUrl": construct_company_url(company.company_id),
            }
            for company in companies
        ]

    # --- reports ---------------------------------------------------------------------------------------------------

    def get_available_company_reports(self, company_name: str) -> dict[str, Any]:
        """Lists the frameworks and reporting periods with active, accepted data of a company.

        :raises ToolError: If the company is not found or has no data.
        """
        company = self.find_company(company_name)
        meta_data = self.client.meta_api.get_list_of_data_meta_info(
            company_id=company.company_id, show_only_active=True, qa_status=QaStatus.ACCEPTED
        )
        if not meta_data:
            raise ToolError(f"There is no accepted data for {company.company_name} on Dataland.")
        reports = sorted(
            {(_enum_value(report.data_type), report.reporting_period) for report in meta_data},
            key=lambda report: (report[0], report[1]),
        )
        return {
            **company.as_dict(),
            "availableReports": [
                {"framework": framework, "reportingPeriod": reporting_period} for framework, reporting_period in reports
            ],
        }

    def get_report_data(self, company_name: str, reporting_period: str, data_type: DataTypeEnum) -> dict[str, Any]:
        """The active, accepted dataset of a company for one framework and reporting period.

        :raises ToolError: If the company or the report is not found, or the report is too large to return.
        """
        company = self.find_company(company_name)
        reporting_period = (reporting_period or "").strip()
        report_data = self._report_getter(data_type)(company_id=company.company_id, reporting_period=reporting_period)
        if not report_data:
            raise ToolError(
                f"There is no {data_type.value} data for {company.company_name} and the reporting period "
                f"{reporting_period} on Dataland. Use Company_Available_Reports to see which reports exist."
            )
        data_url = construct_data_url(company.company_id, reporting_period, data_type)
        result = {
            **company.as_dict(),
            "framework": data_type.value,
            "reportingPeriod": reporting_period,
            "dataUrl": data_url,
            "reportData": _as_json_data(report_data),
        }
        size = len(json.dumps(result, default=str))
        if size > MAX_REPORT_CHARACTERS:
            raise ToolError(
                f"The {data_type.value} report of {company.company_name} for {reporting_period} is too large to be "
                f"returned as a whole ({size} characters). Use Get_Datapoint to retrieve single KPIs, or refer the "
                f"user to {data_url}"
            )
        return result

    def get_datapoint(
        self, company_name: str, framework: str, reporting_period: str, data_point_type: str | None = None
    ) -> dict[str, Any]:
        """A single data point (one KPI) of a dataset. Without data_point_type the available types are listed.

        :raises ToolError: If the company, the dataset or the data point does not exist.
        """
        data_type = parse_framework(framework)
        company = self.find_company(company_name)
        reporting_period = (reporting_period or "").strip()
        datasets = self.client.meta_api.get_list_of_data_meta_info(
            company_id=company.company_id,
            data_type=data_type,
            reporting_period=reporting_period,
            show_only_active=True,
            qa_status=QaStatus.ACCEPTED,
        )
        if not datasets:
            raise ToolError(
                f"There is no {data_type.value} dataset for {company.company_name} and the reporting period "
                f"{reporting_period} on Dataland."
            )
        data_url = construct_data_url(company.company_id, reporting_period, data_type)
        contained = self.client.meta_api.get_contained_data_points(data_id=datasets[0].data_id)
        if not contained:
            raise ToolError(
                f"The {data_type.value} dataset of {company.company_name} for {reporting_period} is not stored as "
                "individual data points. Use the report tool of the framework to retrieve it as a whole."
            )

        base = {**company.as_dict(), "framework": data_type.value, "reportingPeriod": reporting_period}
        if not data_point_type:
            return {**base, "dataUrl": data_url, "availableDataPointTypes": sorted(contained)}

        by_lower_name = {name.lower(): name for name in contained}
        wanted = by_lower_name.get(data_point_type.strip().lower())
        if wanted is None:
            suggestions = sorted(name for name in contained if data_point_type.strip().lower() in name.lower())
            hint = f" Did you mean: {', '.join(suggestions[:10])}?" if suggestions else ""
            raise ToolError(
                f"The dataset has no data point of type '{data_point_type}'.{hint} Call the tool without "
                "data_point_type to list the available types."
            )

        uploaded = self.client.datapoint_api.get_data_point(data_point_id=contained[wanted])
        try:
            value: Any = json.loads(uploaded.data_point)
        except (TypeError, ValueError):
            value = uploaded.data_point
        return {**base, "dataPointType": wanted, "dataPoint": value, "dataUrl": data_url}

    def get_dataset_status(self, company_name: str) -> dict[str, Any]:
        """All datasets of a company visible to the user with their QA status (not only the accepted ones).

        :raises ToolError: If the company or its datasets are not found.
        """
        company = self.find_company(company_name)
        datasets = self.client.meta_api.get_list_of_data_meta_info(company_id=company.company_id)
        if not datasets:
            raise ToolError(f"No datasets of {company.company_name} are visible to you on Dataland.")
        result = [
            {
                "framework": _enum_value(dataset.data_type),
                "reportingPeriod": dataset.reporting_period,
                "qaStatus": _enum_value(dataset.qa_status),
                "isActive": dataset.currently_active,
                "uploadedAt": _iso_time(dataset.upload_time),
            }
            for dataset in datasets
        ]
        result.sort(key=lambda entry: (entry["framework"], entry["reportingPeriod"]))
        return {**company.as_dict(), "datasets": result}

    # --- portfolios and requests of the user -----------------------------------------------------------------------

    def list_portfolios(self) -> list[dict[str, Any]]:
        """The portfolios of the calling user and the portfolios shared with them."""
        own = self.client.portfolio_api.get_all_portfolios_for_current_user()
        portfolios: list[dict[str, Any]] = [
            {
                "portfolioId": portfolio.portfolio_id,
                "portfolioName": portfolio.portfolio_name,
                "numberOfCompanies": len(portfolio.identifiers),
                "isMonitored": portfolio.is_monitored,
                "monitoredFrameworks": list(portfolio.monitored_frameworks),
                "ownership": "own",
            }
            for portfolio in own
        ]
        shared = self.client.portfolio_api.get_all_shared_portfolio_names_for_current_user()
        portfolios.extend(
            {
                "portfolioId": portfolio.portfolio_id,
                "portfolioName": portfolio.portfolio_name,
                "ownership": "shared with you",
            }
            for portfolio in shared
        )
        return portfolios

    def get_portfolio_companies(self, portfolio: str) -> dict[str, Any]:
        """The companies of a portfolio of the calling user (or shared with them), found by name or id.

        :raises ToolError: If no portfolio or more than one portfolio matches.
        """
        known = self.list_portfolios()
        wanted = portfolio.strip().lower()
        matches = [
            entry
            for entry in known
            if entry["portfolioId"] == portfolio.strip() or entry["portfolioName"].lower() == wanted
        ]
        if not matches:
            names = ", ".join(sorted(entry["portfolioName"] for entry in known)) or "none"
            raise ToolError(f"No portfolio '{portfolio}' found. Available portfolios: {names}")
        if len(matches) > 1:
            raise ToolError(
                f"More than one portfolio is called '{portfolio}'. Use the portfolio id: "
                + ", ".join(entry["portfolioId"] for entry in matches)
            )
        enriched = self.client.portfolio_api.get_enriched_portfolio(portfolio_id=matches[0]["portfolioId"])
        return {
            "portfolioId": enriched.portfolio_id,
            "portfolioName": enriched.portfolio_name,
            "companies": [
                {
                    "companyId": entry.company_id,
                    "companyName": entry.company_name,
                    "sector": entry.sector,
                    "countryCode": entry.country_code,
                    "companyUrl": construct_company_url(entry.company_id),
                    "availableFrameworks": sorted(entry.framework_hyphenated_names_to_data_ref),
                    "availableReportingPeriods": dict(entry.available_reporting_periods),
                }
                for entry in enriched.entries
            ],
        }

    def list_data_requests(self, state: str | None = None) -> list[dict[str, Any]]:
        """The data requests of the calling user, most recently changed first.

        :param state: Optional state filter (case-insensitive), e.g. "Open", "Processing", "Processed".
        :raises ToolError: If the user has no (matching) requests.
        """
        requests = self.client.request_api.get_requests_for_requesting_user()
        result = [
            {
                "requestId": request.id,
                "companyId": request.company_id,
                "companyName": request.company_name,
                "framework": request.data_type,
                "reportingPeriod": request.reporting_period,
                "state": _enum_value(request.state),
                "priority": _enum_value(request.request_priority),
                "createdAt": _iso_time(request.creation_timestamp),
                "lastModifiedAt": _iso_time(request.last_modified_date),
            }
            for request in requests
        ]
        if state:
            result = [entry for entry in result if str(entry["state"]).lower() == state.strip().lower()]
        if not result:
            raise ToolError("No data requests found" + (f" in state '{state}'" if state else "") + ".")
        return sorted(result, key=lambda entry: entry["lastModifiedAt"] or "", reverse=True)
