"""Run levels (PL1): a test's directory gives its marker."""

from pathlib import Path

import pytest

_LEVELS = {"unit", "integration", "e2e"}


def pytest_collection_modifyitems(items: list[pytest.Item]) -> None:
    tests_dir = Path(__file__).parent
    for item in items:
        level = item.path.relative_to(tests_dir).parts[0]
        if level in _LEVELS:
            item.add_marker(getattr(pytest.mark, level))
