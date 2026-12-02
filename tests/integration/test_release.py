"""The app's active release on the running stand (spec.md §7.3, §11 T27, plan.md step 16).

`.app-release` is bind-mounted read-only into the app and read per request; the stand
helper (`make release`) rewrites it in place. The tests switch it, call the app without
`mode`, and read the answer, the trace in Phoenix and the container's start time.
"""

from __future__ import annotations

import uuid
from collections.abc import Iterator

import httpx
import pytest
from _stand import app_url, read_env
from test_app_stand import TICKETS, app_started_at

from scenarios import stand

# The answer fields that must be baseline's again after a rollback.
ANSWER = ("release", "model", "category", "priority", "summary", "suggested_reply", "usage")
# T-04 is one of support-fast's declared misclassifications (spec.md §6.1): optimized
# answers it with another category than baseline does.
TICKET = "T-04"


@pytest.fixture(scope="module")
def app() -> Iterator[httpx.Client]:
    """A seeded stand on baseline; the release is set back to baseline afterwards."""
    admin, mock = stand.connect()
    stand.seed(admin)
    mock.reset()
    stand.write_release(stand.DEFAULT_RELEASE)
    with httpx.Client(base_url=app_url(read_env()), timeout=60) as client:
        yield client
    stand.write_release(stand.DEFAULT_RELEASE)
    admin.close()
    mock.close()


def without_mode(app: httpx.Client, client: str, request_id: str | None = None) -> dict:
    ticket = TICKETS[TICKET]
    headers = {"X-Request-ID": request_id} if request_id else {}
    body = {"ticket_id": TICKET, "text": ticket["text"], "client": client}
    response = app.post("/analyze/workflow", json=body, headers=headers)
    assert response.status_code == 200, response.text
    return response.json()


def test_t27_release_switches_answers_without_restart_and_rollback_restores_baseline(
    app: httpx.Client,
) -> None:
    """T27, §7.3: with `.app-release` = baseline a request without `mode` runs baseline;
    after the switch to optimized the next request runs optimized (other models, another
    category on T-04) with no restart of the app container; after the rollback the answer
    is baseline's again, field for field, and the cost is the same."""
    started = app_started_at()
    a = without_mode(app, "beta")
    assert stand.write_release("optimized") == "baseline"
    b = without_mode(app, "alpha")
    assert stand.write_release("baseline") == "optimized"
    again = without_mode(app, "beta")
    assert app_started_at() == started

    assert (a["release"], a["model"]) == ("baseline", "support-premium")
    assert (b["release"], b["model"]) == ("optimized", "support-smart")
    assert b["category"] != a["category"]
    assert {k: again[k] for k in ANSWER} == {k: a[k] for k in ANSWER}
    assert stand.costs_equal(again["cost_usd"], a["cost_usd"])
    assert a["category"] == TICKETS[TICKET]["category"]


def test_t27_root_span_names_the_release_used(app: httpx.Client) -> None:
    """T27, §7.3: the trace of a request without `mode` carries the active release on its
    root span as `app.workflow_config`."""
    stand.write_release("optimized")
    try:
        request_id = f"test-release-{uuid.uuid4().hex[:12]}"
        without_mode(app, "alpha", request_id)
    finally:
        stand.write_release("baseline")
    phoenix = stand.connect_phoenix()
    try:
        _trace_id, spans = phoenix.wait_for_trace(request_id, stand.WORKFLOW_TRACE_SPANS)
    finally:
        phoenix.close()
    [root] = [s for s in spans if s["parent_id"] is None]
    assert root["attributes"]["app.workflow_config"] == "optimized"


def test_t27_reset_writes_baseline(app: httpx.Client) -> None:
    """T27, §7.3, §10: `make reset` writes baseline whatever the release was, and the next
    request without `mode` runs baseline."""
    stand.write_release("models-only")
    admin, mock = stand.connect()
    try:
        stand.reset(admin, mock)
    finally:
        admin.close()
        mock.close()
    assert stand.read_release() == "baseline"
    assert without_mode(app, "beta")["release"] == "baseline"


def test_t27_unknown_mode_is_422_on_the_stand(app: httpx.Client) -> None:
    """§7.3: an unknown `mode` is still 422 with an active release in place."""
    ticket = TICKETS[TICKET]
    body = {"ticket_id": TICKET, "text": ticket["text"], "client": "beta", "mode": "nightly"}
    assert app.post("/analyze/workflow", json=body).status_code == 422
