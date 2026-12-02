"""Gateway settings of stage C that no other unit test pins (spec.md §6.5, §10, S13;
D11; invariants 4 and 5), added by the stage C tester after mutations of the
config were not caught."""

from __future__ import annotations

import yaml
from _repo import ROOT

CONFIG = yaml.safe_load((ROOT / "config" / "litellm.yaml").read_text(encoding="utf-8"))


def test_inv4_gateway_sends_no_telemetry() -> None:
    """Invariant 4, §10: `litellm_settings.telemetry` is false, the gateway makes no
    outbound call of its own."""
    assert CONFIG["litellm_settings"]["telemetry"] is False


def test_d11_s6_5_alert_types_are_exactly_the_four_the_stand_shows() -> None:
    """D11, §6.5, invariant 4: only budget, slow, failed-call and outage alerts are on, so
    nothing else (reports, spend digests) is sent to the receiver or anywhere else."""
    assert CONFIG["general_settings"]["alerting"] == ["slack"]
    assert set(CONFIG["general_settings"]["alert_types"]) == {
        "budget_alerts",
        "llm_too_slow",
        "llm_exceptions",
        "outage_alerts",
    }


def test_d11_budget_alert_repeats_for_a_scenario_run_again() -> None:
    """D11, §6.5, invariant 3 of the scenarios (two runs, equal results): the budget alert
    of the same key and event is sent again within a minute, not once a day (the default),
    so the second run of D11 is alerted too."""
    ttl = CONFIG["general_settings"]["alerting_args"]["budget_alert_ttl"]
    assert 0 < ttl <= 60


def test_step11_seeded_history_matches_the_numbers_the_spec_promises() -> None:
    """Step 11, spec.md §10 seed, invariant 3: 63 days ending the day before the seed day,
    ids marked `seeded-history-`, totals about alpha 103 and beta 553 test USD, about
    3,700 requests of which 95 failed; changing any of it changes what the session notes say."""
    from datetime import date

    from scenarios import history

    seed_day = date(2026, 11, 13)
    days = history.history_days(seed_day)
    assert (len(days), days[0], days[-1]) == (63, date(2026, 9, 11), date(2026, 11, 12))
    assert history.HISTORY_ID_PREFIX == "seeded-history-"
    totals = history.totals_by_team(seed_day)
    assert (round(totals["team-alpha"]), round(totals["team-beta"])) == (103, 553)
    usages = history.history(seed_day)
    assert sum(u.failed for u in usages) == 95
    assert round(sum(u.successful + u.failed for u in usages), -2) == 3700
