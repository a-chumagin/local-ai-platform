"""Seeded usage history (plan.md step 11, owner request 2026-11-13; spec.md §10 seed,
invariant 3, invariant 4) and the reset statement that empties it."""

from __future__ import annotations

import re
from datetime import date, timedelta

import pytest

from scenarios import history, stand

SEED_DAY = date(2026, 11, 13)
TOKENS = {
    "alpha-app": "a" * 64,
    "beta-app": "b" * 64,
    "ratelimit-demo": "c" * 64,
}
# The only tables the history may be written to: the gateway's daily aggregates.
HISTORY_TABLES = {
    "LiteLLM_DailyTeamSpend",
    "LiteLLM_DailyUserSpend",
    "LiteLLM_DailyModelUsage",
    "LiteLLM_DailyGatewayRequests",
    "LiteLLM_DailyGatewayFailedRequests",
}


def test_step11_history_is_deterministic() -> None:
    """Invariant 4, step 11: the same seed day gives the same history, row for row."""
    assert history.history(SEED_DAY) == history.history(SEED_DAY)
    assert history.history_sql(SEED_DAY, TOKENS) == history.history_sql(SEED_DAY, TOKENS)


def test_step11_history_covers_the_weeks_before_the_seed_day_and_not_the_day_itself() -> None:
    """Step 11: the history ends the day before the seed day and, from a seed day in
    November 2026, covers all of October and the November days before it."""
    days = sorted({u.day for u in history.history(SEED_DAY)})
    assert days == history.history_days(SEED_DAY)
    assert days[-1] == SEED_DAY - timedelta(days=1)
    assert len(days) == history.HISTORY_DAYS
    assert days == [days[0] + timedelta(days=n) for n in range(len(days))]
    assert days[0] <= date(2026, 10, 1)
    for seed_day in (date(2026, 11, 1), date(2026, 11, 30)):
        first = history.history_days(seed_day)[0]
        assert first <= date(2026, 10, 1), seed_day


def test_step11_values_depend_only_on_day_offset_and_weekday() -> None:
    """Step 11: deterministic per day offset; a seed day one week later (same weekdays)
    gives the same numbers on every offset, only the dates move."""
    later = SEED_DAY + timedelta(days=7)
    for offset in range(1, history.HISTORY_DAYS + 1):
        for index in range(len(history.STREAMS)):
            a = history.day_usage(SEED_DAY, offset, index)
            b = history.day_usage(later, offset, index)
            assert b.day == a.day + timedelta(days=7)
            assert (a.successful, a.failed, a.prompt_tokens, a.spend) == (
                b.successful,
                b.failed,
                b.prompt_tokens,
                b.spend,
            )
    with pytest.raises(ValueError):
        history.day_usage(SEED_DAY, 0, 0)
    with pytest.raises(ValueError):
        history.day_usage(SEED_DAY, history.HISTORY_DAYS + 1, 0)


def _daily_requests(seed_day: date) -> dict[date, int]:
    totals: dict[date, int] = {}
    for u in history.history(seed_day):
        totals[u.day] = totals.get(u.day, 0) + u.requests
    return totals


def test_step11_history_has_a_weekly_pattern_and_a_rise() -> None:
    """Step 11: weekends are quieter than every weekday of the same week, and the last
    two weeks carry more traffic than the first two."""
    daily = _daily_requests(SEED_DAY)
    days = sorted(daily)
    for monday in (d for d in days if d.weekday() == 0 and d + timedelta(days=6) in daily):
        week = [daily[monday + timedelta(days=n)] for n in range(7)]
        assert max(week[5:]) < min(week[:5]), monday
    first, last = days[:14], days[-14:]
    assert sum(daily[d] for d in last) > 1.4 * sum(daily[d] for d in first)


def test_step11_beta_spends_more_than_alpha_and_premium_is_visible() -> None:
    """Step 11: team-beta's history costs more than team-alpha's; support-premium has
    traffic on every weekday and a visible share of beta's spend."""
    totals = history.totals_by_team(SEED_DAY)
    assert set(totals) == {"team-alpha", "team-beta"}
    assert totals["team-beta"] > 2 * totals["team-alpha"] > 0
    usages = history.history(SEED_DAY)
    premium = [u for u in usages if u.stream.model == "support-premium"]
    assert all(u.successful > 0 for u in premium if u.day.weekday() < 5)
    assert sum(u.spend for u in premium) > 0.2 * totals["team-beta"]


def test_step11_history_cost_is_tokens_times_test_prices() -> None:
    """§6.1, S6, T4 rule: each row costs its tokens times the test prices, the gateway's
    own rule; failed requests carry no tokens; history prices equal the stand's."""
    assert history.PRICES == stand.TEST_PRICES
    for u in history.history(SEED_DAY):
        assert stand.costs_equal(
            u.spend,
            stand.expected_cost(
                u.stream.model,
                {
                    "prompt_tokens": u.prompt_tokens,
                    "completion_tokens": u.completion_tokens,
                },
            ),
            1e-12,
        )
        assert u.successful >= 0 and u.failed >= 0
        assert u.prompt_tokens % u.successful == 0 if u.successful else u.prompt_tokens == 0


def test_step11_streams_stay_inside_the_access_model() -> None:
    """§5: history only on keys of the access model, on models their keys may call, in
    their own team."""
    keys = {spec.alias: spec for spec in stand.KEYS}
    for s in history.STREAMS:
        assert s.alias in keys
        assert s.team_id == keys[s.alias].team_id
        assert s.model in keys[s.alias].models


def _tables(sql: str) -> set[str]:
    return set(re.findall(r'(?:INSERT INTO|DELETE FROM|UPDATE|TRUNCATE)\s+"([^"]+)"', sql))


def test_step11_history_sql_writes_only_daily_aggregate_tables() -> None:
    """Step 11, invariant 3: the history goes only to the daily aggregate tables; never to
    key or team spend, spend logs or any other table; it deletes only its own rows."""
    sql = history.history_sql(SEED_DAY, TOKENS)
    assert _tables(sql) == HISTORY_TABLES
    for forbidden in ("SpendLogs", "VerificationToken", "TeamTable", "UPDATE", "TRUNCATE"):
        assert forbidden not in sql
    deletes = re.findall(r"DELETE FROM[^;]*;", sql)
    assert deletes == [
        f"DELETE FROM \"{t}\" WHERE id LIKE '{history.HISTORY_ID_PREFIX}%';"  # noqa: S608
        for t in ("LiteLLM_DailyTeamSpend", "LiteLLM_DailyUserSpend")
    ]
    assert sql.startswith("BEGIN;\n") and sql.endswith("COMMIT;\n")


def test_step11_history_sql_rows_per_key_carry_the_marker_and_current_tokens() -> None:
    """Step 11, invariant 3: every per-key row is marked as seeded history by its id and
    names the key token it was given; one row per day, key and model in each table."""
    sql = history.history_sql(SEED_DAY, TOKENS)
    per_key = len(history.STREAMS) * history.HISTORY_DAYS
    assert sql.count(f"'{history.HISTORY_ID_PREFIX}' || 'team-'") == per_key
    assert sql.count(f"'{history.HISTORY_ID_PREFIX}' || 'user-'") == per_key
    for alias, token in TOKENS.items():
        rows = sum(1 for s in history.STREAMS if s.alias == alias) * history.HISTORY_DAYS
        assert sql.count(f"'{token}'") == 2 * rows, alias


@pytest.mark.parametrize(
    "tokens",
    [
        {k: v for k, v in TOKENS.items() if k != "beta-app"},
        {**TOKENS, "beta-app": "x'); DROP TABLE x; --"},
        {**TOKENS, "beta-app": "B" * 64},
    ],
)
def test_step11_history_sql_refuses_missing_or_malformed_tokens(tokens: dict) -> None:
    """Step 11: a missing key token or one that is not a sha256 hex digest is refused, so
    nothing but checked values reaches the SQL."""
    with pytest.raises(ValueError):
        history.history_sql(SEED_DAY, tokens)


def test_s10_reset_statement_empties_spend_logs_and_every_daily_table() -> None:
    """§10 reset: one statement truncates the spend logs and every `LiteLLM_Daily*` table
    (found by name, the seeded history with them), plus the copies of deleted keys and
    teams; it never touches keys, teams or budgets."""
    sql = stand.RESET_TABLES_SQL
    # One statement: a single DO block.
    assert sql.strip().startswith("DO $$") and sql.strip().endswith("END $$;")
    assert sql.count("$$") == 2
    assert "LIKE 'LiteLLM\\_Daily%'" in sql
    for table in (
        "LiteLLM_SpendLogs",
        "LiteLLM_DeletedVerificationToken",
        "LiteLLM_DeletedTeamTable",
    ):
        assert f"'{table}'" in sql
    for kept in ("'LiteLLM_VerificationToken'", "'LiteLLM_TeamTable'", "'LiteLLM_BudgetTable'"):
        assert kept not in sql


class _Recorder:
    def __init__(self, calls: list[str]) -> None:
        self.calls = calls

    def reset(self) -> None:
        self.calls.append("mock.reset")


def _patch(monkeypatch, calls: list[str], issue: bool) -> None:
    # The offline profile's gateway: no support-real, no real-app left over (§5).
    monkeypatch.setattr(stand, "served_models", lambda gateway: set())
    monkeypatch.setattr(stand, "_remove_real", lambda gateway: None)
    monkeypatch.setattr(stand, "_ensure_team", lambda gateway, team: None)
    monkeypatch.setattr(
        stand, "_ensure_key", lambda gateway, spec, known: ("k-" + spec.alias, issue)
    )
    monkeypatch.setattr(
        stand, "send_baseline", lambda gateway, spec, key: calls.append(f"send {spec.alias}")
    )
    monkeypatch.setattr(
        stand,
        "wait_for_baseline",
        lambda gateway, keys: calls.append(f"wait {sorted(keys)}"),
    )
    monkeypatch.setattr(
        stand,
        "write_history",
        lambda keys, root, seed_day: calls.append(f"history {sorted(keys)}"),
    )


def test_step11_fresh_seed_sends_all_baselines_then_waits_once_then_writes_history(
    monkeypatch, tmp_path
) -> None:
    """Step 11 (plan.md step 4 hint): a seed that issues keys sends every baseline batch,
    then polls all keys together (one spend write interval, not one per key), then writes
    the seeded history for the current keys, then zeroes the mock counters (T16)."""
    calls: list[str] = []
    _patch(monkeypatch, calls, issue=True)
    stand.seed(object(), tmp_path / ".env.keys", _Recorder(calls))  # type: ignore[arg-type]
    aliases = [spec.alias for spec in stand.KEYS]
    env_names = sorted(spec.env_name for spec in stand.KEYS)
    assert calls == [f"send {a}" for a in aliases] + [
        f"wait {sorted(aliases)}",
        f"history {env_names}",
        "mock.reset",
    ]


def test_step11_seed_crossing_midnight_ends_the_history_before_the_baseline_day(
    monkeypatch, tmp_path
) -> None:
    """Step 11, stage C review (P3, seed day race): the seed day is read once, before the
    baseline traffic; a seed whose baseline and spend wait cross 00:00 UTC writes the
    history for the day it started on, so the history ends before the baseline's day and
    never overlaps it. Also: the clock is read exactly once per seed."""
    calls: list[str] = []
    _patch(monkeypatch, calls, issue=True)
    clock = {"today": SEED_DAY, "reads": 0}

    def today() -> date:
        clock["reads"] += 1
        return clock["today"]

    def send_after_midnight(gateway, spec, key) -> None:
        # The baseline lands after 00:00 UTC: the gateway dates it the next day.
        clock["today"] = SEED_DAY + timedelta(days=1)

    written: list[date] = []
    monkeypatch.setattr(stand, "utc_today", today)
    monkeypatch.setattr(stand, "send_baseline", send_after_midnight)
    monkeypatch.setattr(
        stand, "write_history", lambda keys, root, seed_day: written.append(seed_day)
    )
    stand.seed(object(), tmp_path / ".env.keys", _Recorder(calls))  # type: ignore[arg-type]
    assert written == [SEED_DAY]
    assert clock["reads"] == 1
    baseline_day = clock["today"]
    assert max(history.history_days(written[0])) < SEED_DAY <= baseline_day


def test_step11_idempotent_seed_writes_no_history(monkeypatch, tmp_path) -> None:
    """Step 11: a seed that keeps every key leaves the history as it is."""
    calls: list[str] = []
    _patch(monkeypatch, calls, issue=False)
    stand.seed(object(), tmp_path / ".env.keys", _Recorder(calls))  # type: ignore[arg-type]
    assert calls == []


class _SpendGateway:
    """key_info that reports BASELINE_SPEND for a key from its `ready`-th poll on."""

    def __init__(self, ready: int) -> None:
        self.ready = ready
        self.polls: dict[str, int] = {}

    def key_info(self, key: str) -> dict:
        self.polls[key] = self.polls.get(key, 0) + 1
        alias = key.removeprefix("k-")
        spend = stand.BASELINE_SPEND[alias] if self.polls[key] >= self.ready else 0.0
        return {"spend": spend}


def test_step11_wait_for_baseline_polls_every_key_until_its_spend_lands(monkeypatch) -> None:
    """S7, step 11: the wait ends when every key shows its baseline spend; keys without
    baseline traffic are not polled."""
    monkeypatch.setattr(stand.time, "sleep", lambda s: None)
    gateway = _SpendGateway(ready=3)
    keys = {spec.alias: "k-" + spec.alias for spec in stand.KEYS}
    stand.wait_for_baseline(gateway, keys)  # type: ignore[arg-type]
    assert gateway.polls == {f"k-{a}": 3 for a in stand.BASELINE_SPEND}


def test_step11_wait_for_baseline_fails_when_spend_never_lands(monkeypatch) -> None:
    """S7, step 11: a spend that never reaches the baseline fails seed with the keys named."""
    clock = iter(range(0, 10_000, 5))
    monkeypatch.setattr(stand.time, "monotonic", lambda: next(clock))
    monkeypatch.setattr(stand.time, "sleep", lambda s: None)
    keys = {"alpha-app": "k-alpha-app"}
    with pytest.raises(stand.StandError, match="alpha-app"):
        stand.wait_for_baseline(_SpendGateway(ready=10**9), keys)  # type: ignore[arg-type]
