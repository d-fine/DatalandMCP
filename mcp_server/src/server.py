"""The Dataland MCP server and its tools."""

from __future__ import annotations

import json
import logging
import time
from collections.abc import AsyncIterator, Callable
from dataclasses import dataclass
from typing import Annotated, Any, TypeVar

import anyio
import anyio.to_thread
import dataland_backend
import dataland_data_sourcing
import dataland_users
import urllib3
from dataland_backend.models.data_type_enum import DataTypeEnum
from fastmcp import FastMCP
from fastmcp.exceptions import ToolError
from fastmcp.server.auth import AuthProvider
from fastmcp.server.dependencies import get_access_token
from mcp.types import ToolAnnotations
from pydantic import Field
from starlette.requests import Request
from starlette.responses import JSONResponse, Response, StreamingResponse

from dataland_client import DatalandClient, build_client_from_token
from server_utils import MAX_SEARCH_RESULTS, DatalandMCPUtils, describe_caller, log_pseudonym

logger = logging.getLogger("dataland_mcp.tools")

T = TypeVar("T")

#: Errors of the generated Dataland clients (one class per generated package)
API_EXCEPTIONS: tuple[type[Exception], ...] = (
    dataland_backend.ApiException,
    dataland_users.ApiException,
    dataland_data_sourcing.ApiException,
)

#: Pause between the two events of /health/stream
STREAM_CHECK_INTERVAL_SECONDS = 2.0

FRAMEWORKS = "sfdr, eutaxonomy-financials, eutaxonomy-non-financials, nuclear-and-gas, lksg, pcaf"

# Server-level guidance surfaced to clients via the MCP `initialize` handshake. This carries the data-fidelity rules;
# presentation preferences (tone, formatting, summaries) are intentionally left to the connecting client.
SERVER_INSTRUCTIONS = """\
This server provides access to ESG sustainability data published on Dataland (the SFDR, EU Taxonomy, LkSG \
and PCAF frameworks), to the portfolios and data requests of the logged-in user, and to the QA status of \
datasets. Everything is returned under the permissions of the logged-in user.

When answering ESG data questions:
- Use ONLY data fetched through these tools. Do not rely on outside sources or prior knowledge for \
reported figures, and present values exactly as reported.
- Use `Company_Available_Reports` first to discover which frameworks and reporting periods exist for \
a company. If the user does not specify a reporting period, use the most recent one available.
- Every result names the company it is about (`companyName`). If it is not the company the user meant, say so. \
If a name matches several companies, the tools list the candidates: ask the user, or use `Search_Companies`.
- Use `Get_Datapoint` to answer questions about a single KPI instead of loading a whole report.
- Every report result includes a `dataUrl`. Always cite it as the source, formatted as a markdown \
link: [<Company> <Report type> <Reporting period> Dataland](<dataUrl>).
- If no data is found, state that and explain why (e.g. the company was not found, or no report \
exists for the requested period) instead of guessing."""

READ_ONLY = ToolAnnotations(readOnlyHint=True, idempotentHint=True, openWorldHint=True)

CompanyName = Annotated[
    str,
    Field(
        description='Name, LEI or Dataland company id of the company, e.g. "BASF SE". If it matches several '
        "companies, the tool lists them instead of guessing."
    ),
]
ReportingPeriod = Annotated[str, Field(description='The reporting period (fiscal year) as a string, e.g. "2024".')]


@dataclass(frozen=True)
class ReportTool:
    """A tool that returns the whole dataset of one framework for a company and reporting period."""

    name: str
    data_type: DataTypeEnum
    framework: str
    content: str

    @property
    def description(self) -> str:
        return (
            f"Retrieves the {self.framework} data of a company for one reporting period from Dataland: "
            f"{self.content} Returns the reported values together with the company name and a `dataUrl` to cite "
            "as the source. Use Company_Available_Reports first to find the available reporting periods."
        )


REPORT_TOOLS: tuple[ReportTool, ...] = (
    ReportTool(
        "SFDR_Report",
        DataTypeEnum.SFDR,
        "SFDR (EU Sustainable Finance Disclosure Regulation)",
        "the principal adverse impact (PAI) indicators and further environmental, social and governance metrics, "
        "e.g. greenhouse gas emissions, energy consumption, biodiversity, water, waste, social and employee matters.",
    ),
    ReportTool(
        "EU_Taxonomy_Financial_Report",
        DataTypeEnum.EUTAXONOMY_MINUS_FINANCIALS,
        "EU Taxonomy for financial companies",
        "the taxonomy-eligible and taxonomy-aligned shares of the exposures of a financial company (credit "
        "institution, insurance, asset manager, investment firm), e.g. the green asset ratio.",
    ),
    ReportTool(
        "EU_Taxonomy_Non_Financial_Report",
        DataTypeEnum.EUTAXONOMY_MINUS_NON_MINUS_FINANCIALS,
        "EU Taxonomy for non-financial companies",
        "the taxonomy-eligible and taxonomy-aligned shares of revenue, capital expenditure (CapEx) and operating "
        "expenditure (OpEx) of a non-financial company, per economic activity.",
    ),
    ReportTool(
        "EU_Taxonomy_Nuclear_Gas_Report",
        DataTypeEnum.NUCLEAR_MINUS_AND_MINUS_GAS,
        "EU Taxonomy nuclear and gas",
        "the disclosures on nuclear energy and fossil gas activities (Complementary Delegated Act), i.e. whether "
        "the company carries out such activities and their taxonomy-aligned and -eligible shares.",
    ),
    ReportTool(
        "LKSG_Report",
        DataTypeEnum.LKSG,
        "LkSG (German Supply Chain Due Diligence Act, Lieferkettensorgfaltspflichtengesetz)",
        "the supply chain due diligence of the company: risk management, human rights and environmental risks, "
        "grievance mechanism and remedial actions.",
    ),
    ReportTool(
        "PCAF_Report",
        DataTypeEnum.PCAF,
        "PCAF (Partnership for Carbon Accounting Financials)",
        "the greenhouse gas emissions of the company as used for the financed emissions of financial institutions.",
    ),
)


def describe_api_error(error: Exception) -> str:
    """A short message about a failed Dataland call, without headers or the raw response."""
    status = getattr(error, "status", None)
    detail = ""
    body = getattr(error, "body", None)
    if body and status is not None and 400 <= status < 500 and status != 401:
        try:
            first_error = (json.loads(body).get("errors") or [{}])[0]
            detail = str(first_error.get("message") or first_error.get("summary") or "")[:300]
        except (ValueError, AttributeError, TypeError):
            detail = ""
    detail = f" {detail}" if detail else ""
    if status == 401:
        return "Dataland did not accept the login (401 Unauthorized). Reconnect the Dataland connector and try again."
    if status == 403:
        return f"You are not allowed to access this data on Dataland (403 Forbidden).{detail}"
    if status == 404:
        return f"Dataland did not find the requested data (404 Not Found).{detail}"
    if status is not None and status >= 500:
        return f"Dataland had an internal error ({status}). Try again later."
    reason = getattr(error, "reason", None)
    label = f"{status} {reason}" if reason else str(status)
    return f"Dataland rejected the request ({label}).{detail}"


class DatalandMCPServer:
    def __init__(self, auth: AuthProvider | None = None, fallback_client: DatalandClient | None = None):
        """Create the Dataland MCP server.

        Args:
            auth: OAuth provider used to authenticate connectors (hosted mode). When set, every
                tool call builds its Dataland client from the caller's Keycloak access token.
            fallback_client: Client used when the request carries no user token (local stdio mode, authenticated
                with the static DATALAND_API_KEY).
        """
        self.app = FastMCP(
            "DatalandMCP",
            auth=auth,
            instructions=SERVER_INSTRUCTIONS,
            # Unexpected errors are logged by fastmcp and reach the client only as "Error calling tool ...";
            # the messages of ToolErrors (meant for the model) are passed on unchanged.
            mask_error_details=True,
        )
        self._fallback_client = fallback_client
        self._register_tools()
        self.app.custom_route("/health", methods=["GET"])(self._health_check)
        self.app.custom_route("/health/stream", methods=["GET"])(self._health_stream)

    def run(self, transport: str = "stdio", host: str = "127.0.0.1", port: int = 8001) -> None:
        """Run the MCP server (transport "stdio" or "streamable-http"/"http")."""
        if transport.strip().lower() in {"http", "streamable-http"}:
            self.app.run(transport="streamable-http", host=host, port=port, show_banner=False)
        else:
            self.app.run(transport="stdio", show_banner=False)

    # --- calling Dataland --------------------------------------------------------------------------------------------

    def _client_for(self, access_token: Any) -> DatalandClient:
        """The Dataland client of the caller: built from their Keycloak token, or the fallback in stdio mode."""
        if access_token is not None:
            return build_client_from_token(access_token.token)
        if self._fallback_client is not None:
            return self._fallback_client
        raise ToolError("Not logged in: this request has no access token.")

    async def _run(self, tool: str, lookup: Callable[[DatalandMCPUtils], T]) -> T:
        """Runs a (blocking) lookup with the client of the caller in a worker thread and logs the outcome.

        Errors of the Dataland API become ToolErrors with a short message for the model.
        """
        started = time.monotonic()
        access_token = get_access_token()
        # Never the Keycloak user id itself: the logs are kept for a year
        user = log_pseudonym(access_token)
        outcome = "ok"
        try:
            utils = DatalandMCPUtils(self._client_for(access_token))
            return await anyio.to_thread.run_sync(lookup, utils)
        except ToolError as error:
            outcome = "rejected"
            logger.info("tool=%s user=%s rejected: %s", tool, user, error)
            raise
        except API_EXCEPTIONS as error:
            status = getattr(error, "status", None)
            outcome = f"dataland_{status}"
            log = logger.error if status is None or status >= 500 else logger.warning
            log(
                "tool=%s user=%s Dataland API call failed with status %s %s",
                tool,
                user,
                status,
                getattr(error, "reason", ""),
            )
            raise ToolError(describe_api_error(error)) from error
        except urllib3.exceptions.TimeoutError as error:
            outcome = "dataland_timeout"
            logger.warning("tool=%s user=%s Dataland did not answer in time: %s", tool, user, error)
            raise ToolError(
                "Dataland did not answer in time. Try again later, or ask for less data (e.g. Get_Datapoint for a "
                "single KPI instead of a whole report)."
            ) from error
        except urllib3.exceptions.HTTPError as error:
            outcome = "dataland_unreachable"
            logger.error("tool=%s user=%s Dataland is not reachable: %s", tool, user, error)
            raise ToolError("Dataland cannot be reached right now. Try again later.") from error
        except Exception:
            outcome = "error"
            raise
        finally:
            logger.info(
                "tool=%s user=%s outcome=%s duration_ms=%d", tool, user, outcome, (time.monotonic() - started) * 1000
            )

    # --- tools ---------------------------------------------------------------------------------------------------

    def _register_tools(self) -> None:
        tool = self.app.tool

        @tool(name="Company_Available_Reports", annotations=READ_ONLY)
        async def company_available_reports(company_name: CompanyName) -> dict[str, Any]:
            """Lists the frameworks and reporting periods for which a company has active, accepted data on Dataland.
            Use it first to find out which reports exist before calling a report tool."""
            return await self._run(
                "Company_Available_Reports", lambda utils: utils.get_available_company_reports(company_name)
            )

        for report in REPORT_TOOLS:
            self._register_report_tool(report)

        @tool(name="Search_Companies", annotations=READ_ONLY)
        async def search_companies(
            search_string: Annotated[
                str, Field(description='Part of the company name or an identifier such as LEI or ISIN, e.g. "BASF".')
            ],
            country_code: Annotated[str | None, Field(description='ISO country code to filter by, e.g. "DE".')] = None,
            sector: Annotated[str | None, Field(description="Sector to filter by.")] = None,
            framework: Annotated[
                str | None, Field(description=f"Only companies with data for this framework, one of {FRAMEWORKS}.")
            ] = None,
            limit: Annotated[
                int, Field(description=f"Maximum number of companies to return, 1 to {MAX_SEARCH_RESULTS}.")
            ] = 10,
        ) -> list[dict[str, Any]]:
            """Searches the companies on Dataland by name or identifier (e.g. LEI, ISIN) and returns ALL matches with
            their id, name, headquarters, country, sector and LEI. Use it to find the right company when a name is
            ambiguous, or to find companies by country, sector or available framework."""
            return await self._run(
                "Search_Companies",
                lambda utils: utils.search_companies(search_string, country_code, sector, framework, limit),
            )

        @tool(name="Get_Datapoint", annotations=READ_ONLY)
        async def get_datapoint(
            company_name: CompanyName,
            framework: Annotated[str, Field(description=f"One of {FRAMEWORKS}.")],
            reporting_period: ReportingPeriod,
            data_point_type: Annotated[
                str | None,
                Field(description="The data point type to retrieve (case-insensitive). Omit it to list the types."),
            ] = None,
        ) -> dict[str, Any]:
            """Retrieves a single data point (one KPI) from a company's dataset instead of the whole report. Call it
            WITHOUT data_point_type first to list the available data point types, then again with the type you need.
            Only works for datasets that are stored as individual data points."""
            return await self._run(
                "Get_Datapoint",
                lambda utils: utils.get_datapoint(company_name, framework, reporting_period, data_point_type),
            )

        @tool(name="List_My_Portfolios", annotations=READ_ONLY)
        async def list_my_portfolios() -> list[dict[str, Any]]:
            """Lists the Dataland portfolios of the logged-in user, plus the portfolios shared with them, with name,
            id, number of companies and monitoring settings."""
            return await self._run("List_My_Portfolios", lambda utils: utils.list_portfolios())

        @tool(name="Get_Portfolio_Companies", annotations=READ_ONLY)
        async def get_portfolio_companies(
            portfolio: Annotated[
                str,
                Field(description="Name (case-insensitive) or id of the portfolio; see List_My_Portfolios."),
            ],
        ) -> dict[str, Any]:
            """Lists the companies in one of the logged-in user's portfolios (or one shared with them), with their
            sector, country and the frameworks and reporting periods for which data is available."""
            return await self._run("Get_Portfolio_Companies", lambda utils: utils.get_portfolio_companies(portfolio))

        @tool(name="My_Data_Requests", annotations=READ_ONLY)
        async def my_data_requests(
            state: Annotated[
                str | None,
                Field(description='Only requests in this state, e.g. "Open", "Processing", "Processed", "Withdrawn".'),
            ] = None,
        ) -> list[dict[str, Any]]:
            """Lists the data requests the logged-in user has made on Dataland (requests for data that is not yet
            available), with company, framework, reporting period, state and priority, most recently changed
            first."""
            return await self._run("My_Data_Requests", lambda utils: utils.list_data_requests(state))

        @tool(name="Dataset_QA_Status", annotations=READ_ONLY)
        async def dataset_qa_status(company_name: CompanyName) -> dict[str, Any]:
            """Lists all datasets of a company that the logged-in user may see together with their quality assurance
            (QA) status (Pending, Accepted, Rejected) and whether they are the active version. The report tools only
            return accepted data; use this to find out whether newer data is still in review."""
            return await self._run("Dataset_QA_Status", lambda utils: utils.get_dataset_status(company_name))

        @tool(name="Whoami", annotations=READ_ONLY)
        async def whoami() -> dict[str, Any]:
            """Shows which Dataland user the MCP connector is logged in as: username, name, email, user id and the
            Dataland roles (e.g. ROLE_USER, ROLE_ADMIN) that decide what the other tools may return, plus when the
            login expires, which Dataland environment is queried and the pseudonym under which the user's tool calls
            appear in the server logs. Use it to answer "who am I logged in as" or to explain why a tool shows or hides
            some data."""
            return describe_caller(get_access_token())

    def _register_report_tool(self, report: ReportTool) -> None:
        async def report_tool(company_name: CompanyName, reporting_period: ReportingPeriod) -> dict[str, Any]:
            return await self._run(
                report.name, lambda utils: utils.get_report_data(company_name, reporting_period, report.data_type)
            )

        self.app.tool(name=report.name, description=report.description, annotations=READ_ONLY)(report_tool)

    @staticmethod
    async def _health_check(request: Request) -> Response:
        """Unauthenticated health check (docker health check, deployment verification)."""
        return JSONResponse({"status": "healthy", "service": "DatalandMCP"})

    @staticmethod
    async def _health_stream(request: Request) -> Response:
        """Two server-sent events, STREAM_CHECK_INTERVAL_SECONDS apart.

        Lets the deployment verification check that responses are streamed through the reverse proxy (as the MCP
        streamable-http transport needs) instead of being buffered: the events must arrive at the client apart, too.
        """

        async def events() -> AsyncIterator[str]:
            yield "event: tick\ndata: 1\n\n"
            await anyio.sleep(STREAM_CHECK_INTERVAL_SECONDS)
            yield "event: tick\ndata: 2\n\n"

        return StreamingResponse(events(), media_type="text/event-stream", headers={"Cache-Control": "no-cache"})
