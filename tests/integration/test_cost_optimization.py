"""Cost optimization on the running stand (spec.md §11 T15, T26, FR-07, §6.1, §7.1, S9,
§13 V9; intent session3-ab-pairs Sc3-1, Sc3-3, Sc3-4).

D09 runs as `make scenario S=D09` runs it (PL4: setup resets the stand, then run and the
same `check`); the test then states the T15 table outright, so a change of the expected
table in the scenario cannot pass unnoticed. D07 and D14, the other pairs of session 3,
run the same way and their «Сравнение» tables are checked against the observed results.
The gateway cache (V9) is probed on its own, outside D09.
"""

from __future__ import annotations

import pytest

from scenarios import common, d07_expensive_workload, d09_cost_optimization, run, stand
from scenarios import d14_release_rollback as D14

D07 = d07_expensive_workload
D09 = d09_cost_optimization


@pytest.fixture(scope="module")
def d09() -> tuple[common.Result, list[common.Failure]]:
    return run.execute(D09)


def test_t15_optimized_vs_baseline_equals_the_expected_table(
    d09: tuple[common.Result, list[common.Failure]],
) -> None:
    """T15, FR-07: over the 16 fixtures optimized costs less than baseline, accuracy is
    reported for both, and tokens, gateway cost and accuracy equal the expected table."""
    result, failures = d09
    assert failures == []
    table = {
        mode: {
            k: D09.summary(result, mode)[k]
            for k in ("calls", "prompt_tokens", "completion_tokens", "correct", "misses")
        }
        for mode in ("baseline", "optimized")
    }
    assert table == {
        "baseline": {
            "calls": 16,
            "prompt_tokens": 7221,
            "completion_tokens": 2181,
            "correct": 16,
            "misses": [],
        },
        "optimized": {
            "calls": 16,
            "prompt_tokens": 4295,
            "completion_tokens": 1005,
            "correct": 13,
            "misses": ["T-04", "T-09", "T-13"],
        },
    }
    baseline = D09.summary(result, "baseline")["cost_usd"]
    optimized = D09.summary(result, "optimized")["cost_usd"]
    assert round(baseline, 9) == 27.189
    assert round(optimized, 9) == 1.8915
    assert optimized < baseline


def test_t15_cost_is_the_gateways_and_lands_in_key_spend(
    d09: tuple[common.Result, list[common.Failure]],
) -> None:
    """T15, S6, §5 (refinement of 2026-11-14): each configuration ran on its own cost-* key,
    which starts at zero spend and grew by exactly the costs the gateway returned for its
    calls (the app knows no prices)."""
    result, _ = d09
    assert {entry["mode"]: entry["alias"] for entry in result["modes"]} == {
        "baseline": "cost-baseline",
        "optimized": "cost-optimized",
        "context-only": "cost-context",
        "models-only": "cost-models",
    }
    for entry in result["modes"]:
        assert entry["spend_before"] == 0, entry["alias"]
        grown = entry["spend_after"] - entry["spend_before"]
        assert round(grown, 9) == round(D09.key_cost(result, entry["mode"]), 9), entry["alias"]
        assert round(entry["spend_after"], 9) == round(
            D09.EXPECTED[entry["mode"]]["cost_usd"], 9
        ), entry["alias"]


def test_sc3_3_d09_four_acts_no_cache_and_two_comparisons(
    d09: tuple[common.Result, list[common.Failure]],
) -> None:
    """Intent session3-ab-pairs, Sc3-3: four acts in order baseline, optimized,
    context-only, models-only, no cache fields; the comparison has four observed rows and
    the notes of the A/B pair and of the decomposition."""
    result, failures = d09
    assert failures == []
    assert [entry["mode"] for entry in result["modes"]] == list(D09.MODES)
    assert not {"cache", "cache_logs", "cache_spend"} & set(result)
    c = D09.comparison(result)
    assert [row[1] for row in c.rows] == list(D09.MODES)
    assert [row[5] for row in c.rows] == ["16/16", "13/16", "16/16", "13/16"]
    assert "ухудшились: T-04, T-09, T-13" in c.notes[0]
    assert "контекст меняет только стоимость" in c.notes[1]
    assert "точность меняют модели" in c.notes[2]


@pytest.fixture(scope="module")
def d07() -> tuple[common.Result, list[common.Failure]]:
    return run.execute(D07)


def test_sc3_1_d07_same_key_equal_input_and_the_ratio(
    d07: tuple[common.Result, list[common.Failure]],
) -> None:
    """Intent session3-ab-pairs, Sc3-1, FR-02, S7: both acts on beta-app, team-beta, 16 × 200
    each; equal input tokens; premium costs more than 10× fast; the key's spend grew by
    the sum of both acts and the team's by each act's cost."""
    result, failures = d07
    assert failures == []
    premium, fast = result["premium"], result["fast"]
    for entry, model in ((premium, "support-premium"), (fast, "support-fast")):
        assert (entry["alias"], entry["team_id"], entry["model"]) == (
            "beta-app",
            "team-beta",
            model,
        )
        assert [c["status"] for c in entry["calls"]] == [200] * 16
        team_grown = entry["team_spend_after"] - entry["team_spend_before"]
        assert round(team_grown, 9) == round(D07.run_cost(entry), 9)
    assert D07.run_tokens(premium)[0] == D07.run_tokens(fast)[0]
    assert D07.run_cost(premium) > 10 * D07.run_cost(fast) > 0
    total = fast["spend_after"] - premium["spend_before"]
    assert round(total, 9) == round(D07.run_cost(premium) + D07.run_cost(fast), 9)
    rows = D07.comparison(result).rows
    assert [row[:3] for row in rows] == [
        ["1", "support-premium", "16/16"],
        ["2", "support-fast", "16/16"],
    ]


def test_sc3_4_d14_comparison_of_versions_a_and_b() -> None:
    """Intent session3-ab-pairs, Sc3-4, T27: D14 passes and its comparison shows A on
    release baseline 16/16 and B on release optimized 13/16, worse on T-04, T-09, T-13."""
    result, failures = run.execute(D14)
    assert failures == []
    c = D14.comparison(result)
    assert [row[:2] + row[4:5] for row in c.rows] == [
        ["A", "baseline", "16/16"],
        ["B", "optimized", "13/16"],
    ]
    assert c.rows[1][-1] == "T-04,T-09,T-13"
    assert "Ухудшились на B: T-04, T-09, T-13" in c.notes[1]


def test_t26_one_parameter_acts_equal_the_expected_table(
    d09: tuple[common.Result, list[common.Failure]],
) -> None:
    """T26, §8.2, FR-07: context-only (baseline's models, trimmed context) keeps baseline's
    output tokens and accuracy at a lower cost; models-only (cheap models, full context)
    keeps baseline's prompt tokens, makes optimized's three mistakes and gives most of
    the saving; the cost per correct answer is the cost over the correct tickets."""
    result, failures = d09
    assert failures == []
    table = {
        mode: {
            k: D09.summary(result, mode)[k]
            for k in ("calls", "prompt_tokens", "completion_tokens", "correct", "misses")
        }
        for mode in ("context-only", "models-only")
    }
    assert table == {
        "context-only": {
            "calls": 16,
            "prompt_tokens": 4299,
            "completion_tokens": 2181,
            "correct": 16,
            "misses": [],
        },
        "models-only": {
            "calls": 16,
            "prompt_tokens": 7220,
            "completion_tokens": 1005,
            "correct": 13,
            "misses": ["T-04", "T-09", "T-13"],
        },
    }
    cost = {mode: D09.summary(result, mode)["cost_usd"] for mode in D09.MODES}
    assert round(cost["context-only"], 9) == 22.806
    assert round(cost["models-only"], 9) == 2.769
    assert cost["optimized"] < cost["models-only"] < cost["context-only"] < cost["baseline"]
    per_correct = {mode: round(D09.summary(result, mode)["per_correct"], 9) for mode in D09.MODES}
    assert per_correct == {
        "baseline": 1.6993125,
        "optimized": 0.1455,
        "context-only": 1.425375,
        "models-only": 0.213,
    }


def test_v9_repeated_identical_request_with_use_cache_is_a_zero_cost_cache_hit() -> None:
    """V9, S9, intent session3-ab-pairs (Sc3-3: the cache is told in D09, not shown): a
    standalone gateway probe outside D09. The first call skips the cache read and stores its
    answer (`no-cache` + `use-cache`, so earlier runs do not matter); the repeated identical
    call with `cache: use-cache` is served by the gateway's cache: it does not reach the
    mock, carries a cache key, returns the same answer, and its spend log row, found by its
    call id, is a cache hit with zero cost."""
    with common.connect() as s:
        key = s.keys[stand.KEYS_BY_ALIAS["alpha-app"].env_name]
        prompt = stand.classify_prompt("T-01", common.fixture("T-01")["text"])
        before = sum(s.mock_requests().values())
        miss = s.gateway.chat(
            key, "support-smart", prompt, cache={"no-cache": True, "use-cache": True}
        )
        middle = sum(s.mock_requests().values())
        hit = s.gateway.chat(key, "support-smart", prompt, cache={"use-cache": True})
        after = sum(s.mock_requests().values())
        assert (miss.status_code, hit.status_code) == (200, 200)
        assert (middle - before, after - middle) == (1, 0)
        assert float(miss.headers["x-litellm-response-cost"]) > 0
        assert "x-litellm-cache-key" in hit.headers
        assert hit.headers.get("x-litellm-response-cost") is None
        assert (
            hit.json()["choices"][0]["message"]["content"]
            == (miss.json()["choices"][0]["message"]["content"])
        )
        call_id = hit.headers["x-litellm-call-id"]
        token = stand.key_hash(key)
        rows = common.poll(
            lambda: [
                r
                for r in s.gateway.spend_logs(api_key=token)
                if r.get("litellm_call_id") == call_id
            ],
            bool,
        )
    assert [(r.get("cache_hit"), r.get("spend"), r.get("model_group")) for r in rows] == [
        ("True", 0.0, "support-smart")
    ]
