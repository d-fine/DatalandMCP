"""Shared test setup.

The Dataland API clients (dataland_backend, ...) are generated at build time from the live OpenAPI specs of
Dataland, so they are usually not installed where the unit tests run (e.g. in CI). If they cannot be imported they
are replaced by mocks; if they are installed (local dev environment) the real ones are used.
"""

import enum
import importlib
import os
import sys
from unittest.mock import MagicMock

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))

_GENERATED_MODULES = [
    "dataland_backend",
    "dataland_backend.models",
    "dataland_backend.models.sfdr_data",
    "dataland_backend.models.eutaxonomy_financials_data",
    "dataland_backend.models.eutaxonomy_non_financials_data",
    "dataland_backend.models.nuclear_and_gas_data",
    "dataland_backend.models.data_type_enum",
    "dataland_backend.models.qa_status",
    "dataland_community",
    "dataland_documents",
    "dataland_qa",
    "dataland_users",
]



class _DataTypeEnum(str, enum.Enum):
    """Stand-in with the same members as the generated dataland_backend DataTypeEnum."""

    SFDR = "sfdr"
    EUTAXONOMY_MINUS_FINANCIALS = "eutaxonomy-financials"
    EUTAXONOMY_MINUS_NON_MINUS_FINANCIALS = "eutaxonomy-non-financials"
    NUCLEAR_MINUS_AND_MINUS_GAS = "nuclear-and-gas"
    LKSG = "lksg"
    PCAF = "pcaf"


class _QaStatus(str, enum.Enum):
    """Stand-in with the same members as the generated dataland_backend QaStatus."""

    PENDING = "Pending"
    ACCEPTED = "Accepted"
    REJECTED = "Rejected"


#: True when the real generated clients are installed (local dev environment); then they are used by all tests
USING_REAL_CLIENTS = True
try:
    importlib.import_module("dataland_backend")
except ImportError:
    USING_REAL_CLIENTS = False
    for module_name in _GENERATED_MODULES:
        sys.modules[module_name] = MagicMock(name=module_name)
    # Enums must be real enums, otherwise nothing that iterates or compares them can be tested
    sys.modules["dataland_backend.models.data_type_enum"].DataTypeEnum = _DataTypeEnum
    sys.modules["dataland_backend.models.qa_status"].QaStatus = _QaStatus

KEYCLOAK_ENV = {
    "KEYCLOAK_BASE_URL": "https://dataland.example/keycloak",
    "KEYCLOAK_REALM": "datalandsecurity",
    "MCP_OAUTH_CLIENT_ID": "dataland-mcp",
    "MCP_OAUTH_CLIENT_SECRET": "super-secret-value",
    "MCP_PUBLIC_BASE_URL": "https://mcp.dataland.example",
}


@pytest.fixture
def keycloak_env(monkeypatch):
    """Sets the complete OAuth configuration the hosted server needs."""
    for name, value in KEYCLOAK_ENV.items():
        monkeypatch.setenv(name, value)
    return dict(KEYCLOAK_ENV)
