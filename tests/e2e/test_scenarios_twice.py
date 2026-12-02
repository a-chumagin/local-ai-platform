"""Every registered scenario twice from a reset stand (spec.md §11 e2e, invariant 4, PL4).

The tests take the same path as `make scenario`: `run.execute` (setup →
run → check). A run passes when `check` returns no failures; the two runs
must give equal results after `common.normalize` (ids removed).
"""

from __future__ import annotations

import pytest

from scenarios import common, run


@pytest.fixture(scope="module", autouse=True)
def reset_stand() -> None:
    """§11: the e2e level starts from a reset stand."""
    common.reset_stand()


@pytest.mark.parametrize("scenario_id", list(run.REGISTRY))
def test_inv4_scenario_passes_twice_with_equal_results(scenario_id: str) -> None:
    """Invariant 4, §11 e2e, PRD §5 (D01-D11, plan.md step 11): two runs of the scenario both
    pass their check and give the same result, ignoring request IDs and key tokens."""
    module = run.REGISTRY[scenario_id]
    results = []
    for attempt in (1, 2):
        result, failures = run.execute(module)
        assert failures == [], (scenario_id, attempt, failures)
        results.append(common.normalize(result))
    assert results[0] == results[1], scenario_id
