"""Alert receiver with an in-process client (spec.md §6.5, §11 unit level, plan.md step 9)."""

from __future__ import annotations

import io
import json

import pytest
from alert_receiver.api import MAX_ALERTS, create_app, parse
from fastapi.testclient import TestClient

pytestmark = pytest.mark.unit

BUDGET_TEXT = (
    "Alert type: `budget_alerts`\nLevel: `High`\nTimestamp: `13:05:52`\n\n"
    "Message: Key Budget: Budget Crossed\n Total Budget:`0.0005`"
)
SLOW_TEXT = (
    "Alert type: `llm_too_slow`\nLevel: `Low`\nTimestamp: `13:05:46`\n\n"
    "Message: `Responses are slow - 3.53s response time > Alerting threshold: 3s`"
)


@pytest.fixture
def log() -> io.StringIO:
    return io.StringIO()


@pytest.fixture
def client(log: io.StringIO) -> TestClient:
    return TestClient(create_app(log=log))


def post(client: TestClient, text: str):
    return client.post("/alerts", json={"text": text})


def test_s65_receiver_stores_a_slack_webhook_and_lists_it(client: TestClient) -> None:
    """§6.5: a Slack-style body {"text": ...} is stored with its parsed type and level and
    listed by GET /alerts with the full text."""
    response = post(client, BUDGET_TEXT)
    assert response.status_code == 200
    assert response.json() == {"ok": True, "id": 1}
    alerts = client.get("/alerts").json()["alerts"]
    assert [(a["id"], a["alert_type"], a["level"], a["count"]) for a in alerts] == [
        (1, "budget_alerts", "High", 1)
    ]
    assert alerts[0]["text"] == BUDGET_TEXT
    assert alerts[0]["received_at"]


def test_s65_receiver_lists_oldest_first_and_filters_by_type(client: TestClient) -> None:
    """§6.5: alerts keep their arrival order; ?alert_type= returns only that type."""
    post(client, SLOW_TEXT)
    post(client, BUDGET_TEXT)
    post(client, SLOW_TEXT)
    every = client.get("/alerts").json()["alerts"]
    assert [a["id"] for a in every] == [1, 2, 3]
    slow = client.get("/alerts", params={"alert_type": "llm_too_slow"}).json()["alerts"]
    assert [a["id"] for a in slow] == [1, 3]
    none = client.get("/alerts", params={"alert_type": "llm_exceptions"}).json()["alerts"]
    assert none == []


def test_s65_receiver_clears_and_keeps_counting_ids(client: TestClient) -> None:
    """§6.5, §10 reset: DELETE /alerts forgets every alert and says how many; ids keep
    growing, so a caller that remembered the last id never mistakes a new alert for an
    old one."""
    post(client, SLOW_TEXT)
    post(client, BUDGET_TEXT)
    assert client.delete("/alerts").json() == {"cleared": 2}
    assert client.get("/alerts").json()["alerts"] == []
    assert client.delete("/alerts").json() == {"cleared": 0}
    assert post(client, SLOW_TEXT).json()["id"] == 3


def test_s65_receiver_keeps_only_the_last_100() -> None:
    """§6.5: the last 100 alerts are kept in memory; older ones are dropped."""
    client = TestClient(create_app(log=io.StringIO()))
    assert MAX_ALERTS == 100
    for _ in range(MAX_ALERTS + 5):
        post(client, SLOW_TEXT)
    ids = [a["id"] for a in client.get("/alerts").json()["alerts"]]
    assert ids == list(range(6, MAX_ALERTS + 6))


def test_s65_receiver_prints_one_json_line_per_alert(client: TestClient, log: io.StringIO) -> None:
    """§6.5, `make logs-alerts`: one structured line per alert, multi-line text inside."""
    post(client, BUDGET_TEXT)
    post(client, SLOW_TEXT)
    lines = log.getvalue().splitlines()
    assert len(lines) == 2
    first = json.loads(lines[0])
    assert first["event"] == "alert"
    assert (first["id"], first["alert_type"], first["level"]) == (1, "budget_alerts", "High")
    assert first["text"] == BUDGET_TEXT


@pytest.mark.parametrize(
    "body",
    [{"blocks": []}, {"text": 5}, ["text"], "text"],
)
def test_s65_receiver_rejects_a_body_that_is_not_a_slack_webhook(
    client: TestClient, log: io.StringIO, body: object
) -> None:
    """§6.5: only {"text": "<string>"} is an alert; anything else is refused and not
    stored or printed."""
    response = client.post("/alerts", json=body)
    assert response.status_code == 422
    assert client.post("/alerts", content=b"not json").status_code == 400
    assert client.get("/alerts").json()["alerts"] == []
    assert log.getvalue() == ""


def test_s65_parse_reads_type_level_and_batch_count() -> None:
    """§6.5: the gateway squashes identical alerts into one post prefixed with
    "[Num Alerts: N]"; a text without the markers parses to None and count 1."""
    assert parse(BUDGET_TEXT) == {"alert_type": "budget_alerts", "level": "High", "count": 1}
    batched = f"[Num Alerts: 3]\n\n{SLOW_TEXT}"
    assert parse(batched) == {"alert_type": "llm_too_slow", "level": "Low", "count": 3}
    assert parse("plain text") == {"alert_type": None, "level": None, "count": 1}


def test_s65_receiver_health(client: TestClient) -> None:
    """§10: the Compose healthcheck route."""
    assert client.get("/health").json() == {"status": "ok"}
