"""Seeded usage history on the running stand (plan.md step 11, spec.md §10 seed and reset,
invariant 3, invariant 4).

Read back through the gateway's own daily usage reports, the ones the Admin UI usage
pages chart, so the test sees what the instructor sees.
"""

from __future__ import annotations

from collections.abc import Iterator
from datetime import UTC, date, datetime, timedelta

import pytest

from scenarios import history, stand


@pytest.fixture(scope="module")
def admin() -> Iterator[stand.Gateway]:
    gateway, mock = stand.connect()
    yield gateway
    gateway.close()
    mock.close()


def today() -> date:
    """The seed day: the gateway dates its daily rows in UTC."""
    return datetime.now(UTC).date()


def expected_per_key(seed_day: date) -> dict[str, tuple[float, int, int]]:
    """alias -> (spend, successful, failed) of the history of `seed_day`."""
    totals: dict[str, list] = {}
    for u in history.history(seed_day):
        acc = totals.setdefault(u.stream.alias, [0.0, 0, 0])
        acc[0] += u.spend
        acc[1] += u.successful
        acc[2] += u.failed
    return {alias: (spend, ok, failed) for alias, (spend, ok, failed) in totals.items()}


def history_report(admin: stand.Gateway, seed_day: date) -> dict:
    """The history range as the usage pages show it: per key, per team, per day."""
    start, end = history.history_days(seed_day)[0], seed_day - timedelta(days=1)
    keys = admin.daily_activity("/user/daily/activity/aggregated/keys", start, end)
    teams = admin.daily_activity("/team/daily/activity/aggregated", start, end)
    gateway = admin.daily_activity("/gateway/daily/activity", start, end)
    return {
        "keys": {
            row["api_key"]: (
                row["metadata"]["key_alias"],
                row["metrics"]["spend"],
                row["metrics"]["successful_requests"],
                row["metrics"]["failed_requests"],
            )
            for row in keys["api_keys"]
        },
        "days": sorted(r["date"] for r in teams["results"]),
        "team_spend": {
            team: sum(
                r["breakdown"]["entities"].get(team, {}).get("metrics", {}).get("spend", 0.0)
                for r in teams["results"]
            )
            for team in ("team-alpha", "team-beta")
        },
        "gateway": (gateway["total_successful_requests"], gateway["total_failed_requests"]),
    }


def assert_history_matches(admin: stand.Gateway, keys: dict[str, str]) -> None:
    """The usage pages show exactly the seeded history of today, on the current keys."""
    seed_day = today()
    report = history_report(admin, seed_day)
    expected = expected_per_key(seed_day)
    # Only the client keys have a history stream; the cost-* keys (§5) have none.
    with_history = {s.alias for s in history.STREAMS}
    tokens = {
        stand.key_hash(keys[spec.env_name]): spec.alias
        for spec in stand.KEYS
        if spec.alias in with_history
    }
    assert with_history == {"alpha-app", "beta-app", "ratelimit-demo"}
    assert set(report["keys"]) == set(tokens), "history on keys other than the current ones"
    for token, (alias, spend, ok, failed) in report["keys"].items():
        assert alias == tokens[token]
        want_spend, want_ok, want_failed = expected[alias]
        assert stand.costs_equal(spend, want_spend), (alias, spend, want_spend)
        assert (ok, failed) == (want_ok, want_failed), alias
    assert report["days"] == [d.isoformat() for d in history.history_days(seed_day)]
    for team, spend in history.totals_by_team(seed_day).items():
        assert stand.costs_equal(report["team_spend"][team], spend), team
    usages = history.history(seed_day)
    assert report["gateway"] == (
        sum(u.successful for u in usages),
        sum(u.failed for u in usages),
    )


def seed_day_report(admin: stand.Gateway) -> tuple[float, int]:
    """Spend and requests the usage pages show for the seed day itself."""
    report = admin.daily_activity("/user/daily/activity/aggregated", today(), today())
    return report["metadata"]["total_spend"], report["metadata"]["total_api_requests"]


@pytest.fixture(scope="module")
def mock() -> Iterator[stand.MockControl]:
    client = stand.MockControl(stand.mock_url(stand.read_env_file(stand.ENV_FILE)))
    yield client
    client.close()


def test_step11_history_does_not_accumulate_and_follows_reissued_keys(
    admin: stand.Gateway, mock: stand.MockControl
) -> None:
    """Step 11, invariant 4: a reset of a stand that already holds history leaves it once,
    not twice (the reset tests of §10 check it after every reset), and a seed that
    re-issues a lost key moves the history to the key that exists now (the replaced key
    carries none)."""
    keys = stand.reset(admin, mock)
    assert_history_matches(admin, keys)

    kept = {k: v for k, v in keys.items() if k != "BETA_KEY"}
    stand.ENV_KEYS_FILE.write_text("".join(f"{k}={v}\n" for k, v in kept.items()), encoding="utf-8")
    after = stand.seed(admin, mock=mock)
    assert after["BETA_KEY"] != keys["BETA_KEY"]
    assert_history_matches(admin, after)
