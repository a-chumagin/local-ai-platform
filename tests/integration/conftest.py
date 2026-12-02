"""Integration level: needs the stand up, never starts it (PL3)."""

import pytest
from _stand import gateway_url, mock_url, read_env, require_stand


@pytest.fixture(scope="session", autouse=True)
def _stand_is_up() -> None:
    require_stand()


@pytest.fixture(scope="session")
def gateway() -> str:
    return gateway_url(read_env())


@pytest.fixture(scope="session")
def mock() -> str:
    return mock_url(read_env())


@pytest.fixture(scope="session")
def mock_key() -> str:
    key = read_env().get("MOCK_PROVIDER_KEY")
    assert key, "no MOCK_PROVIDER_KEY in .env: run 'make up'"
    return key
