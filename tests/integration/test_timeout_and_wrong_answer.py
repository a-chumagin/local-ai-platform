"""Timeout and a wrong answer with HTTP 200 on the running stand (spec.md §11 T23, T24,
§8.2, FR-04, FR-07, invariant 5).

D12 and D13 run as `make scenario` runs them (PL4: setup, run, the same `check`); the
tests then state the T23 and T24 figures outright.
"""

from __future__ import annotations

import pytest

from scenarios import common, d12_timeout, d13_wrong_answer, run

D12, D13 = d12_timeout, d13_wrong_answer


@pytest.fixture(scope="module")
def d12() -> tuple[common.Result, list[common.Failure]]:
    return run.execute(D12)


@pytest.fixture(scope="module")
def d13() -> tuple[common.Result, list[common.Failure]]:
    return run.execute(D13)


def test_t23_timeout_fails_within_the_bound(
    d12: tuple[common.Result, list[common.Failure]],
) -> None:
    """T23, FR-04, invariant 5: a provider that holds the call 30 s fails the request in
    at most 1 + 2 upstream calls, below 30 s, with 502 and the gateway's timeout (408);
    the backup is never called; with the provider answering, the same request is 200."""
    result, failures = d12
    assert failures == []
    hung, normal = result["timeout"], result["normal"]
    error = hung["call"]["body"]["error"]
    assert hung["call"]["status"] == 502
    assert (error["type"], error["upstream_status"]) == ("upstream_error", 408)
    assert 1 <= hung["mock"]["primary"]["requests"] <= 3
    assert hung["mock"]["backup"]["requests"] == 0
    assert hung["duration_ms"] < 30_000
    assert normal["call"]["status"] == 200
    assert normal["mock"]["primary"] == {"requests": 1, "injected": 0}


def test_t24_wrong_answer_has_http_200(
    d13: tuple[common.Result, list[common.Failure]],
) -> None:
    """T24, §8.2: support-fast on T-04 answers 200 with a cost and a category that differs
    from the label; support-smart answers with the label's category and priority."""
    result, failures = d13
    assert failures == []
    fast, smart = result["fast"]["call"], result["smart"]["call"]
    assert (fast["status"], smart["status"]) == (200, 200)
    assert fast["body"]["cost_usd"] > 0
    assert fast["body"]["category"] != "technical"
    assert (smart["body"]["category"], smart["body"]["priority"]) == ("technical", "medium")
