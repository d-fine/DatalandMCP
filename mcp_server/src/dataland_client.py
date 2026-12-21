"""Authenticated access to the generated Dataland API clients (backend, users, data sourcing)."""

from __future__ import annotations

import os
import threading
from functools import cached_property
from typing import Any
from urllib.parse import urljoin

import dataland_backend
import dataland_data_sourcing
import dataland_users
import urllib3

DEFAULT_DATALAND_BASE_URL = "https://dataland.com"

#: (connect, read) timeout in seconds of every call to Dataland. The generated clients wait forever by default, which
#: would block one of the worker threads that all tool calls share. The read timeout applies to each read from the
#: socket, not to the whole response, so large reports that keep arriving are not cut off.
REQUEST_TIMEOUT_SECONDS: tuple[float, float] = (5.0, 30.0)

#: Failed connection attempts are retried (the request has not reached Dataland yet). Nothing else is: retrying
#: after a read timeout would send the same, apparently expensive request to Dataland again while the model waits.
RETRIES = urllib3.Retry(total=2, connect=2, read=False, status=False, other=False, redirect=2)

# One connection pool per Dataland service, shared by all clients (i.e. all users). Authentication is not part of the
# pool: every client sends the token of its own user in the Authorization header of each request.
_pool_lock = threading.Lock()
_shared_pools: dict[str, urllib3.PoolManager] = {}


def get_dataland_base_url() -> str:
    """Base URL of the Dataland environment the server talks to.

    Read from DATALAND_BASE_URL (e.g. https://clone.dataland.com to run against the clone server) and
    defaults to production. It must be the environment whose Keycloak issues the tokens the server accepts
    (KEYCLOAK_BASE_URL), otherwise the backend rejects the forwarded user tokens.
    """
    return (os.getenv("DATALAND_BASE_URL") or DEFAULT_DATALAND_BASE_URL).rstrip("/")


def _shared_pool_for(api_client) -> urllib3.PoolManager:
    """The connection pool of the first client of a service, reused by all later clients of that service."""
    host = api_client.configuration.host
    with _pool_lock:
        pool = _shared_pools.get(host)
        if pool is None:
            pool = _shared_pools[host] = api_client.rest_client.pool_manager
        return pool


class _RestClientWithTimeout:
    """The REST client of a generated API client, with REQUEST_TIMEOUT_SECONDS as default timeout of each request."""

    def __init__(self, rest_client: Any) -> None:
        self._rest_client = rest_client

    def request(self, *args: Any, _request_timeout: Any = None, **kwargs: Any) -> Any:
        timeout = _request_timeout if _request_timeout is not None else REQUEST_TIMEOUT_SECONDS
        return self._rest_client.request(*args, _request_timeout=timeout, **kwargs)

    def __getattr__(self, name: str) -> Any:
        return getattr(self._rest_client, name)


class DatalandClient:
    """The Dataland APIs, authenticated with one token (a user's Keycloak access token or an API key).

    Each API client is created on first use and then reused for the lifetime of this object; the underlying HTTP
    connections are shared between all DatalandClients (keep-alive).
    """

    def __init__(self, dataland_url: str, api_key: str) -> None:
        self.dataland_url = dataland_url.rstrip("/")
        self.api_key = api_key

    def _api_client(self, package, path: str):
        config = package.Configuration(access_token=self.api_key, host=urljoin(self.dataland_url + "/", path))
        config.retries = RETRIES
        api_client = package.ApiClient(config)
        api_client.rest_client.pool_manager = _shared_pool_for(api_client)
        api_client.rest_client = _RestClientWithTimeout(api_client.rest_client)
        return api_client

    @cached_property
    def backend_client(self) -> dataland_backend.ApiClient:
        return self._api_client(dataland_backend, "api")

    @cached_property
    def users_client(self) -> dataland_users.ApiClient:
        return self._api_client(dataland_users, "users")

    @cached_property
    def data_sourcing_client(self) -> dataland_data_sourcing.ApiClient:
        return self._api_client(dataland_data_sourcing, "data-sourcing")

    @cached_property
    def company_api(self) -> dataland_backend.CompanyDataControllerApi:
        return dataland_backend.CompanyDataControllerApi(self.backend_client)

    @cached_property
    def meta_api(self) -> dataland_backend.MetaDataControllerApi:
        return dataland_backend.MetaDataControllerApi(self.backend_client)

    @cached_property
    def datapoint_api(self) -> dataland_backend.DataPointControllerApi:
        return dataland_backend.DataPointControllerApi(self.backend_client)

    @cached_property
    def sfdr_api(self) -> dataland_backend.SfdrDataControllerApi:
        return dataland_backend.SfdrDataControllerApi(self.backend_client)

    @cached_property
    def eu_taxonomy_fin_api(self) -> dataland_backend.EutaxonomyFinancialsDataControllerApi:
        return dataland_backend.EutaxonomyFinancialsDataControllerApi(self.backend_client)

    @cached_property
    def eu_taxonomy_nf_api(self) -> dataland_backend.EutaxonomyNonFinancialsDataControllerApi:
        return dataland_backend.EutaxonomyNonFinancialsDataControllerApi(self.backend_client)

    @cached_property
    def eu_taxonomy_nuclear_gas_api(self) -> dataland_backend.NuclearAndGasDataControllerApi:
        return dataland_backend.NuclearAndGasDataControllerApi(self.backend_client)

    @cached_property
    def lksg_api(self) -> dataland_backend.LksgDataControllerApi:
        return dataland_backend.LksgDataControllerApi(self.backend_client)

    @cached_property
    def pcaf_api(self) -> dataland_backend.PcafDataControllerApi:
        return dataland_backend.PcafDataControllerApi(self.backend_client)

    @cached_property
    def portfolio_api(self) -> dataland_users.PortfolioControllerApi:
        return dataland_users.PortfolioControllerApi(self.users_client)

    @cached_property
    def request_api(self) -> dataland_data_sourcing.EnhancedRequestControllerApi:
        return dataland_data_sourcing.EnhancedRequestControllerApi(self.data_sourcing_client)


def build_client_from_token(token: str) -> DatalandClient:
    """Build a DatalandClient for the configured Dataland environment, authenticated with the given token.

    The token is sent as Bearer token with every request: the caller's Keycloak access token in hosted mode, or the
    API key in local stdio mode.
    """
    return DatalandClient(dataland_url=get_dataland_base_url(), api_key=token)
