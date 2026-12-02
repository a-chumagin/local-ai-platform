"""Stage B tester: attempts to refute tracing, redaction and the key invariant on the
running stand (spec.md §9 invariant 1 and Redaction, §10, §11 T6 T7 T14, §13 V6 V7 L4).

Requests go to the app over HTTP; traces are read back from Phoenix by request ID.
Tests leave the mock in `ok` and the stand in the seed state (the last test resets).
"""

from __future__ import annotations

import json
import re
import subprocess
import time
import uuid
from collections.abc import Callable, Iterator
from concurrent.futures import ThreadPoolExecutor
from functools import partial
from typing import Any

import httpx
import pytest
from _repo import ROOT
from _stand import app_url, read_env

from scenarios import common, d04_slow_provider, stand

FIXTURES = json.loads((ROOT / "scenarios" / "fixtures" / "requests.json").read_text("utf-8"))
TICKETS = {r["ticket_id"]: r for r in FIXTURES["requests"]}
GATEWAY_SPANS = {"litellm_proxy_request", "litellm_request"}
SETTLE_S = 10.0


@pytest.fixture(scope="module")
def clients() -> Iterator[tuple[stand.Gateway, stand.MockControl, stand.Phoenix, httpx.Client]]:
    admin, mock = stand.connect()
    phoenix = stand.connect_phoenix()
    stand.seed(admin, phoenix=phoenix)
    mock.reset()
    with httpx.Client(base_url=app_url(read_env()), timeout=90) as app:
        yield admin, mock, phoenix, app
    mock.reset()
    admin.close()
    mock.close()
    phoenix.close()


def needles() -> dict[str, str]:
    text = TICKETS["T-16"]["text"]
    card = re.search(r"\d{4} \d{4} \d{4} \d{4}", text).group(0)
    return {
        "email": re.search(r"[\w.+-]+@example\.com", text).group(0),
        "card": card,
        "card digits": card.replace(" ", ""),
    }


def found(spans: list[dict[str, Any]]) -> dict[str, set[str]]:
    """Per span name, which sensitive strings occur anywhere in the span."""
    out: dict[str, set[str]] = {}
    for span in spans:
        text = json.dumps(span, ensure_ascii=False)
        hits = {n for n, v in needles().items() if v in text}
        out.setdefault(span["name"], set()).update(hits)
    return out


def settled(phoenix: stand.Phoenix, request_id: str, minimum: int) -> list[dict[str, Any]]:
    """Spans of the request's trace once their number has stopped growing."""
    trace_id, spans = phoenix.wait_for_trace(request_id, minimum)
    assert trace_id is not None, request_id
    deadline = time.monotonic() + SETTLE_S
    while time.monotonic() < deadline:
        time.sleep(1)
        again = phoenix.trace_spans(trace_id)
        if len(again) == len(spans):
            break
        spans = again
    return spans


def post(
    app: httpx.Client,
    path: str,
    ticket_id: str,
    headers: dict[str, str] | None = None,
    **extra: Any,
) -> tuple[httpx.Response, str]:
    request_id = f"tst-{uuid.uuid4().hex[:12]}"
    body = {"ticket_id": ticket_id, "text": TICKETS[ticket_id]["text"], "client": "alpha"}
    if path.endswith("/workflow"):
        body["mode"] = "optimized"
    body.update(extra)
    response = app.post(path, json=body, headers={"X-Request-ID": request_id, **(headers or {})})
    return response, request_id


def in_parallel(*calls: Callable[[], Any]) -> list[Any]:
    """Run independent calls at once (each request and each trace settle waits on the
    stand, not on the test) and return their results in order; an error is re-raised."""
    with ThreadPoolExecutor(len(calls)) as pool:
        futures = [pool.submit(call) for call in calls]
        return [future.result() for future in futures]


def app_logs() -> str:
    logs = subprocess.run(
        ["docker", "compose", "logs", "--no-color", "app"],
        cwd=ROOT,
        capture_output=True,
        text=True,
        check=False,
    )
    assert logs.returncode == 0, logs.stderr
    return logs.stdout


# --- T6 on both workflow modes ----------------------------------------------------


WORKFLOW_MODES = {"optimized": "alpha", "baseline": "beta"}  # only beta's key allows premium


@pytest.fixture(scope="module")
def workflow_in_both_modes(
    clients: tuple[Any, Any, stand.Phoenix, httpx.Client],
) -> dict[str, tuple[httpx.Response, str, list[dict[str, Any]]]]:
    """One workflow request per mode, sent and settled at the same time; per mode the
    response, its request ID and the spans of its trace."""
    _, _, phoenix, app = clients
    sent = in_parallel(
        *(
            partial(post, app, "/analyze/workflow", "T-02", mode=mode, client=client)
            for mode, client in WORKFLOW_MODES.items()
        )
    )
    traces = in_parallel(
        *(partial(settled, phoenix, rid, stand.WORKFLOW_TRACE_SPANS) for _, rid in sent)
    )
    return {
        mode: (response, rid, spans)
        for mode, (response, rid), spans in zip(WORKFLOW_MODES, sent, traces, strict=True)
    }


@pytest.mark.parametrize(
    ("mode", "models"),
    [("optimized", ["support-fast", "support-smart"]), ("baseline", ["support-premium"] * 2)],
)
def test_t6_workflow_trace_in_both_modes(
    workflow_in_both_modes: dict[str, tuple[httpx.Response, str, list[dict[str, Any]]]],
    mode: str,
    models: list[str],
) -> None:
    """T6, FR-03, §10: the workflow is one trace of 10 spans in `baseline` as in
    `optimized` mode: root with app.request_id, three steps, two app LLM spans with the
    mode's models and token counts, two gateway spans under each. Both requests run at
    once, so neither trace may take a span of the other."""
    response, request_id, spans = workflow_in_both_modes[mode]
    assert response.status_code == 200, response.text
    body = response.json()
    assert len(spans) == stand.WORKFLOW_TRACE_SPANS, sorted(s["name"] for s in spans)
    assert len({s["context"]["trace_id"] for s in spans}) == 1
    [root] = [s for s in spans if s["parent_id"] is None]
    assert root["attributes"]["app.request_id"] == body["request_id"] == request_id
    assert root["attributes"]["app.trace_content"] == "full"
    steps = [s for depth, s in common.span_tree(spans) if depth == 1]
    assert [s["name"] for s in steps] == ["classify", "load_context", "respond"]
    assert {s["attributes"]["app.mode"] for s in steps} == {mode}
    llm = sorted((s for s in spans if s["name"] == "llm.chat"), key=lambda s: s["start_time"])
    assert [s["attributes"]["llm.model_name"] for s in llm] == models
    assert (
        sum(s["attributes"]["llm.token_count.prompt"] for s in llm)
        == (body["usage"]["prompt_tokens"])
    )
    for call in llm:
        proxy = [s for s in spans if s["parent_id"] == call["context"]["span_id"]]
        assert [s["name"] for s in proxy] == ["litellm_proxy_request"]
        assert proxy[0]["attributes"]["llm.model_name"] == call["attributes"]["llm.model_name"]


# --- redaction: the single-call endpoint and the error path -----------------------


def test_t14_analyze_endpoint_redacted_and_full(
    clients: tuple[Any, Any, stand.Phoenix, httpx.Client],
) -> None:
    """T14, §9, FR-05, D10: the single-call endpoint `/analyze`, not only the workflow, is
    redacted by `X-Trace-Content: redacted` in every span, app and gateway, while the same
    request without the header shows e-mail and card in the app's and the gateway's spans."""
    _, _, phoenix, app = clients
    response, full_id = post(app, "/analyze", "T-16")
    assert response.status_code == 200, response.text
    redacted_response, redacted_id = post(app, "/analyze", "T-16", {"X-Trace-Content": "redacted"})
    assert redacted_response.status_code == 200, redacted_response.text
    full, spans = in_parallel(
        partial(settled, phoenix, full_id, 5), partial(settled, phoenix, redacted_id, 5)
    )
    hits = found(full)
    assert hits["llm.chat"] >= {"email", "card"}
    assert all(hits[name] >= {"email", "card"} for name in GATEWAY_SPANS)

    assert len(spans) == 5, sorted(s["name"] for s in spans)
    assert {n for n, hit in found(spans).items() if hit} == set()
    [root] = [s for s in spans if s["parent_id"] is None]
    assert root["attributes"]["app.trace_content"] == "redacted"
    for name in ("llm.chat", *GATEWAY_SPANS):
        [span] = [s for s in spans if s["name"] == name]
        assert span["attributes"]["llm.model_name"]


FAILING_PATHS = ("/analyze", "/analyze/workflow")


@pytest.fixture(scope="module")
def redacted_requests_the_gateway_fails(
    clients: tuple[Any, stand.MockControl, stand.Phoenix, httpx.Client],
) -> dict[str, tuple[httpx.Response, str, list[dict[str, Any]]]]:
    """A redacted T-16 request per path while both deployments answer 500, sent at once
    (each waits seconds for the gateway's bounded retries); per path the response, its
    request ID and the spans of its trace. The mock is back in `ok` afterwards."""
    _, mock, phoenix, app = clients
    try:
        for deployment in mock.state()["deployments"]:
            mock.set_mode(deployment, mode="error")
        sent = in_parallel(
            *(
                partial(post, app, path, "T-16", {"X-Trace-Content": "redacted"})
                for path in FAILING_PATHS
            )
        )
    finally:
        mock.reset()
    traces = in_parallel(*(partial(settled, phoenix, rid, 3) for _, rid in sent))
    return {
        path: (response, rid, spans)
        for path, (response, rid), spans in zip(FAILING_PATHS, sent, traces, strict=True)
    }


@pytest.mark.parametrize("path", FAILING_PATHS)
def test_t14_redacted_request_the_gateway_fails_leaks_nothing_and_logs_stay_clean(
    redacted_requests_the_gateway_fails: dict[
        str, tuple[httpx.Response, str, list[dict[str, Any]]]
    ],
    path: str,
) -> None:
    """T14, §9, V7, invariant 1: both deployments answer 500 for a redacted T-16 request
    (the gateway returns an error, 502 at the app): no span of the trace, the app's or the
    gateway's, holds e-mail or card number (the failure path of the gateway is observed
    redacted too, V7 caveat), the response and the app's logs hold neither, and the
    trace is still found by request ID and marked as an error."""
    response, request_id, spans = redacted_requests_the_gateway_fails[path]
    assert response.status_code == 502, response.text
    [root] = [s for s in spans if s["parent_id"] is None]
    assert root["status_code"] == "ERROR"
    assert root["attributes"]["app.trace_content"] == "redacted"
    assert [n for n, hit in found(spans).items() if hit] == []
    assert any(s["name"] in GATEWAY_SPANS for s in spans), "no gateway span: nothing was judged"
    logs = app_logs()
    leaks = [n for n, v in needles().items() if v in response.text + logs]
    assert leaks == []
    assert request_id in logs


def test_s10_caller_traceparent_and_request_id_do_not_join_or_change_another_trace(
    clients: tuple[Any, Any, stand.Phoenix, httpx.Client],
) -> None:
    """§10, §7.1: a caller sending the trace context of request A (traceparent with A's
    trace and root span ids) and A's X-Request-ID gets a trace of its own: A's trace keeps
    exactly its spans, no span of B is a child of A's, and B's gateway spans stay in B's trace."""
    _, _, phoenix, app = clients
    response, a_id = post(app, "/analyze/workflow", "T-02")
    assert response.status_code == 200
    a_spans = settled(phoenix, a_id, stand.WORKFLOW_TRACE_SPANS)
    a_trace = a_spans[0]["context"]["trace_id"]
    [a_root] = [s for s in a_spans if s["parent_id"] is None]
    traceparent = f"00-{a_trace}-{a_root['context']['span_id']}-01"
    b_headers = {"traceparent": traceparent, "tracestate": "x=y", "baggage": f"a={a_id}"}
    response, b_id = post(app, "/analyze/workflow", "T-05", b_headers)
    assert response.status_code == 200
    b_spans = settled(phoenix, b_id, stand.WORKFLOW_TRACE_SPANS)
    b_trace = {s["context"]["trace_id"] for s in b_spans}
    assert len(b_trace) == 1 and a_trace not in b_trace
    assert len(b_spans) == stand.WORKFLOW_TRACE_SPANS
    [b_root] = [s for s in b_spans if s["parent_id"] is None]
    assert b_root["attributes"]["app.request_id"] == b_id
    time.sleep(1)
    again = phoenix.trace_spans(a_trace)
    assert {s["context"]["span_id"] for s in again} == {s["context"]["span_id"] for s in a_spans}
    a_ids = {s["context"]["span_id"] for s in a_spans}
    assert not [s for s in b_spans if s["parent_id"] in a_ids]


def test_s10_reused_request_id_makes_a_second_trace_and_leaves_the_first_one_intact(
    clients: tuple[Any, Any, stand.Phoenix, httpx.Client],
) -> None:
    """§7.1, §10: a caller reusing another request's X-Request-ID cannot alter that trace;
    the ID then names two traces (the lookup by request ID is ambiguous, spec gap), each
    with its own spans and content policy."""
    _, _, phoenix, app = clients
    request_id = f"tst-{uuid.uuid4().hex[:12]}"
    traces = []
    for headers in ({}, {"X-Trace-Content": "redacted"}):
        body = {"ticket_id": "T-16", "text": TICKETS["T-16"]["text"], "client": "alpha"}
        response = app.post("/analyze", json=body, headers={"X-Request-ID": request_id, **headers})
        assert response.status_code == 200
        time.sleep(0.6)
        traces.append(request_id)
    deadline = time.monotonic() + stand.TRACE_WAIT_S
    while len(phoenix.trace_ids(request_id)) < 2 and time.monotonic() < deadline:
        time.sleep(0.25)
    ids = phoenix.trace_ids(request_id)
    assert len(ids) == 2
    policies = set()
    for trace_id in ids:
        spans = phoenix.trace_spans(trace_id)
        [root] = [s for s in spans if s["parent_id"] is None]
        policies.add(root["attributes"]["app.trace_content"])
    assert policies == {"full", "redacted"}


# --- invariant 1: no key in any exported span -------------------------------------


def test_inv1_no_secret_in_any_span_of_the_project_nor_in_app_logs_and_responses(
    clients: tuple[stand.Gateway, Any, stand.Phoenix, httpx.Client],
) -> None:
    """Invariant 1, §9, V6, T18: after traffic (workflow, `/analyze`, a refused model, a
    redacted request) not one span of the whole Phoenix project, the app's and the gateway's
    (which also holds the seed's baseline calls made with the demo keys directly), holds the
    provider key, master key, salt or any virtual key, or an Authorization or Bearer value;
    the app's responses and logs hold none of them either."""
    admin, _, phoenix, app = clients
    keys = stand.seed(admin)
    env = read_env()
    secrets = {n: env[n] for n in ("MOCK_PROVIDER_KEY", "LITELLM_MASTER_KEY", "LITELLM_SALT_KEY")}
    secrets.update(keys)
    assert all(secrets.values())
    responses = []
    for path, ticket, headers, extra in (
        ("/analyze/workflow", "T-02", {}, {"mode": "baseline", "client": "beta"}),
        ("/analyze", "T-16", {"X-Trace-Content": "redacted"}, {}),
        ("/analyze", "T-02", {}, {"model": "no-such-model"}),
        ("/analyze", "T-02", {}, {"client": "beta"}),
    ):
        response, request_id = post(app, path, ticket, headers, **extra)
        responses.append(response.text + json.dumps(dict(response.headers)))
    settled(phoenix, request_id, 3)
    spans = phoenix.spans()
    assert len(spans) > 20
    text = json.dumps(spans, ensure_ascii=False) + "\n" + "\n".join(responses) + app_logs()
    assert [n for n, v in secrets.items() if v in text] == []  # names only, never values
    attribute_names = {k.lower() for s in spans for k in s["attributes"]}
    names = [k for k in attribute_names if "authorization" in k or k.endswith((".api_key", ".key"))]
    assert names == []  # `user_api_key_hash` and `_alias` are the gateway's, not a key
    assert "bearer " not in text.lower()


# --- the injected latency does not outlive its scenario or a reset ------------------


def test_d04_latency_is_gone_after_the_scenario_and_after_reset(
    clients: tuple[stand.Gateway, stand.MockControl, stand.Phoenix, httpx.Client],
) -> None:
    """D04, T7, §10 reset, T16: after `run()` the mock is back in `ok` with no latency; a
    reset removes the D04 trace and the mock's counters, and the next workflow request's
    classify step (the one D04 slows down) is faster than the injected latency."""
    admin, mock, phoenix, app = clients
    d04_slow_provider.setup()
    result = d04_slow_provider.run()
    assert d04_slow_provider.check(result) == []
    primary = mock.state()["deployments"]["primary"]
    assert primary["mode"] == "ok" and not primary["latency_ms"] and primary["model"] is None
    assert phoenix.trace_spans(result["trace_id"])

    stand.reset(admin, mock, phoenix=phoenix)
    state = mock.state()["deployments"]
    assert {d["mode"] for d in state.values()} == {"ok"}
    assert {d["requests"] for d in state.values()} == {0} and {
        d["injected"] for d in state.values()
    } == {0}
    deadline = time.monotonic() + stand.TRACE_WAIT_S
    while phoenix.trace_spans(result["trace_id"]) and time.monotonic() < deadline:
        time.sleep(0.25)
    assert phoenix.trace_spans(result["trace_id"]) == []

    response, request_id = post(app, "/analyze/workflow", "T-03", mode="optimized")
    assert response.status_code == 200
    spans = settled(phoenix, request_id, stand.WORKFLOW_TRACE_SPANS)
    durations = {
        s["name"]: common.span_duration_ms(s) for d, s in common.span_tree(spans) if d == 1
    }
    assert durations[d04_slow_provider.SLOW_STEP] < d04_slow_provider.LATENCY_MS, durations
