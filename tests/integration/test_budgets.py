"""Budgets on the running stand (spec.md §5, §11 T5, S7, S13, §13 V2, V11).

The tests issue their own keys in the demo teams, so the seeded keys' spend and budgets
are untouched; `make reset` removes any key left in a demo team. Prices and the mock's
usage make every cost below exact (§6.1, §6.3).
"""

from __future__ import annotations

import time
from collections.abc import Iterator
from datetime import datetime

import httpx
import pytest

from scenarios import common, stand

TICKET = "T-07"
PREMIUM, SMART, FAST = "support-premium", "support-smart", "support-fast"
# Three classify calls of T-07 on support-premium (0.3735 each) cross it.
BETA_BUDGET = 1.0
# Two on support-smart (0.0552 each) cross it.
PERIOD_BUDGET = 0.1
PERIOD_S = 60
# Spent and refused at least this long before the period ends (calls, spend write, margin).
PERIOD_MARGIN_S = stand.SPEND_WAIT_S + 5
# From the refusal to the restore at most: the rest of the period, the reset job's longest
# interval (S13) and a margin for the job and the poll.
RESTORE_BOUND_S = PERIOD_S + stand.BUDGET_RESET_MAX_S + 5


@pytest.fixture(scope="module")
def clients() -> Iterator[tuple[stand.Gateway, stand.MockControl]]:
    gateway, mock = stand.connect()
    stand.seed(gateway)
    yield gateway, mock
    gateway.close()
    mock.close()


def _issue(
    gateway: stand.Gateway,
    alias: str,
    team: str,
    model: str,
    budget: float,
    budget_duration: str | None = None,
) -> str:
    gateway.key_delete(row["token"] for row in gateway.keys(alias=alias))
    spec = stand.KeySpec(alias, team, (model,), budget, 600, "")
    return gateway.key_generate(spec, budget_duration=budget_duration)


@pytest.fixture
def issued(clients: tuple[stand.Gateway, stand.MockControl]) -> Iterator[list[str]]:
    """Keys a test issues; deleted after it."""
    keys: list[str] = []
    yield keys
    clients[0].key_delete(stand.key_hash(k) for k in keys)


def _call(gateway: stand.Gateway, key: str, model: str) -> httpx.Response:
    ticket = common.fixture(TICKET)
    return gateway.chat(key, model, stand.classify_prompt(TICKET, ticket["text"]))


def _spend_to(gateway: stand.Gateway, key: str, model: str, budget: float) -> list[float]:
    """Served calls one after another until their cost reaches `budget` (at most 10)."""
    costs: list[float] = []
    while sum(costs) < budget and len(costs) < 10:
        response = _call(gateway, key, model)
        assert response.status_code == 200, (len(costs), response.text[:300])
        costs.append(float(response.headers["x-litellm-response-cost"]))
    return costs


def _primary_requests(mock: stand.MockControl) -> int:
    return mock.counters()["primary"]["requests"]


def test_t5_budget_reached_next_request_refused_other_team_still_works(
    clients: tuple[stand.Gateway, stand.MockControl], issued: list[str]
) -> None:
    """T5, FR-02, §5, S7, V2: a team-beta key is served up to and including the request
    that crosses its budget; the next request is 429 `budget_exceeded`, right away and after
    the spend is written, and never reaches the provider; a team-alpha key is served right
    after and its spend holds only its own call."""
    gateway, mock = clients
    beta = _issue(gateway, "t5-beta", "team-beta", PREMIUM, BETA_BUDGET)
    alpha = _issue(gateway, "t5-alpha", "team-alpha", FAST, 1.0)
    issued += [beta, alpha]

    costs = _spend_to(gateway, beta, PREMIUM, BETA_BUDGET)
    assert len(costs) == 3
    assert sum(costs[:-1]) < BETA_BUDGET <= sum(costs)
    served = _primary_requests(mock)

    # V2: the gateway counts the spend in memory, so the very next request is refused.
    first = _call(gateway, beta, PREMIUM)
    assert (first.status_code, common.error_type(first.json())) == (429, "budget_exceeded")

    spend = stand.wait_for_spend(gateway, beta, sum(costs))
    assert stand.costs_equal(spend, sum(costs)) and spend >= BETA_BUDGET
    again = _call(gateway, beta, PREMIUM)
    assert (again.status_code, common.error_type(again.json())) == (429, "budget_exceeded")
    assert _primary_requests(mock) == served

    other = _call(gateway, alpha, FAST)
    assert other.status_code == 200, other.text[:300]
    assert _primary_requests(mock) == served + 1
    alpha_cost = float(other.headers["x-litellm-response-cost"])
    assert stand.costs_equal(stand.wait_for_spend(gateway, alpha, alpha_cost), alpha_cost)
    assert stand.costs_equal(gateway.key_info(beta)["spend"], sum(costs))


def test_v11_s13_periodic_budget_is_restored_after_its_period(
    clients: tuple[stand.Gateway, stand.MockControl], issued: list[str]
) -> None:
    """S13, V11, FR-02: a key with `budget_duration: 1m` is refused once its budget is
    spent, and after the period ends on the next whole minute the gateway's budget reset
    job (every 5-10 s) zeroes its spend, moves the period end by 60 s, and the key is
    served again, within the period plus the job's longest interval after the refusal."""
    gateway, _ = clients
    left = stand.seconds_to_minute_boundary()
    if left < PERIOD_MARGIN_S:
        time.sleep(left + 0.5)
    key = _issue(gateway, "t5-period", "team-beta", SMART, PERIOD_BUDGET, "1m")
    issued.append(key)
    info = gateway.key_info(key)
    period_end = datetime.fromisoformat(info["budget_reset_at"])
    assert info["budget_duration"] == "1m"
    assert (period_end.second, period_end.microsecond) == (0, 0)
    assert 0 < period_end.timestamp() - time.time() <= PERIOD_S

    costs = _spend_to(gateway, key, SMART, PERIOD_BUDGET)
    assert len(costs) == 2
    assert stand.costs_equal(stand.wait_for_spend(gateway, key, sum(costs)), sum(costs))
    refused = _call(gateway, key, SMART)
    assert (refused.status_code, common.error_type(refused.json())) == (429, "budget_exceeded")
    assert time.time() < period_end.timestamp()

    started = time.monotonic()
    while True:
        restored = gateway.key_info(key)
        if restored["budget_reset_at"] != info["budget_reset_at"]:
            break
        assert time.monotonic() - started <= RESTORE_BOUND_S, "budget not reset in time"
        time.sleep(1.0)
    assert time.time() >= period_end.timestamp()
    next_end = datetime.fromisoformat(restored["budget_reset_at"])
    assert (next_end - period_end).total_seconds() == PERIOD_S
    assert restored["spend"] == 0.0

    served = _call(gateway, key, SMART)
    assert served.status_code == 200, served.text[:300]
