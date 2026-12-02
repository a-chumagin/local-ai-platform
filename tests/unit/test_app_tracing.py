"""Spans of the app with an in-memory exporter (spec.md §7.1 request ID, §10 tracing
wiring, §11 T6 unit part, V6, invariant 1).

The app runs in process with the gateway replaced at the HTTP transport, as in
test_app.py; every span it makes goes to an InMemorySpanExporter.
"""

from __future__ import annotations

import json
from collections.abc import Iterator
from pathlib import Path

import httpx2
import pytest
from fastapi.testclient import TestClient
from opentelemetry.sdk.trace import ReadableSpan
from opentelemetry.sdk.trace.export import SimpleSpanProcessor
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter
from opentelemetry.trace import SpanKind, StatusCode
from support_assistant import api, tracing
from support_assistant.llm import MAX_TOKENS, Gateway
from test_app import (  # noqa: F401 - fixtures are found by name
    KEYS,
    MODEL_OUTPUT_MARK,
    TICKET_TEXT,
    WORKFLOWS_FILE,
    FakeGateway,
    LogCapture,
    gateway_error,
    keys_file,
    logs,
)


class HeaderRecordingGateway(FakeGateway):
    """FakeGateway that also keeps the headers of every call it gets."""

    def __init__(self) -> None:
        super().__init__()
        self.headers: list[dict[str, str]] = []

    def __call__(self, request: httpx2.Request) -> httpx2.Response:
        self.headers.append(dict(request.headers))
        return super().__call__(request)


@pytest.fixture
def fake() -> HeaderRecordingGateway:
    return HeaderRecordingGateway()


@pytest.fixture
def exporter() -> InMemorySpanExporter:
    return InMemorySpanExporter()


@pytest.fixture
def client(
    fake: HeaderRecordingGateway,
    keys_file: Path,  # noqa: F811 - the fixture imported from test_app
    exporter: InMemorySpanExporter,
) -> Iterator[TestClient]:
    provider = tracing.tracer_provider()
    provider.add_span_processor(SimpleSpanProcessor(exporter))
    http = httpx2.Client(transport=httpx2.MockTransport(fake))
    gateway = Gateway(
        "http://gateway.test",
        keys_file,
        timeout_s=2.0,
        http_client=http,
        tracer=provider.get_tracer(tracing.TRACER_NAME),
    )
    app = api.create_app(gateway, WORKFLOWS_FILE)
    with TestClient(app, raise_server_exceptions=False) as test_client:
        yield test_client
    provider.shutdown()


def workflow(app: TestClient, mode: str = "optimized", **headers: str):
    body = {"ticket_id": "T-02", "text": TICKET_TEXT, "mode": mode}
    return app.post("/analyze/workflow", json=body, headers=headers)


def span_id(span: ReadableSpan) -> int:
    return span.context.span_id


def parent_id(span: ReadableSpan) -> int | None:
    return span.parent.span_id if span.parent else None


def by_name(spans: list[ReadableSpan], name: str) -> list[ReadableSpan]:
    return sorted((s for s in spans if s.name == name), key=lambda s: s.start_time)


def dump(spans: list[ReadableSpan]) -> str:
    """Everything a span exports: name, attributes, status, events, resource, as JSON with
    non-ASCII text unescaped. `ReadableSpan.to_json()` escapes it (`\\u0421...`), so a
    Cyrillic ticket text would never be found in it and an absence check would pass
    vacuously; `test_s10_dump_finds_non_ascii_text_in_attributes_events_and_status` guards it."""
    return "\n".join(json.dumps(json.loads(s.to_json()), ensure_ascii=False) for s in spans)


# --- one trace per request ---------------------------------------------------


def test_t6_workflow_is_one_trace_root_steps_and_llm_spans(
    client: TestClient, exporter: InMemorySpanExporter
) -> None:
    """T6, §7.1, §10: a workflow request is one trace: a root span with app.request_id,
    the three steps as its children in order, an LLM span under classify and respond."""
    response = workflow(client, **{"X-Request-ID": "req-trace-1"})
    assert response.status_code == 200
    spans = list(exporter.get_finished_spans())
    assert len(spans) == 6
    assert len({s.context.trace_id for s in spans}) == 1

    [root] = [s for s in spans if s.parent is None]
    assert root.name == "POST /analyze/workflow"
    assert root.kind == SpanKind.SERVER
    assert root.attributes[tracing.REQUEST_ID_ATTR] == "req-trace-1"
    assert root.attributes["http.response.status_code"] == 200
    assert root.attributes[tracing.SPAN_KIND] == "CHAIN"

    steps = sorted((s for s in spans if parent_id(s) == span_id(root)), key=lambda s: s.start_time)
    assert [s.name for s in steps] == ["classify", "load_context", "respond"]
    assert all(s.attributes[tracing.SPAN_KIND] == "CHAIN" for s in steps)
    assert all(s.attributes["app.mode"] == "optimized" for s in steps)
    assert steps[1].attributes["app.context.records"] >= 0

    llm = by_name(spans, "llm.chat")
    assert [parent_id(s) for s in llm] == [span_id(steps[0]), span_id(steps[2])]
    assert all(s.kind == SpanKind.CLIENT for s in llm)


def test_s7_3_root_span_names_the_workflow_configuration_used(
    fake: HeaderRecordingGateway,
    keys_file: Path,  # noqa: F811 - the fixture imported from test_app
    exporter: InMemorySpanExporter,
    tmp_path: Path,
) -> None:
    """§7.3, T27: the root span of a workflow request carries `app.workflow_config`: the
    named mode, or the active release when the request names none; /analyze has none."""
    release = tmp_path / "app-release"
    release.write_text("models-only\n", encoding="utf-8")
    provider = tracing.tracer_provider()
    provider.add_span_processor(SimpleSpanProcessor(exporter))
    http = httpx2.Client(transport=httpx2.MockTransport(fake))
    gateway = Gateway(
        "http://gateway.test",
        keys_file,
        timeout_s=2.0,
        http_client=http,
        tracer=provider.get_tracer(tracing.TRACER_NAME),
    )
    app = api.create_app(gateway, WORKFLOWS_FILE, release_file=release)
    with TestClient(app, raise_server_exceptions=False) as client:
        body = {"ticket_id": "T-02", "text": TICKET_TEXT}
        assert client.post("/analyze/workflow", json=body).status_code == 200
        assert workflow(client, "context-only").status_code == 200
        assert client.post("/analyze", json=body).status_code == 200
    provider.shutdown()
    roots = sorted(
        (s for s in exporter.get_finished_spans() if s.parent is None), key=lambda s: s.start_time
    )
    assert [(s.name, s.attributes.get(api.WORKFLOW_CONFIG_ATTR)) for s in roots] == [
        ("POST /analyze/workflow", "models-only"),
        ("POST /analyze/workflow", "context-only"),
        ("POST /analyze", None),
    ]


def test_t6_llm_spans_carry_model_and_token_counts(
    client: TestClient, exporter: InMemorySpanExporter
) -> None:
    """T6, §10: each LLM span carries the OpenInference kind, model name, invocation
    parameters and the token counts of its own call; they add up to the response usage."""
    usage = workflow(client).json()["usage"]
    llm = by_name(list(exporter.get_finished_spans()), "llm.chat")
    assert [s.attributes["llm.model_name"] for s in llm] == ["support-fast", "support-smart"]
    assert all(s.attributes["openinference.span.kind"] == "LLM" for s in llm)
    assert all(
        json.loads(s.attributes["llm.invocation_parameters"]) == {"max_tokens": MAX_TOKENS}
        for s in llm
    )
    prompt = [s.attributes["llm.token_count.prompt"] for s in llm]
    completion = [s.attributes["llm.token_count.completion"] for s in llm]
    assert prompt[0] == 11 and completion == [7, 9]  # FakeGateway's usage per task
    assert sum(prompt) == usage["prompt_tokens"]
    assert sum(completion) == usage["completion_tokens"]
    assert [s.attributes["llm.token_count.total"] for s in llm] == [
        p + c for p, c in zip(prompt, completion, strict=True)
    ]
    assert all(s.attributes["app.client"] == "alpha" for s in llm)


def test_t6_llm_span_holds_the_prompt_and_the_answer(
    client: TestClient, fake: HeaderRecordingGateway, exporter: InMemorySpanExporter
) -> None:
    """§9 (TRACE_CONTENT=full, the default): an LLM span shows the messages sent and the
    answer, as OpenInference input and output messages."""
    workflow(client)
    classify = by_name(list(exporter.get_finished_spans()), "llm.chat")[0]
    attrs = classify.attributes
    assert attrs["llm.input_messages.0.message.role"] == "system"
    assert attrs["llm.input_messages.1.message.role"] == "user"
    assert attrs["input.value"] == attrs["llm.input_messages.1.message.content"]
    assert TICKET_TEXT in attrs["input.value"]
    assert attrs["input.value"] in fake.requests[0]["prompt"]
    assert json.loads(attrs["output.value"])["summary"] == MODEL_OUTPUT_MARK
    assert attrs["llm.output_messages.0.message.role"] == "assistant"


def test_t6_analyze_is_root_classify_and_one_llm_span(
    client: TestClient, exporter: InMemorySpanExporter
) -> None:
    """T6, §10: /analyze is one trace of root → classify → LLM span on the default model."""
    response = client.post("/analyze", json={"ticket_id": "T-02", "text": TICKET_TEXT})
    assert response.status_code == 200
    spans = list(exporter.get_finished_spans())
    names = {s.name: s for s in spans}
    assert sorted(names) == ["POST /analyze", "classify", "llm.chat"]
    assert parent_id(names["classify"]) == span_id(names["POST /analyze"])
    assert parent_id(names["llm.chat"]) == span_id(names["classify"])
    assert names["llm.chat"].attributes["llm.model_name"] == "support-smart"
    request_id = response.headers["x-request-id"]
    assert names["POST /analyze"].attributes[tracing.REQUEST_ID_ATTR] == request_id


def test_s10_each_request_is_its_own_trace_whatever_the_caller_sends(
    client: TestClient, exporter: InMemorySpanExporter
) -> None:
    """§7.1, §10: the root span starts a new trace; a caller's traceparent is not followed,
    so one request is exactly one trace found by its request ID."""
    caller = "00-11111111111111111111111111111111-2222222222222222-01"
    workflow(client, traceparent=caller)
    workflow(client)
    roots = [s for s in exporter.get_finished_spans() if s.parent is None]
    assert len(roots) == 2
    trace_ids = {format(s.context.trace_id, "032x") for s in roots}
    assert len(trace_ids) == 2
    assert "11111111111111111111111111111111" not in trace_ids


def test_s10_health_is_not_traced(client: TestClient, exporter: InMemorySpanExporter) -> None:
    """§10: the healthcheck route makes no span (it is called every few seconds)."""
    assert client.get("/health").status_code == 200
    assert exporter.get_finished_spans() == ()


def test_s10_project_of_the_spans_is_support_assistant(
    client: TestClient, exporter: InMemorySpanExporter
) -> None:
    """§8, §10: the app's spans belong to the Phoenix project `support-assistant`."""
    workflow(client)
    resources = {
        s.resource.attributes.get("openinference.project.name")
        for s in exporter.get_finished_spans()
    }
    assert resources == {"support-assistant"}


# --- traceparent to the gateway (V6) ----------------------------------------


def test_v6_traceparent_of_each_llm_span_goes_to_the_gateway(
    client: TestClient, fake: HeaderRecordingGateway, exporter: InMemorySpanExporter
) -> None:
    """V6, §10: every gateway call carries a W3C traceparent naming the app's trace and
    that call's LLM span, so the gateway's spans become its children."""
    workflow(client)
    llm = by_name(list(exporter.get_finished_spans()), "llm.chat")
    expected = [
        f"00-{s.context.trace_id:032x}-{s.context.span_id:016x}-{s.context.trace_flags:02x}"
        for s in llm
    ]
    assert all(s.context.trace_flags.sampled for s in llm)
    assert [h.get("traceparent") for h in fake.headers] == expected


# --- logs carry the trace ----------------------------------------------------


def test_s7_1_every_log_line_of_a_request_carries_its_trace_id(
    client: TestClient,
    exporter: InMemorySpanExporter,
    logs: LogCapture,  # noqa: F811 - the fixture imported from test_app
) -> None:
    """§7.1: the `trace_id` field of every log line of a request is its trace's ID."""
    workflow(client)
    [root] = [s for s in exporter.get_finished_spans() if s.parent is None]
    assert logs.lines
    assert {line["trace_id"] for line in logs.lines} == {f"{root.context.trace_id:032x}"}


# --- failures ---------------------------------------------------------------


def test_s10_upstream_failure_marks_the_llm_span_step_and_root(
    client: TestClient, fake: HeaderRecordingGateway, exporter: InMemorySpanExporter
) -> None:
    """§7.1, §10: a gateway refusal marks the LLM span (status and upstream type), its
    step and the root (502) as errors; no exception event, whose message could quote
    the prompt or the gateway's error text."""
    fake.handler = lambda request: gateway_error(503, "service_unavailable")
    assert workflow(client).status_code == 502
    spans = list(exporter.get_finished_spans())
    assert sorted(s.name for s in spans) == ["POST /analyze/workflow", "classify", "llm.chat"]
    names = {s.name: s for s in spans}
    llm = names["llm.chat"]
    assert llm.status.status_code == StatusCode.ERROR
    assert llm.attributes["app.upstream_status"] == 503
    assert llm.attributes["app.upstream_type"] == "service_unavailable"
    assert "llm.token_count.prompt" not in llm.attributes
    assert names["classify"].status.status_code == StatusCode.ERROR
    root = names["POST /analyze/workflow"]
    assert root.status.status_code == StatusCode.ERROR
    assert root.attributes["http.response.status_code"] == 502
    assert all(s.events == () for s in spans)
    assert all(TICKET_TEXT not in (s.status.description or "") for s in spans)
    assert "Gateway refused" not in dump(spans)


def test_s10_app_bug_marks_the_root_without_details(
    client: TestClient, exporter: InMemorySpanExporter, monkeypatch
) -> None:
    """§7.1, §10: an exception in the app is a 500 and an error root span named by the
    exception class only."""

    def broken(*args, **kwargs):
        raise RuntimeError(f"bug while handling {TICKET_TEXT}")

    monkeypatch.setattr(api, "run_workflow", broken)
    assert workflow(client).status_code == 500
    [root] = list(exporter.get_finished_spans())
    assert root.status.status_code == StatusCode.ERROR
    assert root.attributes["http.response.status_code"] == 500
    assert TICKET_TEXT not in dump([root])


# --- invariant 1 ------------------------------------------------------------


def test_inv1_spans_hold_no_virtual_key(
    client: TestClient, fake: HeaderRecordingGateway, exporter: InMemorySpanExporter
) -> None:
    """Invariant 1, §10: no virtual key, and no Authorization header, in any span the
    app exports, on success and on a refusal, for both clients."""
    workflow(client)
    workflow(client, "baseline")
    client.post("/analyze", json={"ticket_id": "T-02", "text": "x", "client": "beta"})
    fake.handler = lambda request: gateway_error(401, "auth_error")
    workflow(client)
    spans = list(exporter.get_finished_spans())
    assert len(spans) > 10
    text = dump(spans)
    assert {h["authorization"] for h in fake.headers} == {f"Bearer {v}" for v in KEYS.values()}
    for value in KEYS.values():
        assert value not in text
    assert "Bearer" not in text
    assert "authorization" not in text.lower()


# --- content policy: TRACE_CONTENT and X-Trace-Content (spec.md §9, D10, T14) -----


@pytest.fixture
def redacted_client(
    fake: HeaderRecordingGateway,
    keys_file: Path,  # noqa: F811 - the fixture imported from test_app
    exporter: InMemorySpanExporter,
) -> Iterator[TestClient]:
    """The app started with TRACE_CONTENT=redacted."""
    provider = tracing.tracer_provider()
    provider.add_span_processor(SimpleSpanProcessor(exporter))
    http = httpx2.Client(transport=httpx2.MockTransport(fake))
    gateway = Gateway(
        "http://gateway.test",
        keys_file,
        timeout_s=2.0,
        http_client=http,
        tracer=provider.get_tracer(tracing.TRACER_NAME),
    )
    app = api.create_app(gateway, WORKFLOWS_FILE, tracing.content_policy("redacted"))
    with TestClient(app, raise_server_exceptions=False) as test_client:
        yield test_client
    provider.shutdown()


CONTENT_KEYS = ("llm.input_messages", "llm.output_messages")


plain = dump  # kept for the callers below: the unescaped dump


def assert_redacted(spans: list[ReadableSpan]) -> None:
    """No prompt or answer text in any span; LLM spans keep only the placeholders and
    their model and token counts; steps keep the ticket id; the root names the policy."""
    text = plain(spans)
    assert TICKET_TEXT not in text and MODEL_OUTPUT_MARK not in text
    assert "BK-0000" not in text  # a fragment of the ticket text
    for span in by_name(spans, "llm.chat"):
        attrs = span.attributes
        assert attrs["input.value"] == tracing.REDACTED_VALUE
        assert attrs["output.value"] == tracing.REDACTED_VALUE
        assert not [k for k in attrs if k.startswith(CONTENT_KEYS)]
        assert attrs["llm.model_name"] and attrs["llm.token_count.prompt"] > 0
    [root] = [s for s in spans if s.parent is None]
    assert root.attributes[tracing.CONTENT_ATTR] == "redacted"
    steps = [s for s in spans if parent_id(s) == span_id(root)]
    assert {s.attributes["app.ticket_id"] for s in steps} == {"T-02"}


def test_t14_header_narrows_one_request_to_redacted(
    client: TestClient, fake: HeaderRecordingGateway, exporter: InMemorySpanExporter
) -> None:
    """T14, §9, D10: with the server on `full`, X-Trace-Content: redacted removes prompt
    and answer text from that request's spans and asks the gateway to redact its own
    (x-litellm-enable-message-redaction on every call); the answer itself is unchanged."""
    response = workflow(client, **{"X-Trace-Content": "redacted", "X-Request-ID": "rid-14"})
    assert response.status_code == 200
    assert response.json()["summary"] == MODEL_OUTPUT_MARK
    spans = list(exporter.get_finished_spans())
    assert_redacted(spans)
    [root] = [s for s in spans if s.parent is None]
    assert root.attributes[tracing.REQUEST_ID_ATTR] == "rid-14"
    assert [h.get(tracing.GATEWAY_REDACTION_HEADER) for h in fake.headers] == ["true", "true"]


def test_t14_full_is_the_default_and_sends_no_redaction_header(
    client: TestClient, fake: HeaderRecordingGateway, exporter: InMemorySpanExporter
) -> None:
    """§9: without the header the server's default `full` applies: the root names it and
    the gateway is not asked to redact; the next request is not affected by an earlier
    redacted one."""
    workflow(client, **{"X-Trace-Content": "redacted"})
    exporter.clear()
    fake.headers.clear()
    workflow(client)
    spans = list(exporter.get_finished_spans())
    [root] = [s for s in spans if s.parent is None]
    assert root.attributes[tracing.CONTENT_ATTR] == "full"
    assert TICKET_TEXT in plain(spans)
    assert [tracing.GATEWAY_REDACTION_HEADER in h for h in fake.headers] == [False, False]


@pytest.mark.parametrize("header", [None, "full", "FULL", "redacted"])
def test_t14_server_redacted_cannot_be_widened_by_the_caller(
    redacted_client: TestClient,
    fake: HeaderRecordingGateway,
    exporter: InMemorySpanExporter,
    header: str | None,
) -> None:
    """T14, §9: with TRACE_CONTENT=redacted every request is redacted, whatever the caller
    sends in X-Trace-Content, and the gateway is asked to redact every call."""
    headers = {} if header is None else {"X-Trace-Content": header}
    assert workflow(redacted_client, **headers).status_code == 200
    assert_redacted(list(exporter.get_finished_spans()))
    assert [h.get(tracing.GATEWAY_REDACTION_HEADER) for h in fake.headers] == ["true", "true"]


@pytest.mark.parametrize("header", ["redact", "none", "", "yes"])
def test_t14_unknown_header_value_fails_closed_to_redacted(
    client: TestClient, exporter: InMemorySpanExporter, header: str
) -> None:
    """§9: any X-Trace-Content value other than `full` narrows to redacted, so a typo
    never shows content the caller meant to hide."""
    assert workflow(client, **{"X-Trace-Content": header}).status_code == 200
    assert_redacted(list(exporter.get_finished_spans()))


def test_t14_failed_redacted_request_has_no_content_in_spans(
    client: TestClient, fake: HeaderRecordingGateway, exporter: InMemorySpanExporter
) -> None:
    """§9: a redacted request the gateway refuses still exports no prompt text."""
    fake.handler = lambda request: gateway_error(503, "service_unavailable")
    assert workflow(client, **{"X-Trace-Content": "redacted"}).status_code == 502
    spans = list(exporter.get_finished_spans())
    assert TICKET_TEXT not in plain(spans)
    [llm] = by_name(spans, "llm.chat")
    assert llm.attributes["input.value"] == tracing.REDACTED_VALUE


@pytest.mark.parametrize(
    ("setting", "policy"),
    [(None, "full"), ("", "full"), ("full", "full"), ("Redacted", "redacted")],
)
def test_s9_trace_content_setting_defaults_to_full(setting: str | None, policy: str) -> None:
    """§9: TRACE_CONTENT unset is `full`; the two values are accepted in any case."""
    assert tracing.content_policy(setting) == policy


@pytest.mark.parametrize("setting", ["redact", "off", "true"])
def test_s9_unknown_trace_content_setting_stops_the_app(
    setting: str, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """§9: a TRACE_CONTENT other than full or redacted is a configuration error at start,
    not a silent fallback."""
    monkeypatch.setenv("TRACE_CONTENT", setting)
    monkeypatch.setenv("LITELLM_BASE_URL", "http://gateway.test")
    monkeypatch.setenv("VIRTUAL_KEYS_FILE", str(tmp_path / "keys.env"))
    monkeypatch.delenv("OTEL_EXPORTER_OTLP_TRACES_ENDPOINT", raising=False)
    with pytest.raises(ValueError, match="TRACE_CONTENT"):
        api.app_from_env()


# --- added by the stage B tester --------------------------------------------------

ERROR_MARK = "ОШИБКА-ШЛЮЗА-ЦИТИРУЕТ-ПРОМПТ"


def test_s10_dump_finds_non_ascii_text_in_attributes_events_and_status(
    exporter: InMemorySpanExporter,
) -> None:
    """§9, T14 (guard of the guard): `dump` finds Cyrillic text in an attribute, an event
    and a status description. `ReadableSpan.to_json()` alone escapes non-ASCII, which made
    every `TICKET_TEXT not in dump(...)` assert vacuous."""
    provider = tracing.tracer_provider()
    provider.add_span_processor(SimpleSpanProcessor(exporter))
    with provider.get_tracer("t").start_as_current_span("s", attributes={"a": TICKET_TEXT}) as sp:
        sp.add_event("e", {"msg": "событие-" + MODEL_OUTPUT_MARK})
        sp.set_status(StatusCode.ERROR, "статус-" + ERROR_MARK)
    spans = list(exporter.get_finished_spans())
    assert "\\u" in spans[0].to_json()  # the escaping the old helper suffered from
    text = dump(spans)
    assert TICKET_TEXT in text and MODEL_OUTPUT_MARK in text and ERROR_MARK in text
    provider.shutdown()


@pytest.mark.parametrize("redacted", [False, True])
def test_s9_gateway_error_text_that_quotes_the_prompt_reaches_no_span_or_log(
    client: TestClient,
    fake: HeaderRecordingGateway,
    exporter: InMemorySpanExporter,
    logs: LogCapture,  # noqa: F811
    redacted: bool,
) -> None:
    """§9, §7.1, invariant 1, T14: the gateway's error message (here quoting the ticket and
    a marker) is in no span (attribute, status description, event) and no log line, in
    `full` as in `redacted`; in `redacted` the ticket text is nowhere at all."""
    fake.handler = lambda request: gateway_error(
        500, "internal_server_error", f"{ERROR_MARK}: {TICKET_TEXT}"
    )
    headers = {"X-Trace-Content": "redacted"} if redacted else {}
    response = workflow(client, **headers)
    assert response.status_code == 502
    spans = list(exporter.get_finished_spans())
    assert spans and all(s.events == () for s in spans)
    text = dump(spans) + logs.text + response.text
    assert ERROR_MARK not in text
    assert (TICKET_TEXT in dump(spans)) is (not redacted)  # the check is not vacuous in full
    if redacted:
        assert TICKET_TEXT not in text and "BK-0000" not in text


@pytest.mark.parametrize("header", ["redacted", " REDACTED ", "Redacted", "full, redacted", "ful"])
def test_t14_header_spellings_that_are_not_full_narrow_to_redacted(
    client: TestClient, exporter: InMemorySpanExporter, header: str
) -> None:
    """T14, §9: every value but `full` (any case, padding trimmed) narrows, including a
    comma list and a near miss."""
    assert workflow(client, **{"X-Trace-Content": header}).status_code == 200
    assert_redacted(list(exporter.get_finished_spans()))


@pytest.mark.parametrize("header", ["full", "FULL", " Full "])
def test_t14_header_full_in_any_case_keeps_the_server_default(
    client: TestClient, exporter: InMemorySpanExporter, header: str
) -> None:
    """§9: `full` in any case is the server default, content stays visible."""
    assert workflow(client, **{"X-Trace-Content": header}).status_code == 200
    spans = list(exporter.get_finished_spans())
    assert TICKET_TEXT in dump(spans)
    [root] = [s for s in spans if s.parent is None]
    assert root.attributes[tracing.CONTENT_ATTR] == "full"


@pytest.mark.parametrize("order", [("full", "redacted"), ("redacted", "full")])
def test_t14_repeated_header_one_redacted_means_redacted(
    client: TestClient, exporter: InMemorySpanExporter, order: tuple[str, str]
) -> None:
    """T14, §9 ("any value other than `full` means redacted"): when the header comes twice
    and one of the values asks for redaction, the request is redacted whichever is first
    (a proxy that adds its own header must not undo the caller's narrowing)."""
    headers = [("X-Trace-Content", v) for v in order]
    body = {"ticket_id": "T-02", "text": TICKET_TEXT, "mode": "optimized"}
    assert client.post("/analyze/workflow", json=body, headers=headers).status_code == 200
    assert_redacted(list(exporter.get_finished_spans()))


@pytest.mark.parametrize("server", ["full", "redacted"])
@pytest.mark.parametrize("requested", [None, "", "full", "FULL", " full ", "redacted", "x"])
def test_t14_request_policy_never_widens_the_server_policy(
    server: str, requested: str | None
) -> None:
    """T14, §9 (unit level): the effective policy is `redacted` if the server says so,
    whatever the header; on a `full` server it is `full` only for a missing or `full`
    header."""
    got = tracing.request_content_policy(server, requested)
    if server == "redacted":
        assert got == "redacted"
    else:
        wants_full = requested is None or requested.strip().lower() == "full"
        assert got == ("full" if wants_full else "redacted")


@pytest.mark.parametrize("path", ["/analyze", "/analyze/workflow"])
def test_t14_server_redacted_covers_both_endpoints_logs_and_gateway_headers(
    redacted_client: TestClient,
    fake: HeaderRecordingGateway,
    exporter: InMemorySpanExporter,
    logs: LogCapture,  # noqa: F811
    path: str,
) -> None:
    """T14, §9, FR-05: with TRACE_CONTENT=redacted the single-call endpoint and the
    workflow endpoint alike leave no ticket or model text in spans or logs, and each
    gateway call is marked for redaction, even for a caller asking for `full`."""
    body = {"ticket_id": "T-02", "text": TICKET_TEXT, "mode": "baseline"}
    response = redacted_client.post(path, json=body, headers={"X-Trace-Content": "full"})
    assert response.status_code == 200
    spans = list(exporter.get_finished_spans())
    assert_redacted_text = dump(spans) + logs.text
    assert TICKET_TEXT not in assert_redacted_text and MODEL_OUTPUT_MARK not in assert_redacted_text
    assert all(s.events == () for s in spans)
    assert fake.headers and all(
        h.get(tracing.GATEWAY_REDACTION_HEADER) == "true" for h in fake.headers
    )
    llm = by_name(spans, "llm.chat")
    assert llm and all(s.attributes["input.value"] == tracing.REDACTED_VALUE for s in llm)


def test_t14_app_from_env_applies_server_redacted_to_every_request(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, exporter: InMemorySpanExporter
) -> None:
    """§9, T14: `TRACE_CONTENT=redacted` in the environment reaches the app built by
    `app_from_env` (the way the container starts it): spans carry the placeholder and the
    root names `redacted`, although the caller sends `X-Trace-Content: full`."""
    keys = tmp_path / "keys.env"
    keys.write_text("".join(f"{k}={v}\n" for k, v in KEYS.items()), encoding="utf-8")
    monkeypatch.setenv("TRACE_CONTENT", "redacted")
    monkeypatch.setenv("LITELLM_BASE_URL", "http://127.0.0.1:9")  # nothing listens: 502
    monkeypatch.setenv("VIRTUAL_KEYS_FILE", str(keys))
    monkeypatch.setenv("LLM_TIMEOUT_S", "1")
    provider = tracing.tracer_provider()
    provider.add_span_processor(SimpleSpanProcessor(exporter))
    monkeypatch.setattr(tracing, "otlp_tracer_provider", lambda endpoint: provider)
    with TestClient(api.app_from_env(), raise_server_exceptions=False) as test_client:
        body = {"ticket_id": "T-02", "text": TICKET_TEXT}
        test_client.post("/analyze", json=body, headers={"X-Trace-Content": "full"})
    spans = list(exporter.get_finished_spans())
    [root] = [s for s in spans if s.parent is None]
    assert root.attributes[tracing.CONTENT_ATTR] == "redacted"
    [llm] = by_name(spans, "llm.chat")
    assert llm.attributes["input.value"] == tracing.REDACTED_VALUE
    assert TICKET_TEXT not in dump(spans)
    provider.shutdown()


def test_s10_caller_trace_context_headers_neither_join_nor_reach_the_gateway(
    client: TestClient, fake: HeaderRecordingGateway, exporter: InMemorySpanExporter
) -> None:
    """§10, §7.1: a caller's traceparent, tracestate and baggage cannot make the request
    a child of another trace: every span is in a new trace, the root has no parent, and
    the gateway gets the app's own trace id only (the app forwards no caller headers)."""
    caller_trace = "11111111111111111111111111111111"
    headers = {
        "traceparent": f"00-{caller_trace}-2222222222222222-01",
        "tracestate": "vendor=poison",
        "baggage": "app.request_id=victim",
        "X-Request-ID": "mine-1",
    }
    assert workflow(client, **headers).status_code == 200
    spans = list(exporter.get_finished_spans())
    assert {format(s.context.trace_id, "032x") for s in spans} != {caller_trace}
    assert all(format(s.context.trace_id, "032x") != caller_trace for s in spans)
    [root] = [s for s in spans if s.parent is None]
    assert root.attributes[tracing.REQUEST_ID_ATTR] == "mine-1"
    assert len({s.context.trace_id for s in spans}) == 1
    for sent in fake.headers:
        assert caller_trace not in sent["traceparent"]
        assert "tracestate" not in sent and "baggage" not in sent
    assert caller_trace not in dump(spans)
    assert "vendor=poison" not in dump(spans)
