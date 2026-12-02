"""The app's only way to an LLM: the gateway with a virtual key (invariant 1).

The app knows the gateway URL and the virtual keys, nothing else: no
provider, no prices, no retry policy (spec.md §2). Cost comes from the
gateway's `x-litellm-response-cost` header (S6); the openai client never
retries (S8), all retries and fallbacks live in the gateway.
"""

from __future__ import annotations

import logging
import time
from dataclasses import dataclass, field
from pathlib import Path

import httpx2
import openai
from openai._legacy_response import LegacyAPIResponse
from openai.types.chat import ChatCompletion
from opentelemetry import trace

from support_assistant import tracing
from support_assistant.logs import log_event

# `client` of the request body -> variable in the virtual keys file (spec.md §5, §7.1).
# The cost-* clients are the D09/D14 workflow configurations, each on its own key (§5).
KEY_NAMES = {
    "alpha": "ALPHA_KEY",
    "beta": "BETA_KEY",
    "cost-baseline": "COST_BASELINE_KEY",
    "cost-context": "COST_CONTEXT_KEY",
    "cost-optimized": "COST_OPTIMIZED_KEY",
    "cost-models": "COST_MODELS_KEY",
    # The real profile's client (spec.md §8.3): key real-app, issued by seed only when the
    # gateway serves support-real (`make up PROFILE=real`).
    "real": "REAL_APP_KEY",
}
# Clients whose key exists only in the real profile: without it the request is refused
# as `real_profile_off`, never sent with another client's key to a mock (spec.md §8.3).
REAL_PROFILE_CLIENTS = frozenset({"real"})
COST_HEADER = "x-litellm-response-cost"
# The gateway's routing headers the app echoes in its response (spec.md §7.1, `gateway`):
# response field -> header. The app copies them; it knows nothing of deployments, retry
# or fallback settings.
ROUTING_HEADERS = {
    "model_group": "x-litellm-model-group",
    "attempted_retries": "x-litellm-attempted-retries",
    "attempted_fallbacks": "x-litellm-attempted-fallbacks",
}
# Upper bound of an answer. The gateway reserves budget for a request's
# worst-case cost before the call (input plus max output tokens; 16 384
# output tokens when the request names none) and releases the reservation
# only after the answer, so without a bound one premium call holds the whole
# remaining key budget and the next call of the same workflow is refused.
MAX_TOKENS = 1024


@dataclass(frozen=True)
class Completion:
    """One answer of the gateway: content plus what it cost."""

    model: str
    content: str
    prompt_tokens: int
    completion_tokens: int
    cost_usd: float | None
    # The gateway's routing headers as it sent them, None when absent (§7.1).
    routing: dict[str, str | None] = field(default_factory=dict)


class UpstreamError(Exception):
    """The gateway or the provider behind it failed or refused (spec.md §7.1).

    Holds only the status and the error type, never the gateway's message,
    which may quote the prompt.
    """

    def __init__(self, upstream_status: int | None, upstream_type: str) -> None:
        super().__init__(f"upstream {upstream_status} {upstream_type}")
        self.upstream_status = upstream_status
        self.upstream_type = upstream_type


class MissingVirtualKey(Exception):  # noqa: N818 - a state, not a failure of the call
    """The keys file has no virtual key for this client (seed has not run yet)."""


class RealProfileOff(Exception):  # noqa: N818 - a state of the stand, not a failure
    """A real-profile client was asked for while its key is absent: the stand runs the
    offline profile (spec.md §8.3)."""


def read_virtual_keys(path: Path) -> dict[str, str]:
    """KEY=VALUE lines of the keys file written by `make seed`.

    Read on every call: `make reset` issues new keys and the app picks them
    up without a restart.
    """
    if not path.is_file():
        return {}
    keys: dict[str, str] = {}
    for line in path.read_text(encoding="utf-8").splitlines():
        name, sep, value = line.strip().partition("=")
        if sep and not name.startswith("#"):
            keys[name.strip()] = value.strip()
    return keys


def parse_cost(value: str | None) -> float | None:
    try:
        return float(value) if value is not None else None
    except ValueError:
        return None


class Gateway:
    """Chat completions through the gateway, one call per method call."""

    def __init__(
        self,
        base_url: str,
        keys_file: Path,
        timeout_s: float,
        http_client: httpx2.Client | None = None,
        tracer: trace.Tracer | None = None,
    ) -> None:
        self.base_url = base_url.rstrip("/") + "/v1"
        self.keys_file = keys_file
        self.timeout_s = timeout_s
        # Unit tests pass a client whose transport stands in for the gateway (S10).
        self.http_client = http_client or httpx2.Client(timeout=timeout_s)
        # Spans of the request, its workflow steps and its gateway calls (spec.md §10).
        self.tracer = tracer or trace.NoOpTracer()

    def virtual_key(self, client: str) -> str:
        key = read_virtual_keys(self.keys_file).get(KEY_NAMES[client])
        if not key:
            if client in REAL_PROFILE_CLIENTS:
                raise RealProfileOff(client)
            raise MissingVirtualKey(client)
        return key

    def complete(
        self, *, client: str, model: str, messages: list[dict[str, str]], request_id: str
    ) -> Completion:
        """One chat completion inside its own LLM span (spec.md §10)."""
        with self.tracer.start_as_current_span(
            "llm.chat",
            kind=trace.SpanKind.CLIENT,
            attributes={
                **tracing.llm_request_attributes(model, {"max_tokens": MAX_TOKENS}),
                "app.client": client,
            },
            record_exception=False,  # an exception message may quote the prompt
            set_status_on_exception=False,
        ) as span:
            redacted = tracing.content_redacted()
            span.set_attributes(tracing.llm_input_attributes(messages, redacted))
            try:
                completion = self._complete(client, model, messages, request_id)
            except UpstreamError as exc:
                span.set_attributes(
                    {
                        "app.upstream_status": exc.upstream_status or 0,
                        "app.upstream_type": exc.upstream_type,
                    }
                )
                span.set_status(trace.StatusCode.ERROR, f"upstream_error {exc.upstream_type}")
                raise
            span.set_attributes(
                tracing.llm_usage_attributes(completion.prompt_tokens, completion.completion_tokens)
            )
            span.set_attributes(tracing.llm_output_attributes(completion.content, redacted))
            return completion

    def _complete(
        self, client: str, model: str, messages: list[dict[str, str]], request_id: str
    ) -> Completion:
        api = openai.OpenAI(
            api_key=self.virtual_key(client),
            base_url=self.base_url,
            max_retries=0,  # S8: retries belong to the gateway only
            timeout=self.timeout_s,
            http_client=self.http_client,
        )
        started = time.perf_counter()
        status: int | None = None
        error_type: str | None = None
        headers = {"X-Request-ID": request_id, **tracing.traceparent_headers()}
        if tracing.content_redacted():
            # The gateway's spans of this call carry no messages either (spec.md §9, V7).
            headers[tracing.GATEWAY_REDACTION_HEADER] = "true"
        try:
            raw = api.chat.completions.with_raw_response.create(
                model=model,
                messages=messages,
                max_tokens=MAX_TOKENS,
                # The request ID goes in the request metadata (spec.md §7.1); the
                # gateway's spans show it as `metadata.requester_metadata.request_id`.
                extra_body={"metadata": {"request_id": request_id}},
                # traceparent of the LLM span: the gateway's spans join this trace (V6).
                extra_headers=headers,
            )
            status = raw.status_code
            return read_completion(raw, model)
        except UpstreamError as exc:
            error_type = exc.upstream_type
            raise
        except openai.APIStatusError as exc:
            status, error_type = exc.status_code, exc.type or "unknown"
            raise UpstreamError(status, error_type) from None
        except openai.APITimeoutError:
            error_type = "timeout"
            raise UpstreamError(None, error_type) from None
        except openai.APIConnectionError:
            error_type = "connection_error"
            raise UpstreamError(None, error_type) from None
        finally:
            log_event(
                "llm_call",
                logging.INFO if error_type is None else logging.WARNING,
                model=model,
                client=client,
                duration_ms=round((time.perf_counter() - started) * 1000, 1),
                status=status,
                upstream_type=error_type,
            )


def read_completion(raw: LegacyAPIResponse[ChatCompletion], model: str) -> Completion:
    """Content, usage and cost of a 200 answer; a malformed answer is `bad_output`."""
    try:
        completion = raw.parse()
        content = completion.choices[0].message.content
        prompt_tokens = completion.usage.prompt_tokens
        completion_tokens = completion.usage.completion_tokens
    except (AttributeError, IndexError, TypeError, ValueError, openai.APIError):
        raise UpstreamError(raw.status_code, "bad_output") from None
    if not (
        isinstance(content, str)
        and isinstance(prompt_tokens, int)
        and isinstance(completion_tokens, int)
    ):
        raise UpstreamError(raw.status_code, "bad_output")
    return Completion(
        model=model,
        content=content,
        prompt_tokens=prompt_tokens,
        completion_tokens=completion_tokens,
        cost_usd=parse_cost(raw.headers.get(COST_HEADER)),
        routing={name: raw.headers.get(header) for name, header in ROUTING_HEADERS.items()},
    )
