"""This module contains the Dataland MCP server and its defined tools."""

from typing import Optional

from fastmcp import FastMCP
from fastmcp.server.auth import OAuthProxy
from fastmcp.server.dependencies import get_access_token
from starlette.requests import Request
from starlette.responses import JSONResponse, Response

from dataland_client import DatalandClient, build_client_from_token
from server_utils import DatalandMCPUtils
from dataland_backend.models.data_type_enum import DataTypeEnum


# Server-level guidance surfaced to clients via the MCP `initialize` handshake. This carries the
# data-fidelity rules; presentation preferences (tone, formatting, summaries) are intentionally left
# to the connecting client.
SERVER_INSTRUCTIONS = """\
This server provides access to ESG sustainability data published on Dataland (the SFDR, EU Taxonomy, LkSG \
and PCAF frameworks), to the portfolios and data requests of the logged-in user, and to the QA status of \
datasets. Everything is returned under the permissions of the logged-in user.

When answering ESG data questions:
- Use ONLY data fetched through these tools. Do not rely on outside sources or prior knowledge for \
reported figures, and present values exactly as reported.
- Use `Company_Available_Reports` first to discover which frameworks and reporting periods exist for \
a company. If the user does not specify a reporting period, use the most recent one available.
- Use `Search_Companies` when a company name may be ambiguous; it returns all matches. Use `Get_Datapoint` \
to answer questions about a single KPI instead of loading a whole report.
- Every report result includes a `data_url`. Always cite it as the source, formatted as a markdown \
link: [<Company> <Report type> <Reporting period> Dataland](<data_url>).
- If no data is found, state that and explain why (e.g. the company was not found, or no report \
exists for the requested period) instead of guessing."""


class DatalandMCPServer:

    def __init__(self, auth: Optional[OAuthProxy] = None, fallback_client: Optional[DatalandClient] = None):
        """Create the Dataland MCP server.

        Args:
            auth: OAuth provider used to authenticate connectors (hosted mode). When set, every
                tool call builds its Dataland client from the caller's Keycloak access token.
            fallback_client: Optional shared client used when no per-request token is available
                (local stdio/dev mode authenticated with a static DATALAND_API_KEY).
        """
        self.app = FastMCP("DatalandMCP", auth=auth, instructions=SERVER_INSTRUCTIONS)
        self._fallback_client: Optional[DatalandClient] = fallback_client
        self._register_tools()
        self._register_custom_routes()

    def _utils_for_request(self) -> DatalandMCPUtils:
        """Build a DatalandMCPUtils scoped to the caller of the current request.

        Uses the caller's Keycloak access token when authenticated; otherwise falls back to the
        shared client (local stdio/dev mode). Forwarding the user token gives per-user authorization.
        """
        access_token = get_access_token()
        if access_token is not None:
            return DatalandMCPUtils(build_client_from_token(access_token.token))
        if self._fallback_client is not None:
            return DatalandMCPUtils(self._fallback_client)
        raise RuntimeError("No access token available for this request and no fallback client is configured.")

    def run(self, transport: str = "stdio", host: Optional[str] = "0.0.0.0", port: Optional[int] = 8001) -> None:
        """
        Run the MCP server.

        :param transport: Transport type (http, streamable-http, stdio). Default is stdio.
        :param host: Host of URL. Only used for http, streamable-http transport.
        :param port: Port of URL. Only used for http, streamable-http transport.
        """
        t = (transport or "").strip().lower()
        if t in {"http", "streamable-http"}:
            self.app.run(transport="streamable-http", host=host, port=port)
        else:
            # stdio mode: no host/port
            self.app.run(transport="stdio")

    def _register_tools(self):
        """Register tools for the Dataland MCP Server."""
        self.app.tool(name="Company_Available_Reports")(self._get_company_available_reports)
        self.app.tool(name="SFDR_Report")(self._get_sfdr_data)
        self.app.tool(name="EU_Taxonomy_Financial_Report")(self._get_eu_fin_taxonomy_data)
        self.app.tool(name="EU_Taxonomy_Non_Financial_Report")(self._get_eu_nf_taxonomy_data)
        self.app.tool(name="EU_Taxonomy_Nuclear_Gas_Report")(self._get_eu_nuclear_gas_taxonomy_data)
        self.app.tool(name="LKSG_Report")(self._get_lksg_data)
        self.app.tool(name="PCAF_Report")(self._get_pcaf_data)
        self.app.tool(name="Search_Companies")(self._search_companies)
        self.app.tool(name="Get_Datapoint")(self._get_datapoint)
        self.app.tool(name="List_My_Portfolios")(self._list_my_portfolios)
        self.app.tool(name="Get_Portfolio_Companies")(self._get_portfolio_companies)
        self.app.tool(name="My_Data_Requests")(self._my_data_requests)
        self.app.tool(name="Dataset_QA_Status")(self._dataset_qa_status)
        self.app.tool(name="Whoami")(self._whoami)

    def _register_custom_routes(self):
        """Register custom routes to perform health checks."""
        self.app.custom_route("/health", methods=["GET"])(self._health_check)

    def _get_company_available_reports(self, company_name: str):
        """
        Retrieves a list of the available reports and its metadata for a given company from Dataland.
        It contains the active and accepted reports of all available frameworks and reporting periods.

        :param company_name: Name of the company for which the SFDR report is retrieved, e.g. "BASF SE".

        :return: Returns a list of data types and reporting periods of the available reports if the company is found,
        otherwise an Exception string.
        """
        try:
            available_reports = self._utils_for_request().get_available_company_reports(company_name=company_name)
        except Exception as exc:
            return str(exc)
        else:
            return available_reports

    def _get_sfdr_data(self, company_name: str, reporting_period: str):# -> Union[str, Dict[str, SfdrData]]:
        """
        Retrieves the SFDR data for a given company name and reporting period from Dataland.
        This data refers to the environmental, social, and governance (ESG) metrics and
        disclosures required by EU regulations

        :param company_name: Name of the company for which the SFDR report is retrieved, e.g. "BASF SE".
        :param reporting_period: The fiscal year of the SFDR report as a string, e.g. "2024".

        :return: The SFDR data for the given company name and reporting period if found, otherwise an Exception string.
        """
        try:
            sfdr_data = self._utils_for_request().get_report_data(
                company_name=company_name,
                reporting_period=reporting_period,
                data_type=DataTypeEnum.SFDR
            )
        except Exception as exc:
            return str(exc)
        else:
            return sfdr_data

    def _get_eu_fin_taxonomy_data(self, company_name: str, reporting_period: str):# -> Union[str, Dict[str, EutaxonomyFinancialsData]]:
        """
        Retrieves the EU Taxonomy data of financial companies for a given company name and
        reporting period from Dataland. It encompasses disclosures on how financial products manage
        environmental, social, and governance (ESG) risks and adverse sustainability impacts.

        :param company_name: Name of the financial company for which the Taxonomy report is retrieved, e.g. "Allianz SE".
        :param reporting_period: The fiscal year of the Taxonomy report as a string, e.g. "2024".

        :return: The financial Taxonomy data for the given company name and reporting period if found,
        otherwise an Exception string.
        """
        try:
            tax_fin_data = self._utils_for_request().get_report_data(
                company_name=company_name,
                reporting_period=reporting_period,
                data_type=DataTypeEnum.EUTAXONOMY_MINUS_FINANCIALS
            )
        except Exception as exc:
            return str(exc)
        else:
            return tax_fin_data

    def _get_eu_nf_taxonomy_data(self, company_name: str, reporting_period: str):# -> Union[str, Dict[str, EutaxonomyNonFinancialsData]]:
        """
        Retrieves the EU Taxonomy data of non-financial companies for a given company name and
        reporting period from Dataland. It encompasses disclosures on how financial products manage
        environmental, social, and governance (ESG) risks and adverse sustainability impacts.

        :param company_name: Name of the non-financial company for which the Taxonomy report is retrieved, e.g. "BASF SE".
        :param reporting_period: The fiscal year of the Taxonomy report as a string, e.g. "2024".

        :return: The non-financial Taxonomy data for the given company name and reporting period if found,
        otherwise an Exception string.
        """
        try:
            tax_nf_data = self._utils_for_request().get_report_data(
                company_name=company_name,
                reporting_period=reporting_period,
                data_type=DataTypeEnum.EUTAXONOMY_MINUS_NON_MINUS_FINANCIALS
            )
        except Exception as exc:
            return str(exc)
        else:
            return tax_nf_data

    def _get_eu_nuclear_gas_taxonomy_data(self, company_name: str, reporting_period: str):# -> Union[str, Dict[str, NuclearAndGasData]]:
        """
        Retrieves the EU Nuclear and Gas Taxonomy data for a given company name and reporting period from Dataland.
        It outlines the inclusion of nuclear energy and natural gas as transitional activities,
        provided they meet strict criteria such as safety, emissions thresholds.

        :param company_name: Name of the company for which the nuclear and gas Taxonomy report is retrieved, e.g. "BASF SE".
        :param reporting_period: The fiscal year of the Taxonomy report as a string, e.g. "2024".

        :return: The nuclear and gas Taxonomy data for the given company name and reporting period if found,
        otherwise an Exception string.
        """
        try:
            tax_nuclear_gas_data = self._utils_for_request().get_report_data(
                company_name=company_name,
                reporting_period=reporting_period,
                data_type=DataTypeEnum.NUCLEAR_MINUS_AND_MINUS_GAS
            )
        except Exception as exc:
            return str(exc)
        else:
            return tax_nuclear_gas_data

    def _get_lksg_data(self, company_name: str, reporting_period: str):
        """
        Retrieves the LkSG (German Supply Chain Due Diligence Act, Lieferkettensorgfaltspflichtengesetz) data for a
        given company name and reporting period from Dataland.

        :param company_name: Name of the company for which the LkSG report is retrieved, e.g. "BASF SE".
        :param reporting_period: The fiscal year of the LkSG report as a string, e.g. "2024".

        :return: The LkSG data for the given company name and reporting period if found, otherwise an Exception string.
        """
        try:
            return self._utils_for_request().get_report_data(
                company_name=company_name,
                reporting_period=reporting_period,
                data_type=DataTypeEnum.LKSG
            )
        except Exception as exc:
            return str(exc)

    def _get_pcaf_data(self, company_name: str, reporting_period: str):
        """
        Retrieves the PCAF (Partnership for Carbon Accounting Financials) data for a given company name and
        reporting period from Dataland. It covers the financed emissions of financial companies.

        :param company_name: Name of the company for which the PCAF report is retrieved, e.g. "Allianz SE".
        :param reporting_period: The fiscal year of the PCAF report as a string, e.g. "2024".

        :return: The PCAF data for the given company name and reporting period if found, otherwise an Exception string.
        """
        try:
            return self._utils_for_request().get_report_data(
                company_name=company_name,
                reporting_period=reporting_period,
                data_type=DataTypeEnum.PCAF
            )
        except Exception as exc:
            return str(exc)

    def _search_companies(
            self,
            search_string: str,
            country_code: Optional[str] = None,
            sector: Optional[str] = None,
            framework: Optional[str] = None,
            limit: int = 10):
        """
        Searches the companies on Dataland by name or identifier (e.g. LEI, ISIN) and returns ALL matches with
        their id, headquarters, country, sector and LEI. Use it to find the right company when a name is ambiguous,
        or to find companies by country, sector or available framework.

        :param search_string: Part of the company name or an identifier, e.g. "BASF" or a LEI.
        :param country_code: Optional ISO country code to filter by, e.g. "DE".
        :param sector: Optional sector to filter by.
        :param framework: Optional framework: only companies with data for it, one of sfdr, eutaxonomy-financials,
        eutaxonomy-non-financials, nuclear-and-gas, lksg, pcaf.
        :param limit: Maximum number of companies to return, 1 to 50. Default 10.

        :return: A list of matching companies, otherwise an Exception string.
        """
        try:
            return self._utils_for_request().search_companies(
                search_string=search_string,
                country_code=country_code,
                sector=sector,
                framework=framework,
                limit=limit,
            )
        except Exception as exc:
            return str(exc)

    def _get_datapoint(
            self,
            company_name: str,
            framework: str,
            reporting_period: str,
            data_point_type: Optional[str] = None):
        """
        Retrieves a single data point (one KPI) from a company's dataset instead of the whole report. Call it
        WITHOUT data_point_type first to list the available data point types, then again with the type you need.

        :param company_name: Name of the company, e.g. "BASF SE".
        :param framework: One of sfdr, eutaxonomy-financials, eutaxonomy-non-financials, nuclear-and-gas, lksg, pcaf.
        :param reporting_period: The fiscal year as a string, e.g. "2024".
        :param data_point_type: The data point type to retrieve (case-insensitive). Omit to list the available types.

        :return: The data point (or the list of available types) if found, otherwise an Exception string.
        """
        try:
            return self._utils_for_request().get_datapoint(
                company_name=company_name,
                framework=framework,
                reporting_period=reporting_period,
                data_point_type=data_point_type,
            )
        except Exception as exc:
            return str(exc)

    def _list_my_portfolios(self):
        """
        Lists the Dataland portfolios of the logged-in user, plus the portfolios shared with them, with name, id,
        number of companies and monitoring settings.

        :return: The portfolios of the user, otherwise an Exception string.
        """
        try:
            return self._utils_for_request().list_portfolios()
        except Exception as exc:
            return str(exc)

    def _get_portfolio_companies(self, portfolio: str):
        """
        Lists the companies in one of the logged-in user's portfolios (or one shared with them), with their sector,
        country and the frameworks and reporting periods for which data is available.

        :param portfolio: The name (case-insensitive) or the id of the portfolio. Use List_My_Portfolios to find it.

        :return: The portfolio and its companies, otherwise an Exception string.
        """
        try:
            return self._utils_for_request().get_portfolio_companies(portfolio=portfolio)
        except Exception as exc:
            return str(exc)

    def _my_data_requests(self, state: Optional[str] = None):
        """
        Lists the data requests the logged-in user has made on Dataland (requests for data that is not yet available),
        with company, framework, reporting period, state and priority, most recently changed first.

        :param state: Optional state filter, e.g. "Open", "Processing", "Processed", "Withdrawn".

        :return: The user's data requests, otherwise an Exception string.
        """
        try:
            return self._utils_for_request().list_data_requests(state=state)
        except Exception as exc:
            return str(exc)

    def _dataset_qa_status(self, company_name: str):
        """
        Lists all datasets of a company that the logged-in user may see together with their quality assurance (QA)
        status (Pending, Accepted, Rejected) and whether they are the active version. Other tools only return
        accepted data; use this to find out whether newer data is still in review.

        :param company_name: Name of the company, e.g. "BASF SE".

        :return: The datasets with framework, reporting period and QA status, otherwise an Exception string.
        """
        try:
            return self._utils_for_request().get_dataset_status(company_name=company_name)
        except Exception as exc:
            return str(exc)

    def _whoami(self):
        """
        Shows which Dataland user the MCP connector is logged in as: username, name, email, user id and the Dataland
        roles (e.g. ROLE_USER, ROLE_ADMIN) that decide what the other tools may return, plus when the login expires and
        which Dataland environment is queried. Use it to answer "who am I logged in as" or to explain why a tool
        shows or hides some data.

        :return: The user and their roles, otherwise an Exception string.
        """
        try:
            return DatalandMCPUtils.describe_caller(get_access_token())
        except Exception as exc:
            return str(exc)

    @staticmethod
    async def _health_check(request: Request) -> Response:
        """This custom route is used to perform health checks on the server."""
        return JSONResponse({"status": "healthy", "service": "DatalandMCP"})
