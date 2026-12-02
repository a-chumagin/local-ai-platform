"""Traces of the running stand in Phoenix (spec.md §10 tracing, §11 T6, T18, V6, V8,
invariant 1).

Requests go to the app over HTTP; their traces are read back from Phoenix's REST and
GraphQL APIs, found by the request ID the test sends.
"""

from __future__ import annotations

import json
import uuid
from collections.abc import Iterator
from typing import Any

import httpx
import pytest
from _repo import ROOT
from _stand import app_url, read_env

from scenarios import stand

FIXTURES = json.loads((ROOT / "scenarios" / "fixtures" / "requests.json").read_text("utf-8"))
TICKETS = {r["ticket_id"]: r for r in FIXTURES["requests"]}
# A workflow trace: root, three steps, two app LLM spans, and per LLM call the
# gateway's litellm_proxy_request and litellm_request. The gateway's
# raw_gen_ai_request span (raw provider payload) is turned off (spec.md §9, V7).
WORKFLOW_SPANS = 1 + 3 + 2 + 2 * 2
GATEWAY_SPANS = {"litellm_proxy_request", "litellm_request"}


@pytest.fixture(scope="module")
def stand_clients() -> Iterator[tuple[stand.Gateway, stand.Phoenix, dict[str, str]]]:
    """Seeded keys and test prices in Phoenix; the mock in `ok` mode."""
    admin, mock = stand.connect()
    phoenix = stand.connect_phoenix()
    keys = stand.seed(admin, phoenix=phoenix)
    mock.reset()
    yield admin, phoenix, keys
    mock.reset()
    admin.close()
    mock.close()
    phoenix.close()


@pytest.fixture(scope="module")
def phoenix(stand_clients: tuple[stand.Gateway, stand.Phoenix, dict[str, str]]) -> stand.Phoenix:
    return stand_clients[1]


@pytest.fixture(scope="module")
def app() -> Iterator[httpx.Client]:
    with httpx.Client(base_url=app_url(read_env()), timeout=60) as client:
        yield client


@pytest.fixture(scope="module")
def workflow_trace(
    app: httpx.Client, phoenix: stand.Phoenix
) -> tuple[dict[str, Any], str | None, list[dict[str, Any]]]:
    """One optimized workflow request of client alpha, and its trace once complete."""
    request_id = f"test-trace-{uuid.uuid4().hex[:12]}"
    ticket = TICKETS["T-02"]
    body = {"ticket_id": "T-02", "text": ticket["text"], "mode": "optimized", "client": "alpha"}
    response = app.post("/analyze/workflow", json=body, headers={"X-Request-ID": request_id})
    assert response.status_code == 200, response.text
    trace_id, spans = phoenix.wait_for_trace(request_id, WORKFLOW_SPANS)
    return response.json(), trace_id, spans


def children(spans: list[dict[str, Any]], parent: dict[str, Any]) -> list[dict[str, Any]]:
    return [s for s in spans if s["parent_id"] == parent["context"]["span_id"]]


def named(spans: list[dict[str, Any]], name: str) -> list[dict[str, Any]]:
    return [s for s in spans if s["name"] == name]


def test_t6_workflow_request_is_one_trace_with_steps_and_llm_spans(
    workflow_trace: tuple[dict[str, Any], str | None, list[dict[str, Any]]],
) -> None:
    """T6, §7.1, §10: a workflow request is found in Phoenix by its request ID as one
    trace; the root carries app.request_id, the three steps are its children, and the
    LLM spans name the model and the token counts of the response."""
    body, trace_id, spans = workflow_trace
    assert trace_id is not None
    assert len(spans) == WORKFLOW_SPANS, sorted(s["name"] for s in spans)
    assert {s["context"]["trace_id"] for s in spans} == {trace_id}

    [root] = [s for s in spans if s["parent_id"] is None]
    assert root["name"] == "POST /analyze/workflow"
    assert root["attributes"]["app.request_id"] == body["request_id"]
    steps = sorted(children(spans, root), key=lambda s: s["start_time"])
    assert [s["name"] for s in steps] == ["classify", "load_context", "respond"]

    llm = sorted(named(spans, "llm.chat"), key=lambda s: s["start_time"])
    assert [s["parent_id"] for s in llm] == [
        steps[0]["context"]["span_id"],
        steps[2]["context"]["span_id"],
    ]
    assert [s["attributes"]["llm.model_name"] for s in llm] == ["support-fast", "support-smart"]
    assert all(s["span_kind"] == "LLM" for s in llm)
    prompt = sum(s["attributes"]["llm.token_count.prompt"] for s in llm)
    completion = sum(s["attributes"]["llm.token_count.completion"] for s in llm)
    assert (prompt, completion) == (
        body["usage"]["prompt_tokens"],
        body["usage"]["completion_tokens"],
    )


def test_v6_gateway_spans_are_children_of_the_apps_llm_span(
    workflow_trace: tuple[dict[str, Any], str | None, list[dict[str, Any]]],
) -> None:
    """V6, §10: the gateway's spans of each call are in the app's trace, its
    litellm_proxy_request a child of the app's LLM span for that call, with the same
    model; V7, §9: no raw_gen_ai_request span (raw provider payload) is exported."""
    _, _, spans = workflow_trace
    for llm in named(spans, "llm.chat"):
        [proxy] = children(spans, llm)
        assert proxy["name"] == "litellm_proxy_request"
        assert proxy["attributes"]["llm.model_name"] == llm["attributes"]["llm.model_name"]
        [request] = children(spans, proxy)
        assert request["name"] == "litellm_request"
        assert children(spans, request) == []
    assert sum(s["name"] in GATEWAY_SPANS for s in spans) == 4
    assert named(spans, "raw_gen_ai_request") == []


def test_v8_phoenix_holds_the_test_prices_and_costs_match_the_gateway(
    phoenix: stand.Phoenix,
    workflow_trace: tuple[dict[str, Any], str | None, list[dict[str, Any]]],
) -> None:
    """V8, §6.1, §10: Phoenix's model settings hold the test prices of every model, and
    the cost Phoenix shows on each app LLM span adds up to the gateway's cost of the
    request (the response's cost_usd, from x-litellm-response-cost)."""
    prices = phoenix.custom_model_prices()
    for model, (input_price, output_price) in stand.TEST_PRICES.items():
        assert prices[model]["pattern"] == f"^{model}$"
        assert stand.costs_equal(prices[model]["input"], input_price, 1e-15)
        assert stand.costs_equal(prices[model]["output"], output_price, 1e-15)

    body, trace_id, spans = workflow_trace
    assert trace_id is not None
    costs = phoenix.trace_costs(trace_id)
    llm = [costs.get(s["context"]["span_id"]) for s in named(spans, "llm.chat")]
    assert None not in llm, llm
    assert stand.costs_equal(sum(llm), body["cost_usd"]), (llm, body["cost_usd"])


def test_inv1_t18_no_key_in_any_span_of_the_trace(
    stand_clients: tuple[stand.Gateway, stand.Phoenix, dict[str, str]],
    workflow_trace: tuple[dict[str, Any], str | None, list[dict[str, Any]]],
) -> None:
    """Invariant 1, T18, §10: no span of the trace, the app's or the gateway's, holds the
    provider key, the master or salt key, or a virtual key."""
    _, _, keys = stand_clients
    _, _, spans = workflow_trace
    assert spans
    env = read_env()
    secrets = [
        env[name] for name in ("MOCK_PROVIDER_KEY", "LITELLM_MASTER_KEY", "LITELLM_SALT_KEY")
    ]
    secrets += list(keys.values())
    assert all(secrets)
    text = json.dumps(spans, ensure_ascii=False)
    leaked = [i for i, secret in enumerate(secrets) if secret in text]
    assert leaked == []  # indexes only: a failing assert must not print a key


def test_s10_failed_request_trace_shows_the_error(
    app: httpx.Client, phoenix: stand.Phoenix
) -> None:
    """§7.1, §10: a request the gateway refuses (unknown model alias) is still a trace,
    its root and LLM span marked as errors with the upstream status."""
    request_id = f"test-trace-{uuid.uuid4().hex[:12]}"
    body = {"ticket_id": "T-02", "text": "x", "model": "no-such-model"}
    response = app.post("/analyze", json=body, headers={"X-Request-ID": request_id})
    assert response.status_code == 502, response.text
    trace_id, spans = phoenix.wait_for_trace(request_id, 3)
    assert trace_id is not None
    [root] = [s for s in spans if s["parent_id"] is None]
    assert root["status_code"] == "ERROR"
    assert root["attributes"]["http.response.status_code"] == 502
    [llm] = named(spans, "llm.chat")
    assert llm["status_code"] == "ERROR"
    assert 400 <= llm["attributes"]["app.upstream_status"] < 500
