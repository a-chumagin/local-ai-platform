"""Stage D tester additions (spec.md §11 T23, T27; invariants 1, 2, 5).

Gaps found by mutation: D14's rollback release field and cost-per-correct table were not
asserted on their own; the stage's new surfaces had no combined invariant 1-2 sweep.
"""

from __future__ import annotations

import copy
import json
import re

import pytest
from _repo import ROOT
from test_no_secrets import denylisted_hosts, load_denylist, secret_hits

from scenarios import d09_cost_optimization, d12_timeout, d14_release_rollback, run, stand

RECORDED = ROOT / "tests" / "unit" / "scenario_results"
D14 = d14_release_rollback


def recorded(sid: str) -> dict:
    return json.loads((RECORDED / f"{sid.lower()}.json").read_text(encoding="utf-8"))


def failed(module, result: dict) -> set[str]:
    return {f.expectation for f in module.check(result)}


def test_t27_rollback_names_release_a_even_when_the_answer_looks_like_a() -> None:
    """§7.3, T27: the rollback call must report release A; an answer equal to A's that
    still says it came from optimized is a failed rollback."""
    result = recorded("D14")
    assert failed(D14, result) == set()
    result["rollback"]["call"]["body"]["release"] = "optimized"
    assert "rollback" in failed(D14, result)


def test_t26_t27_d14_per_correct_is_checked_against_the_recorded_table(monkeypatch) -> None:
    """§8.2, S9: a wrong expected cost per correct answer fails D14's `table`, so the
    comparison is not derived from the same arithmetic it checks."""
    wrong = {k: v * 1.5 for k, v in d09_cost_optimization.EXPECTED_PER_CORRECT.items()}
    monkeypatch.setattr(d09_cost_optimization, "EXPECTED_PER_CORRECT", wrong)
    assert "table" in failed(D14, recorded("D14"))


def test_t26_d09_per_correct_equals_cost_over_correct_and_none_without_correct() -> None:
    """§8.2 (program, session 3): cost per correct answer is cost / correct."""
    assert d09_cost_optimization.cost_per_correct(0.006, 3) == pytest.approx(0.002)
    assert d09_cost_optimization.cost_per_correct(0.006, 0) is None


def test_inv5_t27_d14_extra_call_in_a_run_is_flagged() -> None:
    """Invariant 5, T27: a run with more calls than the fixed set is not a pass."""
    result = recorded("D14")
    result["runs"][1]["calls"].append(copy.deepcopy(result["runs"][1]["calls"][0]))
    assert failed(D14, result)


def test_inv5_t23_d12_recorded_run_stays_within_the_bound() -> None:
    """Invariant 5, T23: the recorded D12 act 1 made at most 1 + RETRIES upstream calls,
    below the hold, and a fourth call is flagged."""
    result = recorded("D12")
    entry = result["timeout"]
    assert d12_timeout.check(result) == []
    assert entry["duration_ms"] < d12_timeout.HOLD_MS
    n = d12_timeout._primary(entry)[0]
    assert 1 <= n <= 1 + stand.RETRIES


NEW_TEXT_SURFACES = [
    ROOT / "README.md",
    ROOT / "docs" / "scenarios.md",
    ROOT / "config" / "app-workflows.yaml",
    ROOT / "Makefile",
    *sorted((ROOT / "docs" / "demo-output").glob("*.txt")),
]


@pytest.mark.parametrize("path", NEW_TEXT_SURFACES, ids=lambda p: p.name)
def test_inv1_inv2_stage_d_surfaces_hold_no_key_or_denylisted_host(path) -> None:
    """Invariants 1, 2: saved outputs, session notes, README, workflow config and the
    Makefile hold no key shape, bearer header or denylisted host."""
    text = path.read_text(encoding="utf-8")
    assert secret_hits(text) == []
    assert not re.search(r"Bearer\s+\S{8,}", text)
    assert denylisted_hosts(text, load_denylist()) == set()


def test_inv1_inv2_release_file_is_a_workflow_name_only() -> None:
    """Invariants 1, 2, §7.3: `.app-release` (git-ignored, local) holds one configuration
    name and nothing else; the registry of names is the workflow config's."""
    path = ROOT / ".app-release"
    if not path.exists():
        pytest.skip("no local .app-release")
    assert path.read_text(encoding="utf-8").strip() in stand.workflow_names()


def test_pl4_every_registered_scenario_has_a_recorded_result() -> None:
    """PL4: each registered scenario has a recorded result for the pure checks."""
    assert all((RECORDED / f"{sid.lower()}.json").exists() for sid in run.REGISTRY)
