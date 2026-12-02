"""A slow provider seen in the trace, and redaction of trace content (spec.md §9,
§11 T7, T14, §13 V7; D04, D10).

Requests go to the app over HTTP; the mock's latency is set over its control API;
traces are read back from Phoenix's REST API by the request ID the test sends; the
app's logs are read with `docker compose logs`.
"""

from __future__ import annotations

import json
import re
import subprocess
import uuid
from collections.abc import Iterator
from typing import Any

import httpx
import pytest
from _repo import ROOT
from _stand import app_url, read_env

from scenarios import common, stand

FIXTURES = json.loads((ROOT / "scenarios" / "fixtures" / "requests.json").read_text("utf-8"))
TICKETS = {r["ticket_id"]: r for r in FIXTURES["requests"]}
LATENCY_MS = 1500
SLOW_MODEL = "support-smart"
CONTENT_KEY = re.compile(
    r"^(input\.value|output\.value|llm\.(input|output)_messages\.\d+\.message\.content)$"
)
PLACEHOLDERS = {"__REDACTED__", "redacted-by-litellm"}
LLM_SPANS = {"llm.chat", "litellm_proxy_request", "litellm_request"}


@pytest.fixture(scope="module")
def clients() -> Iterator[tuple[stand.MockControl, stand.Phoenix, httpx.Client]]:
    """Seeded keys, the mock in `ok` mode before and after."""
    admin, mock = stand.connect()
    phoenix = stand.connect_phoenix()
    stand.seed(admin, phoenix=phoenix)
    mock.reset()
    with httpx.Client(base_url=app_url(read_env()), timeout=60) as app:
        yield mock, phoenix, app
    mock.reset()
    admin.close()
    mock.close()
    phoenix.close()


def workflow(
    app: httpx.Client, phoenix: stand.Phoenix, ticket_id: str, headers: dict[str, str] | None = None
) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    """One optimized workflow request of client alpha and the spans of its trace."""
    request_id = f"test-{ticket_id.lower()}-{uuid.uuid4().hex[:12]}"
    body = {
        "ticket_id": ticket_id,
        "text": TICKETS[ticket_id]["text"],
        "mode": "optimized",
        "client": "alpha",
    }
    response = app.post(
        "/analyze/workflow", json=body, headers={"X-Request-ID": request_id, **(headers or {})}
    )
    assert response.status_code == 200, response.text
    trace_id, spans = phoenix.wait_for_trace(request_id, stand.WORKFLOW_TRACE_SPANS)
    assert trace_id is not None
    assert len(spans) == stand.WORKFLOW_TRACE_SPANS, sorted(s["name"] for s in spans)
    return response.json(), spans


def test_t7_slow_provider_shows_as_the_slowest_step_of_the_trace(
    clients: tuple[stand.MockControl, stand.Phoenix, httpx.Client],
) -> None:
    """T7, D04: with latency on the primary deployment for the respond model only, the
    trace shows respond as the slowest step, at least the latency long, the other
    steps shorter than it, and under respond the app's and the gateway's spans of the
    support-smart call both carry the latency; the mock delayed one call of two."""
    mock, phoenix, app = clients
    try:
        mock.set_mode("primary", mode="latency", latency_ms=LATENCY_MS, model=SLOW_MODEL)
        body, spans = workflow(app, phoenix, "T-03")
        primary = mock.state()["deployments"]["primary"]
    finally:
        mock.set_mode("primary", mode="ok")
    assert body["model"] == SLOW_MODEL
    assert (primary["injected"], primary["requests"]) == (1, 2)

    tree = common.span_tree(spans)
    steps = {s["name"]: common.span_duration_ms(s) for depth, s in tree if depth == 1}
    assert set(steps) == {"classify", "load_context", "respond"}
    assert max(steps, key=steps.get) == "respond"
    assert steps["respond"] >= LATENCY_MS
    assert steps["classify"] < LATENCY_MS and steps["load_context"] < LATENCY_MS

    for name in LLM_SPANS:
        durations = {
            s["attributes"]["llm.model_name"]: common.span_duration_ms(s)
            for s in spans
            if s["name"] == name
        }
        assert durations[SLOW_MODEL] >= LATENCY_MS, (name, durations)
        assert durations["support-fast"] < LATENCY_MS, (name, durations)


def sensitive() -> dict[str, str]:
    """The synthetic e-mail and card number of T-16, the card also without spaces."""
    text = TICKETS["T-16"]["text"]
    card = re.search(r"\d{4} \d{4} \d{4} \d{4}", text).group(0)
    return {
        "email": re.search(r"[\w.+-]+@example\.com", text).group(0),
        "card": card,
        "card digits": card.replace(" ", ""),
    }


def found(spans: list[dict[str, Any]], needles: dict[str, str]) -> set[str]:
    text = json.dumps(spans, ensure_ascii=False)
    return {name for name, needle in needles.items() if needle in text}


def test_t14_redacted_request_leaves_no_ticket_content_in_traces_or_logs(
    clients: tuple[stand.MockControl, stand.Phoenix, httpx.Client],
) -> None:
    """T14, §9, D10, V7: T-16's e-mail and card number are in the app's and the
    gateway's spans of a `full` request (the check is not vacuous); with
    `X-Trace-Content: redacted` they are in no span of the trace, every content
    attribute holds a placeholder, and the ids stay (request ID on the root and on
    the gateway spans, ticket ID on the steps, model on the LLM spans). The app's
    logs hold the request IDs and neither string."""
    _, phoenix, app = clients
    needles = sensitive()

    full_body, full_spans = workflow(app, phoenix, "T-16")
    [full_root] = [s for s in full_spans if s["parent_id"] is None]
    assert full_root["attributes"]["app.trace_content"] == "full"
    for name in LLM_SPANS:
        named = [s for s in full_spans if s["name"] == name]
        assert found(named, needles) >= {"email", "card"}, name

    body, spans = workflow(app, phoenix, "T-16", headers={"X-Trace-Content": "redacted"})
    assert body["category"] == TICKETS["T-16"]["category"]
    assert found(spans, needles) == set()
    [root] = [s for s in spans if s["parent_id"] is None]
    assert root["attributes"]["app.trace_content"] == "redacted"
    assert root["attributes"]["app.request_id"] == body["request_id"]
    for span in spans:
        content = {k: v for k, v in span["attributes"].items() if CONTENT_KEY.match(k)}
        assert set(content.values()) <= PLACEHOLDERS, (span["name"], content)
        if span["name"] in LLM_SPANS:
            assert content, span["name"]
            assert span["attributes"]["llm.model_name"]
    steps = [s for depth, s in common.span_tree(spans) if depth == 1]
    assert [s["attributes"]["app.ticket_id"] for s in steps] == ["T-16"] * 3
    proxies = [s for s in spans if s["name"] == "litellm_proxy_request"]
    assert len(proxies) == 2
    assert {s["attributes"]["metadata.requester_metadata.request_id"] for s in proxies} == {
        body["request_id"]
    }

    logs = subprocess.run(
        ["docker", "compose", "logs", "--no-color", "app"],
        cwd=ROOT,
        capture_output=True,
        text=True,
        check=False,
    )
    assert logs.returncode == 0, logs.stderr
    assert body["request_id"] in logs.stdout and full_body["request_id"] in logs.stdout
    assert [name for name, needle in needles.items() if needle in logs.stdout] == []
