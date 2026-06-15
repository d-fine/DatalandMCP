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
# data-fidelity rules that used to live in the LibreChat system prompt; presentation preferences
# (tone, formatting, summaries) are intentionally left to the connecting client.
SERVER_INSTRUCTIONS = """\
This server provides access to ESG sustainability reports published on Dataland \
(the SFDR and EU Taxonomy frameworks).

When answering ESG data questions:
- Use ONLY data fetched through these tools. Do not rely on outside sources or prior knowledge for \
reported figures, and present values exactly as reported.
- Use `Company_Available_Reports` first to discover which frameworks and reporting periods exist for \
a company. If the user does not specify a reporting period, use the most recent one available.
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

    @staticmethod
    async def _health_check(request: Request) -> Response:
        """This custom route is used to perform health checks on the server."""
        return JSONResponse({"status": "healthy", "service": "DatalandMCP"})
