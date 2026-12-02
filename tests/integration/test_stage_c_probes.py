"""Stage C tester probes on the running stand (spec.md §5, §6.4, §10, §11 T3, T9, T16;
S9, V9; invariants 1, 4, 5).

Gaps the step tests leave: usage and spend routes against a team key after the seeded
history, the history never in spend logs or key and team spend, both support-smart
deployments timing out, and the open cross-team cache reuse of V9 pinned as it is.
"""

from __future__ import annotations

import subprocess
import time
import uuid
from collections.abc import Iterator
from datetime import date, timedelta

import httpx
import pytest
from _repo import ROOT

from scenarios import history, stand

SMART = "support-smart"
APP_TIMEOUT_S = 50


@pytest.fixture(scope="module")
def admin() -> Iterator[stand.Gateway]:
    gateway, mock = stand.connect()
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


def _client_key(admin: stand.Gateway, alias: str, team: str) -> Iterator[str]:
    admin.key_delete(row["token"] for row in admin.keys(alias=alias))
    key = admin.key_generate(stand.KeySpec(alias, team, (SMART,), None, 600, "STAGE-C"))
    yield key
    admin.key_delete([stand.key_hash(key)])


@pytest.fixture
def alpha_key(admin: stand.Gateway) -> Iterator[str]:
    yield from _client_key(admin, "stagec-alpha", "team-alpha")


@pytest.fixture
def beta_key(admin: stand.Gateway) -> Iterator[str]:
    yield from _client_key(admin, "stagec-beta", "team-beta")


USAGE_ROUTES = [
    "/user/daily/activity",
    "/user/daily/activity/aggregated",
    "/user/daily/activity/aggregated/keys",
    "/team/daily/activity",
    "/team/daily/activity/aggregated",
    "/gateway/daily/activity",
    "/spend/logs",
    "/spend/logs/ui",
    "/spend/tags",
    "/global/spend/logs",
    "/global/spend/keys",
    "/global/spend/teams",
    "/global/spend/report",
    "/key/list",
    "/team/list",
]


@pytest.mark.parametrize("path", USAGE_ROUTES)
def test_t3_step11_team_keys_cannot_read_usage_or_spend_reports(
    gateway: str, alpha_key: str, beta_key: str, path: str
) -> None:
    """T3, FR-05, §5, step 11 (sets of identifiers): with the seeded history in the daily
    tables, neither team's key gets a report from any usage or spend route: no 200, and
    the answer names neither team's key tokens nor any seeded history id."""
    tokens = {stand.key_hash(alpha_key), stand.key_hash(beta_key)}
    for key in (alpha_key, beta_key):
        response = httpx.get(
            f"{gateway}{path}",
            params={
                "start_date": (date.today() - timedelta(days=90)).isoformat(),
                "end_date": (date.today() + timedelta(days=1)).isoformat(),
            },
            headers={"Authorization": f"Bearer {key}"},
            timeout=20,
        )
        assert response.status_code in {401, 403, 404, 422}, (path, response.status_code)
        assert not [t for t in tokens if t in response.text]
        assert history.HISTORY_ID_PREFIX not in response.text


def test_step11_t16_history_rows_are_not_spend_logs_nor_key_or_team_spend(
    admin: stand.Gateway,
) -> None:
    """Step 11, T16, §10 (sets of identifiers): on a reset stand the spend logs hold exactly
    the baseline calls of the current keys (no `seeded-history-` id, no other key token),
    and key and team spend are the baseline spend: the history is in the daily tables only."""
    mock = stand.connect()[1]
    try:
        keys = stand.reset(admin, mock)
    finally:
        mock.close()
    tokens = {
        stand.key_hash(keys[spec.env_name])
        for spec in stand.KEYS
        if spec.alias in stand.BASELINE_CALLS
    }
    deadline = time.monotonic() + stand.SPEND_WAIT_S
    baseline = sum(len(c) for c in stand.BASELINE_CALLS.values())
    while True:
        logs = admin.spend_logs()
        if len(logs) >= baseline or time.monotonic() > deadline:
            break
        time.sleep(0.25)
    assert len(logs) == baseline
    assert not [r["request_id"] for r in logs if history.HISTORY_ID_PREFIX in r["request_id"]]
    assert {r["api_key"] for r in logs} == tokens
    for alias, spend in stand.BASELINE_SPEND.items():
        row = admin.keys(alias=alias)[0]
        assert stand.costs_equal(row["spend"], spend), alias
    team_spend = {t.team_id: admin.team_info(t.team_id)["spend"] for t in stand.TEAMS}
    assert stand.costs_equal(team_spend["team-alpha"], stand.BASELINE_SPEND["alpha-app"])
    assert stand.costs_equal(team_spend["team-beta"], stand.BASELINE_SPEND["beta-app"])


def test_t9_inv5_both_smart_deployments_timing_out_stay_within_six_calls_and_the_app_timeout(
    gateway: str, mock: stand.MockControl
) -> None:
    """T9, T10, invariant 5, §6.4: with both support-smart deployments holding every call
    for 60 s, one app request ends in 502 upstream_error (not the app's own timeout), makes
    at most 6 upstream calls (3 per deployment), and returns at least 2 s before the app's 50 s
    client timeout. Starts after the cooldown so the primary is tried."""
    time.sleep(stand.COOLDOWN_S + 1)
    env = stand.read_env_file(stand.ENV_FILE)
    mock.set_mode("primary", mode="timeout", latency_ms=60_000)
    mock.set_mode("backup", mode="timeout", latency_ms=60_000)
    body = {"ticket_id": "T-05", "text": "synthetic", "model": SMART, "client": "alpha"}
    started = time.monotonic()
    response = httpx.post(f"{stand.app_url(env)}/analyze", json=body, timeout=90)
    elapsed = time.monotonic() - started
    counts = {d: c["requests"] for d, c in mock.counters().items()}
    assert response.status_code == 502, (response.status_code, response.text[:300], elapsed)
    assert response.json()["error"]["type"] == "upstream_error"
    assert response.json()["error"]["upstream_status"] is not None, response.text[:300]
    assert counts == {"primary": 3, "backup": 3}, counts
    assert counts["primary"] + counts["backup"] <= stand.MAX_UPSTREAM_CALLS
    assert elapsed < APP_TIMEOUT_S - 2, elapsed


def test_s9_v9_cross_team_cache_reuse_is_the_current_behaviour(
    admin: stand.Gateway, mock: stand.MockControl, alpha_key: str, beta_key: str
) -> None:
    """S9, V9 (OPEN item, owner to decide): the gateway's cache key is model plus messages,
    not the virtual key, so an answer cached for a team-alpha key is served to a team-beta
    key that asks with cache control: 200, no provider call, cost 0. This pins the current
    behaviour; when the owner decides to isolate the cache by key or team, this test must be
    inverted (the second team's call reaches the provider)."""
    prompt = f"task: classify\nticket_id: T-02\n\nsynthetic {uuid.uuid4()}"
    control = {"use-cache": True}
    first = admin.chat(alpha_key, SMART, prompt, cache=control)
    assert first.status_code == 200, first.text[:300]
    before = mock.counters()["primary"]["requests"]
    second = admin.chat(beta_key, SMART, prompt, cache=control)
    assert second.status_code == 200, second.text[:300]
    assert mock.counters()["primary"]["requests"] == before, "cross-team cache is closed now"
    assert second.json()["choices"] == first.json()["choices"]
    assert second.headers.get("x-litellm-cache-key") is not None
    cost = second.headers.get("x-litellm-response-cost")
    assert cost in (None, "0", "0.0"), cost


def test_s12_v10_each_host_port_reaches_its_own_service_not_just_some_service() -> None:
    """S12 (c), V10, §2, stage C probe: the ingress table maps every host port to its own
    service: a route only that service has answers on its port (alert receiver `/alerts`,
    mock `/control`, app `POST /analyze` validating its body, gateway `/v1/models` refusing
    a call without a key, Phoenix `/healthz` in plain text); a swapped table fails here
    though every port still answers `/health`."""
    env = stand.read_env_file(stand.ENV_FILE)
    alerts = httpx.get(f"{stand.alerts_url(env)}/alerts", timeout=5)
    assert alerts.status_code == 200 and "alerts" in alerts.json()
    control = httpx.get(f"{stand.mock_url(env)}/control", timeout=5)
    assert control.status_code == 200 and "deployments" in control.json()
    app = httpx.post(f"{stand.app_url(env)}/analyze", json={}, timeout=5)
    assert app.status_code == 422, app.text[:200]
    gateway = httpx.get(f"{stand.gateway_url(env)}/v1/models", timeout=5)
    assert gateway.status_code == 401, gateway.text[:200]
    phoenix = httpx.get(f"{stand.phoenix_url(env)}/healthz", timeout=5)
    assert phoenix.status_code == 200 and phoenix.text.strip() == "OK"


def test_inv1_no_secret_in_service_logs_after_alerts_and_failures() -> None:
    """Invariant 1, §6.5, D11, stage C probe: the provider, master and salt keys and every
    current virtual key are absent from the logs of the alert receiver, the app, the gateway
    and the mock (alert texts, failed calls and budget refusals went through them in the
    stage's tests). Values are compared, never printed."""
    env = stand.read_env_file(stand.ENV_FILE)
    secrets = {
        name: env[name]
        for name in ("MOCK_PROVIDER_KEY", "LITELLM_MASTER_KEY", "LITELLM_SALT_KEY")
        if env.get(name)
    }
    secrets |= {f"virtual {n}": v for n, v in stand.read_env_file(stand.ENV_KEYS_FILE).items() if v}
    assert len(secrets) >= 5
    for service in ("alert-receiver", "app", "litellm", "mock-provider"):
        result = subprocess.run(
            ["docker", "compose", "logs", "--no-color", service],
            cwd=ROOT,
            capture_output=True,
            text=True,
            check=False,
            timeout=60,
        )
        text = result.stdout + result.stderr
        assert text.strip(), service
        assert [n for n, v in secrets.items() if v in text] == [], service
