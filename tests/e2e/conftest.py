"""E2E level: needs the stand up, never starts it (PL3)."""

import pytest
from _stand import require_stand


@pytest.fixture(scope="session", autouse=True)
def _stand_is_up() -> None:
    require_stand()
