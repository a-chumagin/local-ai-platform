"""Scenario checks as pure functions on recorded results (plan.md PL4, spec.md §8, §11 unit).

The JSON files in scenario_results/ are results of `run()` recorded on the
stand (key tokens and masks replaced by placeholders). Each scenario's
`check` passes on its recording and names the broken expectation on a
mutated copy; the CLI output is built from the same `check`.
"""

from __future__ import annotations

import copy
import json
from collections.abc import Callable
from pathlib import Path

import pytest
import yaml

from scenarios import (
    common,
    d01_happy_path,
    d02_multiple_clients,
    d03_unauthorized,
    d04_slow_provider,
    d05_provider_outage,
    d06_rate_limit,
    d07_expensive_workload,
    d09_cost_optimization,
    d10_sensitive_content,
    d11_alerts,
    d12_timeout,
    d13_wrong_answer,
    d14_release_rollback,
    d15_where_it_broke,
    run,
    stand,
)

RECORDED = Path(__file__).parent / "scenario_results"
# Every registered scenario; each has a recorded passing result.
SCENARIOS = [
    "D01",
    "D02",
    "D03",
    "D04",
    "D05",
    "D06",
    "D07",
    "D09",
    "D10",
    "D11",
    "D12",
    "D13",
    "D14",
    "D15",
]


def recorded(scenario_id: str) -> dict:
    return json.loads((RECORDED / f"{scenario_id.lower()}.json").read_text(encoding="utf-8"))


def failed(module, result: dict) -> set[str]:
    return {f.expectation for f in module.check(result)}


# --- contract and registry -----------------------------------------------------


def test_pl4_registry_holds_every_built_scenario_with_the_module_contract() -> None:
    """PL4, PRD §5, §8.2, Sab-2: D01-D15 are registered; each exports setup, run, check,
    reset and its Russian texts (PL5); IDs match the module."""
    assert list(run.REGISTRY) == SCENARIOS
    for sid, module in run.REGISTRY.items():
        assert sid == module.ID
        for name in ("setup", "run", "check", "reset", "report", "links"):
            assert callable(getattr(module, name)), (sid, name)
        assert module.TITLE and module.GOAL and module.STEPS and module.HOW_TO_READ
        assert module.EXPECTATIONS


@pytest.mark.parametrize("scenario_id", SCENARIOS)
def test_pl4_check_passes_on_recorded_result(scenario_id: str) -> None:
    """PL4, §8: the recorded result of a passing run gives no failures."""
    assert run.REGISTRY[scenario_id].check(recorded(scenario_id)) == []


@pytest.mark.parametrize("scenario_id", SCENARIOS)
def test_pl4_failures_name_declared_expectations(scenario_id: str) -> None:
    """§8: every failure points at an expectation the output prints with its mark."""
    module = run.REGISTRY[scenario_id]
    for mutate in MUTATIONS[scenario_id]:
        result = copy.deepcopy(recorded(scenario_id))
        mutate[1](result)
        names = failed(module, result)
        assert names, mutate[0]
        assert names <= set(module.EXPECTATIONS), names


# --- D01 -----------------------------------------------------------------------


def _d01_wrong_category(r: dict) -> None:
    r["analyze"]["body"]["category"] = "technical"


def _d01_cost_off(r: dict) -> None:
    r["analyze"]["body"]["cost_usd"] += 2e-9


def _d01_header_mismatch(r: dict) -> None:
    r["workflow"]["request_id_header"] = "something-else"


def _d01_extra_mock_call(r: dict) -> None:
    r["mock_requests"][2]["primary"] += 1


def _d01_workflow_cost_out_of_bounds(r: dict) -> None:
    r["workflow"]["body"]["cost_usd"] = 1.0


def _d01_workflow_failed(r: dict) -> None:
    r["workflow"] = {"status": 502, "request_id_header": "x", "body": {"error": {}}}


def test_d01_check_flags_each_broken_expectation() -> None:
    """D01, FR-01, FR-02: wrong label, cost not equal to tokens × test price, mismatched
    request ID, an unexpected provider call, workflow cost outside the price bounds and a
    failed workflow are each reported under their expectation."""
    cases = {
        "analyze": _d01_wrong_category,
        "analyze_cost": _d01_cost_off,
        "request_id": _d01_header_mismatch,
        "mock": _d01_extra_mock_call,
        "workflow_cost": _d01_workflow_cost_out_of_bounds,
        "workflow": _d01_workflow_failed,
    }
    for expectation, mutate in cases.items():
        result = recorded("D01")
        mutate(result)
        assert expectation in failed(d01_happy_path, result), expectation


def test_d01_same_request_id_for_both_calls_fails() -> None:
    """D01, §7.1: each response carries its own request ID."""
    result = recorded("D01")
    rid = result["analyze"]["body"]["request_id"]
    result["workflow"]["body"]["request_id"] = rid
    result["workflow"]["request_id_header"] = rid
    assert failed(d01_happy_path, result) == {"request_id"}


# --- D02 -----------------------------------------------------------------------


def _d02(r: dict, alias: str) -> dict:
    return next(c for c in r["clients"] if c["alias"] == alias)


def _d02_alpha_premium_served(r: dict) -> None:
    beta_call = copy.deepcopy(_d02(r, "beta-app")["calls"][1])
    _d02(r, "alpha-app")["calls"][1] = beta_call


def _d02_same_token(r: dict) -> None:
    _d02(r, "beta-app")["token"] = _d02(r, "alpha-app")["token"]


def _d02_beta_spend_includes_alpha(r: dict) -> None:
    _d02(r, "beta-app")["spend_after"] += _d02(r, "alpha-app")["calls"][0]["body"]["cost_usd"]


def _d02_not_seed_state(r: dict) -> None:
    _d02(r, "alpha-app")["spend_before"] = 0.0


def _d02_team_spend_differs(r: dict) -> None:
    _d02(r, "beta-app")["team_spend"] += 0.1


def _d02_alpha_sees_premium(r: dict) -> None:
    _d02(r, "alpha-app")["models"] = ["support-fast", "support-premium", "support-smart"]


def _d02_different_answer(r: dict) -> None:
    _d02(r, "beta-app")["calls"][0]["body"]["usage"]["prompt_tokens"] += 1


def _d02_wrong_team(r: dict) -> None:
    _d02(r, "alpha-app")["team_id"] = "team-beta"


def test_d02_check_flags_each_broken_expectation() -> None:
    """D02, FR-01, FR-05, FR-02, §5: alpha served on support-premium, one key for both
    teams, a key's spend holding the other team's call, a start outside the seed state,
    team spend not equal to the key's, a wrong model list and unequal answers to the same
    request are each reported."""
    cases = {
        "premium": _d02_alpha_premium_served,
        "distinct_keys": _d02_same_token,
        "spend": _d02_beta_spend_includes_alpha,
        "spend_before": _d02_not_seed_state,
        "team_spend": _d02_team_spend_differs,
        "models": _d02_alpha_sees_premium,
        "same_request": _d02_different_answer,
    }
    for expectation, mutate in cases.items():
        result = recorded("D02")
        mutate(result)
        assert expectation in failed(d02_multiple_clients, result), expectation
    result = recorded("D02")
    _d02_wrong_team(result)
    assert "distinct_keys" in failed(d02_multiple_clients, result)


# --- D03 -----------------------------------------------------------------------


def _d03_no_key_served(r: dict) -> None:
    r["gateway"]["no_key"] = {"status": 200, "error_type": None}


def _d03_unknown_key_other_type(r: dict) -> None:
    r["gateway"]["unknown_key"]["error_type"] = "auth_error"


def _d03_foreign_model_served(r: dict) -> None:
    r["gateway"]["foreign_model"] = {"status": 200, "error_type": None}


def _d03_app_passes_403(r: dict) -> None:
    r["app"]["status"] = 403


def _d03_provider_reached(r: dict) -> None:
    r["mock_requests"][1]["primary"] += 1


def test_d03_check_flags_each_broken_expectation() -> None:
    """D03, FR-05, §5, §7.1: a request served without a key, a different refusal type for
    an unknown key, a foreign model served, the app passing the gateway's 403 through and
    a refused request reaching the provider are each reported."""
    cases = {
        "no_key": _d03_no_key_served,
        "unknown_key": _d03_unknown_key_other_type,
        "foreign_model": _d03_foreign_model_served,
        "app": _d03_app_passes_403,
        "mock": _d03_provider_reached,
    }
    for expectation, mutate in cases.items():
        result = recorded("D03")
        mutate(result)
        assert failed(d03_unauthorized, result) == {expectation}, expectation


# --- D07 -----------------------------------------------------------------------


def _d07_budget_refusal(r: dict) -> None:
    call = r["premium"]["calls"][-1]
    call.update(status=502, model=None, usage=None, cost_usd=None, error="budget_exceeded")


def _d07_cost_off(r: dict) -> None:
    r["fast"]["calls"][0]["cost_usd"] += 1e-6


def _d07_log_missing(r: dict) -> None:
    r["premium"]["logs"]["count"] = 15


def _d07_spend_not_written(r: dict) -> None:
    r["premium"]["spend_after"] = r["premium"]["spend_before"]


def _d07_cheap_premium(r: dict) -> None:
    r["premium"]["calls"], r["fast"]["calls"] = r["fast"]["calls"], r["premium"]["calls"]


def _d07_over_budget(r: dict) -> None:
    r["fast"]["spend_after"] = 60.0


def _d07_input_differs(r: dict) -> None:
    r["fast"]["calls"][3]["usage"]["prompt_tokens"] += 1


def _d07_team_not_charged(r: dict) -> None:
    r["fast"]["team_spend_after"] = r["fast"]["team_spend_before"]


def _d07_team_charged_between_acts(r: dict) -> None:
    """Each act grew team-beta by its own cost, but the team's spend moved between acts."""
    r["fast"]["team_spend_before"] += 1.0
    r["fast"]["team_spend_after"] += 1.0


def _d07_premium_answered_by_fast(r: dict) -> None:
    r["premium"]["calls"][0]["model_group"] = "support-fast"


def _d07_fast_on_other_key(r: dict) -> None:
    r["fast"]["alias"] = "alpha-app"


def test_d07_check_flags_each_broken_expectation() -> None:
    """D07, FR-02, S6, S7, intent session3-ab-pairs Sc3-1: a call refused by the budget, a
    call cost not equal to tokens × test price, a missing spend log, spend not written,
    premium not more than 10× fast, the key over its budget, unequal input tokens, team
    spend not grown and an act on another key are each reported."""
    cases = {
        "served": _d07_budget_refusal,
        "call_cost": _d07_cost_off,
        "logs": _d07_log_missing,
        "spend": _d07_spend_not_written,
        "ratio": _d07_cheap_premium,
        "budget": _d07_over_budget,
        "tokens": _d07_input_differs,
        "team": _d07_team_not_charged,
    }
    assert failed(d07_expensive_workload, recorded("D07")) == set()
    for expectation, mutate in cases.items():
        result = recorded("D07")
        mutate(result)
        assert expectation in failed(d07_expensive_workload, result), expectation
    result = recorded("D07")
    _d07_fast_on_other_key(result)
    assert failed(d07_expensive_workload, result) == {"served"}


def test_sc3_1_d07_team_spend_checked_across_both_acts() -> None:
    """Intent session3-ab-pairs, Sc3-1, S7: team-beta's growth over both acts must equal
    the sum of both acts, not only each act's own growth."""
    result = recorded("D07")
    _d07_team_charged_between_acts(result)
    assert failed(d07_expensive_workload, result) == {"team"}


def test_sc3_1_d07_model_column_is_the_model_that_answered() -> None:
    """Intent session3-ab-pairs, Sc3-1: the table's model is the gateway's model group of
    the answers, and an answer from another model than requested fails "served"."""
    result = recorded("D07")
    _d07_premium_answered_by_fast(result)
    assert failed(d07_expensive_workload, result) == {"served"}
    rows = d07_expensive_workload.comparison(result).rows
    assert rows[0][1] == "support-fast,support-premium"


def test_sc3_1_d07_both_acts_on_beta_app_only_the_model_differs() -> None:
    """Intent session3-ab-pairs, Sc3-1: both acts go through the app on beta-app, client
    beta, team-beta, with the same 16 tickets in the same order; only the model differs;
    alpha-app is not used."""
    m = d07_expensive_workload
    assert (m.CLIENT, m.ALIAS, m.TEAM) == ("beta", "beta-app", "team-beta")
    assert [model for _f, model in m.RUNS] == ["support-premium", "support-fast"]
    result = recorded("D07")
    premium, fast = result["premium"], result["fast"]
    for entry in (premium, fast):
        assert (entry["client"], entry["alias"], entry["team_id"]) == (
            "beta",
            "beta-app",
            "team-beta",
        )
    assert [c["ticket_id"] for c in premium["calls"]] == [c["ticket_id"] for c in fast["calls"]]
    assert [c["ticket_id"] for c in fast["calls"]] == [f["ticket_id"] for f in common.fixtures()]
    assert "alpha-app" not in json.dumps(result)
    assert [a.keys for a in m.ACTS] == [("premium",), ("premium", "fast")]


def test_d07_baseline_traffic_does_not_use_the_measured_models() -> None:
    """D07, §10 seed: the spend logs D07 counts (beta-app on support-premium and on
    support-fast) cannot include the seed's baseline calls."""
    m = d07_expensive_workload
    for _field, model in m.RUNS:
        assert model not in {mm for mm, _ in stand.BASELINE_CALLS.get(m.ALIAS, ())}


# --- D09 -----------------------------------------------------------------------

D09 = d09_cost_optimization
MOCK_TABLE = Path(__file__).parents[2] / "mock-provider" / "src" / "mock_provider" / "answers.json"


def _d09(r: dict, mode: str) -> dict:
    return next(m for m in r["modes"] if m["mode"] == mode)


def _d09_call(r: dict, mode: str, ticket_id: str) -> dict:
    return next(c for c in _d09(r, mode)["calls"] if c["ticket_id"] == ticket_id)


def _d09_throttled(r: dict) -> None:
    _d09_call(r, "optimized", "T-15").update(
        status=502, model=None, usage=None, cost_usd=None, error="throttling_error"
    )


def _d09_baseline_cost_off(r: dict) -> None:
    _d09_call(r, "baseline", "T-01")["cost_usd"] += 1e-6


def _d09_optimized_cost_above_smart(r: dict) -> None:
    call = _d09_call(r, "optimized", "T-02")
    call["cost_usd"] = stand.expected_cost("support-premium", call["usage"])


def _d09_fast_misclassification_hidden(r: dict) -> None:
    label = common.fixture("T-13")
    _d09_call(r, "optimized", "T-13").update(category=label["category"], priority=label["priority"])


def _d09_baseline_wrong_label(r: dict) -> None:
    _d09_call(r, "baseline", "T-05")["priority"] = "high"


def _d09_tokens_off_table(r: dict) -> None:
    call = _d09_call(r, "baseline", "T-03")
    call["usage"]["prompt_tokens"] += 1
    call["cost_usd"] = stand.expected_cost("support-premium", call["usage"])


def _d09_optimized_not_cheaper(r: dict) -> None:
    for call in _d09(r, "optimized")["calls"]:
        call["cost_usd"] *= 20


def _d09_spend_not_written(r: dict) -> None:
    mode = _d09(r, "baseline")
    mode["spend_after"] = mode["spend_before"]


def _d09_not_seed_state(r: dict) -> None:
    _d09(r, "optimized")["spend_before"] += 1.0


def test_d09_check_flags_each_broken_expectation() -> None:
    """D09, FR-07, S6, S9: a refused workflow, a baseline cost not equal to tokens ×
    premium price, an optimized cost above the smart price, a hidden or an extra
    misclassification, totals off the expected table, optimized not cheaper, spend not
    written or not from seed are each reported under their expectation (the cache act is
    gone, intent session3-ab-pairs Sc3-3)."""
    cases = [
        ("served", _d09_throttled),
        ("call_cost", _d09_baseline_cost_off),
        ("call_cost", _d09_optimized_cost_above_smart),
        ("accuracy", _d09_fast_misclassification_hidden),
        ("accuracy", _d09_baseline_wrong_label),
        ("table", _d09_tokens_off_table),
        ("table", _d09_fast_misclassification_hidden),
        ("cheaper", _d09_optimized_not_cheaper),
        ("spend", _d09_spend_not_written),
        ("spend", _d09_not_seed_state),
    ]
    for expectation, mutate in cases:
        result = recorded("D09")
        mutate(result)
        assert expectation in failed(D09, result), (expectation, mutate.__name__)


def test_d09_tokens_off_table_is_only_a_table_failure() -> None:
    """T15, FR-07: one more prompt token, priced right, is caught by the expected table
    (and the spend the gateway wrote), not passed as a valid run."""
    result = recorded("D09")
    _d09_tokens_off_table(result)
    assert failed(D09, result) == {"table", "spend"}


def test_d09_accuracy_counts_category_and_priority_against_fixture_labels() -> None:
    """D09, FR-07, §6.1: a ticket is correct only if both labels match; the recorded run
    has 16 of 16 in baseline and 13 of 16 in optimized, wrong on exactly T-04, T-09, T-13."""
    result = recorded("D09")
    assert D09.summary(result, "baseline")["correct"] == 16
    optimized = D09.summary(result, "optimized")
    assert (optimized["correct"], optimized["misses"]) == (13, ["T-04", "T-09", "T-13"])
    _d09_call(result, "baseline", "T-07")["category"] = "booking"
    assert D09.summary(result, "baseline")["misses"] == ["T-07"]


def test_d09_expected_misses_are_the_mock_tables_declared_misclassifications() -> None:
    """§6.1, §6.2: the misses D09 expects per mode are the deliberate errors of the models
    the mode classifies with, as the mock's answer table declares them."""
    declared = json.loads(MOCK_TABLE.read_text(encoding="utf-8"))["declared_misclassifications"]
    for mode, (*_who, classify_model, _respond) in D09.MODES.items():
        assert list(D09.MISSES[mode]) == declared[classify_model], mode


def test_d09_expected_table_follows_the_test_prices() -> None:
    """T15, §6.1, S6: the expected baseline cost is its tokens at the premium price; the
    optimized cost lies between its tokens at the fast and at the smart price; optimized is
    cheaper and 13 of 16 against 16 of 16."""
    base, opt = D09.EXPECTED["baseline"], D09.EXPECTED["optimized"]
    assert stand.costs_equal(base["cost_usd"], stand.expected_cost("support-premium", base))
    low = stand.expected_cost("support-fast", opt)
    high = stand.expected_cost("support-smart", opt)
    assert low < opt["cost_usd"] < high
    assert opt["cost_usd"] < base["cost_usd"]
    assert (base["correct"], opt["correct"]) == (16, 16 - len(D09.MISSES["optimized"]))


def test_d09_modes_use_the_workflow_models_and_keys_allowed_to_call_them() -> None:
    """§7.1, §5: baseline is premium → premium, optimized fast → smart; each mode runs on
    its own cost-* key (refinement of 2026-11-14), the app's client of that key, which may
    call its models."""
    models = {mode: (m[3], m[4]) for mode, m in D09.MODES.items()}
    assert models == {
        "baseline": ("support-premium", "support-premium"),
        "optimized": ("support-fast", "support-smart"),
        "context-only": ("support-premium", "support-premium"),
        "models-only": ("support-fast", "support-smart"),
    }
    for _client, alias, team, classify_model, respond_model in D09.MODES.values():
        spec = stand.KEYS_BY_ALIAS[alias]
        assert spec.team_id == team
        assert {classify_model, respond_model} <= set(spec.models), alias
    assert {mode: (m[0], m[1]) for mode, m in D09.MODES.items()} == {
        "baseline": ("cost-baseline", "cost-baseline"),
        "optimized": ("cost-optimized", "cost-optimized"),
        "context-only": ("cost-context", "cost-context"),
        "models-only": ("cost-models", "cost-models"),
    }


def test_d09_each_key_stays_under_its_rpm_limit_and_budget() -> None:
    """§5, D09: every configuration has a key of its own, so one minute of one key holds
    its seed calls and 2 calls per workflow, under the key's rpm limit (two modes on one
    key would not be). Each key's budget holds its seed spend and its configuration's
    cost, so no act resets."""
    aliases = [alias for _client, alias, *_models in D09.MODES.values()]
    assert len(set(aliases)) == len(D09.MODES)
    for mode, (_client, alias, *_models) in D09.MODES.items():
        spec = stand.KEYS_BY_ALIAS[alias]
        calls = len(stand.BASELINE_CALLS.get(alias, ())) + 2 * D09.CALLS_PER_MODE
        assert calls <= spec.rpm_limit < calls + 2 * D09.CALLS_PER_MODE, (alias, calls)
        spend = stand.BASELINE_SPEND.get(alias, 0.0) + D09.EXPECTED[mode]["cost_usd"]
        assert spend < spec.max_budget, (alias, spend)


def test_sc3_3_d09_has_four_acts_and_no_cache() -> None:
    """Intent session3-ab-pairs, Sc3-3: acts baseline, optimized, context-only,
    models-only; no cache act, no cache expectation, no cache field in the result."""
    assert [D09.ACT_MODES[k] for k in range(len(D09.ACTS))] == list(D09.MODES)
    assert len(D09.ACTS) == 4
    assert "cache" not in D09.EXPECTATIONS
    assert not {"cache", "cache_logs", "cache_spend"} & set(recorded("D09"))
    assert not any(hasattr(D09, name) for name in ("CACHE_ALIAS", "CACHE_CALLS", "cache_call"))
    assert all(act.keys == ("modes",) and not act.direct for act in D09.ACTS)


def test_sc3_3_d09_act_2_waits_for_baseline_and_optimized_spend() -> None:
    """Intent session3-ab-pairs, Sc3-3: the spend poll of baseline and optimized moved
    from the cache act into act 2; the recorded run has both keys' spend after act 2."""
    assert D09.ACTS[1].wait == D09.SPEND_WAIT
    for mode in ("baseline", "optimized"):
        assert _d09(recorded("D09"), mode)["spend_after"] is not None


def _d09_context_only_loses_accuracy(r: dict) -> None:
    """context-only made a mistake baseline does not: the context, not the models, hurt."""
    _d09_call(r, "context-only", "T-05")["priority"] = "high"


def _d09_models_only_not_cheaper(r: dict) -> None:
    for call in _d09(r, "models-only")["calls"]:
        call["cost_usd"] *= 20


def _d09_context_only_more_output(r: dict) -> None:
    call = _d09_call(r, "context-only", "T-02")
    call["usage"]["completion_tokens"] += 1
    call["cost_usd"] = stand.expected_cost("support-premium", call["usage"])


def _d09_context_only_spend_not_from_reset(r: dict) -> None:
    """Act 4's key already carried another configuration's spend (not the reset's seed
    state)."""
    entry = _d09(r, "context-only")
    entry["spend_before"] += 27.189
    entry["spend_after"] += 27.189


def _d09_models_only_refused(r: dict) -> None:
    _d09_call(r, "models-only", "T-16").update(
        status=502, model=None, usage=None, cost_usd=None, error="throttling_error"
    )


def test_d09_one_parameter_acts_flag_each_broken_expectation() -> None:
    """§8.2, T26: acts 3 and 4 are checked like the first modes (served, table, spend
    from the reset's seed state) and against baseline: context-only keeps output tokens
    and accuracy, models-only is cheaper."""
    cases = [
        ("accuracy", _d09_context_only_loses_accuracy),
        ("one_parameter", _d09_context_only_loses_accuracy),
        ("table", _d09_context_only_loses_accuracy),
        ("one_parameter", _d09_models_only_not_cheaper),
        ("one_parameter", _d09_context_only_more_output),
        ("table", _d09_context_only_more_output),
        ("spend", _d09_context_only_spend_not_from_reset),
        ("served", _d09_models_only_refused),
    ]
    for expectation, mutate in cases:
        result = recorded("D09")
        mutate(result)
        assert expectation in failed(D09, result), (expectation, mutate.__name__)


def test_d09_cost_per_correct_answer_is_cost_over_correct_tickets() -> None:
    """§8.2, program session 3 ("стоимость успешной задачи"): cost per correct answer is the
    run's gateway cost divided by the correctly classified tickets, None with none correct;
    the recorded run gives the expected values of every configuration."""
    assert D09.cost_per_correct(1.8915, 13) == pytest.approx(0.1455, abs=1e-12)
    assert D09.cost_per_correct(27.189, 16) == pytest.approx(1.6993125, abs=1e-12)
    assert D09.cost_per_correct(50.0, 0) is None
    result = recorded("D09")
    for mode, want in D09.EXPECTED_PER_CORRECT.items():
        t = D09.summary(result, mode)
        assert t["per_correct"] == pytest.approx(t["cost_usd"] / t["correct"], abs=1e-15)
        assert stand.costs_equal(t["per_correct"], want), mode
        assert stand.costs_equal(
            want, D09.EXPECTED[mode]["cost_usd"] / D09.EXPECTED[mode]["correct"]
        )
    # A wrong answer raises the cost per correct answer, though the cost is unchanged.
    _d09_call(result, "baseline", "T-07")["category"] = "booking"
    t = D09.summary(result, "baseline")
    assert t["per_correct"] == pytest.approx(t["cost_usd"] / 15, abs=1e-15)


def test_d09_one_parameter_configurations_change_one_parameter_of_baseline() -> None:
    """§7.3, §8.2: context-only has baseline's models and optimized's context, models-only
    optimized's models and baseline's context; the expected table follows the test
    prices (context-only all premium, models-only between fast and smart)."""
    m, c = D09.MODES, D09.CONTEXT
    assert (m["context-only"][3:], c["context-only"]) == (m["baseline"][3:], c["optimized"])
    assert (m["models-only"][3:], c["models-only"]) == (m["optimized"][3:], c["baseline"])
    ctx, mdl = D09.EXPECTED["context-only"], D09.EXPECTED["models-only"]
    assert stand.costs_equal(ctx["cost_usd"], stand.expected_cost("support-premium", ctx))
    low, high = (stand.expected_cost(x, mdl) for x in ("support-fast", "support-smart"))
    assert low < mdl["cost_usd"] < high
    assert D09.ACT_MODES == {0: "baseline", 1: "optimized", 2: "context-only", 3: "models-only"}


def test_d09_no_act_resets_the_stand(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """§5 (refinement of 2026-11-14), S9: each configuration runs on its own key, so no act
    resets the stand: only setup does, and the Admin UI keeps all four configurations."""
    events: list[str] = []

    class Stop(Exception):
        pass

    def connect():
        events.append("connect")
        raise Stop

    monkeypatch.setattr(common, "reset_stand", lambda: events.append("reset"))
    monkeypatch.setattr(common, "connect", connect)
    for k in range(len(D09.ACTS)):
        with pytest.raises(Stop):
            D09.run_act(k, {})
    assert events == ["connect"] * len(D09.ACTS)
    D09.setup()
    assert events[-1] == "reset"
    assert not any("make reset" in step for step in D09.STEPS[1:])


def test_d09_report_shows_the_modes_misses_and_short_lines() -> None:
    """D09, §8, intent session3-ab-pairs Sc3-3: the comparison table has cost and accuracy
    of every mode, the times are printed, the three misclassifications with expected and
    observed labels; no cache section; lines fit."""
    lines = D09.report(recorded("D09"))
    text = "\n".join(lines)
    assert "27.189000" in text and "1.891500" in text and "16/16" in text and "13/16" in text
    assert "22.806000" in text and "2.769000" in text
    assert "1.699313" in text and "0.145500" in text and "1.425375" in text and "0.213000" in text
    for line in ("T-04: technical/medium → account/low", "T-13: payment/high → technical/medium"):
        assert line in text
    assert "Время ответа приложения" in text and "из кэша" not in text
    for alias in ("cost-baseline", "cost-optimized", "cost-context", "cost-models"):
        assert alias in text, alias
    assert "Admin UI" in text
    assert all(len(line) <= run.WIDTH for line in lines)


# --- D04 -----------------------------------------------------------------------


def _d04_span(r: dict, name: str, model: str | None = None) -> dict:
    return next(
        s for s in r["spans"] if s["name"] == name and (model is None or s["model"] == model)
    )


def _d04_respond_slow(r: dict) -> None:
    """The latency hit respond instead: respond becomes the slowest step."""
    _d04_span(r, "respond")["duration_ms"] = 5000.0


def _d04_latency_on_every_call(r: dict) -> None:
    r["mock"]["injected"] = 2


def _d04_latency_on_other_model(r: dict) -> None:
    r["mock"]["model"] = "support-smart"


def _d04_classify_fast(r: dict) -> None:
    """No delay seen in the trace: every span of the classify branch is short."""
    for span in r["spans"]:
        if span["model"] == "support-fast" or span["name"] == "classify":
            span["duration_ms"] = 20.0


def _d04_gateway_span_missing(r: dict) -> None:
    r["spans"] = [s for s in r["spans"] if s["name"] != "litellm_request"]


def _d04_no_trace(r: dict) -> None:
    r["trace_id"], r["spans"] = None, []


def _d04_workflow_failed(r: dict) -> None:
    r["workflow"] = {"status": 502, "request_id_header": "x", "body": {"error": {}}}


def _d04_gw_span(r: dict, name: str, model: str = "support-fast") -> dict:
    return next(s for s in r["gateway"]["spans"] if s["name"] == name and s["model"] == model)


def _d04_gateway_no_wait(r: dict) -> None:
    """Act 2: the trace shows no wait on classify, nothing is slow."""
    for span in r["gateway"]["spans"]:
        span["duration_ms"] = min(span["duration_ms"], 20.0)


def _d04_gateway_own_span_slow(r: dict) -> None:
    """Act 2: the gateway's own span is as long as the app's call (time inside the
    gateway or at the provider, not before it)."""
    llm = _d04_gw_span(r, "llm.chat")
    _d04_gw_span(r, "litellm_proxy_request")["duration_ms"] = llm["duration_ms"] - 5


def _d04_gateway_provider_delayed(r: dict) -> None:
    r["gateway"]["mock"]["injected"] = 1


def _d04_gateway_no_trace(r: dict) -> None:
    r["gateway"]["trace_id"], r["gateway"]["spans"] = None, []


def test_d04_check_flags_each_broken_expectation() -> None:
    """D04, FR-03, T7: the slow step not classify, latency on every call or on another
    model, no delay visible in the respond branch, a missing gateway span, no trace and a
    failed workflow are each reported."""
    cases = [
        ("slowest", _d04_respond_slow),
        ("injected", _d04_latency_on_every_call),
        ("injected", _d04_latency_on_other_model),
        ("slowest", _d04_classify_fast),
        ("provider", _d04_classify_fast),
        ("trace", _d04_gateway_span_missing),
        ("trace", _d04_no_trace),
        ("workflow", _d04_workflow_failed),
        ("gateway_gap", _d04_gateway_no_wait),
        ("gateway_gap", _d04_gateway_own_span_slow),
        ("gateway_workflow", _d04_gateway_provider_delayed),
        ("gateway_trace", _d04_gateway_no_trace),
    ]
    for expectation, mutate in cases:
        result = recorded("D04")
        mutate(result)
        assert expectation in failed(d04_slow_provider, result), (expectation, mutate.__name__)


def test_d04_slowest_path_follows_the_longest_child_at_each_level() -> None:
    """D04, T7: the slowest path goes root → classify → its LLM call → the gateway's spans
    on the recording, and switches to respond when respond is the longer step."""
    result = recorded("D04")
    names = [s["name"] for s in d04_slow_provider.slowest_path(result["spans"])]
    assert names == [
        "POST /analyze/workflow",
        "classify",
        "llm.chat",
        "litellm_proxy_request",
        "litellm_request",
    ]
    _d04_respond_slow(result)
    assert d04_slow_provider.slowest_path(result["spans"])[1]["name"] == "respond"


def test_d04_slow_branch_tells_provider_from_gateway_on_the_recording() -> None:
    """D04, T7: on the recording, act 1's slow branch has the gateway's span close to
    the app's call (small gap), act 2's has almost the whole call before the gateway;
    both on classify, the same step."""
    result = recorded("D04")
    provider = d04_slow_provider.slow_branch(result["spans"])
    gateway = d04_slow_provider.slow_branch(result["gateway"]["spans"])
    assert provider["step"]["name"] == "classify"
    assert gateway["step"]["name"] == "classify"
    assert provider["gap_ms"] < d04_slow_provider.GATEWAY_OWN_MS
    assert gateway["gap_ms"] > d04_slow_provider.PAUSE_MS - d04_slow_provider.PAUSE_SLACK_MS - (
        d04_slow_provider.GATEWAY_OWN_MS
    )


# --- D10 -----------------------------------------------------------------------


def _d10_spans(r: dict, run_: str, *names: str) -> list[dict]:
    return [s for s in r[run_]["spans"] if s["name"] in names]


def _d10_gateway_leaks_email(r: dict) -> None:
    _d10_spans(r, "redacted", "litellm_request")[0]["found"] = ["email"]


def _d10_app_shows_prompt(r: dict) -> None:
    _d10_spans(r, "redacted", "llm.chat")[0]["shown"] = ["input.value"]


def _d10_gateway_not_redacted(r: dict) -> None:
    """The gateway ignored the redaction header: its spans hold no placeholder."""
    for span in _d10_spans(r, "redacted", "litellm_proxy_request", "litellm_request"):
        span["hidden"] = []


def _d10_server_redacted(r: dict) -> None:
    """The app runs with TRACE_CONTENT=redacted: the full run shows nothing."""
    r["full"]["spans"][0]["ids"]["trace_content"] = "redacted"
    for span in r["full"]["spans"]:
        span["found"] = []


def _d10_full_gateway_silent(r: dict) -> None:
    for span in _d10_spans(r, "full", "litellm_proxy_request", "litellm_request"):
        span["found"] = []


def _d10_header_ignored(r: dict) -> None:
    r["redacted"]["spans"][0]["ids"]["trace_content"] = "full"


def _d10_ticket_id_lost(r: dict) -> None:
    _d10_spans(r, "redacted", "respond")[0]["ids"]["ticket_id"] = None


def _d10_gateway_request_id_lost(r: dict) -> None:
    for span in _d10_spans(r, "redacted", "litellm_proxy_request"):
        span["ids"]["request_id"] = None


def _d10_trace_incomplete(r: dict) -> None:
    r["redacted"]["spans"] = r["redacted"]["spans"][:4]


def test_d10_check_flags_each_broken_expectation() -> None:
    """D10, FR-05, T14: an e-mail in a gateway span, prompt text in an app span, gateway
    spans without the placeholder, the server already redacted, a full run whose gateway
    spans show nothing, the header ignored, lost ids and an incomplete trace are each
    reported."""
    cases = [
        ("redacted", _d10_gateway_leaks_email),
        ("redacted", _d10_app_shows_prompt),
        ("redacted", _d10_gateway_not_redacted),
        ("full", _d10_server_redacted),
        ("full", _d10_full_gateway_silent),
        ("redacted", _d10_header_ignored),
        ("ids", _d10_ticket_id_lost),
        ("ids", _d10_gateway_request_id_lost),
        ("requests", _d10_trace_incomplete),
    ]
    for expectation, mutate in cases:
        result = recorded("D10")
        mutate(result)
        assert expectation in failed(d10_sensitive_content, result), (
            expectation,
            mutate.__name__,
        )


def test_d10_sensitive_strings_come_from_the_fixture() -> None:
    """D10, §9: the strings D10 searches for are the e-mail and the card number of T-16,
    and the recording found both in the full run, so the search is not vacuous."""
    needles = d10_sensitive_content.sensitive_strings()
    text = common.fixture("T-16")["text"]
    assert needles["email"].endswith("@example.com") and needles["email"] in text
    assert len(needles["card"].replace(" ", "")) == 16 and needles["card"] in text
    found = {f for s in recorded("D10")["full"]["spans"] for f in s["found"]}
    assert found == {"email", "card"}


def test_d10_span_view_finds_strings_anywhere_and_splits_content() -> None:
    """D10, T14: a sensitive string is found in any attribute, not only the content ones;
    content attributes holding a placeholder count as hidden, others as shown."""
    needles = {"email": "a.b@example.com", "card": "1111 2222 3333 4444"}
    span = {
        "name": "litellm_request",
        "attributes": {
            "input.value": "redacted-by-litellm",
            "output.value": "__REDACTED__",
            "llm.input_messages.0.message.content": "text",
            "metadata.something": "mail a.b@example.com",
            "metadata.requester_metadata.request_id": "rid",
        },
    }
    view = d10_sensitive_content._span_view(2, span, needles)
    assert view["found"] == ["email"]
    assert view["hidden"] == ["input.value", "output.value"]
    assert view["shown"] == ["llm.input_messages.0.message.content"]
    assert view["ids"]["request_id"] == "rid"


# --- D05 -----------------------------------------------------------------------


def _d05_retry_not_counted(r: dict) -> None:
    r["transient"]["call"]["headers"]["x-litellm-attempted-retries"] = "1"


def _d05_transient_reached_backup(r: dict) -> None:
    r["transient"]["mock"]["backup"]["requests"] = 1


def _d05_transient_failed(r: dict) -> None:
    r["transient"]["call"].update(status=503, served_by=None)


def _d05_no_fallback(r: dict) -> None:
    r["fallback"]["call"].update(status=503, served_by=None, model=None)


def _d05_fallback_from_primary(r: dict) -> None:
    r["fallback"]["call"]["served_by"] = "primary"
    r["fallback"]["call"]["headers"]["x-litellm-attempted-fallbacks"] = "0"


def _d05_primary_tried_once(r: dict) -> None:
    r["fallback"]["mock"]["primary"] = {"requests": 1, "injected": 1}


def _d05_act3_fell_back(r: dict) -> None:
    r["no_fallback"]["call"].update(status=200, served_by="backup")
    r["no_fallback"]["call"]["headers"]["x-litellm-attempted-fallbacks"] = "1"
    r["no_fallback"]["mock"]["backup"]["requests"] = 1


def _d05_act3_backup_called(r: dict) -> None:
    r["no_fallback"]["mock"]["backup"]["requests"] = 1


def _d05_act3_cooled_on_first_try(r: dict) -> None:
    # What act 3 got on the stand without its wait (2026-11-23): 429, one primary call.
    r["no_fallback"]["call"]["status"] = 429
    r["no_fallback"]["mock"]["primary"] = {"requests": 1, "injected": 1}


def _d05_act3_another_model(r: dict) -> None:
    r["no_fallback"]["call"]["sent"]["model"] = "support-fast"


def _d05_act3_without_the_flag(r: dict) -> None:
    del r["no_fallback"]["call"]["sent"]["disable_fallbacks"]


def _d05_act2_with_the_flag(r: dict) -> None:
    r["fallback"]["call"]["sent"]["disable_fallbacks"] = True


def _d05_over_the_bound(r: dict) -> None:
    r["bounded"]["mock"]["primary"] = {"requests": 4, "injected": 4}
    r["bounded"]["mock"]["backup"] = {"requests": 3, "injected": 3}


def _d05_backup_never_tried(r: dict) -> None:
    r["bounded"]["mock"]["backup"] = {"requests": 0, "injected": 0}


def _d05_app_answers(r: dict) -> None:
    r["bounded"]["call"].update(status=200, body={"category": "billing"})


def _d05_app_error_type(r: dict) -> None:
    r["bounded"]["call"]["body"]["error"]["type"] = "internal_error"


def _d05_backup_answered_in_act3(r: dict) -> None:
    r["bounded"]["mock"]["backup"]["injected"] -= 1


def _d05_still_on_backup(r: dict) -> None:
    r["recovery"]["call"]["served_by"] = "backup"
    r["recovery"]["call"]["headers"]["x-litellm-attempted-fallbacks"] = "1"


def _d05_recovery_failed(r: dict) -> None:
    r["recovery"]["call"].update(status=503, served_by=None)


def _d05_recovery_too_slow(r: dict) -> None:
    r["recovery"]["duration_ms"] = (d05_provider_outage.RECOVERY_WAIT_S + 60) * 1000


def test_d05_check_flags_each_broken_expectation() -> None:
    """D05, FR-04, §6.4, T8, T9, T12, invariant 5, Sab-1: a retry not counted, a transient
    failure that reached the backup or failed, no fallback, a fallback served by the
    primary, a primary tried once, act 3 (no fallback) answered by the backup, calling
    it, cooled on its first try, or sending another request than act 2's plus the flag,
    more than 6 upstream calls, the backup never tried, an
    app answer or a wrong error type on both down, a backup answer in act 3, recovery
    still on the backup, failed or too slow are each reported under their expectation."""
    cases = {
        "transient": (_d05_retry_not_counted, _d05_transient_reached_backup, _d05_transient_failed),
        "fallback": (_d05_no_fallback, _d05_fallback_from_primary, _d05_primary_tried_once),
        "no_fallback": (
            _d05_act3_fell_back,
            _d05_act3_backup_called,
            _d05_act3_cooled_on_first_try,
            _d05_act3_another_model,
            _d05_act3_without_the_flag,
        ),
        "bounded": (
            _d05_over_the_bound,
            _d05_backup_never_tried,
            _d05_app_answers,
            _d05_app_error_type,
            _d05_backup_answered_in_act3,
        ),
        "recovery": (_d05_still_on_backup, _d05_recovery_failed, _d05_recovery_too_slow),
    }
    for expectation, mutations in cases.items():
        for mutate in mutations:
            result = recorded("D05")
            mutate(result)
            assert failed(d05_provider_outage, result) == {expectation}, mutate.__name__


def test_sab1_d05_act3_differs_from_act2_only_in_disable_fallbacks() -> None:
    """Intent session2-ab-pairs, apple to apple, Sab-1: the recorded acts 2 and 3 sent the
    same model and ticket and act 3 only added `disable_fallbacks: true`; a flag already
    on act 2 or one more field on act 3 is the no_fallback expectation."""
    result = recorded("D05")
    sent_2 = result["fallback"]["call"]["sent"]
    sent_3 = result["no_fallback"]["call"]["sent"]
    assert {k: v for k, v in sent_3.items() if k != "disable_fallbacks"} == sent_2
    assert sent_3["disable_fallbacks"] is True
    assert failed(d05_provider_outage, result) == set()

    def extra_field(r: dict) -> None:
        r["no_fallback"]["call"]["sent"]["cache"] = {"no-cache": True}

    for mutate in (_d05_act2_with_the_flag, extra_field):
        mutated = copy.deepcopy(result)
        mutate(mutated)
        assert failed(d05_provider_outage, mutated) == {"no_fallback"}, mutate.__name__


def test_sab1_d05_records_the_body_as_posted() -> None:
    """Intent session2-ab-pairs, apple to apple, Sab-1: D05 records `sent` from the HTTP
    request that went out, not from its own arguments, so a body the gateway client
    changed (here max_tokens) shows up in the comparison of acts 2 and 3; the key, sent
    in a header, is not recorded."""
    import httpx

    wire = {"model": "support-smart", "messages": [], "max_tokens": 7, "disable_fallbacks": True}

    class Gateway:
        def chat(self, key: str, model: str, content: str, extra: object = None) -> httpx.Response:
            request = httpx.Request(
                "POST",
                "http://gateway/v1/chat/completions",
                json=wire,
                headers={"Authorization": f"Bearer {key}"},
            )
            return httpx.Response(503, json={"error": {"type": "x"}}, request=request)

    class Stand:
        gateway = Gateway()

    call = d05_provider_outage.gateway_call(Stand(), "sk-fake", {"disable_fallbacks": True})
    assert call["sent"] == wire
    assert "sk-fake" not in json.dumps(call)


def test_sab1_d05_report_compares_act2_and_act3() -> None:
    """Intent session2-ab-pairs, Sab-1: the report has the table «Сравнение: акт 2 и акт 3»
    with the flag, HTTP, who answered, primary and backup calls and time of both acts from
    the result, and one line on what the fallback bought and what it cost."""
    result = recorded("D05")
    lines = d05_provider_outage.report(result)
    start = lines.index("Сравнение: акт 2 и акт 3 — отличается только disable_fallbacks")
    header, _rule, act2, act3 = lines[start + 1 : start + 5]
    for column in ("disable_fallbacks", "HTTP", "Кто ответил", "primary", "backup", "Время"):
        assert column in header
    assert act2.split()[:6] == ["2", "—", "200", "backup", "3", "1"]
    assert act3.split()[:6] == ["3", "true", "503", "никто", "3", "0"]
    bought = " ".join(_comparison_takeaway(lines, start))
    assert bought.startswith("Fallback купил 200 вместо 503 ценой ещё одного вызова")
    assert "(4 против 3)" in bought
    result["no_fallback"]["mock"]["primary"]["requests"] = 7
    lines = d05_provider_outage.report(result)
    observed = " ".join(_comparison_takeaway(lines, start))
    assert "Fallback купил" not in observed and "вызовов primary 7, backup 0" in observed


def _comparison_takeaway(lines: list[str], start: int) -> list[str]:
    """The lines under D05's comparison table up to the wait line."""
    end = next(i for i in range(start + 5, len(lines)) if lines[i].startswith("Перед актом 3"))
    return lines[start + 5 : end]


def _d05_act3_fell_back_too(r: dict) -> None:
    r["no_fallback"]["call"].update(status=200, served_by="backup")
    r["no_fallback"]["mock"]["backup"]["requests"] = 1


def _d05_act2_failed_too(r: dict) -> None:
    r["fallback"]["call"].update(status=503, served_by=None)


def _d05_act3_cut_short_by_cooldown(r: dict) -> None:
    r["no_fallback"]["call"].update(status=429, served_by=None)
    r["no_fallback"]["mock"]["primary"] = {"requests": 1, "injected": 1}


def _d05_act2_primary_cut_short(r: dict) -> None:
    r["fallback"]["mock"]["primary"] = {"requests": 1, "injected": 1}


def _d05_act3_reached_the_backup(r: dict) -> None:
    r["no_fallback"]["mock"]["backup"]["requests"] = 1


@pytest.mark.parametrize(
    "mutate",
    [
        _d05_act3_fell_back_too,
        _d05_act2_failed_too,
        _d05_act3_cut_short_by_cooldown,
        _d05_act2_primary_cut_short,
        _d05_act3_reached_the_backup,
    ],
)
def test_sab1_d05_takeaway_only_when_the_comparison_shows_it(
    mutate: Callable[[dict], None],
) -> None:
    """Intent session2-ab-pairs, Sab-1, §8.1 (nothing pre-drawn): the line on what the
    fallback bought is printed only when act 2 got 200 from the backup after the
    primary's 3 tries (3 + 1 calls) and act 3 got 503 after the primary's 3 tries with no
    backup call; otherwise (a 429 from cooldown, a primary cut short, a backup call in
    act 3) a line says the comparison did not show the effect, with the observed values.
    Every line of the block fits 78 columns with the CLI's indent."""
    result = recorded("D05")
    lines = d05_provider_outage.report(result)
    start = lines.index("Сравнение: акт 2 и акт 3 — отличается только disable_fallbacks")
    shown = _comparison_takeaway(lines, start)
    assert " ".join(shown).startswith("Fallback купил 200 вместо 503")
    assert all(len(line) <= 76 for line in shown)
    mutate(result)
    lines = d05_provider_outage.report(result)
    shown = _comparison_takeaway(lines, start)
    text = " ".join(shown)
    assert "Fallback купил" not in text
    assert text.startswith("Сравнение не показало эффекта fallback")
    status_2, status_3 = (
        result["fallback"]["call"]["status"],
        result["no_fallback"]["call"]["status"],
    )
    assert f"акт 2 — HTTP {status_2}" in text and f"акт 3 — HTTP {status_3}" in text
    assert all(len(line) <= 76 for line in shown)


def test_d05_bound_is_six_upstream_calls_from_the_retry_policy() -> None:
    """Invariant 5, §6.4: the bound D05 checks is (1 + 2) on the primary + (1 + 2) on the
    backup; exactly 6 failing calls pass the bound, 7 do not."""
    assert stand.MAX_UPSTREAM_CALLS == 6
    result = recorded("D05")
    result["bounded"]["mock"]["primary"] = {"requests": 3, "injected": 3}
    result["bounded"]["mock"]["backup"] = {"requests": 3, "injected": 3}
    assert failed(d05_provider_outage, result) == set()
    result["bounded"]["mock"]["primary"] = {"requests": 4, "injected": 4}
    result["bounded"]["mock"]["backup"] = {"requests": 2, "injected": 2}
    assert failed(d05_provider_outage, result) == {"bounded"}


def test_d05_recovery_keeps_only_deterministic_counters() -> None:
    """Invariant 4: the recovery act keeps the number of polls and the wait as volatile
    fields and no backup counter, so two runs compare equal whatever the cooldown left."""
    first, second = recorded("D05"), recorded("D05")
    second["recovery"]["polls"] += 3
    second["recovery"]["duration_ms"] += 3000
    assert "backup" not in first["recovery"]["mock"]
    assert common.normalize(first) == common.normalize(second)


def test_d05_recovery_checks_the_cooldown_its_act_made() -> None:
    """§8.1 page review, invariant 5: act 4 passes only if its failing requests put the
    primary into cooldown (the last one cut short, served by the backup) and the backup
    answered while it cooled; a full try sequence on the last request, a primary answer
    meanwhile, or a request that failed fewer times than it tried is the recovery
    expectation, nothing else."""

    def last_not_cut(r: dict) -> None:
        r["recovery"]["outage"]["calls"][-1].update(primary_calls=3, primary_failed=3)

    def primary_meanwhile(r: dict) -> None:
        r["recovery"]["meanwhile"]["served_by"] = "primary"
        r["recovery"]["meanwhile_served"] = ["primary"]

    def no_cooldown_at_fix(r: dict) -> None:
        r["recovery"]["meanwhile"] = None
        r["recovery"]["meanwhile_served"] = []

    def earlier_cut(r: dict) -> None:
        cut = dict(r["recovery"]["outage"]["calls"][-1])
        r["recovery"]["outage"]["calls"].insert(0, cut)

    def not_injected(r: dict) -> None:
        r["recovery"]["outage"]["calls"][-1].update(primary_calls=1, primary_failed=0)

    result = recorded("D05")
    assert failed(d05_provider_outage, result) == set()
    for mutate in (last_not_cut, primary_meanwhile, no_cooldown_at_fix, earlier_cut, not_injected):
        mutated = copy.deepcopy(result)
        mutate(mutated)
        assert failed(d05_provider_outage, mutated) == {"recovery"}, mutate.__name__


# --- D06 -----------------------------------------------------------------------


def _d06_refuse(entry: dict, n: int, error: str) -> None:
    """Refuse the n-th call of an act consistently: no cost, no provider call, no spend."""
    call = entry["calls"][n]
    if call["status"] == 200:
        entry["provider_calls"] -= 1
        entry["spend"] -= call["cost_usd"]
    call.update(status=429, error_type=error, cost_usd=None)


def _d06_rpm_key_with_budget(r: dict) -> None:
    r["rpm"]["max_budget"] = 1.5


def _d06_unlimited_refused(r: dict) -> None:
    _d06_refuse(r["unlimited"], 7, "throttling_error")


def _d06_rpm_remaining_not_counting(r: dict) -> None:
    r["rpm"]["calls"][1]["headers"]["x-ratelimit-api_key-remaining-requests"] = "4"


def _d06_rpm_no_retry_after(r: dict) -> None:
    r["rpm"]["calls"][12]["headers"]["retry-after"] = None


def _d06_rpm_refused_for_budget(r: dict) -> None:
    r["rpm"]["calls"][5]["error_type"] = "budget_exceeded"


def _d06_budget_early_refusal(r: dict) -> None:
    _d06_refuse(r["budget"], 2, "budget_exceeded")


def _d06_budget_one_more_served(r: dict) -> None:
    entry = r["budget"]
    served = d06_rate_limit.served(entry)
    entry["calls"][served].update(
        status=200, error_type=None, cost_usd=entry["calls"][0]["cost_usd"]
    )
    entry["provider_calls"] += 1
    entry["spend"] += entry["calls"][0]["cost_usd"]


def _d06_budget_never_refused(r: dict) -> None:
    """All 20 served, the budget crossed only by the last one: no refusal follows."""
    entry = r["budget"]
    for call in entry["calls"]:
        call.update(status=200, error_type=None, cost_usd=0.01)
    entry["calls"][-1]["cost_usd"] = 2.0
    entry["provider_calls"] = len(entry["calls"])
    entry["spend"] = sum(c["cost_usd"] for c in entry["calls"])


def _d06_budget_spend_wait_timed_out(r: dict) -> None:
    """The written spend did not arrive after request 2: the act stopped there."""
    entry = r["budget"]
    entry["calls"] = entry["calls"][:2]
    entry["provider_calls"] = 2
    entry["spend"] = sum(c["cost_usd"] for c in entry["calls"])
    entry["spend_wait_timeout"] = 2


def _d06_refused_by_provider(r: dict) -> None:
    r["rpm"]["provider_calls"] = 20


def _d06_spend_not_written(r: dict) -> None:
    r["budget"]["spend"] -= r["budget"]["calls"][0]["cost_usd"]


def _d06_app_missing(r: dict) -> None:
    del r["budget"]["app"]


def _d06_app_served(r: dict) -> None:
    r["budget"]["app"].update(
        status=200, error_type=None, upstream_status=None, upstream_type=None, provider_calls=1
    )


def _d06_app_throttled(r: dict) -> None:
    r["budget"]["app"]["upstream_type"] = "throttling_error"


def _d06_app_own_error(r: dict) -> None:
    r["budget"]["app"].update(status=500, error_type="missing_virtual_key")


def _d06_app_reached_provider(r: dict) -> None:
    r["budget"]["app"]["provider_calls"] = 1


def test_d06_check_flags_each_broken_expectation() -> None:
    """D06, intent session3-ab-pairs Sc3-2, T11, FR-02, FR-04: a key with another limit, a
    refusal in the unlimited act, a remaining count that does not fall, a throttled call
    without retry-after or with the budget's error, a budget refusal before the budget or
    a call served after it, a refusal that reached the provider and spend not written are
    each reported under their expectation alone; so is the app request of act 3 (intent
    session3-limits-one-scenario, Sl-2) that is missing, served, refused for another
    reason or reached the provider."""
    cases = {
        "keys": (_d06_rpm_key_with_budget,),
        "unlimited": (_d06_unlimited_refused,),
        "rpm": (
            _d06_rpm_remaining_not_counting,
            _d06_rpm_no_retry_after,
            _d06_rpm_refused_for_budget,
        ),
        "budget": (
            _d06_budget_early_refusal,
            _d06_budget_one_more_served,
            _d06_budget_never_refused,
            _d06_budget_spend_wait_timed_out,
        ),
        "provider": (_d06_refused_by_provider,),
        "spend": (_d06_spend_not_written,),
        "app": (
            _d06_app_missing,
            _d06_app_served,
            _d06_app_throttled,
            _d06_app_own_error,
            _d06_app_reached_provider,
        ),
    }
    assert failed(d06_rate_limit, recorded("D06")) == set()
    for expectation, mutations in cases.items():
        for mutate in mutations:
            result = recorded("D06")
            mutate(result)
            assert failed(d06_rate_limit, result) == {expectation}, mutate.__name__


def test_d06_an_act_short_of_the_burst_or_missing_fails() -> None:
    """Sc3-2: an act that sent fewer than 20 requests proves nothing and fails; an act
    not run fails under "keys"."""
    result = recorded("D06")
    result["unlimited"]["calls"] = result["unlimited"]["calls"][:19]
    assert "unlimited" in failed(d06_rate_limit, result)
    result = recorded("D06")
    del result["budget"]
    assert failed(d06_rate_limit, result) == {"keys"}


def test_sc3_2_d06_setup_restarts_the_gateway_before_anything_else(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Intent session3-ab-pairs, Sc3-2, S2: D06 setup restarts the gateway first, so the
    rpm windows of act 2 start in an empty in-memory usage cache whatever ran before
    (a full cache evicts them and the 5 rpm limit is not enforced)."""
    calls: list[str] = []
    monkeypatch.setattr(stand, "restart_gateway", lambda: calls.append("restart") or 12.0)
    monkeypatch.setattr(common, "ensure_seed", lambda: calls.append("seed"))

    class _Stand:
        gateway = type(
            "G",
            (),
            {
                "keys": lambda self, alias: calls.append(f"keys {alias}") or [],
                "key_delete": lambda self, tokens: calls.append("delete"),
            },
        )()

        def __enter__(self) -> _Stand:
            return self

        def __exit__(self, *exc: object) -> None:
            return None

    monkeypatch.setattr(common, "connect", _Stand)
    d06_rate_limit.setup()
    assert calls[:2] == ["restart", "seed"]


def test_d06_keys_differ_only_in_the_limit() -> None:
    """Sc3-2, §5: three keys of team-beta on support-premium only; act 1 60 rpm without
    a budget, act 2 5 rpm, act 3 60 rpm with the budget; the same burst of 20 T-06 calls;
    the recording shows 20, 5 and 4 served."""
    assert d06_rate_limit.RUNS == (
        ("unlimited", "d06-no-limit", 60, None),
        ("rpm", "d06-rpm-5", 5, None),
        ("budget", "d06-budget", 60, d06_rate_limit.BUDGET),
    )
    assert (d06_rate_limit.TEAM, d06_rate_limit.MODEL) == ("team-beta", "support-premium")
    assert (d06_rate_limit.BURST, d06_rate_limit.TICKET) == (20, "T-06")
    result = recorded("D06")
    assert [d06_rate_limit.statuses(result[f]) for f, *_ in d06_rate_limit.RUNS] == [
        (20, 0),
        (5, 15),
        (4, 16),
    ]
    assert [result[f]["provider_calls"] for f, *_ in d06_rate_limit.RUNS] == [20, 5, 4]
    # No D06 key is a seeded key: make reset deletes them with the rest of team-beta's.
    assert not set(d06_rate_limit.ALIASES) & set(stand.KEYS_BY_ALIAS)


# --- D11 -----------------------------------------------------------------------


def _d11_slow_not_slow(r: dict) -> None:
    r["slow"]["call"]["slower_than_threshold"] = False


def _d11_slow_failed(r: dict) -> None:
    r["slow"]["call"].update(status=502, model=None, error_type="upstream_error")


def _d11_slow_no_alert(r: dict) -> None:
    r["slow"]["alerts"] = []


def _d11_slow_two_alerts(r: dict) -> None:
    r["slow"]["alerts"] *= 2


def _d11_slow_wrong_key(r: dict) -> None:
    r["slow"]["alerts"][0]["marks"]["alpha-app"] = False


def _d11_slow_batched(r: dict) -> None:
    r["slow"]["alerts"][0]["count"] = 2


def _d11_errors_served(r: dict) -> None:
    r["errors"]["call"].update(status=200, error_type=None, upstream_status=None)


def _d11_errors_other_upstream(r: dict) -> None:
    r["errors"]["call"]["upstream_status"] = 429


def _d11_errors_no_alert(r: dict) -> None:
    r["errors"]["alerts"] = []


def _d11_errors_wrong_level(r: dict) -> None:
    r["errors"]["alerts"][0]["level"] = "Low"


def _d11_errors_not_injected(r: dict) -> None:
    r["errors"]["alerts"][0]["marks"]["Injected provider failure"] = False


def _d11_budget_never_refused(r: dict) -> None:
    r["budget"]["calls"][1].update(status=200, cost_usd=0.0552, error_type=None)


def _d11_budget_first_refused(r: dict) -> None:
    r["budget"]["calls"] = [{"status": 429, "cost_usd": None, "error_type": "budget_exceeded"}]


def _d11_budget_not_crossed(r: dict) -> None:
    r["budget"]["calls"][0]["cost_usd"] = 0.01


def _d11_budget_no_alert(r: dict) -> None:
    r["budget"]["alerts"] = []


def _d11_budget_wrong_type(r: dict) -> None:
    r["budget"]["alerts"][0]["alert_type"] = "llm_exceptions"


def _d11_budget_threshold_only(r: dict) -> None:
    r["budget"]["alerts"][0]["marks"]["Budget Crossed"] = False


def _d11_provider_key_leaked(r: dict) -> None:
    r["secrets_in_alerts"] = ["MOCK_PROVIDER_KEY"]


def _d11_no_alerts_at_all(r: dict) -> None:
    r["alerts_seen"] = False


def test_d11_check_flags_each_broken_expectation() -> None:
    """D11, T13, FR-06, §6.5: each broken expectation is reported under its own name and
    only there: the slow request not slow or failed, its alert missing, doubled, without
    the key or batched; the failing request served or failed for another reason, its alert
    missing, of the wrong level or about something else; the budget never refused, refused
    at once or not crossed, its alert missing, of another type or not "Budget Crossed";
    a secret in an alert (invariant 1) or no alert received at all."""
    cases = {
        "slow": (
            _d11_slow_not_slow,
            _d11_slow_failed,
            _d11_slow_no_alert,
            _d11_slow_two_alerts,
            _d11_slow_wrong_key,
            _d11_slow_batched,
        ),
        "errors": (
            _d11_errors_served,
            _d11_errors_other_upstream,
            _d11_errors_no_alert,
            _d11_errors_wrong_level,
            _d11_errors_not_injected,
        ),
        "budget": (
            _d11_budget_never_refused,
            _d11_budget_first_refused,
            _d11_budget_not_crossed,
            _d11_budget_no_alert,
            _d11_budget_wrong_type,
            _d11_budget_threshold_only,
        ),
        "secrets": (_d11_provider_key_leaked, _d11_no_alerts_at_all),
    }
    for expectation, mutations in cases.items():
        for mutate in mutations:
            result = recorded("D11")
            mutate(result)
            assert failed(d11_alerts, result) == {expectation}, mutate.__name__


def test_d11_summarize_keeps_type_level_marks_and_the_message_line() -> None:
    """§6.5: an alert as the receiver stored it is reduced to its type, level, batch count
    and which expected texts it holds; the message line is kept for the output only."""
    alert = {
        "id": 7,
        "alert_type": "budget_alerts",
        "level": "High",
        "count": 1,
        "text": "Alert type: `budget_alerts`\nLevel: `High`\n\nMessage: Key Budget: Budget "
        "Crossed\n Total Budget:`0.05`\n*key_alias:* `alert-budget-demo`",
    }
    got = d11_alerts.summarize(alert, ("alert-budget-demo", "Budget Crossed", "team-beta"))
    assert got == {
        "alert_type": "budget_alerts",
        "level": "High",
        "count": 1,
        "marks": {"alert-budget-demo": True, "Budget Crossed": True, "team-beta": False},
        "alert_text": "Key Budget: Budget Crossed",
    }
    assert "alert_text" in common.VOLATILE_FIELDS
    assert d11_alerts.last_alert_id([{"id": 3}, {"id": 9}, {"id": 4}]) == 9
    assert d11_alerts.last_alert_id([]) == 0


def test_d11_secrets_in_names_only_values_found_in_alert_texts() -> None:
    """Invariant 1: a secret is reported by name when its value is in any alert; empty
    values never match."""
    texts = ["Key Name: `alpha-app` sk-...gfCA", "API Base: http://mock-provider:8000/v1"]
    secrets = {"MOCK_PROVIDER_KEY": "mock-abc", "virtual key X": "sk-123gfCA", "EMPTY": ""}
    assert d11_alerts.secrets_in(texts, secrets) == []
    assert d11_alerts.secrets_in([*texts, "token mock-abc"], secrets) == ["MOCK_PROVIDER_KEY"]


def test_d11_threshold_and_budget_come_from_the_gateway_config() -> None:
    """§6.5, D11: the scenario's threshold is the gateway's alerting_threshold, its alert
    types are configured, the injected latency is above the threshold and below the 5 s
    upstream timeout (§6.4), and the budget is below one recorded call."""
    general = yaml.safe_load((stand.ROOT / "config" / "litellm.yaml").read_text())[
        "general_settings"
    ]
    assert general["alerting"] == ["slack"]
    assert general["alerting_threshold"] == d11_alerts.THRESHOLD_S
    assert {t for t, _, _ in d11_alerts.ALERT_RULES.values()} <= set(general["alert_types"])
    assert d11_alerts.THRESHOLD_S * 1000 < d11_alerts.LATENCY_MS < stand.UPSTREAM_TIMEOUT_S * 1000
    first = recorded("D11")["budget"]["calls"][0]["cost_usd"]
    assert first > d11_alerts.BUDGET


def test_d11_report_shows_each_act_its_alert_and_short_lines() -> None:
    """§8, PL5: the Russian report names each act's answer and alert type."""
    lines = d11_alerts.report(recorded("D11"))
    text = "\n".join(lines)
    assert "алерт: llm_too_slow (Low)" in text
    assert "502 upstream_error (gateway 500)" in text and "алерт: llm_exceptions (High)" in text
    assert "200, 429 budget_exceeded" in text and "Budget Crossed" in text
    assert "Секреты в текстах алертов: нет" in text
    assert all(len(line) <= run.WIDTH for line in lines)


# --- D12 -----------------------------------------------------------------------

D12 = d12_timeout


def _d12_answered(r: dict) -> None:
    r["timeout"]["call"] = copy.deepcopy(r["normal"]["call"])


def _d12_other_error(r: dict) -> None:
    r["timeout"]["call"]["body"]["error"]["upstream_status"] = 500


def _d12_more_calls(r: dict) -> None:
    """A fourth try: retries beyond the bound (invariant 5)."""
    r["timeout"]["mock"]["primary"] = {"requests": 4, "injected": 4}
    r["timeout"]["duration_ms"] = 26000.0


def _d12_reached_backup(r: dict) -> None:
    r["timeout"]["mock"]["backup"] = {"requests": 1, "injected": 0}


def _d12_waited_the_hold(r: dict) -> None:
    """The client waited out the mock's hold: the gateway's timeout did not act."""
    r["timeout"]["duration_ms"] = 30500.0


def _d12_faster_than_the_timeouts(r: dict) -> None:
    """Three calls cannot each have waited 5 s in 2 s."""
    r["timeout"]["duration_ms"] = 2000.0


def _d12_normal_slow(r: dict) -> None:
    r["normal"]["duration_ms"] = 5200.0


def _d12_normal_failed(r: dict) -> None:
    r["normal"]["mock"]["primary"] = {"requests": 1, "injected": 1}


def test_d12_check_flags_each_broken_expectation() -> None:
    """§8.2, T23, invariant 5: an answer instead of a failure, a failure that is not the
    gateway's timeout, more than 1 + 2 calls or a call to the backup, a time that waited
    the mock's hold or is shorter than the calls' timeouts, and a slow or failed normal
    request are each reported under their expectation."""
    cases = [
        ("failed", _d12_answered),
        ("failed", _d12_other_error),
        ("calls", _d12_more_calls),
        ("calls", _d12_reached_backup),
        ("bound", _d12_waited_the_hold),
        ("bound", _d12_faster_than_the_timeouts),
        ("normal", _d12_normal_slow),
        ("normal", _d12_normal_failed),
    ]
    for expectation, mutate in cases:
        result = recorded("D12")
        mutate(result)
        assert expectation in failed(D12, result), (expectation, mutate.__name__)


def test_d12_bound_follows_the_gateway_settings() -> None:
    """§6.4, §8.2: 1 + 2 tries of 5 s fit below the mock's 30 s hold and the app's 50 s
    client timeout; the recorded run made 3 calls in about 20 s and its output names the
    configured timeout, the measured time and the call count."""
    assert D12.TRIES * stand.UPSTREAM_TIMEOUT_S < D12.HOLD_MS / 1000 < D12.APP_TIMEOUT_S
    result = recorded("D12")
    assert result["timeout"]["mock"]["primary"] == {"requests": 3, "injected": 3}
    text = "\n".join(D12.report(result))
    assert "таймаут 5 с" in text and "Вызовов primary" in text
    assert f"{result['timeout']['duration_ms'] / 1000:.2f}" in text
    assert all(len(line) <= run.WIDTH for line in D12.report(result))


# --- D13 -----------------------------------------------------------------------

D13 = d13_wrong_answer


def _d13_fast_right(r: dict) -> None:
    r["fast"]["call"]["body"].update(category="technical", priority="medium")


def _d13_fast_failed(r: dict) -> None:
    r["fast"]["call"] = {
        "status": 502,
        "body": {"error": {"type": "upstream_error", "upstream_status": 503}},
    }


def _d13_smart_wrong_priority(r: dict) -> None:
    r["smart"]["call"]["body"]["priority"] = "low"


def _d13_no_cost(r: dict) -> None:
    r["smart"]["call"]["body"]["cost_usd"] = None


def test_d13_check_flags_each_broken_expectation() -> None:
    """§8.2, T24: support-fast answering right, a failed request instead of a 200, a wrong
    priority on support-smart and a missing gateway cost are each reported."""
    cases = [
        ("wrong", _d13_fast_right),
        ("http_ok", _d13_fast_failed),
        ("wrong", _d13_fast_failed),
        ("right", _d13_smart_wrong_priority),
        ("http_ok", _d13_no_cost),
    ]
    for expectation, mutate in cases:
        result = recorded("D13")
        mutate(result)
        assert expectation in failed(D13, result), (expectation, mutate.__name__)


def test_d13_wrong_answer_is_the_mock_tables_declared_misclassification() -> None:
    """§6.1, §8.2, invariant 3: T-04 is a declared misclassification of support-fast in
    the mock's answer table and not of support-smart; the label comes from the fixture."""
    declared = json.loads(MOCK_TABLE.read_text(encoding="utf-8"))["declared_misclassifications"]
    assert D13.TICKET in declared[D13.WRONG_MODEL]
    assert D13.TICKET not in declared[D13.RIGHT_MODEL]
    result = recorded("D13")
    fixture = common.fixture(D13.TICKET)
    for name in ("fast", "smart"):
        assert result[name]["label"] == {
            "category": fixture["category"],
            "priority": fixture["priority"],
        }
    assert "mock" in D13.IMITATION and any("mock" in line for line in D13.HOW_TO_READ)


# --- D14 -----------------------------------------------------------------------

D14 = d14_release_rollback


def _d14_a_on_optimized(r: dict) -> None:
    r["runs"][0]["calls"][3]["release"] = "optimized"


def _d14_active_not_baseline(r: dict) -> None:
    r["runs"][0]["active"] = "optimized"


def _d14_b_not_switched(r: dict) -> None:
    for call in r["runs"][1]["calls"]:
        call["release"] = "baseline"


def _d14_switch_from_elsewhere(r: dict) -> None:
    r["release_b"]["from"] = "models-only"


def _d14_b_cost_off(r: dict) -> None:
    r["runs"][1]["calls"][0]["cost_usd"] += 1e-6


def _d14_b_no_regression(r: dict) -> None:
    labels = {f["ticket_id"]: f for f in common.fixtures()}
    for call in r["runs"][1]["calls"]:
        call["category"] = labels[call["ticket_id"]]["category"]
        call["priority"] = labels[call["ticket_id"]]["priority"]


def _d14_rollback_still_b(r: dict) -> None:
    body = r["rollback"]["call"]["body"]
    b = next(c for c in r["runs"][1]["calls"] if c["ticket_id"] == D14.ROLLBACK_TICKET)
    body.update(release="optimized", category=b["category"], priority=b["priority"])


def _d14_rollback_reply_differs(r: dict) -> None:
    r["rollback"]["call"]["body"]["suggested_reply"] = "другой черновик"


def _d14_rollback_failed(r: dict) -> None:
    r["rollback"]["call"] = {"status": 502, "body": {"error": {"type": "upstream_error"}}}


def _d14_left_on_optimized(r: dict) -> None:
    r["rollback"]["active_after"] = "optimized"


def test_d14_check_flags_each_broken_expectation() -> None:
    """§8.2, T27: a call of A on another release, A's run not on baseline, B's answers not
    from optimized, a switch from another release, a cost off the table, no regression on
    B, a rollback answer that is still B's or differs from A's, a failed rollback and a
    stand left on optimized are each reported."""
    cases = [
        ("version_a", _d14_a_on_optimized),
        ("version_a", _d14_active_not_baseline),
        ("release_b", _d14_b_not_switched),
        ("release_b", _d14_switch_from_elsewhere),
        ("table", _d14_b_cost_off),
        ("compare", _d14_b_no_regression),
        ("rollback", _d14_rollback_still_b),
        ("rollback", _d14_rollback_reply_differs),
        ("rollback", _d14_rollback_failed),
        ("ends_baseline", _d14_left_on_optimized),
    ]
    for expectation, mutate in cases:
        result = recorded("D14")
        mutate(result)
        assert expectation in failed(D14, result), (expectation, mutate.__name__)


def test_d14_versions_are_configurations_of_the_app_and_keys_that_may_call_them() -> None:
    """§7.3, §5: A and B are names of config/app-workflows.yaml with the models of the
    spec's table; A runs on cost-baseline and B on cost-optimized, keys whose models cover
    them (§5, refinement of 2026-11-14); the rollback goes on A's key."""
    configs = yaml.safe_load(stand.APP_WORKFLOWS_FILE.read_text(encoding="utf-8"))["workflows"]
    for version, (client, alias, team, classify_model, respond_model) in D14.RUNS.items():
        assert configs[version]["classify_model"] == classify_model
        assert configs[version]["respond_model"] == respond_model
        spec = stand.KEYS_BY_ALIAS[alias]
        assert {classify_model, respond_model} <= set(spec.models)
        assert spec.team_id == team and client == alias
    assert {v: r[1] for v, r in D14.RUNS.items()} == {
        "baseline": "cost-baseline",
        "optimized": "cost-optimized",
    }
    assert D14.RUNS[D14.VERSION_A][0] == D14.ROLLBACK_CLIENT


def test_d14_each_key_stays_under_its_rpm_and_budget() -> None:
    """S9, §5: per key and minute, seed's calls plus the scenario's (two per workflow) stay
    under 60 rpm; cost-baseline's spend (seed, version A, the rollback) stays within its
    budget."""
    calls = {alias: len(stand.BASELINE_CALLS.get(alias, ())) for _c, alias, *_ in D14.RUNS.values()}
    for _version, (_client, alias, *_rest) in D14.RUNS.items():
        calls[alias] += 2 * D14.CALLS_PER_RUN
    calls[D14.RUNS[D14.VERSION_A][1]] += 2
    for alias, n in calls.items():
        assert n < stand.KEYS_BY_ALIAS[alias].rpm_limit, (alias, n)
    result = recorded("D14")
    rollback_cost = result["rollback"]["call"]["body"]["cost_usd"]
    alias_a = D14.RUNS[D14.VERSION_A][1]
    spend_a = stand.BASELINE_SPEND.get(alias_a, 0.0) + D14.totals(result, "baseline")["cost_usd"]
    assert spend_a + rollback_cost < stand.KEYS_BY_ALIAS[alias_a].max_budget


def test_d14_rollback_ticket_is_one_of_bs_regressions() -> None:
    """§8.2: the rollback act sends a ticket B answered wrong, so the answer visibly turns
    back to A's; the regressions are the mock's declared misclassifications (invariant 3)."""
    assert D14.ROLLBACK_TICKET in d09_cost_optimization.FAST_MISSES
    assert D14.regressed(recorded("D14")) == sorted(d09_cost_optimization.FAST_MISSES)
    assert "mock" in D14.IMITATION and any("mock" in line for line in D14.HOW_TO_READ)


def test_d14_scenario_ends_on_baseline_and_starts_from_reset(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """§7.3, T27: setup is the full reset (which writes baseline); the act sequence
    switches to B in act 2 and back to A in act 3, so a full run ends on baseline."""
    calls: list[str] = []
    monkeypatch.setattr(common, "reset_stand", lambda: calls.append("reset"))
    D14.setup()
    assert calls == ["reset"]
    writes: list[str] = []
    monkeypatch.setattr(stand, "write_release", lambda name, *a: writes.append(name))
    monkeypatch.setattr(stand, "read_release", lambda *a: writes[-1] if writes else "baseline")

    class FakeStand:
        def app_post(self, path, body):
            return {"status": 200, "request_id_header": "x", "body": {"release": None}}

    class Connect:
        def __enter__(self):
            return FakeStand()

        def __exit__(self, *exc):
            return False

    monkeypatch.setattr(common, "connect", Connect)
    state = D14.run()
    assert writes == ["optimized", "baseline"]
    assert state["rollback"]["active_after"] == "baseline"


def test_d14_report_names_the_comparison_the_regressions_and_the_rollback() -> None:
    """§8.2: the output compares cost, cost per correct answer, time and accuracy of A and
    B, lists the regressed tickets, says B needs more human review, shows the rollback
    answer, and keeps lines short for Zoom."""
    lines = D14.report(recorded("D14"))
    text = "\n".join(lines)
    for needle in ("27.189000", "1.891500", "1.699313", "0.145500", "16/16", "13/16"):
        assert needle in text, needle
    for tid in d09_cost_optimization.FAST_MISSES:
        assert f"{tid}:" in text
    assert "проверки человеком" in text
    assert "совпал с ответом A целиком" in text
    assert "Активный выпуск после сценария: baseline." in text
    assert "cost-baseline" in text and "cost-optimized" in text
    assert all(len(line) <= 78 for line in lines), [x for x in lines if len(x) > 78]


# --- D15 -----------------------------------------------------------------------


def _d15_span(r: dict, act: str, name: str) -> dict:
    return next(s for s in r[act]["spans"] if s["name"] == name)


def _d15_other_ticket(r: dict) -> None:
    r["dependency"]["sent"]["body"]["ticket_id"] = "T-02"


def _d15_other_mode(r: dict) -> None:
    r["app_failure"]["sent"]["body"]["mode"] = "baseline"


def _d15_other_path(r: dict) -> None:
    for act in d15_where_it_broke.ACT_KEYS:
        r[act]["sent"]["path"] = "/analyze"


def _d15_shared_request_id(r: dict) -> None:
    r["dependency"]["request_id"] = r["ok"]["request_id"]


def _d15_ok_failed(r: dict) -> None:
    r["ok"]["call"].update(status=502, body={"error": {"type": "upstream_error"}})


def _d15_ok_extra_call(r: dict) -> None:
    r["ok"]["mock"]["primary"] = {"requests": 3, "injected": 1}


def _d15_ok_red_span(r: dict) -> None:
    _d15_span(r, "ok", "load_context")["status"] = "ERROR"


def _d15_ok_no_gateway_span(r: dict) -> None:
    r["ok"]["spans"] = [s for s in r["ok"]["spans"] if s["name"] != "litellm_request"]


def _d15_ok_llm_chat_replaced(r: dict) -> None:
    for span in r["ok"]["spans"]:
        if span["name"] == "llm.chat":
            span["name"] = "other_span"


def _d15_ok_models_swapped(r: dict) -> None:
    calls = [s for s in r["ok"]["spans"] if s["name"] == "llm.chat"]
    calls[0]["model"], calls[1]["model"] = calls[1]["model"], calls[0]["model"]


def _d15_ok_gateway_beside_the_step(r: dict) -> None:
    for span in r["ok"]["spans"]:
        if span["name"] in d15_where_it_broke.GATEWAY_SPANS:
            span["depth"] = 2


def _d15_dependency_two_more_requests(r: dict) -> None:
    extra = dict(_d15_span(r, "dependency", "litellm_request"))
    r["dependency"]["spans"] += [dict(extra), dict(extra)]


def _d15_dependency_answered(r: dict) -> None:
    r["dependency"]["call"]["status"] = 200


def _d15_dependency_app_error(r: dict) -> None:
    r["dependency"]["call"]["status"] = 500
    r["dependency"]["call"]["body"]["error"]["type"] = "workflow_config_error"


def _d15_dependency_one_call(r: dict) -> None:
    r["dependency"]["mock"]["primary"] = {"requests": 1, "injected": 1}


def _d15_dependency_reached_backup(r: dict) -> None:
    r["dependency"]["mock"]["backup"]["requests"] = 1


def _d15_dependency_mock_on_every_model(r: dict) -> None:
    r["dependency"]["mode"]["model"] = None


def _d15_dependency_gateway_span_ok(r: dict) -> None:
    _d15_span(r, "dependency", "litellm_request")["status"] = "OK"


def _d15_dependency_no_gateway_span(r: dict) -> None:
    r["dependency"]["spans"] = [
        s for s in r["dependency"]["spans"] if s["name"] not in d15_where_it_broke.GATEWAY_SPANS
    ]


def _d15_dependency_respond_reached(r: dict) -> None:
    r["dependency"]["spans"].append(
        {"name": "respond", "depth": 1, "status": "UNSET", "message": None, "model": None}
    )


def _d15_dependency_no_upstream_status(r: dict) -> None:
    _d15_span(r, "dependency", "llm.chat")["upstream_status"] = None


def _d15_dependency_root_ok(r: dict) -> None:
    r["dependency"]["spans"][0]["status"] = "UNSET"


def _d15_app_upstream(r: dict) -> None:
    r["app_failure"]["call"]["status"] = 502
    r["app_failure"]["call"]["body"]["error"]["type"] = "upstream_error"


def _d15_app_called_provider(r: dict) -> None:
    r["app_failure"]["mock"]["primary"]["requests"] = 1


def _d15_app_trace_has_steps(r: dict) -> None:
    r["app_failure"]["spans"] = r["dependency"]["spans"]


def _d15_app_root_plus_gateway_span(r: dict) -> None:
    """Sab-2: the root is right but a gateway span sits in the trace: the request reached
    more than the application."""
    r["app_failure"]["spans"].append(dict(_d15_span(r, "dependency", "litellm_request")))


def _d15_app_root_ok(r: dict) -> None:
    r["app_failure"]["spans"][0].update(status="UNSET", message=None)


def _d15_app_no_trace(r: dict) -> None:
    r["app_failure"].update(trace_id=None, spans=[])


def _d15_not_restored(r: dict) -> None:
    r["app_failure"]["restored"] = False


D15_CASES = {
    "same_request": (
        _d15_other_ticket,
        _d15_other_mode,
        _d15_other_path,
        _d15_shared_request_id,
    ),
    "ok": (_d15_ok_failed, _d15_ok_extra_call),
    "ok_trace": (
        _d15_ok_red_span,
        _d15_ok_no_gateway_span,
        _d15_ok_llm_chat_replaced,
        _d15_ok_models_swapped,
        _d15_ok_gateway_beside_the_step,
    ),
    "dependency": (
        _d15_dependency_answered,
        _d15_dependency_app_error,
        _d15_dependency_one_call,
        _d15_dependency_reached_backup,
        _d15_dependency_mock_on_every_model,
    ),
    "dependency_trace": (
        _d15_dependency_gateway_span_ok,
        _d15_dependency_no_gateway_span,
        _d15_dependency_respond_reached,
        _d15_dependency_no_upstream_status,
        _d15_dependency_root_ok,
        _d15_dependency_two_more_requests,
    ),
    "app_failure": (_d15_app_upstream, _d15_app_called_provider),
    "app_trace": (
        _d15_app_trace_has_steps,
        _d15_app_root_plus_gateway_span,
        _d15_app_root_ok,
        _d15_app_no_trace,
    ),
    "restored": (_d15_not_restored,),
    "gateway_down": (
        lambda r: r["gateway_down"]["call"].update(status=200, body={"model": "support-smart"}),
        lambda r: r["gateway_down"]["call"]["body"]["error"].update(upstream_status=503),
        lambda r: r["gateway_down"]["call"]["body"]["error"].update(upstream_type="timeout"),
        lambda r: r["gateway_down"]["mock"].update(primary={"requests": 2, "injected": 2}),
        lambda r: r["gateway_down"]["mock"].update(primary={"requests": 0, "injected": 0}),
        lambda r: r["gateway_down"]["mock"]["backup"].update(requests=1),
        lambda r: r["gateway_down"]["mode"].update(mode="ok", latency_ms=None),
        lambda r: r["gateway_down"]["mode"].update(model=None),
        lambda r: r["gateway_down"].update(killed=False),
        lambda r: r["gateway_down"]["timing"].update(kill_ms=4200.0),
        lambda r: r["gateway_down"]["timing"].update(answered_ms=4100.0),
        # Timed from the arrival: a kill before the mock held the request, an answer
        # before the kill started, or both past the arrival plus the delay.
        lambda r: r["gateway_down"]["timing"].update(arrived_ms=500.0),
        lambda r: r["gateway_down"]["timing"].update(arrived_ms=None),
        lambda r: r["gateway_down"]["timing"].update(answered_ms=10.0),
        lambda r: r["gateway_down"]["timing"].update(
            arrived_ms=200.0, kill_ms=4300.0, answered_ms=4400.0
        ),
        lambda r: r["gateway_down"].update(killed=False, kill_missed=True),
    ),
    "gateway_down_trace": (
        lambda r: r["gateway_down"]["spans"].append(
            dict(_d15_span(r, "dependency", "litellm_proxy_request"), depth=3)
        ),
        lambda r: _d15_span(r, "gateway_down", "classify").update(status="UNSET"),
        lambda r: _d15_span(r, "gateway_down", "llm.chat").update(upstream_type="timeout"),
        lambda r: _d15_span(r, "gateway_down", "llm.chat").update(upstream_status=503),
        lambda r: r["gateway_down"]["spans"].append(
            {"name": "respond", "depth": 1, "status": "ERROR", "message": None, "model": None}
        ),
        lambda r: r["gateway_down"].update(trace_id=None, spans=[]),
    ),
    "gateway_log": (
        lambda r: r["gateway_down"]["gateway_log"].update(records=1, statuses=["failure"]),
        lambda r: r["gateway_down"].pop("gateway_log"),
    ),
    "gateway_back": (
        lambda r: r["gateway_down"]["gateway"].update(ready=False),
        lambda r: r["gateway_down"]["gateway"].update(ready_s=None, restarted=False),
        lambda r: r["gateway_down"]["mock_after"].update(mode="latency", latency_ms=4000),
    ),
}
D15_CASES["same_request"] += (
    lambda r: r["gateway_down"]["sent"]["body"].update(ticket_id="T-02"),
    lambda r: r["gateway_down"].update(request_id=r["app_failure"]["request_id"]),
    lambda r: r["gateway_gone"]["sent"]["body"].update(mode="standard"),
    lambda r: r["garbage"]["sent"]["body"].update(client="beta"),
    lambda r: r["limit"]["sent"].update(path="/analyze"),
    lambda r: r["limit"].update(request_id=r["garbage"]["request_id"]),
)


def _d15_gateway_pairs_dropped(r: dict) -> None:
    r["limit"]["spans"] = r["limit"]["spans"][:3]


# Acts 5-7 (intent d15-more-failures, Smf-2..Smf-4): each mutation breaks one expectation.
D15_CASES |= {
    "gateway_gone": (
        lambda r: r["gateway_gone"]["call"].update(status=200, body={"model": "support-smart"}),
        lambda r: r["gateway_gone"]["call"]["body"]["error"].update(upstream_status=503),
        lambda r: r["gateway_gone"]["call"]["body"]["error"].update(upstream_type="timeout"),
        lambda r: r["gateway_gone"]["mock"].update(primary={"requests": 1, "injected": 0}),
        lambda r: r["gateway_gone"]["mock"]["backup"].update(requests=1),
        lambda r: r["gateway_gone"].update(killed=False),
        lambda r: r["gateway_gone"].update(down=False),
        lambda r: r["gateway_gone"]["gateway"].update(ready=False),
        lambda r: r["gateway_gone"]["gateway"].update(ready_s=None, restarted=False),
    ),
    "gateway_gone_trace": (
        lambda r: r["gateway_gone"]["spans"].append(
            dict(_d15_span(r, "dependency", "litellm_proxy_request"), depth=3)
        ),
        lambda r: _d15_span(r, "gateway_gone", "classify").update(status="UNSET"),
        lambda r: _d15_span(r, "gateway_gone", "llm.chat").update(upstream_type="timeout"),
        lambda r: _d15_span(r, "gateway_gone", "llm.chat").update(upstream_status=503),
        lambda r: _d15_span(r, "gateway_gone", "llm.chat").update(model="support-smart"),
        lambda r: r["gateway_gone"].update(trace_id=None, spans=[]),
    ),
    "garbage": (
        lambda r: r["garbage"]["call"].update(status=200, body={"model": "support-smart"}),
        lambda r: r["garbage"]["call"]["body"]["error"].update(upstream_status=503),
        lambda r: r["garbage"]["call"]["body"]["error"].update(upstream_type="other"),
        lambda r: r["garbage"]["mock"].update(primary={"requests": 3, "injected": 3}),
        lambda r: r["garbage"]["mock"].update(primary={"requests": 1, "injected": 0}),
        lambda r: r["garbage"]["mock"]["backup"].update(requests=1),
        lambda r: r["garbage"]["mode"].update(mode="ok"),
        lambda r: r["garbage"]["mode"].update(model=None),
    ),
    "garbage_trace": (
        lambda r: _d15_span(r, "garbage", "litellm_request").update(status="ERROR"),
        lambda r: _d15_span(r, "garbage", "llm.chat").update(status="ERROR"),
        lambda r: _d15_span(r, "garbage", "classify").update(message="upstream_error x"),
        lambda r: _d15_span(r, "garbage", "POST /analyze/workflow").update(status="UNSET"),
        lambda r: _d15_span(r, "garbage", "llm.chat").update(model="support-smart"),
        lambda r: r["garbage"].update(spans=r["garbage"]["spans"][:3]),
        lambda r: r["garbage"].update(trace_id=None, spans=[]),
    ),
    "limit": (
        lambda r: r["limit"]["call"].update(status=200, body={"model": "support-smart"}),
        lambda r: r["limit"]["call"]["body"]["error"].update(upstream_status=503),
        lambda r: r["limit"]["call"]["body"]["error"].update(upstream_type="other"),
        lambda r: r["limit"]["mock"].update(primary={"requests": 1, "injected": 0}),
        lambda r: r["limit"]["set"].update(status=None),
        lambda r: r["limit"]["key_lowered"].update(rpm_limit=60),
        lambda r: r["limit"]["key_lowered"].update(same_key=False),
        lambda r: r["limit"]["key_lowered"].update(rows=2),
    ),
    "limit_trace": (
        lambda r: _d15_span(r, "limit", "litellm_request").update(status="OK"),
        lambda r: r["limit"].update(spans=r["limit"]["spans"][:-1]),
        _d15_gateway_pairs_dropped,
        lambda r: _d15_span(r, "limit", "llm.chat").update(upstream_status=503),
        lambda r: _d15_span(r, "limit", "classify").update(status="UNSET"),
        lambda r: r["limit"].update(trace_id=None, spans=[]),
    ),
    "limit_restored": (
        lambda r: r["limit"]["key_after"].update(rpm_limit=0),
        lambda r: r["limit"]["key_after"].update(same_key=False),
        lambda r: r["limit"]["key_after"].update(rows=0),
        lambda r: r["limit"]["key_after"].update(status=None),
        lambda r: r["limit"].pop("key_after"),
    ),
}


def test_sab2_d15_check_flags_each_broken_expectation() -> None:
    """Intent session2-ab-pairs, Sab-2, Sab-3: another ticket, mode or endpoint in one act
    or a request ID shared by two acts (apple to apple); act 1 failing, calling the
    provider more, a red or missing span in its trace, its llm.chat spans replaced, the
    step models swapped, gateway spans not under llm.chat (the span shapes Sab-2 teaches);
    act 2 answered, answered as an app error, tried once, reaching the backup, the mock
    failing every model, a gateway span not red or missing, respond reached, no upstream
    status on llm.chat, a root not red, two more litellm_request spans (three tries are
    one span);
    act 3 answered as upstream, calling the provider, a trace with steps, a root not red,
    no trace; the file not restored;
    Sab-6, act 4: answered, an upstream status, another upstream type, two or no provider
    calls, the backup reached, the mock not delayed or delaying every model, the gateway
    not killed or killed or answered after the provider's delay; a gateway span, a step
    not red, another type or a status on llm.chat, respond reached, no trace; a record in
    the gateway's logs or no lookup; the gateway not ready or the mock still delayed
    after the act; another ticket or a shared request ID in act 4: each is reported under
    its own expectation only."""
    assert set(D15_CASES) == set(d15_where_it_broke.EXPECTATIONS)
    for expectation, mutations in D15_CASES.items():
        for mutate in mutations:
            result = recorded("D15")
            mutate(result)
            assert failed(d15_where_it_broke, result) == {expectation}, mutate.__name__


def test_sab2_d15_acts_send_the_same_request_with_their_own_ids() -> None:
    """Intent session2-ab-pairs, apple to apple, Sab-2, Smf-1: the recording's seven acts sent
    one body to one endpoint (client alpha, T-01, optimized), each with its own request
    ID that the app answered with."""
    result = recorded("D15")
    entries = [result[k] for k in d15_where_it_broke.ACT_KEYS]
    assert all(e["sent"] == entries[0]["sent"] for e in entries)
    body = entries[0]["sent"]["body"]
    assert entries[0]["sent"]["path"] == "/analyze/workflow"
    assert (body["client"], body["ticket_id"], body["mode"]) == ("alpha", "T-01", "optimized")
    ids = [e["request_id"] for e in entries]
    assert len(set(ids)) == len(d15_where_it_broke.ACT_KEYS) == 7
    assert [e["call"]["request_id_header"] for e in entries] == ids


def test_sab2_d15_report_compares_the_seven_outcomes() -> None:
    """Intent session2-ab-pairs, Sab-2, Sab-6, intent d15-more-failures Smf-1: the output
    gives each act's trace link and span tree, then the table «Сравнение: один запрос,
    семь исходов» with HTTP, error type (with the upstream status where there is one),
    spans, red spans, gateway spans and provider calls per act; lines but the links fit
    76 columns with the CLI's indent."""
    result = recorded("D15")
    lines = d15_where_it_broke.report(result)
    text = "\n".join(lines)
    for key in d15_where_it_broke.ACT_KEYS:
        assert result[key]["trace_url"] in text
    # Two model calls in act 1, one (three tries) in act 2, none in acts 3-5, one in act
    # 6, two refused pairs in act 7.
    assert text.count("litellm_request") == 3 + 1 + 2 + 1  # + the pair-count line
    start = lines.index("Сравнение: один запрос, семь исходов")
    header = lines[start + 2]
    for column in ("Акт", "Сломалось", "HTTP", "Тип ошибки", "Span", "ERROR", "Шлюз", "Вызовов"):
        assert column in header
    rows = [line.split() for line in lines[start + 4 : start + 11]]
    assert rows == [
        ["1", "ничего", "200", "—", "10", "0", "да", "2"],
        ["2", "провайдер", "502", "upstream_error", "503", "5", "5", "да", "3"],
        ["3", "приложение", "500", "workflow_config_error", "1", "1", "нет", "0"],
        ["4", "шлюз", "упал", "502", "connection_error", "3", "3", "нет", "1"],
        ["5", "шлюз", "лежал", "502", "connection_error", "3", "3", "нет", "0"],
        ["6", "ответ", "модели", "502", "upstream_error", "200", "5", "2", "да", "1"],
        ["7", "лимит", "ключа", "502", "upstream_error", "429", "7", "7", "да", "0"],
    ]
    # Trace links are printed whole, on their own line.
    assert max(len(line) for line in lines if "://" not in line) <= 76


def test_sab6_d15_act4_report_states_the_condition_the_restart_and_the_logs() -> None:
    """Intent session2-ab-pairs, Sab-6: act 4's output names the one extra condition (the
    mock's delay on support-fast) and the gateway kill, the app's 502 with
    connection_error and no upstream status, the gateway back and how long it took, the
    mock back in ok, and the gateway's log records of the request, all from the result;
    the "not accounted" line only when the provider got the call and no record exists."""
    result = recorded("D15")
    entry = result["gateway_down"]
    text = "\n".join(d15_where_it_broke.report(result))
    joined = " ".join(text.split())
    assert (
        "Единственное дополнительное условие: mock отвечает support-fast с задержкой 4000 мс"
        in joined
    )
    assert "docker compose kill запущен через" in joined
    assert "upstream_type connection_error" in joined and "upstream_status нет" in joined
    assert f"готов через {entry['gateway']['ready_s']} с после docker compose start" in joined
    assert "Mock после акта: режим ok." in joined
    assert "записей с этим request ID: 0" in joined
    assert "вызов не учтён" in joined

    other = copy.deepcopy(result)
    other["gateway_down"]["gateway_log"].update(records=1, statuses=["failure"])
    other["gateway_down"]["mode"]["latency_ms"] = 2500
    joined = " ".join("\n".join(d15_where_it_broke.report(other)).split())
    assert "записей с этим request ID: 1" in joined and "вызов не учтён" not in joined
    assert "с задержкой 2500 мс" in joined


def test_sab6_d15_comparison_note_on_act4_only_from_what_it_observed() -> None:
    """Intent session2-ab-pairs, Sab-5, Sab-6: the note under the table says the provider
    got a call that neither the trace nor the gateway's logs show only when act 4 counted
    a provider call, had no gateway span and no log record; otherwise it gives the
    numbers without the conclusion; with act 4 not run there is no act 4 note."""
    conclusion = "ни trace, ни шлюз его не показывают"
    notes = d15_where_it_broke.comparison(recorded("D15")).notes
    assert len(notes) == 5 and conclusion in notes[1]
    assert "вызовов провайдера 1, span шлюза нет, записей в логах шлюза 0" in notes[1]
    for mutate in (
        lambda r: r["gateway_down"]["gateway_log"].update(records=1),
        lambda r: r["gateway_down"]["mock"].update(primary={"requests": 0, "injected": 0}),
        lambda r: r["gateway_down"]["spans"].append(
            {"name": "litellm_request", "depth": 3, "status": "ERROR"}
        ),
    ):
        result = recorded("D15")
        mutate(result)
        notes = d15_where_it_broke.comparison(result).notes
        assert len(notes) == 5 and conclusion not in notes[1] and notes[1].startswith("Акт 4:")
    result = {
        k: v
        for k, v in recorded("D15").items()
        if k not in ("gateway_down", "gateway_gone", "garbage", "limit")
    }
    assert d15_where_it_broke.comparison(result).notes == (d15_where_it_broke.COMPARISON_NOTE,)


def _d15_notes(result: dict) -> dict[str, str]:
    return {n.split(":", 1)[0]: n for n in d15_where_it_broke.comparison(result).notes[1:]}


def test_smf2_d15_comparison_note_on_act5_only_from_what_it_observed() -> None:
    """Intent d15-more-failures, Smf-2: act 5's note says its answer and trace are act 4's
    and only the provider counter tells them apart, when both acts were observed that
    way; another answer, trace or an equal counter (or act 4 not run) gives the numbers
    without the conclusion."""
    conclusion = "различает их только счётчик провайдера"
    note = _d15_notes(recorded("D15"))["Акт 5"]
    assert conclusion in note and "вызовов провайдера 1 и 0" in note
    for mutate in (
        lambda r: r["gateway_gone"]["call"]["body"]["error"].update(upstream_type="timeout"),
        lambda r: _d15_span(r, "gateway_gone", "classify").update(status="UNSET"),
        lambda r: r["gateway_gone"]["mock"].update(primary={"requests": 1, "injected": 0}),
        lambda r: r.pop("gateway_down"),
    ):
        result = recorded("D15")
        mutate(result)
        note = _d15_notes(result)["Акт 5"]
        assert conclusion not in note and note.endswith(".")


def test_smf3_d15_comparison_note_on_act6_only_from_what_it_observed() -> None:
    """Intent d15-more-failures, Smf-3: act 6's note concludes the model's answer broke,
    not availability, only with upstream_status 200, gateway spans present and none red,
    and only app spans red."""
    conclusion = "сломан ответ модели"
    assert conclusion in _d15_notes(recorded("D15"))["Акт 6"]
    for mutate in (
        lambda r: r["garbage"]["call"]["body"]["error"].update(upstream_status=503),
        lambda r: _d15_span(r, "garbage", "litellm_request").update(status="ERROR"),
        lambda r: _d15_span(r, "garbage", "llm.chat").update(status="ERROR"),
        lambda r: r["garbage"].update(spans=r["garbage"]["spans"][:3]),
        lambda r: r["garbage"]["mock"].update(primary={"requests": 0, "injected": 0}),
    ):
        result = recorded("D15")
        mutate(result)
        assert conclusion not in _d15_notes(result)["Акт 6"]


def test_smf4_d15_comparison_note_on_act7_only_from_what_it_observed() -> None:
    """Intent d15-more-failures, Smf-4: act 7's note says the gateway itself returned 429
    only with upstream_status 429, no provider call and every gateway span red."""
    conclusion = "429 вернул сам шлюз"
    assert conclusion in _d15_notes(recorded("D15"))["Акт 7"]
    for mutate in (
        lambda r: r["limit"]["call"]["body"]["error"].update(upstream_status=503),
        lambda r: r["limit"]["mock"].update(primary={"requests": 1, "injected": 0}),
        lambda r: _d15_span(r, "limit", "litellm_request").update(status="OK"),
        _d15_gateway_pairs_dropped,
    ):
        result = recorded("D15")
        mutate(result)
        assert conclusion not in _d15_notes(result)["Акт 7"]


def test_sab6_d15_error_type_of_a_lost_connection() -> None:
    """Intent session2-ab-pairs, Sab-6: the comparison names an upstream error with no
    upstream status (no answer came back) by its connection failure, and any other error
    by the app's type."""
    error_type = d15_where_it_broke._error_type
    assert error_type({"type": "upstream_error", "upstream_type": "connection_error"}) == (
        "connection_error"
    )
    assert error_type({"type": "upstream_error", "upstream_status": 503, "upstream_type": "x"}) == (
        "upstream_error 503"
    )
    assert error_type(
        {"type": "upstream_error", "upstream_status": 200, "upstream_type": "bad_output"}
    ) == ("upstream_error 200")
    assert error_type({"type": "workflow_config_error"}) == "workflow_config_error"
    assert error_type({}) is None


def test_inv4_d15_act4_two_runs_compare_equal_but_not_a_different_outcome() -> None:
    """Invariant 4, §11 e2e, Sab-6: two runs of act 4 differ in their measured times
    (arrival, kill, answer, restart, log wait: observed 0.1-0.6 apart between two runs),
    which normalize drops; what those times must show stays comparable: a run outside
    the window or without the gateway's restart compares unequal."""
    first = recorded("D15")
    second = copy.deepcopy(first)
    entry = second["gateway_down"]
    entry["timing"].update(arrived_ms=33.9, kill_ms=34.0, answered_ms=145.8)
    entry["gateway"]["ready_s"] = 8.1
    entry["gateway_log"]["waited_s"] = 10.1
    assert common.normalize(first) == common.normalize(second)
    for mutate in (
        lambda e: e["timing"].update(in_window=False),
        lambda e: e["gateway"].update(restarted=False),
        lambda e: e.update(killed=False),
        lambda e: e["gateway_log"].update(records=1),
    ):
        other = copy.deepcopy(first)
        mutate(other["gateway_down"])
        assert common.normalize(first) != common.normalize(other)


def test_sab6_d15_gateway_log_rows_match_the_request_id() -> None:
    """Intent session2-ab-pairs, Sab-6: a spend log row belongs to the request when the
    app's request ID is in its request metadata, in either place the gateway keeps it
    (`metadata.requester_metadata` headers, or `proxy_server_request.metadata`); rows of
    other requests, without it, or with it only as the row's own completion ID are not
    counted."""

    def headers_row(request_id: str | None) -> dict:
        headers = {} if request_id is None else {"x-request-id": request_id}
        return {"metadata": {"requester_metadata": {"headers": headers}}}

    stored = {
        "metadata": {"user_api_key_alias": "alpha-app"},
        "proxy_server_request": {"metadata": {"request_id": "d15-b", "headers": {}}},
    }
    rows = [
        headers_row("d15-a"),
        headers_row("d15-b"),
        headers_row(None),
        stored,
        {"request_id": "d15-b", "metadata": None},
        {},
    ]
    assert d15_where_it_broke.gateway_log_rows(rows, "d15-b") == [rows[1], stored]
    assert d15_where_it_broke.gateway_log_rows(rows, "d15-c") == []


def test_sab6_d15_how_to_read_and_imitation_name_the_gateway_crash() -> None:
    """Intent session2-ab-pairs, Sab-6: HOW_TO_READ says connection_error with no
    upstream_status means the gateway itself is gone, the provider got the call that
    neither the trace nor the gateway's logs show, and compares with act 3; the
    imitation line and HOW_TO_READ say act 4 kills the gateway for real and only the
    mock's delay is the mock's part."""
    text = " ".join(d15_where_it_broke.HOW_TO_READ)
    assert "connection_error и без upstream_status" in text and "пропал сам шлюз" in text
    assert "пробел наблюдаемости" in text and "Сравните с актом 3" in text
    assert "процесс шлюза действительно убит" in text
    imitation = d15_where_it_broke.IMITATION
    assert "акт 4 — настоящее падение шлюза" in imitation and "только задержка" in imitation


def test_sab2_d15_how_to_read_names_the_reading_rules() -> None:
    """Intent session2-ab-pairs, Sab-2: HOW_TO_READ says 502 with upstream fields and red
    gateway spans points at the dependency, 500 with a lone red root at the application,
    and that three tries show as one litellm_request span."""
    text = " ".join(d15_where_it_broke.HOW_TO_READ)
    assert "502 upstream_error" in text and "span шлюза" in text
    assert "500 и один красный корневой span" in text
    assert "один span litellm_request" in text and "счётчике mock-провайдера" in text


MUTATIONS = {
    "D01": [
        (f.__name__, f)
        for f in (
            _d01_wrong_category,
            _d01_cost_off,
            _d01_header_mismatch,
            _d01_extra_mock_call,
            _d01_workflow_cost_out_of_bounds,
            _d01_workflow_failed,
        )
    ],
    "D02": [
        (f.__name__, f)
        for f in (
            _d02_alpha_premium_served,
            _d02_same_token,
            _d02_beta_spend_includes_alpha,
            _d02_not_seed_state,
            _d02_team_spend_differs,
            _d02_alpha_sees_premium,
            _d02_different_answer,
            _d02_wrong_team,
        )
    ],
    "D03": [
        (f.__name__, f)
        for f in (
            _d03_no_key_served,
            _d03_unknown_key_other_type,
            _d03_foreign_model_served,
            _d03_app_passes_403,
            _d03_provider_reached,
        )
    ],
    "D05": [
        (f.__name__, f)
        for f in (
            _d05_retry_not_counted,
            _d05_transient_reached_backup,
            _d05_no_fallback,
            _d05_over_the_bound,
            _d05_backup_never_tried,
            _d05_app_answers,
            _d05_still_on_backup,
            _d05_recovery_failed,
        )
    ],
    "D06": [
        (f.__name__, f)
        for f in (
            _d06_rpm_key_with_budget,
            _d06_unlimited_refused,
            _d06_rpm_remaining_not_counting,
            _d06_budget_early_refusal,
            _d06_refused_by_provider,
            _d06_spend_not_written,
            _d06_app_reached_provider,
        )
    ],
    "D07": [
        (f.__name__, f)
        for f in (
            _d07_budget_refusal,
            _d07_cost_off,
            _d07_log_missing,
            _d07_spend_not_written,
            _d07_cheap_premium,
            _d07_over_budget,
            _d07_input_differs,
            _d07_team_not_charged,
            _d07_fast_on_other_key,
        )
    ],
    "D09": [
        (f.__name__, f)
        for f in (
            _d09_throttled,
            _d09_baseline_cost_off,
            _d09_optimized_cost_above_smart,
            _d09_fast_misclassification_hidden,
            _d09_baseline_wrong_label,
            _d09_tokens_off_table,
            _d09_optimized_not_cheaper,
            _d09_spend_not_written,
            _d09_not_seed_state,
            _d09_context_only_loses_accuracy,
            _d09_models_only_not_cheaper,
            _d09_context_only_more_output,
            _d09_context_only_spend_not_from_reset,
            _d09_models_only_refused,
        )
    ],
    "D04": [
        (f.__name__, f)
        for f in (
            _d04_respond_slow,
            _d04_latency_on_every_call,
            _d04_latency_on_other_model,
            _d04_classify_fast,
            _d04_gateway_span_missing,
            _d04_no_trace,
            _d04_workflow_failed,
            _d04_gateway_no_wait,
            _d04_gateway_own_span_slow,
            _d04_gateway_provider_delayed,
            _d04_gateway_no_trace,
        )
    ],
    "D10": [
        (f.__name__, f)
        for f in (
            _d10_gateway_leaks_email,
            _d10_app_shows_prompt,
            _d10_gateway_not_redacted,
            _d10_server_redacted,
            _d10_full_gateway_silent,
            _d10_header_ignored,
            _d10_ticket_id_lost,
            _d10_gateway_request_id_lost,
            _d10_trace_incomplete,
        )
    ],
    "D11": [
        (f.__name__, f)
        for f in (
            _d11_slow_no_alert,
            _d11_errors_served,
            _d11_budget_never_refused,
            _d11_provider_key_leaked,
        )
    ],
    "D12": [
        (f.__name__, f)
        for f in (
            _d12_answered,
            _d12_other_error,
            _d12_more_calls,
            _d12_reached_backup,
            _d12_waited_the_hold,
            _d12_faster_than_the_timeouts,
            _d12_normal_slow,
            _d12_normal_failed,
        )
    ],
    "D13": [
        (f.__name__, f)
        for f in (
            _d13_fast_right,
            _d13_fast_failed,
            _d13_smart_wrong_priority,
            _d13_no_cost,
        )
    ],
    "D14": [
        (f.__name__, f)
        for f in (
            _d14_a_on_optimized,
            _d14_active_not_baseline,
            _d14_b_not_switched,
            _d14_switch_from_elsewhere,
            _d14_b_cost_off,
            _d14_b_no_regression,
            _d14_rollback_still_b,
            _d14_rollback_reply_differs,
            _d14_rollback_failed,
            _d14_left_on_optimized,
        )
    ],
    "D15": [
        (f.__name__, f)
        for f in (
            _d15_other_ticket,
            _d15_ok_failed,
            _d15_ok_red_span,
            _d15_dependency_one_call,
            _d15_dependency_gateway_span_ok,
            _d15_app_upstream,
            _d15_app_trace_has_steps,
            _d15_not_restored,
        )
    ],
}


# --- normalization (invariant 4) -----------------------------------------------


def test_inv4_normalize_drops_ids_and_keeps_everything_else() -> None:
    """Invariant 4, §11 e2e: request IDs, key tokens and key masks are removed at any
    depth; statuses, labels, tokens and costs stay."""
    result = {
        "request_id": "a",
        "calls": [{"request_id_header": "b", "body": {"request_id": "c", "cost_usd": 0.5}}],
        "clients": [{"token": "t", "key_name": "sk-...0000", "spend": 0.25, "status": 200}],
    }
    assert common.normalize(result) == {
        "calls": [{"body": {"cost_usd": 0.5}}],
        "clients": [{"spend": 0.25, "status": 200}],
    }


def test_inv4_two_runs_differing_only_in_ids_are_equal() -> None:
    """Invariant 4: a recorded D01 and a copy with new request IDs normalize equal; a
    changed token count or cost does not."""
    first = recorded("D01")
    second = copy.deepcopy(first)
    for call in (second["analyze"], second["workflow"]):
        call["body"]["request_id"] = call["request_id_header"] = "00000000-new"
    assert common.normalize(first) == common.normalize(second)
    second["analyze"]["body"]["usage"]["prompt_tokens"] += 1
    assert common.normalize(first) != common.normalize(second)
    third = copy.deepcopy(first)
    third["analyze"]["body"]["cost_usd"] += 1e-8
    assert common.normalize(first) != common.normalize(third)


def test_inv4_normalize_drops_trace_ids_and_span_durations() -> None:
    """Invariant 4, D04, D10: trace ids, trace URLs and span durations differ per run and
    are removed; span names and depths stay."""
    result = {"trace_id": "t", "trace_url": "u", "spans": [{"name": "a", "duration_ms": 1.5}]}
    assert common.normalize(result) == {"spans": [{"name": "a"}]}


def _span(span_id: str, parent: str | None, name: str, start: str, end: str) -> dict:
    return {
        "name": name,
        "context": {"span_id": span_id},
        "parent_id": parent,
        "start_time": f"2026-11-12T10:00:{start}+00:00",
        "end_time": f"2026-11-12T10:00:{end}+00:00",
    }


def test_s10_span_tree_orders_parents_before_children_by_start_time() -> None:
    """§10, D04, D10: Phoenix's spans in tree order with depths; siblings by start time;
    a span whose parent was not exported counts as a root; durations from the timestamps."""
    spans = [
        _span("c2", "r", "respond", "02.000", "03.500"),
        _span("g", "c2", "llm.chat", "02.100", "03.400"),
        _span("r", None, "POST /analyze/workflow", "00.000", "03.600"),
        _span("c1", "r", "classify", "00.100", "01.000"),
        _span("o", "missing", "orphan", "05.000", "05.001"),
    ]
    tree = [(depth, span["name"]) for depth, span in common.span_tree(spans)]
    assert tree == [
        (0, "POST /analyze/workflow"),
        (1, "classify"),
        (1, "respond"),
        (2, "llm.chat"),
        (0, "orphan"),
    ]
    assert common.span_duration_ms(spans[0]) == 1500.0
    assert common.span_duration_ms(spans[4]) == 1.0


def test_inv4_normalize_rounds_float_noise_below_1e9() -> None:
    """Invariant 4, T4: the same costs summed in another order compare equal."""
    assert common.normalize({"spend": 0.1 + 0.2}) == common.normalize({"spend": 0.3})


# --- output (spec.md §8) -------------------------------------------------------


def test_s8_unknown_scenario_exits_non_zero_with_the_list(capsys) -> None:
    """§8, §10: `make scenario S=D99` fails and lists the registered IDs."""
    assert run.main(["D99"]) == 2
    err = capsys.readouterr().err
    assert all(sid in err for sid in run.REGISTRY)


def test_s8_list_prints_each_id_with_its_title(capsys) -> None:
    """§10: `make scenarios` lists every ID with a one-line Russian title."""
    assert run.main(["--list"]) == 0
    lines = capsys.readouterr().out.splitlines()
    assert lines == [f"{sid}  {m.TITLE}" for sid, m in run.REGISTRY.items()]


@pytest.mark.parametrize("scenario_id", SCENARIOS)
def test_s8_report_has_every_section_and_short_lines(scenario_id: str) -> None:
    """§8, D13: header, steps, result table, "Что открыть" with URLs from the configured
    ports, "Ожидаемый результат" with marks, "Как читать результат"; lines under 100
    characters for a terminal shared over Zoom."""
    module = run.REGISTRY[scenario_id]
    result = recorded(scenario_id)
    lines = run.header(module) + run.verdict(module, result, module.check(result))
    text = "\n".join(lines)
    for section in ("Шаги:", "Результат:", "Что открыть:", "Ожидаемый результат:"):
        assert section in text
    assert "Как читать результат:" in text and "Итог: ПРОЙДЕН" in text
    assert "[FAIL]" not in text
    assert text.count("[ ok ]") == len(module.EXPECTATIONS)
    base = common.urls(stand.read_env_file(stand.ENV_FILE))
    # The UI the scenario is about: Phoenix for the trace scenarios, else the gateway's.
    url = base["phoenix"] if scenario_id in ("D04", "D10") else f"{base['gateway']}/ui"
    assert url in text
    assert max(len(line) for line in lines) < 100


def test_s8_failed_expectation_is_marked_and_verdict_is_not_passed() -> None:
    """§8: the mark of an expectation and the verdict come from check."""
    result = recorded("D03")
    _d03_app_passes_403(result)
    failures = d03_unauthorized.check(result)
    text = "\n".join(run.verdict(d03_unauthorized, result, failures))
    assert "[FAIL] через приложение" in text
    assert "Итог: НЕ ПРОЙДЕН (замечаний: 1)" in text
    assert text.count("[ ok ]") == len(d03_unauthorized.EXPECTATIONS) - 1


def test_s8_table_is_fixed_width_with_numbers_right_aligned() -> None:
    """§8: compact fixed-width table."""
    lines = common.table(["Ключ", "HTTP"], [["alpha-app", 200], ["b", 502]])
    assert lines == ["Ключ       HTTP", "---------  ----", "alpha-app   200", "b           502"]


# --- added by the stage A tester ------------------------------------------------


@pytest.mark.parametrize("scenario_id", SCENARIOS)
def test_inv3_check_never_passes_an_empty_or_failed_run(scenario_id: str) -> None:
    """Invariant 3, PL4 (a verdict rests on what the stand returned): an empty result, a
    result where every call failed with 500, and a result with the calls removed never give
    "no failures"; `check` may raise on a malformed result but never returns []."""
    module = run.REGISTRY[scenario_id]

    def verdict_of(result: dict) -> list:
        try:
            return module.check(result)
        except (KeyError, TypeError, AttributeError, IndexError):
            return ["crashed"]

    assert verdict_of({}) != []

    def break_calls(node: object) -> None:
        if isinstance(node, dict):
            if "status" in node and isinstance(node["status"], int):
                node["status"] = 500
            for value in node.values():
                break_calls(value)
        elif isinstance(node, list):
            for value in node:
                break_calls(value)

    failed_run = recorded(scenario_id)
    break_calls(failed_run)
    assert verdict_of(failed_run) != []

    stripped = recorded(scenario_id)
    # D09: the workflows of each mode; D14: the run of each version.
    for key in ("clients", "modes", "runs"):
        if key in stripped:
            for entry in stripped[key]:
                entry["calls"] = []
    # D07: the batch of each act; D06: the burst of each act.
    for key in ("premium", "fast", "unlimited", "rpm", "budget"):
        if isinstance(stripped.get(key), dict) and "calls" in stripped[key]:
            stripped[key]["calls"] = []
    for key in (
        "analyze",
        "workflow",
        "app",
        "transient",
        "fallback",
        "bounded",
        "recovery",
        "slow",  # D11: the three acts
        "errors",
        "budget",
        "ok",  # D15: the three acts
        "dependency",
        "app_failure",
    ):
        if key in stripped:
            stripped[key] = {}
    # D10: one app call per trace content policy; D12: the hung and the normal call;
    # D13: the two models' calls; D14: the rollback call.
    for key in ("full", "redacted", "timeout", "normal", "fast", "smart", "rollback"):
        if key in stripped:
            stripped[key]["call"] = {}
    assert verdict_of(stripped) != []


@pytest.mark.parametrize("scenario_id", SCENARIOS)
def test_inv3_cli_exit_code_and_verdict_come_from_check(
    scenario_id: str, monkeypatch: pytest.MonkeyPatch, capsys
) -> None:
    """Invariant 3, §8, §10, PL4: `run.main` prints ПРОЙДЕН and exits 0 for the recorded
    passing result of `run()` and prints НЕ ПРОЙДЕН and exits 1 when the same `run()` returns
    a result with one broken expectation; nothing but `check` decides."""
    module = run.REGISTRY[scenario_id]
    monkeypatch.setattr(module, "setup", lambda: None)
    broken = copy.deepcopy(recorded(scenario_id))
    MUTATIONS[scenario_id][0][1](broken)
    for result, code, word in (
        (recorded(scenario_id), 0, "Итог: ПРОЙДЕН"),
        (broken, 1, "НЕ ПРОЙДЕН"),
    ):
        monkeypatch.setattr(module, "run", lambda result=result: result)
        assert run.main([scenario_id]) == code
        assert word in capsys.readouterr().out


def test_pl4_unreachable_stand_is_exit_1_with_a_message_not_a_verdict(
    monkeypatch: pytest.MonkeyPatch, capsys
) -> None:
    """§10, PL4 (job crash): a scenario whose run() cannot reach the stand exits 1, says so on
    stderr, and prints no verdict (no "ПРОЙДЕН")."""

    def down() -> None:
        raise stand.StandError("gateway: connection refused")

    monkeypatch.setattr(d03_unauthorized, "setup", lambda: None)
    monkeypatch.setattr(d03_unauthorized, "run", down)
    assert run.main(["D03"]) == 1
    captured = capsys.readouterr()
    assert "Стенд не ответил" in captured.err
    assert "ПРОЙДЕН" not in captured.out


# --- review fixes of stage A ----------------------------------------------------


def _not_json() -> dict:
    return json.loads("<html>502 Bad Gateway</html>")


def _bug(result: dict) -> list:
    raise KeyError("calls")


@pytest.mark.parametrize(
    ("broken_run", "broken_check", "kind"),
    [
        (_not_json, None, "ответ не в формате JSON"),
        (None, _bug, "внутренняя ошибка"),
    ],
)
def test_pl4_unexpected_error_is_exit_1_with_a_short_message_not_a_verdict(
    broken_run, broken_check, kind, monkeypatch: pytest.MonkeyPatch, capsys
) -> None:
    """§8, §10, PL4: a non-JSON answer inside run() or a bug inside check() ends with a short
    Russian message on stderr and exit 1: no traceback and no verdict."""
    monkeypatch.delenv(run.DEBUG_ENV, raising=False)
    monkeypatch.setattr(d03_unauthorized, "setup", lambda: None)
    monkeypatch.setattr(d03_unauthorized, "run", broken_run or (lambda: recorded("D03")))
    if broken_check:
        monkeypatch.setattr(d03_unauthorized, "check", broken_check)
    assert run.main(["D03"]) == 1
    captured = capsys.readouterr()
    assert kind in captured.err and "Вердикта нет" in captured.err
    assert "Traceback" not in captured.err
    assert "ПРОЙДЕН" not in captured.out and "Результат:" not in captured.out


@pytest.mark.parametrize(
    "error", [stand.StandError("gateway: connection refused"), RuntimeError("bug")]
)
def test_smf4_cli_shows_the_note_an_act_attached_to_its_error(
    error: Exception, monkeypatch: pytest.MonkeyPatch, capsys
) -> None:
    """Intent d15-more-failures, Smf-4: a note a scenario attached to its error (D15 act 7:
    the limit not put back) is printed on stderr under the error's message; no verdict."""
    note = "лимит ключа alpha-app НЕ возвращён: RuntimeError; make reset"
    error.add_note(note)

    def broken() -> None:
        raise error

    monkeypatch.delenv(run.DEBUG_ENV, raising=False)
    monkeypatch.setattr(d03_unauthorized, "setup", lambda: None)
    monkeypatch.setattr(d03_unauthorized, "run", broken)
    assert run.main(["D03"]) == 1
    captured = capsys.readouterr()
    assert note in captured.err
    assert "ПРОЙДЕН" not in captured.out


@pytest.mark.parametrize("how", ["flag", "env"])
def test_pl4_unexpected_error_traceback_behind_debug(
    how: str, monkeypatch: pytest.MonkeyPatch, capsys
) -> None:
    """§10, PL4: --debug or SCENARIO_DEBUG=1 shows the traceback; still no verdict, exit 1."""
    monkeypatch.delenv(run.DEBUG_ENV, raising=False)
    monkeypatch.setattr(d03_unauthorized, "setup", lambda: None)
    monkeypatch.setattr(d03_unauthorized, "run", _not_json)
    argv = ["D03", "--debug"] if how == "flag" else ["D03"]
    if how == "env":
        monkeypatch.setenv(run.DEBUG_ENV, "1")
    assert run.main(argv) == 1
    captured = capsys.readouterr()
    assert "Traceback" in captured.err and "JSONDecodeError" in captured.err
    assert "ПРОЙДЕН" not in captured.out


@pytest.mark.parametrize("scenario_id", SCENARIOS)
def test_prd5_last_line_names_the_scenario_reset_command(scenario_id: str) -> None:
    """PRD §5 (reset command per scenario): the last output line names
    `make scenario S=<ID> RESET=1`, and `make reset` since every scenario's reset is full."""
    module = run.REGISTRY[scenario_id]
    result = recorded(scenario_id)
    last = run.verdict(module, result, module.check(result))[-1]
    assert f"make scenario S={scenario_id} RESET=1" in last
    assert "make reset" in last
    assert len(last) <= run.WIDTH


@pytest.mark.parametrize("scenario_id", SCENARIOS)
def test_prd5_reset_flag_calls_only_the_scenario_reset(
    scenario_id: str, monkeypatch: pytest.MonkeyPatch, capsys
) -> None:
    """PRD §5: `--reset` (make scenario S=<ID> RESET=1) calls that scenario's reset() and
    nothing else: no setup, no run, no verdict."""
    module = run.REGISTRY[scenario_id]
    calls: list[str] = []
    monkeypatch.setattr(module, "reset", lambda: calls.append("reset"))
    monkeypatch.setattr(module, "setup", lambda: calls.append("setup"))
    monkeypatch.setattr(module, "run", lambda: calls.append("run"))
    assert run.main([scenario_id.lower(), "--reset"]) == 0
    assert calls == ["reset"]
    assert "Итог" not in capsys.readouterr().out


def test_prd5_make_scenario_passes_reset_and_debug_flags() -> None:
    """PRD §5: the Makefile maps RESET=1 to --reset and DEBUG=1 to --debug of the runner."""
    text = (Path(__file__).parents[2] / "Makefile").read_text(encoding="utf-8")
    recipe = text.split("\nscenario:", 1)[1].split("\n\n", 1)[0]
    assert "$(SCENARIOS) $(S)" in recipe
    assert "$(RESET)),--reset)" in recipe and "$(DEBUG)),--debug)" in recipe


def test_spx2_d11_alert_budget_is_005_and_crossed_by_the_first_recorded_call() -> None:
    """intent test-prices-x100, Spx-2: the D11 alert budget is 0.05 (old 0.0005 x100), equal
    to the recorded act's max_budget, and the first call (cost 0.0552) crosses it, and
    it is far above the old 0.0005, so the budget is not left at the old value."""
    assert d11_alerts.BUDGET == 0.05
    recorded_budget = recorded("D11")["budget"]
    assert recorded_budget["max_budget"] == d11_alerts.BUDGET
    assert recorded_budget["calls"][0]["cost_usd"] > d11_alerts.BUDGET > 0.001


def test_smf1_d15_result_prose_fits_76_columns_with_the_cli_indent() -> None:
    """Intent d15-more-failures, Smf-1: the act condition and after-the-answer lines of
    D15's result block are wrapped at 74, so with the CLI's 2-space indent they fit 76."""
    module = d15_where_it_broke
    result = recorded("D15")
    helpers = {
        "gateway_down": (module._down_condition, module._down_after),
        "gateway_gone": (module._gone_condition, module._back_line),
        "garbage": (module._garbage_condition,),
        "limit": (module._limit_condition, module._limit_after),
    }
    lines = [line for key, fns in helpers.items() for fn in fns for line in fn(result[key])]
    assert lines and max(len(line) for line in lines) <= 74


# --- session 3 comparison tables (intent session3-ab-pairs, Sab-5) ------------------------


def _dashes(row: list) -> bool:
    return set(row[1:]) == {common.NOT_RUN}


def test_sl1_d06_two_case_tables_come_from_the_observed_acts() -> None:
    """Intent session3-limits-one-scenario, Sl-1 (refines session3-ab-pairs Sc3-2, Sab-5):
    case «по запросам» after act 2 has rows act 1 and act 2, case «по бюджету» after act 3
    rows act 1 and act 3; each row states limit, served, refused, refusal type, provider
    calls and spend as recorded; an act not run is dashes and the notes that need it are
    absent."""
    assert d06_rate_limit.COMPARISON_SHOWN_AFTER == (1, 2)
    rows = {
        "1": ["1", "60 rpm, без бюджета", 20, 0, "—", 20, "8.7900"],
        "2": ["2", "5 rpm, без бюджета", 5, 15, "429 throttling_error", 5, "2.1975"],
        "3": ["3", "60 rpm, бюджет 1.50", 4, 16, "429 budget_exceeded", 4, "1.7580"],
    }
    by_rpm = d06_rate_limit.comparison(recorded("D06"), 1)
    by_budget = d06_rate_limit.comparison(recorded("D06"), 2)
    assert "«по запросам»" in by_rpm.title and "«по бюджету»" in by_budget.title
    assert by_rpm.rows == [rows["1"], rows["2"]]
    assert by_budget.rows == [rows["1"], rows["3"]]
    assert d06_rate_limit.comparison(recorded("D06")).rows == by_budget.rows
    text = " ".join(by_rpm.notes)
    assert "не дошли" in text and "throttling_error" in text and "budget_exceeded" not in text
    text = " ".join(by_budget.notes)
    assert "не дошли" in text and "budget_exceeded" in text and "502 upstream_error" in text
    # After act 2 (the panel's first table) act 3 has not run: its table is act 1 and dashes.
    part = recorded("D06")
    del part["budget"]
    assert d06_rate_limit.comparison(part, 1).rows == by_rpm.rows
    c = d06_rate_limit.comparison(part, 2)
    assert [_dashes(r) for r in c.rows] == [False, True]
    assert "budget_exceeded" not in " ".join(c.notes) and "upstream_error" not in " ".join(c.notes)
    part = recorded("D06")
    del part["rpm"], part["budget"]
    for after_act in (1, 2):
        c = d06_rate_limit.comparison(part, after_act)
        assert [_dashes(r) for r in c.rows] == [False, True]
        assert not c.notes
    part = recorded("D06")
    del part["unlimited"]
    assert [_dashes(r) for r in d06_rate_limit.comparison(part, 1).rows] == [True, False]


def test_sc3_2_d06_refused_requests_never_reached_the_provider_is_said_only_when_true() -> None:
    """Sc3-2, Sl-1: the note "refused did not reach the provider" follows the observed
    provider calls of the case's rows; when the mock saw more than the 200s the note says
    the counts differ, and only in the table of that case."""
    result = recorded("D06")
    result["rpm"]["provider_calls"] = 9
    text = " ".join(d06_rate_limit.comparison(result, 1).notes)
    assert "не дошли" not in text and "не столько" in text
    assert d06_rate_limit.comparison(result, 1).rows[1][5] == 9
    assert "не дошли" in " ".join(d06_rate_limit.comparison(result, 2).notes)
    result = recorded("D06")
    result["budget"]["provider_calls"] = 5
    assert "не столько" in " ".join(d06_rate_limit.comparison(result, 2).notes)


def test_sl2_d06_app_view_note_and_report_follow_the_recorded_app_call() -> None:
    """Sl-2: the budget table's note gives what the user got through the app as recorded;
    without the app call there is no such note; the report shows both case tables."""
    result = recorded("D06")
    assert result["budget"]["app"] == {
        "ticket_id": "T-06",
        "status": 502,
        "error_type": "upstream_error",
        "upstream_status": 429,
        "upstream_type": "budget_exceeded",
        "provider_calls": 0,
    }
    note = [n for n in d06_rate_limit.comparison(result, 2).notes if "приложение" in n]
    assert note and "502 upstream_error (шлюз: 429 budget_exceeded)" in note[0]
    assert "0 вызовов" in note[0]
    del result["budget"]["app"]
    assert not [n for n in d06_rate_limit.comparison(result, 2).notes if "приложение" in n]
    lines = d06_rate_limit.report(recorded("D06"))
    titles = [line for line in lines if line.startswith("Сравнение «")]
    assert [t.split("»")[0] for t in titles] == ["Сравнение «по запросам", "Сравнение «по бюджету"]


def test_sc3_1_d07_comparison_rows_and_ratio_come_from_the_observed_acts() -> None:
    """Intent session3-ab-pairs, Sc3-1: both rows from the app's answers, equal input tokens
    and the ratio in the notes; act 2 not run is dashes without notes; unequal input is
    said as such."""
    c = d07_expensive_workload.comparison(recorded("D07"))
    assert c.rows == [
        ["1", "support-premium", "16/16", 1755, 794, "8.587500", "0.536719"],
        ["2", "support-fast", "16/16", 1755, 345, "0.139500", "0.008719"],
    ]
    assert "поровну (1755)" in c.notes[0] and "61.6×" in c.notes[1]
    part = recorded("D07")
    del part["fast"]
    c = d07_expensive_workload.comparison(part)
    assert [_dashes(r) for r in c.rows] == [False, True] and not c.notes
    result = recorded("D07")
    result["fast"]["calls"][0]["usage"]["prompt_tokens"] += 5
    notes = d07_expensive_workload.comparison(result).notes
    assert "не поровну" in notes[0] and "1760" in notes[0]


def test_sc3_3_d09_comparison_rows_and_notes_come_from_the_observed_modes() -> None:
    """Intent session3-ab-pairs, Sc3-3: four rows as recorded; acts not run are dashes; the
    optimized note needs acts 1-2, the decomposition notes need their own act; a
    one-parameter act that does not show its effect gets no conclusion."""
    c = d09_cost_optimization.comparison(recorded("D09"))
    assert [r[1:] for r in c.rows] == [
        ["baseline", 7221, 2181, "27.189000", "16/16", "1.699313", "нет"],
        ["optimized", 4295, 1005, "1.891500", "13/16", "0.145500", "T-04,T-09,T-13"],
        ["context-only", 4299, 2181, "22.806000", "16/16", "1.425375", "нет"],
        ["models-only", 7220, 1005, "2.769000", "13/16", "0.213000", "T-04,T-09,T-13"],
    ]
    assert "14.4×" in c.notes[0] and "84%" in c.notes[1] and "10%" in c.notes[2]
    part = recorded("D09")
    part["modes"] = part["modes"][:2]
    c = d09_cost_optimization.comparison(part)
    assert [_dashes(r) for r in c.rows] == [False, False, True, True]
    assert len(c.notes) == 2 and "optimized дешевле" in c.notes[0]
    assert c.notes[1] == (
        "Кроме конфигурации, отличается ключ: каждая идёт своим ключом cost-*: baseline — "
        "cost-baseline (team-beta), optimized — cost-optimized (team-alpha)."
    )
    part = recorded("D09")
    part["modes"] = part["modes"][:1]
    c = d09_cost_optimization.comparison(part)
    assert [_dashes(r) for r in c.rows] == [False, True, True, True] and not c.notes
    result = recorded("D09")
    result["modes"][3]["calls"] = copy.deepcopy(result["modes"][0]["calls"])
    notes = d09_cost_optimization.comparison(result).notes
    assert any("вывода нет" in n for n in notes if n.startswith("models-only"))


def test_sc3_3_d09_cheaper_wording_follows_the_observed_costs() -> None:
    """Intent session3-ab-pairs, Sc3-3, invariant 3: "optimized дешевле" only when its
    observed cost is lower; otherwise the note says it is not cheaper."""
    result = recorded("D09")
    result["modes"][1]["calls"] = copy.deepcopy(result["modes"][0]["calls"])
    note = d09_cost_optimization.comparison(result).notes[0]
    assert note.startswith("optimized не дешевле baseline") and "дешевле baseline в" not in note
    notes = d09_cost_optimization.comparison(recorded("D09")).notes
    assert notes[0].startswith("optimized дешевле baseline в 14.4×")
    assert "cost-context (team-beta)" in notes[-1] and "cost-models (team-alpha)" in notes[-1]


def test_sc3_4_d14_comparison_rows_and_note_come_from_the_observed_runs() -> None:
    """Intent session3-ab-pairs, Sc3-4: rows of versions A and B (release the answers named,
    cost, correct, misses); B not yet run is dashes without notes; the note names the
    tickets that got worse and does not claim a price win B did not show."""
    c = d14_release_rollback.comparison(recorded("D14"))
    assert c.rows == [
        ["A", "baseline", "27.189000", "1.34", "16/16", "1.699313", "нет"],
        ["B", "optimized", "1.891500", "1.91", "13/16", "0.145500", "T-04,T-09,T-13"],
    ]
    assert "14.4×" in c.notes[0] and "T-04, T-09, T-13" in c.notes[1]
    assert c.notes[2] == (
        "Кроме выпуска, отличается ключ: каждая версия идёт своим ключом cost-*: "
        "A — cost-baseline (team-beta), B — cost-optimized (team-alpha)."
    )
    part = recorded("D14")
    part["runs"] = part["runs"][:1]
    c = d14_release_rollback.comparison(part)
    assert [_dashes(r) for r in c.rows] == [False, True] and not c.notes
    result = recorded("D14")
    result["runs"][1]["calls"] = copy.deepcopy(result["runs"][0]["calls"])
    result["runs"][1]["calls"][0]["cost_usd"] = 1e3
    c = d14_release_rollback.comparison(result)
    assert "не дешевле" in c.notes[0] and "Ухудшившихся на B обращений нет" in c.notes[1]
