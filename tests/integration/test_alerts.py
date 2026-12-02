"""Alerts of the gateway at the local receiver (spec.md §6.5, §11 T13, §13 V5; D11).

Each test remembers the receiver's last alert id first and looks only at alerts that
arrived after it, so alerts of other tests do not count. The tests issue their own key
in a demo team; `make reset` removes any key left there.
"""

from __future__ import annotations

import time
from collections.abc import Iterator

import httpx
import pytest

from scenarios import common, stand

TICKET = "T-07"
# One classify call of T-07 on support-smart costs 0.0552: the first call crosses it.
BUDGET = 0.05
ALIAS = "test-alert-budget"
# §6.5: llm_too_slow above 3 s; below the 5 s upstream timeout (§6.4).
THRESHOLD_S = 3
LATENCY_MS = 3500
FAST = "support-fast"
# The gateway sends queued alerts every second (compose.yaml); margin for the poll.
ALERT_WAIT_S = 8.0


@pytest.fixture(scope="module")
def clients() -> Iterator[tuple[stand.Gateway, stand.MockControl, stand.AlertReceiver]]:
    gateway, mock = stand.connect()
    receiver = stand.connect_alerts()
    stand.seed(gateway)
    yield gateway, mock, receiver
    gateway.close()
    mock.close()
    receiver.close()


def _last_id(receiver: stand.AlertReceiver) -> int:
    return max((a["id"] for a in receiver.alerts()), default=0)


def _await(receiver: stand.AlertReceiver, alert_type: str, after: int, mark: str) -> list[dict]:
    """Alerts of `alert_type` newer than `after` whose text holds `mark`, once there is
    one or the wait is over."""
    deadline = time.monotonic() + ALERT_WAIT_S
    while True:
        alerts = [a for a in receiver.alerts(alert_type) if a["id"] > after and mark in a["text"]]
        if alerts or time.monotonic() > deadline:
            return alerts
        time.sleep(0.25)


def _secrets() -> dict[str, str]:
    env = stand.read_env_file(stand.ENV_FILE)
    names = ("MOCK_PROVIDER_KEY", "LITELLM_MASTER_KEY", "LITELLM_SALT_KEY")
    return {name: env[name] for name in names if env.get(name)}


def test_t13_budget_alert_arrives_at_the_receiver(
    clients: tuple[stand.Gateway, stand.MockControl, stand.AlertReceiver],
) -> None:
    """T13, FR-06, §6.5, V5 (budget): a key whose spend crossed its max_budget is refused
    429 budget_exceeded, and exactly one budget_alerts "Budget Crossed" alert for that key
    reaches the receiver, without the provider, master, salt or virtual key (inv. 1)."""
    gateway, _mock, receiver = clients
    after = _last_id(receiver)
    gateway.key_delete(row["token"] for row in gateway.keys(alias=ALIAS))
    key = gateway.key_generate(
        stand.KeySpec(ALIAS, "team-alpha", ("support-smart",), BUDGET, 60, "")
    )
    try:
        prompt = stand.classify_prompt(TICKET, common.fixture(TICKET)["text"])
        first = gateway.chat(key, "support-smart", prompt)
        assert first.status_code == 200, first.text[:300]
        assert float(first.headers["x-litellm-response-cost"]) > BUDGET
        refused = gateway.chat(key, "support-smart", prompt)
        assert (refused.status_code, common.error_type(refused.json())) == (
            429,
            "budget_exceeded",
        )
        alerts = _await(receiver, "budget_alerts", after, ALIAS)
    finally:
        gateway.key_delete([stand.key_hash(key)])
    assert len(alerts) == 1, alerts
    assert (alerts[0]["level"], alerts[0]["count"]) == ("High", 1)
    assert "Budget Crossed" in alerts[0]["text"]
    leaked = [n for n, v in {**_secrets(), "key": key}.items() if v in alerts[0]["text"]]
    assert leaked == []


def test_t13_slow_request_alert_arrives_at_the_receiver(
    clients: tuple[stand.Gateway, stand.MockControl, stand.AlertReceiver],
) -> None:
    """T13, FR-06, §6.5, V5 (slow): a request served in more than 3 s through the app gives
    exactly one llm_too_slow alert naming the model and the client's key alias, without any
    secret of the stand (inv. 1)."""
    _gateway, mock, receiver = clients
    after = _last_id(receiver)
    ticket = common.fixture(TICKET)
    body = {"ticket_id": TICKET, "text": ticket["text"], "client": "alpha", "model": FAST}
    app = stand.app_url(stand.read_env_file(stand.ENV_FILE))
    mock.set_mode("primary", mode="latency", latency_ms=LATENCY_MS, model=FAST)
    try:
        started = time.monotonic()
        response = httpx.post(f"{app}/analyze", json=body, timeout=60)
        elapsed = time.monotonic() - started
    finally:
        mock.reset()
    assert response.status_code == 200, response.text[:300]
    assert elapsed > THRESHOLD_S
    alerts = _await(receiver, "llm_too_slow", after, FAST)
    assert len(alerts) == 1, alerts
    assert (alerts[0]["level"], alerts[0]["count"]) == ("Low", 1)
    assert "`alpha-app`" in alerts[0]["text"]
    assert f"Alerting threshold: {THRESHOLD_S}s" in alerts[0]["text"]
    keys = stand.read_env_file(stand.ENV_KEYS_FILE)
    leaked = [n for n, v in {**_secrets(), **keys}.items() if v and v in alerts[0]["text"]]
    assert leaked == []
