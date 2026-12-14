"""This is a helper module containing helper functions for the server."""

import json
from datetime import datetime, timezone
from typing import Any, Union, Dict, List, Callable, Optional

from pydantic import BaseModel

from dataland_client import DatalandClient, get_dataland_base_url
from dataland_backend.models.sfdr_data import SfdrData
from dataland_backend.models.eutaxonomy_financials_data import EutaxonomyFinancialsData
from dataland_backend.models.eutaxonomy_non_financials_data import EutaxonomyNonFinancialsData
from dataland_backend.models.nuclear_and_gas_data import NuclearAndGasData
from dataland_backend.models.data_type_enum import DataTypeEnum
from dataland_backend.models.qa_status import QaStatus


class DatalandMCPUtils:

    def __init__(self, client: DatalandClient):
        self.client: DatalandClient = client
        self.report_dispatch: Dict[DataTypeEnum, Callable[..., BaseModel]] = {
            DataTypeEnum.SFDR: self.client.sfdr_api.get_all_company_sfdr_data,
            DataTypeEnum.EUTAXONOMY_MINUS_FINANCIALS: self.client.eu_taxonomy_fin_api.get_all_company_eutaxonomy_financials_data,
            DataTypeEnum.EUTAXONOMY_MINUS_NON_MINUS_FINANCIALS: self.client.eu_taxonomy_nf_api.get_all_company_eutaxonomy_non_financials_data,
            DataTypeEnum.NUCLEAR_MINUS_AND_MINUS_GAS: self.client.eu_taxonomy_nuclear_gas_api.get_all_company_nuclear_and_gas_data,
            DataTypeEnum.LKSG: self.client.lksg_api.get_all_company_lksg_data,
            DataTypeEnum.PCAF: self.client.pcaf_api.get_all_company_pcaf_data,
        }

    def get_company_id(self, company_name: str) -> str:
        """
        Fetches the Dataland internal company identifier for a given company name.

        :param company_name: The name of the company as a string, e.g. "BASF SE"

        :return: The unique company identifier used in Dataland.
        :raises Exception: If no company was found or an unexpected error occurred.
        """
        company_data = self.client.company_api.get_companies(search_string=company_name)

        if not company_data:
            raise ValueError(f"No company found with name '{company_name}' in Dataland")

        return company_data[0].company_id

    def get_available_company_reports(
            self,
            company_name: str) ->  List[Dict[str, Union[str, DataTypeEnum]]]:
        """
        Retrieves a list of the available reports and its metadata for a given company.

        :param company_name: Name of the company for which the available reports are retrieved, e.g. "BASF SE".

        :return: Returns a list of data types and reporting periods of the available reports if the company is found,
        :raises Exception: If no meta_data was found or an unexpected error occurred.
        """
        company_id = self.get_company_id(company_name=company_name)
        meta_data = self.client.meta_api.get_list_of_data_meta_info(
            company_id=company_id,
            show_only_active=True,
            qa_status=QaStatus.ACCEPTED)

        if not meta_data:
            raise ValueError(f"No meta information was found for the company {company_name} in Dataland!")
        else:
            available_reports = []
            for report in meta_data:
                available_reports.append({
                    "dataType": report.data_type,
                    "reportingPeriod": report.reporting_period,
                })
            return available_reports

    def get_report_data(
            self,
            company_name: str,
            reporting_period: str,
            data_type: DataTypeEnum) -> Dict[str, Union[str, SfdrData, EutaxonomyFinancialsData, EutaxonomyNonFinancialsData, NuclearAndGasData]]:
        """
        Fetches the Dataland reports data for a given company name, reporting period and data framework (SFDR, EU Taxonomy,...).
        Calls the respective GET-Endpoint of Dataland API via the REPORT_DISPATCH.

        :param company_name: Name of the company for which the SFDR report is retrieved, e.g. "BASF SE".
        :param reporting_period: The fiscal year of the published report as a string, e.g. "2024".
        :param data_type: The type of reporting framework, e.g. DataTypeEnum.SFDR.

        :return: The report data and source URL for the given company name, reporting period and data framework.
        :raises Exception: If no company or report was found or an unexpected error occurred.
        """
        company_id = self.get_company_id(company_name=company_name)
        report_data = self.report_dispatch[data_type](company_id=company_id, reporting_period=reporting_period)

        if not report_data:
            raise ValueError(
                f"No {data_type.value} data found in Dataland for "
                f"reporting period {reporting_period} and company '{company_name}'"
            )

        data_url = self.construct_data_url(
            company_id=company_id,
            reporting_period=reporting_period,
            data_type=data_type,
        )
        return {"data_url": data_url, "report_data": report_data}

    @staticmethod
    def construct_data_url(company_id: str, reporting_period: str, data_type: DataTypeEnum) -> str:
        """
        Construct a link to the Dataland website which should be provided as a source of the retrieved reports.

        :param company_id: The unique identifier of a company used in Dataland.
        :param reporting_period: The fiscal year of the published report as a string, e.g. "2024".
        :param data_type: The type of reporting framework, e.g. DataTypeEnum.SFDR.

        :return: Constructed Dataland URL of the given company, data framework and reporting period.
        """
        return f"{get_dataland_base_url()}/companies/{company_id}/frameworks/{data_type.value}/reportingPeriods/{reporting_period}"

    # ------------------------------------------------------------------------------------------------------------
    # Further lookups. They all use the client of the calling user, i.e. results depend on the user's permissions.
    # ------------------------------------------------------------------------------------------------------------

    MAX_SEARCH_RESULTS = 50

    @staticmethod
    def describe_caller(access_token: Any) -> Dict[str, Any]:
        """
        Describes the logged-in user from the claims of the verified Keycloak access token.

        The token itself is never part of the result.

        :param access_token: The verified access token of the current request, or None if there is none.
        :raises ValueError: If there is no access token (local stdio mode with a shared API key).
        """
        if access_token is None:
            raise ValueError(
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
            "tokenExpiresAt": datetime.fromtimestamp(int(expires_at), tz=timezone.utc).isoformat() if expires_at else None,
            "datalandUrl": get_dataland_base_url(),
        }

    @staticmethod
    def parse_framework(framework: str) -> DataTypeEnum:
        """
        Converts the name of a framework as written by a user or an LLM into a DataTypeEnum.

        :param framework: Framework name, e.g. "sfdr", "eutaxonomy-financials", "lksg" (case-insensitive,
            "_" is accepted instead of "-").
        :raises ValueError: If the framework is unknown. The message lists the valid values.
        """
        normalized = (framework or "").strip().lower().replace("_", "-")
        for data_type in DataTypeEnum:
            if data_type.value == normalized:
                return data_type
        valid = ", ".join(sorted(data_type.value for data_type in DataTypeEnum))
        raise ValueError(f"Unknown framework '{framework}'. Valid frameworks are: {valid}")

    @staticmethod
    def _enum_value(value: Any) -> Any:
        return getattr(value, "value", value)

    @staticmethod
    def _iso_time(epoch_milliseconds: Optional[int]) -> Optional[str]:
        if epoch_milliseconds is None:
            return None
        return datetime.fromtimestamp(epoch_milliseconds / 1000, tz=timezone.utc).isoformat()

    @staticmethod
    def construct_company_url(company_id: str) -> str:
        """Link to the company page on Dataland."""
        return f"{get_dataland_base_url()}/companies/{company_id}"

    def search_companies(
            self,
            search_string: str,
            country_code: Optional[str] = None,
            sector: Optional[str] = None,
            framework: Optional[str] = None,
            limit: int = 10) -> List[Dict[str, Any]]:
        """
        Searches companies by name, LEI or other identifier and returns all matches (not just the first one).

        :param search_string: Part of the company name or an identifier such as the LEI or ISIN.
        :param country_code: Optional ISO country code filter, e.g. "DE".
        :param sector: Optional sector filter.
        :param framework: Optional framework filter: only companies that have data for it, e.g. "sfdr".
        :param limit: Maximum number of companies to return (1 to 50).

        :raises ValueError: If nothing was found.
        """
        limit = max(1, min(int(limit), self.MAX_SEARCH_RESULTS))
        companies = self.client.company_api.get_companies(
            search_string=search_string,
            country_codes=[country_code.upper()] if country_code else None,
            sectors=[sector] if sector else None,
            data_types=[self.parse_framework(framework)] if framework else None,
            chunk_size=limit,
            chunk_index=0,
        )
        if not companies:
            raise ValueError(f"No company found for '{search_string}' with the given filters in Dataland")
        return [
            {
                "companyId": company.company_id,
                "companyName": company.company_name,
                "headquarters": company.headquarters,
                "countryCode": company.country_code,
                "sector": company.sector,
                "lei": company.lei,
                "companyUrl": self.construct_company_url(company.company_id),
            }
            for company in companies
        ]

    def get_datapoint(
            self,
            company_name: str,
            framework: str,
            reporting_period: str,
            data_point_type: Optional[str] = None) -> Dict[str, Any]:
        """
        Retrieves a single data point (one KPI) of a dataset instead of the whole report.
        Without data_point_type the available data point types of the dataset are listed.

        :param company_name: Name of the company, e.g. "BASF SE".
        :param framework: The framework of the dataset, e.g. "sfdr".
        :param reporting_period: The fiscal year as a string, e.g. "2024".
        :param data_point_type: The type of the data point to retrieve. Case-insensitive.

        :raises ValueError: If the company, the dataset or the data point does not exist.
        """
        data_type = self.parse_framework(framework)
        company_id = self.get_company_id(company_name=company_name)
        datasets = self.client.meta_api.get_list_of_data_meta_info(
            company_id=company_id,
            data_type=data_type,
            reporting_period=reporting_period,
            show_only_active=True,
            qa_status=QaStatus.ACCEPTED,
        )
        if not datasets:
            raise ValueError(
                f"No {data_type.value} dataset found in Dataland for reporting period {reporting_period} "
                f"and company '{company_name}'"
            )
        data_url = self.construct_data_url(company_id, reporting_period, data_type)
        contained = self.client.meta_api.get_contained_data_points(data_id=datasets[0].data_id)
        if not contained:
            raise ValueError(
                f"The {data_type.value} dataset of '{company_name}' for {reporting_period} is not stored as "
                "individual data points. Use the framework report tool to retrieve it as a whole."
            )

        if not data_point_type:
            return {"dataUrl": data_url, "availableDataPointTypes": sorted(contained)}

        by_lower_name = {name.lower(): name for name in contained}
        wanted = by_lower_name.get(data_point_type.strip().lower())
        if wanted is None:
            suggestions = sorted(name for name in contained if data_point_type.strip().lower() in name.lower())
            hint = f" Did you mean: {', '.join(suggestions[:10])}?" if suggestions else ""
            raise ValueError(f"The dataset has no data point of type '{data_point_type}'.{hint}")

        uploaded = self.client.datapoint_api.get_data_point(data_point_id=contained[wanted])
        try:
            value: Any = json.loads(uploaded.data_point)
        except (TypeError, ValueError):
            value = uploaded.data_point
        return {
            "dataPointType": wanted,
            "reportingPeriod": reporting_period,
            "dataPoint": value,
            "dataUrl": data_url,
        }

    def list_portfolios(self) -> List[Dict[str, Any]]:
        """Lists the portfolios of the calling user and the portfolios shared with them."""
        own = self.client.portfolio_api.get_all_portfolios_for_current_user()
        portfolios: List[Dict[str, Any]] = [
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

    def get_portfolio_companies(self, portfolio: str) -> Dict[str, Any]:
        """
        Lists the companies of a portfolio of the calling user (or shared with them).

        :param portfolio: Name (case-insensitive) or id of the portfolio.
        :raises ValueError: If no portfolio or more than one portfolio matches.
        """
        known = self.list_portfolios()
        wanted = portfolio.strip().lower()
        matches = [
            entry for entry in known
            if entry["portfolioId"] == portfolio.strip() or entry["portfolioName"].lower() == wanted
        ]
        if not matches:
            names = ", ".join(sorted(entry["portfolioName"] for entry in known)) or "none"
            raise ValueError(f"No portfolio '{portfolio}' found. Available portfolios: {names}")
        if len(matches) > 1:
            raise ValueError(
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
                    "companyUrl": self.construct_company_url(entry.company_id),
                    "availableFrameworks": sorted(entry.framework_hyphenated_names_to_data_ref),
                    "availableReportingPeriods": dict(entry.available_reporting_periods),
                }
                for entry in enriched.entries
            ],
        }

    def list_data_requests(self, state: Optional[str] = None) -> List[Dict[str, Any]]:
        """
        Lists the data requests the calling user has made.

        :param state: Optional state filter (case-insensitive), e.g. "Open", "Processing", "Processed".
        :raises ValueError: If the user has no (matching) requests.
        """
        requests = self.client.request_api.get_requests_for_requesting_user()
        result = [
            {
                "requestId": request.id,
                "companyId": request.company_id,
                "companyName": request.company_name,
                "framework": request.data_type,
                "reportingPeriod": request.reporting_period,
                "state": self._enum_value(request.state),
                "priority": self._enum_value(request.request_priority),
                "createdAt": self._iso_time(request.creation_timestamp),
                "lastModifiedAt": self._iso_time(request.last_modified_date),
            }
            for request in requests
        ]
        if state:
            result = [entry for entry in result if str(entry["state"]).lower() == state.strip().lower()]
        if not result:
            raise ValueError("No data requests found" + (f" in state '{state}'" if state else "") + ".")
        return sorted(result, key=lambda entry: entry["lastModifiedAt"] or "", reverse=True)

    def get_dataset_status(self, company_name: str) -> List[Dict[str, Any]]:
        """
        Lists all datasets of a company that are visible to the calling user together with their QA status
        (Pending, Accepted, Rejected), not only the accepted ones.

        :param company_name: Name of the company, e.g. "BASF SE".
        :raises ValueError: If the company or its datasets are not found.
        """
        company_id = self.get_company_id(company_name=company_name)
        datasets = self.client.meta_api.get_list_of_data_meta_info(company_id=company_id)
        if not datasets:
            raise ValueError(f"No datasets visible to you were found for the company '{company_name}' in Dataland")
        result = [
            {
                "framework": self._enum_value(dataset.data_type),
                "reportingPeriod": dataset.reporting_period,
                "qaStatus": self._enum_value(dataset.qa_status),
                "isActive": dataset.currently_active,
                "uploadedAt": self._iso_time(dataset.upload_time),
            }
            for dataset in datasets
        ]
        return sorted(result, key=lambda entry: (entry["framework"], entry["reportingPeriod"]), reverse=False)

