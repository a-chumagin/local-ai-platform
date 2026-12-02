"""Reset after every scenario returns the same seed state (spec.md §10, §11 T16, invariant 4,
plan.md stage C probe).

Each scenario leaves its own mark (keys, spend, spend logs, alerts, mock modes, cache,
traces); `make reset` must remove all of it and leave the seeded history exactly once.
The state is compared by names and numbers (aliases, spend, ids counts), never by key
values, which differ after every reset.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest

from scenarios import common, history, run, stand


def snapshot(s: common.Stand) -> dict:
    """The seed state as an instructor sees it, independent of key values."""
    today = datetime.now(UTC).date()
    days = history.history_days(today)
    keys = s.gateway.keys()
    aggregated = s.gateway.daily_activity(
        "/user/daily/activity/aggregated/keys", days[0], today - timedelta(days=1)
    )
    daily = s.gateway.daily_activity("/user/daily/activity/aggregated", today, today)
    deployments = s.mock.state()["deployments"]
    logs = s.gateway.spend_logs()
    receiver = stand.connect_alerts()
    try:
        alerts = receiver.alerts()
    finally:
        receiver.close()
    return {
        "key_aliases": sorted(row["key_alias"] or "" for row in keys),
        "key_spend": {row["key_alias"]: round(row["spend"], 9) for row in keys},
        "team_spend": {
            t.team_id: round(s.gateway.team_info(t.team_id)["spend"], 9) for t in stand.TEAMS
        },
        "log_shape": sorted((row["model_group"], row["status"]) for row in logs),
        "history": sorted(
            (
                row["metadata"]["key_alias"],
                round(row["metrics"]["spend"], 9),
                row["metrics"]["successful_requests"],
                row["metrics"]["failed_requests"],
            )
            for row in aggregated["api_keys"]
        ),
        "today": (
            round(daily["metadata"]["total_spend"], 9),
            daily["metadata"]["total_api_requests"],
        ),
        "alerts": alerts,
        "mock": {
            name: (d["mode"], d["requests"], d.get("injected", 0))
            for name, d in deployments.items()
        },
        # The app's active release (§7.3): reset writes baseline, D14 switches it.
        "release": stand.read_release(),
    }


@pytest.fixture(scope="module")
def seed_state() -> dict:
    common.reset_stand()
    with common.connect() as s:
        return snapshot(s)


def test_t16_seed_state_is_the_expected_one(seed_state: dict) -> None:
    """T16, §10: the reference state is the seed: only the seeded aliases, baseline spend,
    no alerts, mock in ok with zero counters."""
    assert seed_state["key_aliases"] == sorted(spec.alias for spec in stand.KEYS)
    assert seed_state["alerts"] == []
    assert all(v == ("ok", 0, 0) for v in seed_state["mock"].values())
    assert seed_state["release"] == stand.DEFAULT_RELEASE
    assert seed_state["team_spend"] == {
        "team-alpha": pytest.approx(stand.BASELINE_SPEND["alpha-app"], abs=1e-9),
        "team-beta": pytest.approx(stand.BASELINE_SPEND["beta-app"], abs=1e-9),
    }


@pytest.mark.parametrize("scenario_id", list(run.REGISTRY))
def test_t16_reset_after_a_scenario_returns_the_same_seed_state(
    scenario_id: str, seed_state: dict
) -> None:
    """T16, §10, invariant 4, PRD §9: after the scenario ran and `make reset`, keys,
    key and team spend, spend log shape, seeded history, the receiver, and the mock are
    exactly the seed state; scenario keys and alerts are gone."""
    result, failures = run.execute(run.REGISTRY[scenario_id])
    assert failures == [], failures
    common.reset_stand()
    with common.connect() as s:
        assert snapshot(s) == seed_state, scenario_id
