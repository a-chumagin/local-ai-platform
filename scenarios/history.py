"""Seeded usage history of the stand (plan.md step 11; owner request, 2026-11-13).

The gateway's Admin UI usage pages chart the daily spend aggregate tables. A
freshly seeded stand has traffic of one day only, so the charts show no trend.
Seed therefore writes a synthetic history of the HISTORY_DAYS days before the
seed day into those tables, and only into them:

- `LiteLLM_DailyUserSpend`, `LiteLLM_DailyTeamSpend`: per day, key and model;
- `LiteLLM_DailyModelUsage`: per day and model;
- `LiteLLM_DailyGatewayRequests`, `LiteLLM_DailyGatewayFailedRequests`: per day.

Never into key or team spend nor into `LiteLLM_SpendLogs`: budgets, T4 and the
access tests keep counting only real calls. It is seeded data, not traffic
(invariant 3): every per-key row has an id starting with HISTORY_ID_PREFIX, and
the seed output and the session notes call it seeded history.

The numbers are a pure function of the seed day: the day offset (1 = the day
before the seed day) sets a gradual rise, the weekday a working-week pattern,
and a fixed wiggle per offset; no clock and no randomness, so every reset on
the same day writes the same rows. Cost is tokens times the test prices of
spec.md §6.1, exactly as the gateway would charge them.
"""

from __future__ import annotations

import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import date, timedelta

# Nine weeks: from a seed day in November 2026 the history reaches back into
# September, so October and November (the course) are covered.
HISTORY_DAYS = 63
HISTORY_ID_PREFIX = "seeded-history-"
PROVIDER = "openai"
ENDPOINT = "/chat/completions"
# `task_type` the gateway gives a request without a task tag (LiteLLM 1.108.5).
TASK_TYPE = "uncategorized"
# Status of the failed requests of the history: provider unavailable.
FAILED_STATUS = 503

# Test prices of spec.md §6.1 (test USD per token: input, output); the same table as
# scenarios.stand.TEST_PRICES, repeated so this module has no stand dependency.
PRICES: dict[str, tuple[float, float]] = {
    "support-fast": (0.00005, 0.00015),
    "support-smart": (0.0003, 0.0015),
    "support-premium": (0.0015, 0.0075),
}

# Requests per weekday, Monday first: a working week, a quiet weekend.
WEEKDAY_FACTOR = (1.0, 1.05, 1.1, 1.05, 0.9, 0.3, 0.2)
# Volume of the oldest day relative to the day before the seed day (a gradual rise).
OLDEST_LEVEL = 0.55


@dataclass(frozen=True)
class Stream:
    """One key's daily traffic on one model, at the level of the day before the seed day:
    requests on an average weekday, prompt and completion tokens per request."""

    alias: str
    team_id: str
    model: str
    requests: int
    prompt_tokens: int
    completion_tokens: int


# The demo clients of spec.md §5 on the models their keys may call. Beta spends more
# than alpha (more requests on smart, some on premium); premium is a small, visible
# share; ratelimit-demo is a trickle on support-fast.
STREAMS: tuple[Stream, ...] = (
    Stream("alpha-app", "team-alpha", "support-fast", 40, 190, 45),
    Stream("alpha-app", "team-alpha", "support-smart", 12, 190, 70),
    Stream("ratelimit-demo", "team-alpha", "support-fast", 4, 120, 30),
    Stream("beta-app", "team-beta", "support-fast", 8, 200, 45),
    Stream("beta-app", "team-beta", "support-smart", 24, 230, 90),
    Stream("beta-app", "team-beta", "support-premium", 6, 260, 160),
)


@dataclass(frozen=True)
class DayUsage:
    """One stream on one day of the history."""

    day: date
    stream: Stream
    successful: int
    failed: int
    prompt_tokens: int
    completion_tokens: int
    spend: float

    @property
    def requests(self) -> int:
        return self.successful + self.failed


def history_days(seed_day: date) -> list[date]:
    """The days of the history, oldest first, ending the day before `seed_day`."""
    return [seed_day - timedelta(days=offset) for offset in range(HISTORY_DAYS, 0, -1)]


def day_usage(seed_day: date, offset: int, index: int) -> DayUsage:
    """Usage of STREAMS[index] on the day `offset` days before `seed_day` (1..HISTORY_DAYS)."""
    if not 1 <= offset <= HISTORY_DAYS:
        raise ValueError(f"offset {offset} outside 1..{HISTORY_DAYS}")
    stream = STREAMS[index]
    day = seed_day - timedelta(days=offset)
    rise = OLDEST_LEVEL + (1 - OLDEST_LEVEL) * (HISTORY_DAYS - offset) / (HISTORY_DAYS - 1)
    # A fixed wiggle of -10 %..+10 %, different per stream and day.
    wiggle = ((offset * 37 + index * 11) % 13 - 6) / 60
    requests = round(stream.requests * rise * WEEKDAY_FACTOR[day.weekday()] * (1 + wiggle))
    # A failure now and then: on every fourth offset of a stream, one request and one
    # more per 40 fail.
    failed = min(requests, 1 + requests // 40) if (offset + index) % 4 == 0 else 0
    successful = requests - failed
    # Prompt size varies a little with the day; failed requests carry no tokens.
    prompt_tokens = successful * (stream.prompt_tokens + offset % 7)
    completion_tokens = successful * (stream.completion_tokens + offset % 5)
    input_price, output_price = PRICES[stream.model]
    spend = prompt_tokens * input_price + completion_tokens * output_price
    return DayUsage(day, stream, successful, failed, prompt_tokens, completion_tokens, spend)


def history(seed_day: date) -> list[DayUsage]:
    """Every stream on every day of the history, oldest day first."""
    return [
        day_usage(seed_day, offset, index)
        for offset in range(HISTORY_DAYS, 0, -1)
        for index in range(len(STREAMS))
    ]


def totals_by_team(seed_day: date) -> dict[str, float]:
    """Spend of the history per team, test USD."""
    totals: dict[str, float] = {}
    for usage in history(seed_day):
        team = usage.stream.team_id
        totals[team] = totals.get(team, 0.0) + usage.spend
    return totals


# --- SQL ------------------------------------------------------------------------

_TOKEN_RE = re.compile(r"^[0-9a-f]{64}$")
_SAFE_TEXT_RE = re.compile(r"^[A-Za-z0-9 ._/%-]*$")


def _text(value: str) -> str:
    """A SQL string literal of a value built here (names, dates); refuses anything else."""
    if not _SAFE_TEXT_RE.match(value):
        raise ValueError(f"unexpected text in seeded history: {value!r}")
    return f"'{value}'"


def _number(value: float) -> str:
    return repr(float(value)) if isinstance(value, float) else str(int(value))


def _values(rows: Sequence[Sequence[str]]) -> str:
    return ",\n".join(f"  ({', '.join(row)})" for row in rows)


def history_sql(seed_day: date, tokens: Mapping[str, str]) -> str:
    """One transaction that writes the history of `seed_day` for the keys in `tokens`
    (alias -> stored key token, sha256 hex).

    Per-key rows written before (by an earlier seed) are replaced, so a seed that issues
    new keys moves the history to them. Rows per model and per day are added only where
    the gateway has none for that day, so real traffic of an earlier day is never
    overwritten; `make reset` empties these tables first, so a reset never accumulates
    history."""
    missing = sorted({s.alias for s in STREAMS} - set(tokens))
    if missing:
        raise ValueError(f"no key token for {missing}")
    for alias, token in tokens.items():
        if not _TOKEN_RE.match(token):
            raise ValueError(f"key token of {alias} is not a sha256 hex digest")
    usages = history(seed_day)

    per_key: list[list[str]] = []
    for u in usages:
        iso = u.day.isoformat()
        per_key.append(
            [
                _text(iso),
                _text(u.stream.team_id),
                _text(tokens[u.stream.alias]),
                _text(f"{PROVIDER}/{u.stream.model}"),
                _text(u.stream.model),
                _number(u.prompt_tokens),
                _number(u.completion_tokens),
                _number(u.spend),
                _number(u.requests),
                _number(u.successful),
                _number(u.failed),
                _text(f"{u.stream.alias}-{u.stream.model}-{iso}"),
            ]
        )

    per_model: dict[tuple[str, str], list[float]] = {}
    per_day: dict[str, list[int]] = {}
    for u in usages:
        iso = u.day.isoformat()
        acc = per_model.setdefault((iso, u.stream.model), [0, 0, 0.0, 0, 0])
        acc[0] += u.prompt_tokens
        acc[1] += u.completion_tokens
        acc[2] += u.spend
        acc[3] += u.successful
        acc[4] += u.failed
        day = per_day.setdefault(iso, [0, 0])
        day[0] += u.successful
        day[1] += u.failed

    team_rows = [
        [
            f"{_text(HISTORY_ID_PREFIX)} || 'team-' || {r[11]}",
            r[1],
            r[0],
            r[2],
            r[3],
            r[4],
            _text(PROVIDER),
            *r[5:11],
            _text(ENDPOINT),
            "now()",
        ]
        for r in per_key
    ]
    user_rows = [
        [
            f"{_text(HISTORY_ID_PREFIX)} || 'user-' || {r[11]}",
            "NULL",
            r[0],
            r[2],
            r[3],
            r[4],
            _text(PROVIDER),
            *r[5:11],
            _text(ENDPOINT),
            "now()",
        ]
        for r in per_key
    ]
    model_rows = [
        [
            _text(iso),
            _text(model),
            _text(f"{PROVIDER}/{model}"),
            _text(PROVIDER),
            _text(TASK_TYPE),
            _number(spend),
            _number(prompt),
            _number(completion),
            _number(ok + failed),
            _number(ok),
            _number(failed),
            "now()",
        ]
        for (iso, model), (prompt, completion, spend, ok, failed) in sorted(per_model.items())
    ]
    gateway_rows = [
        [_text(iso), _text("llm"), _text(ENDPOINT), _number(ok), _number(failed), "now()"]
        for iso, (ok, failed) in sorted(per_day.items())
    ]
    failed_rows = [
        [_text(iso), _text("llm"), _text(ENDPOINT), str(FAILED_STATUS), _number(failed), "now()"]
        for iso, (_, failed) in sorted(per_day.items())
        if failed
    ]
    spend_columns = (
        "id, {owner}, date, api_key, model, model_group, custom_llm_provider, "
        "prompt_tokens, completion_tokens, spend, api_requests, successful_requests, "
        "failed_requests, endpoint, updated_at"
    )
    inserts = (
        ("LiteLLM_DailyTeamSpend", spend_columns.format(owner="team_id"), team_rows),
        ("LiteLLM_DailyUserSpend", spend_columns.format(owner="user_id"), user_rows),
        (
            "LiteLLM_DailyModelUsage",
            "date, model_group, model, custom_llm_provider, task_type, spend, prompt_tokens, "
            "completion_tokens, request_count, successful_requests, failed_requests, updated_at",
            model_rows,
        ),
        (
            "LiteLLM_DailyGatewayRequests",
            "date, category, route, successful_requests, failed_requests, updated_at",
            gateway_rows,
        ),
        (
            "LiteLLM_DailyGatewayFailedRequests",
            "date, category, route, status_code, failed_requests, updated_at",
            failed_rows,
        ),
    )
    prefix = _text(f"{HISTORY_ID_PREFIX}%")
    # Every literal above is a number or passed _text(), and the key tokens are checked
    # as sha256 hex: nothing from outside this module reaches the statement unchecked.
    statements = [
        "BEGIN;",
        f'DELETE FROM "LiteLLM_DailyTeamSpend" WHERE id LIKE {prefix};',  # noqa: S608
        f'DELETE FROM "LiteLLM_DailyUserSpend" WHERE id LIKE {prefix};',  # noqa: S608
    ]
    statements += [
        f'INSERT INTO "{table}" ({columns}) VALUES\n{_values(rows)}\nON CONFLICT DO NOTHING;'
        for table, columns, rows in inserts
        if rows
    ]
    statements.append("COMMIT;")
    return "\n".join(statements) + "\n"
