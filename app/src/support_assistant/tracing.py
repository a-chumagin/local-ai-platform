"""Tracing of the assistant: OTLP/HTTP to Phoenix with OpenInference attributes
(spec.md §7.1, §10).

One trace per request: a root span with `app.request_id`, a span per workflow
step, and an LLM span per gateway call. The LLM span's context goes to the
gateway as a W3C `traceparent` header, so the gateway's own spans join the
same trace (§13 V6).

Spans never carry a virtual key or any other credential (invariant 1): the
key is read by the LLM client and is never passed here.

Content policy (spec.md §9, D10): `TRACE_CONTENT=full|redacted` is the
server's setting, `full` by default. A caller may narrow one request to
`redacted` with the `X-Trace-Content` header but can never widen it: the
effective policy is `redacted` if either says so. In `redacted` the LLM
spans hold no prompt or answer text (the OpenInference hide-inputs/outputs
convention: `input.value` and `output.value` are `__REDACTED__`, the message
lists are left out) and the gateway is asked to redact its own spans.
"""

from __future__ import annotations

import json
from collections.abc import Mapping, Sequence
from contextvars import ContextVar

from openinference.semconv.resource import ResourceAttributes
from openinference.semconv.trace import (
    MessageAttributes,
    OpenInferenceSpanKindValues,
    SpanAttributes,
)
from opentelemetry import trace
from opentelemetry.sdk.resources import Resource
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import BatchSpanProcessor, SpanExporter
from opentelemetry.trace.propagation.tracecontext import TraceContextTextMapPropagator

# The Phoenix project of the stand (spec.md §8); the gateway exports into it too.
PROJECT_NAME = "support-assistant"
TRACER_NAME = "support_assistant"
# Attribute of the root span that finds a request's trace (spec.md §7.1).
REQUEST_ID_ATTR = "app.request_id"
# Spans leave the app within half a second, so a trace is complete soon after
# the request; the SDK default is 5 s.
EXPORT_DELAY_MS = 500

SPAN_KIND = SpanAttributes.OPENINFERENCE_SPAN_KIND
CHAIN = OpenInferenceSpanKindValues.CHAIN.value
LLM = OpenInferenceSpanKindValues.LLM.value

_propagator = TraceContextTextMapPropagator()

# Content policies of spans (spec.md §9).
FULL = "full"
REDACTED = "redacted"
CONTENT_POLICIES = (FULL, REDACTED)
# Root span attribute naming the policy a request was traced with.
CONTENT_ATTR = "app.trace_content"
# Placeholder of hidden text, as OpenInference's hide-inputs/outputs settings write it.
REDACTED_VALUE = "__REDACTED__"
# Gateway request header that redacts the messages of the call in the gateway's
# callbacks, its spans included (spec.md §9, §13 V7).
GATEWAY_REDACTION_HEADER = "x-litellm-enable-message-redaction"

# Policy of the request being served; set by the API middleware.
content_policy_var: ContextVar[str] = ContextVar("trace_content", default=FULL)


def content_policy(setting: str | None) -> str:
    """The server's policy from `TRACE_CONTENT`: unset is `full`; any other value than
    the two policies is a configuration error, so the app does not start on a typo."""
    value = (setting or FULL).strip().lower()
    if value not in CONTENT_POLICIES:
        raise ValueError(f"TRACE_CONTENT must be one of {CONTENT_POLICIES}, got {setting!r}")
    return value


def request_content_policy(server: str, requested: str | None) -> str:
    """Effective policy of one request: the server's, narrowed to `redacted` when the
    caller asks for anything but `full`; a caller can never widen it."""
    if server == REDACTED:
        return REDACTED
    if requested is None or requested.strip().lower() == FULL:
        return FULL
    return REDACTED


def content_redacted() -> bool:
    return content_policy_var.get() == REDACTED


def tracer_provider(exporter: SpanExporter | None = None) -> TracerProvider:
    """The app's provider: spans of the `support-assistant` project, exported in
    batches to `exporter`; without one, spans are made and dropped."""
    resource = Resource.create(
        {"service.name": PROJECT_NAME, ResourceAttributes.PROJECT_NAME: PROJECT_NAME}
    )
    provider = TracerProvider(resource=resource)
    if exporter is not None:
        provider.add_span_processor(
            BatchSpanProcessor(exporter, schedule_delay_millis=EXPORT_DELAY_MS)
        )
    return provider


def otlp_tracer_provider(endpoint: str | None) -> TracerProvider:
    """Provider exporting OTLP/HTTP protobuf to `endpoint` (Phoenix's /v1/traces)."""
    if not endpoint:
        return tracer_provider()
    from opentelemetry.exporter.otlp.proto.http.trace_exporter import OTLPSpanExporter

    return tracer_provider(OTLPSpanExporter(endpoint=endpoint, timeout=5))


def traceparent_headers() -> dict[str, str]:
    """W3C trace context of the current span, as headers for the gateway call."""
    carrier: dict[str, str] = {}
    _propagator.inject(carrier)
    return carrier


def current_trace_id() -> str | None:
    """Hex trace ID of the current span, for log lines; None outside a trace."""
    context = trace.get_current_span().get_span_context()
    return format(context.trace_id, "032x") if context.is_valid else None


def llm_request_attributes(model: str, invocation: Mapping[str, object]) -> dict[str, object]:
    """OpenInference attributes of an LLM span known before the call."""
    return {
        SPAN_KIND: LLM,
        SpanAttributes.LLM_MODEL_NAME: model,
        SpanAttributes.LLM_INVOCATION_PARAMETERS: json.dumps(dict(invocation)),
    }


def llm_usage_attributes(prompt_tokens: int, completion_tokens: int) -> dict[str, object]:
    """Token counts of an answered call (OpenInference `llm.token_count.*`)."""
    return {
        SpanAttributes.LLM_TOKEN_COUNT_PROMPT: prompt_tokens,
        SpanAttributes.LLM_TOKEN_COUNT_COMPLETION: completion_tokens,
        SpanAttributes.LLM_TOKEN_COUNT_TOTAL: prompt_tokens + completion_tokens,
    }


def llm_input_attributes(
    messages: Sequence[Mapping[str, str]], redacted: bool = False
) -> dict[str, object]:
    """Prompt text of an LLM span: the messages sent and the last one as `input.value`.

    The only place the app puts prompt text into a span, so the content policy
    acts here (spec.md §9, TRACE_CONTENT): redacted, only the placeholder is left."""
    if redacted:
        return {SpanAttributes.INPUT_VALUE: REDACTED_VALUE}
    attributes: dict[str, object] = {}
    for index, message in enumerate(messages):
        prefix = f"{SpanAttributes.LLM_INPUT_MESSAGES}.{index}"
        attributes[f"{prefix}.{MessageAttributes.MESSAGE_ROLE}"] = message["role"]
        attributes[f"{prefix}.{MessageAttributes.MESSAGE_CONTENT}"] = message["content"]
    if messages:
        attributes[SpanAttributes.INPUT_VALUE] = messages[-1]["content"]
    return attributes


def llm_output_attributes(content: str, redacted: bool = False) -> dict[str, object]:
    """Answer text of an LLM span; the only place model output enters a span (§9).
    Redacted, only the placeholder is left."""
    if redacted:
        return {SpanAttributes.OUTPUT_VALUE: REDACTED_VALUE}
    prefix = f"{SpanAttributes.LLM_OUTPUT_MESSAGES}.0"
    return {
        SpanAttributes.OUTPUT_VALUE: content,
        f"{prefix}.{MessageAttributes.MESSAGE_ROLE}": "assistant",
        f"{prefix}.{MessageAttributes.MESSAGE_CONTENT}": content,
    }
