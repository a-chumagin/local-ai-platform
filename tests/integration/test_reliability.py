"""Provider failures, rate limit and the bound of upstream calls on the running stand
(spec.md §6.4, §11 T8-T12, invariant 5; D05, D06).

Failures are injected over the mock's control API; the mock's counters are the ground
truth of how many upstream calls one client request made. Gateway calls use keys this
module issues (team-alpha), so the seeded keys' spend and rpm windows are untouched;
calls through the app use its alpha key, and failed calls spend nothing.

The gateway keeps per-deployment fail counts and cooldowns in memory (S2) for
`cooldown_time` seconds. Tests that assert exact counters first wait until the primary of
support-smart is out of cooldown and its fail count has expired (`settled`); the other
tests assert only the bound, which holds in any state. T10 runs between T9 and T8 and
does not touch support-smart, so most of that wait has passed when T8 starts.
"""

from __future__ import annotations

import time
from collections.abc import Iterator
from typing import Any

import httpx
import pytest
from _stand import app_url, read_env

from scenarios import common, run, stand
from scenarios import d05_provider_outage as d05
from scenarios import d06_rate_limit as d06
from scenarios import d14_release_rollback as d14

SMART, BACKUP_GROUP, FAST = "support-smart", "support-smart-backup", "support-fast"
TICKET = "T-05"
TRIES = 1 + stand.RETRIES
# Hold of the timeout mode: far beyond the gateway's bound, so a failure that took the
# hold would show.
HOLD_MS = 60_000
FAILING = {"mode": "error", "status": 503}
# Monotonic time of the last request that failed on the primary of support-smart in this
# session; the gateway forgets it `cooldown_time` seconds later.
_last_primary_failure: float | None = None


@pytest.fixture(scope="module")
def admin() -> Iterator[stand.Gateway]:
    gateway, mock = stand.connect()
    stand.seed(gateway)
    mock.close()
    yield gateway
    gateway.close()


@pytest.fixture
def mock() -> Iterator[stand.MockControl]:
    _, control = stand.connect()
    control.reset()
    yield control
    control.reset()
    control.close()


@pytest.fixture(scope="module")
def app() -> Iterator[httpx.Client]:
    with httpx.Client(base_url=app_url(read_env()), timeout=60) as client:
        yield client


def _issue(admin: stand.Gateway, alias: str, models: tuple[str, ...], rpm: int) -> str:
    admin.key_delete(row["token"] for row in admin.keys(alias=alias))
    return admin.key_generate(stand.KeySpec(alias, "team-alpha", models, None, rpm, "T8"))


@pytest.fixture(scope="module")
def key(admin: stand.Gateway) -> Iterator[str]:
    """A client key of team-alpha on support-fast and support-smart, not the seeded one."""
    value = _issue(admin, "t8-reliability", (FAST, SMART), 600)
    yield value
    admin.key_delete([stand.key_hash(value)])


def chat(admin: stand.Gateway, key: str, model: str = SMART) -> dict[str, Any]:
    ticket = common.fixture(TICKET)
    response = httpx.post(
        f"{admin.base_url}/v1/chat/completions",
        json={
            "model": model,
            "messages": [
                {"role": "user", "content": stand.classify_prompt(TICKET, ticket["text"])}
            ],
            "max_tokens": stand.MAX_TOKENS,
        },
        headers={"Authorization": f"Bearer {key}"},
        timeout=60,
    )
    headers = {h: response.headers.get(h) for h in stand.ROUTING_HEADERS}
    body = response.json()
    return {
        "status": response.status_code,
        "headers": headers,
        "served_by": stand.served_by(headers["x-litellm-model-api-base"]),
        "model": body.get("model"),
        "error_type": common.error_type(body),
    }


def analyze(app: httpx.Client, model: str) -> tuple[httpx.Response, float]:
    ticket = common.fixture(TICKET)
    body = {"ticket_id": TICKET, "text": ticket["text"], "model": model, "client": "alpha"}
    started = time.monotonic()
    response = app.post("/analyze", json=body)
    return response, time.monotonic() - started


def counts(mock: stand.MockControl) -> dict[str, tuple[int, int]]:
    return {d: (c["requests"], c["injected"]) for d, c in mock.counters().items()}


def primary_failed() -> None:
    global _last_primary_failure
    _last_primary_failure = time.monotonic()


def wait_for_primary(admin: stand.Gateway, key: str) -> tuple[dict[str, Any], float]:
    """Call support-smart until the primary answers or cooldown + 10 s pass; the last call
    and the time it took."""
    started = time.monotonic()
    while True:
        call = chat(admin, key)
        elapsed = time.monotonic() - started
        if call["served_by"] == "primary" or elapsed > stand.COOLDOWN_S + 10:
            return call, elapsed
        time.sleep(1)


def settled(admin: stand.Gateway, key: str, mock: stand.MockControl) -> None:
    """The primary of support-smart answers and no fail of it is remembered: the gateway's
    fail count of a deployment lives `cooldown_time` seconds after its last failure."""
    if _last_primary_failure is not None:
        remaining = _last_primary_failure + stand.COOLDOWN_S + 1 - time.monotonic()
        if remaining > 0:
            time.sleep(remaining)
    call, _ = wait_for_primary(admin, key)
    assert call["served_by"] == "primary", call
    mock.reset()


def test_t9_both_deployments_failing_app_returns_502_after_at_most_six_upstream_calls(
    admin: stand.Gateway, key: str, mock: stand.MockControl, app: httpx.Client
) -> None:
    """T9, FR-04, invariant 5, §6.4, §7.1: with 503 on both deployments, the app returns
    502 upstream_error; the mock counted exactly 3 calls on the primary and 3 on the
    backup, all failed on purpose: the bound of 6 is reached and not passed."""
    settled(admin, key, mock)
    mock.set_mode("primary", **FAILING)
    mock.set_mode("backup", **FAILING)
    response, _ = analyze(app, SMART)
    primary_failed()
    assert response.status_code == 502, response.text
    error = response.json()["error"]
    assert error["type"] == "upstream_error"
    assert error["upstream_status"] is not None
    assert counts(mock) == {"primary": (TRIES, TRIES), "backup": (TRIES, TRIES)}
    assert TRIES * 2 == stand.MAX_UPSTREAM_CALLS == 6


def test_t10_timeout_fails_within_the_gateway_bound_not_the_mock_hold(
    mock: stand.MockControl, app: httpx.Client
) -> None:
    """T10, FR-04, §6.4: with the primary holding every connection for 60 s, a
    support-fast request fails with 502 upstream_error after 3 tries of 5 s each and the
    waits between them, far before the hold ends; the mock counted 3 calls."""
    mock.set_mode("primary", mode="timeout", latency_ms=HOLD_MS)
    response, elapsed = analyze(app, FAST)
    assert response.status_code == 502, response.text
    assert response.json()["error"]["type"] == "upstream_error"
    assert stand.UPSTREAM_TIMEOUT_S * TRIES <= elapsed <= stand.UPSTREAM_TIMEOUT_S * TRIES + 10
    assert elapsed < HOLD_MS / 1000 / 2
    assert counts(mock)["primary"] == (TRIES, TRIES)
    assert counts(mock)["backup"] == (0, 0)


def test_t8_retry_heals_a_transient_failure_and_fallback_answers_from_backup(
    admin: stand.Gateway, key: str, mock: stand.MockControl
) -> None:
    """T8, FR-04, §6.4, V3: two 503s on the primary are healed by the gateway's retries
    (x-litellm-attempted-retries 2, 3 calls on the primary, none on the backup); with the
    primary down the client still gets 200, served by the backup group
    (x-litellm-attempted-fallbacks 1) after 3 failed calls on the primary and 1 on the
    backup."""
    settled(admin, key, mock)
    mock.set_mode("primary", **FAILING, fail_first_n=2)
    call = chat(admin, key)
    primary_failed()
    assert (call["status"], call["served_by"], call["model"]) == (200, "primary", SMART), call
    assert call["headers"]["x-litellm-attempted-retries"] == str(stand.RETRIES)
    assert call["headers"]["x-litellm-attempted-fallbacks"] == "0"
    assert counts(mock) == {"primary": (TRIES, 2), "backup": (0, 0)}

    mock.reset()
    mock.set_mode("primary", **FAILING)
    call = chat(admin, key)
    primary_failed()
    assert (call["status"], call["served_by"], call["model"]) == (200, "backup", SMART), call
    assert call["headers"]["x-litellm-model-group"] == BACKUP_GROUP
    assert call["headers"]["x-litellm-attempted-fallbacks"] == "1"
    assert counts(mock) == {"primary": (TRIES, TRIES), "backup": (1, 0)}


def test_t22_app_gateway_object_matches_the_mock_counters_for_retry_and_fallback(
    admin: stand.Gateway, key: str, mock: stand.MockControl, app: httpx.Client
) -> None:
    """T22, §7.1, D20: D05's acts 1 and 2 sent through the app. With two 503s on the
    primary, the app's `gateway` object reports the retries the mock counted as injected
    failures and no fallback; with the primary down, one fallback (the backup's one
    call) to the backup group and the backup's retries (none)."""
    settled(admin, key, mock)
    mock.set_mode("primary", **FAILING, fail_first_n=2)
    response, _ = analyze(app, SMART)
    primary_failed()
    assert response.status_code == 200, response.text
    gateway = response.json()["gateway"]
    primary, backup = counts(mock)["primary"], counts(mock)["backup"]
    assert (primary, backup) == ((TRIES, 2), (0, 0))
    assert gateway == {
        "model_group": SMART,
        "attempted_retries": str(primary[1]),
        "attempted_fallbacks": str(backup[0]),
    }

    mock.reset()
    mock.set_mode("primary", **FAILING)
    response, _ = analyze(app, SMART)
    primary_failed()
    assert response.status_code == 200, response.text
    gateway = response.json()["gateway"]
    primary, backup = counts(mock)["primary"], counts(mock)["backup"]
    assert (primary, backup) == ((TRIES, TRIES), (1, 0))
    assert gateway == {
        "model_group": BACKUP_GROUP,
        "attempted_retries": str(backup[1]),
        "attempted_fallbacks": str(backup[0]),
    }


@pytest.mark.parametrize(
    ("model", "failure"),
    [
        (SMART, {"mode": "error", "status": 500}),
        (SMART, {"mode": "rate_limit"}),
        (FAST, {"mode": "error", "status": 500}),
        (FAST, {"mode": "rate_limit"}),
    ],
    ids=["smart-500", "smart-429", "fast-500", "fast-429"],
)
def test_inv5_no_failure_mode_makes_more_upstream_calls_than_the_bound(
    model: str, failure: dict[str, Any], mock: stand.MockControl, app: httpx.Client
) -> None:
    """Invariant 5, §6.4, T9: whatever the failure (500, 429; 503 is T9) on both deployments and
    whatever the gateway's cooldown state, one app request makes at most 6 upstream calls
    for support-smart (at most 3 per deployment) and at most 3 for support-fast, which has
    no fallback; the app returns 502 upstream_error."""
    mock.set_mode("primary", **failure)
    mock.set_mode("backup", **failure)
    response, _ = analyze(app, model)
    if model == SMART:
        primary_failed()
    assert response.status_code == 502, response.text
    assert response.json()["error"]["type"] == "upstream_error"
    seen = counts(mock)
    primary, backup = seen["primary"][0], seen["backup"][0]
    assert primary <= TRIES and backup <= TRIES, seen
    assert primary + backup <= stand.MAX_UPSTREAM_CALLS, seen
    if model == FAST:
        assert (primary, backup) == (TRIES, 0), seen
    assert all(requests == injected for requests, injected in seen.values()), seen


def test_t12_recovery_primary_answers_again_after_reset_and_cooldown(
    admin: stand.Gateway, key: str, mock: stand.MockControl
) -> None:
    """T12, FR-04, §6.4: with the primary down the gateway puts it in cooldown (a request
    no longer reaches it); after the mock is back to ok the backup serves until the
    cooldown ends, then the primary answers again without fallback, within cooldown + 10 s."""
    mock.set_mode("primary", **FAILING)
    for _ in range(5):
        before = counts(mock)["primary"][0]
        call = chat(admin, key)
        primary_failed()
        assert call["status"] == 200 and call["served_by"] == "backup", call
        if counts(mock)["primary"][0] == before:
            break
    else:
        pytest.fail(f"the primary never went into cooldown: {counts(mock)}")

    mock.reset()
    call = chat(admin, key)
    assert (call["status"], call["served_by"]) == (200, "backup"), call
    assert counts(mock)["primary"] == (0, 0)

    call, elapsed = wait_for_primary(admin, key)
    assert (call["status"], call["served_by"], call["model"]) == (200, "primary", SMART), call
    assert call["headers"]["x-litellm-attempted-fallbacks"] == "0"
    assert elapsed <= stand.COOLDOWN_S + 10
    assert counts(mock)["primary"] == (1, 0)


def test_t11_key_rpm_limit_refuses_the_sixth_request_without_reaching_the_provider(
    admin: stand.Gateway, mock: stand.MockControl
) -> None:
    """T11, D06, FR-04, §5: a key with the rpm limit of ratelimit-demo (5) gets 200 five
    times and 429 throttling_error on the sixth request within the minute; the refused
    request never reaches the mock; a key without that limit is still served."""
    spec = stand.KEYS_BY_ALIAS["ratelimit-demo"]
    assert spec.rpm_limit == 5
    limited = _issue(admin, "t11-ratelimit", spec.models, spec.rpm_limit)
    other = _issue(admin, "t11-other", spec.models, 600)
    try:
        calls = [chat(admin, limited, FAST) for _ in range(spec.rpm_limit + 1)]
        statuses = [(c["status"], c["error_type"]) for c in calls]
        assert statuses == [(200, None)] * spec.rpm_limit + [(429, "throttling_error")]
        assert counts(mock)["primary"][0] == spec.rpm_limit
        assert chat(admin, other, FAST)["status"] == 200
        assert counts(mock)["primary"][0] == spec.rpm_limit + 1
    finally:
        admin.key_delete([stand.key_hash(limited), stand.key_hash(other)])


def test_sc3_2_d06_series_statuses_provider_calls_and_spend_per_act(
    admin: stand.Gateway,
) -> None:
    """Intent session3-ab-pairs, Sc3-2, T11, FR-02, FR-04, S7: D06 as `make scenario S=D06`
    runs it, twice (e2e repeats it from the stand it leaves). The same 20 requests on
    three keys of team-beta that differ only in the limit: 20 × 200; 5 × 200 then 15 ×
    429 throttling_error; served until the spend crosses the budget, then 429
    budget_exceeded. The provider saw only the served calls, each key's written spend is
    their cost, and `make reset` would delete every D06 key (they are team-beta's).
    Intent session3-limits-one-scenario, Sl-2: act 3 ends with the same ticket through
    the app on d06-budget: 502 upstream_error with the gateway's 429 budget_exceeded, no
    provider call; the app's keys file is the same before and after the run."""
    keys_before = stand.ENV_KEYS_FILE.read_bytes()
    for _ in range(2):
        result, failures = run.execute(d06)
        assert failures == []
        assert stand.ENV_KEYS_FILE.read_bytes() == keys_before
        assert result["budget"]["app"] == {
            "ticket_id": d06.TICKET,
            "status": 502,
            "error_type": "upstream_error",
            "upstream_status": 429,
            "upstream_type": "budget_exceeded",
            "provider_calls": 0,
        }
        unlimited, rpm, budget = (result[field] for field, *_ in d06.RUNS)
        assert [c["status"] for c in unlimited["calls"]] == [200] * 20
        assert [(c["status"], c["error_type"]) for c in rpm["calls"]] == [(200, None)] * 5 + [
            (429, "throttling_error")
        ] * 15
        served = d06.served(budget)
        assert 3 <= served <= 6
        assert [(c["status"], c["error_type"]) for c in budget["calls"][served:]] == [
            (429, "budget_exceeded")
        ] * (20 - served)
        assert d06.cost(budget) >= d06.BUDGET > d06.cost(budget) - budget["calls"][0]["cost_usd"]
        for entry, n in ((unlimited, 20), (rpm, 5), (budget, served)):
            assert entry["provider_calls"] == n, entry["alias"]
            assert round(entry["spend"], 9) == round(d06.cost(entry), 9), entry["alias"]
            assert (entry["team_id"], entry["models"]) == ("team-beta", ["support-premium"])
    rows = admin.keys(team_id="team-beta")
    issued = {row["token"] for row in rows if row.get("key_alias") in d06.ALIASES}
    assert len(issued) == 3  # each run replaced the keys of the run before
    assert issued <= stand.demo_key_tokens(admin)


def test_sc3_2_d06_act2_limited_right_after_d14(admin: stand.Gateway) -> None:
    """Intent session3-ab-pairs, Sc3-2, T11, FR-04, S2: D06 right after D14 in one session
    (the panel's order is free). D14's reset and 66 workflow calls leave the gateway's
    bounded in-memory usage cache full of 10-minute token counters; without D06's gateway
    restart a fresh rpm window was evicted at once and act 2 served all 20 (2026-12-01).
    With it, act 2 is 5 × 200 (remaining 4…0) then 15 × 429 throttling_error."""
    _result, failures = run.execute(d14)
    assert failures == []
    result, failures = run.execute(d06)
    assert failures == []
    calls = result["rpm"]["calls"]
    assert [c["headers"][d06.LIMIT_HEADERS[1]] for c in calls[: d06.RPM_LIMIT]] == [
        str(n) for n in range(d06.RPM_LIMIT - 1, -1, -1)
    ]
    assert [(c["status"], c["error_type"]) for c in calls] == [(200, None)] * 5 + [
        (429, "throttling_error")
    ] * 15


def test_sab1_d05_act3_without_fallback_answers_503_and_acts_4_5_still_pass(
    admin: stand.Gateway, key: str, mock: stand.MockControl
) -> None:
    """Intent session2-ab-pairs, Sab-1, Sab-4, §6.4, invariant 5: D05 run act by act as
    the panel runs it. Act 3 is act 2's direct request plus `disable_fallbacks: true`
    and nothing else: 503 from the primary, 3 calls on the primary, none on the backup,
    no fallback header, while act 2 got 200 from the backup. Its wait clears act 2's
    fail count and takes at most the configured wait. Acts 4 and 5 after it keep their
    expectations: 502 upstream_error within 6 calls, then the primary cut short into
    cooldown and back after the fix."""
    settled(admin, key, mock)
    d05.setup()
    state: dict[str, Any] = {}
    try:
        for k in range(len(d05.ACTS)):
            d05.run_act(k, state)
    finally:
        primary_failed()

    act2, act3 = state["fallback"], state["no_fallback"]
    call = act3["call"]
    # `sent` is the JSON body as posted to the gateway (read back from the HTTP request),
    # so a different max_tokens or prompt in act 3 alone fails here.
    assert set(act2["call"]["sent"]) == {"model", "messages", "max_tokens"}
    assert act2["call"]["sent"]["max_tokens"] == stand.MAX_TOKENS
    assert call["sent"] == {**act2["call"]["sent"], "disable_fallbacks": True}
    assert "disable_fallbacks" not in act2["call"]["sent"]
    assert (act2["call"]["status"], act2["call"]["served_by"]) == (200, "backup")
    assert (call["status"], call["served_by"]) == (503, None), call
    assert call["headers"]["x-litellm-attempted-fallbacks"] is None
    assert act3["mock"]["primary"] == {"requests": TRIES, "injected": TRIES}
    assert act3["mock"]["backup"]["requests"] == 0
    assert act2["mock"]["primary"] == act3["mock"]["primary"]
    assert 0 <= act3["wait"]["duration_ms"] <= (d05.FAIL_COUNT_WAIT_S + 1) * 1000

    bounded = state["bounded"]
    assert bounded["call"]["status"] == 502
    assert common.error_type(bounded["call"]["body"]) == "upstream_error"
    calls = [bounded["mock"][d]["requests"] for d in ("primary", "backup")]
    assert min(calls) >= 1 and max(calls) <= TRIES and sum(calls) <= stand.MAX_UPSTREAM_CALLS
    outage = state["recovery"]["outage"]["calls"]
    assert outage[-1]["primary_calls"] < TRIES and outage[-1]["served_by"] == "backup"
    assert state["recovery"]["call"]["served_by"] == "primary"
    assert d05.check(state) == []
