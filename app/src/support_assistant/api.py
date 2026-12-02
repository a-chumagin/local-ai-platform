"""HTTP API of the Synthetic Support Assistant (spec.md §7.1).

Run in the container with `uvicorn --factory support_assistant.api:app_from_env`.
Settings come from the environment: `LITELLM_BASE_URL` (the gateway),
`VIRTUAL_KEYS_FILE` (the keys file `make seed` writes), `APP_WORKFLOWS_FILE` (the
workflow configurations, spec.md §7.3), `APP_RELEASE_FILE` (the active release, §7.3),
`LLM_TIMEOUT_S`,
`OTEL_EXPORTER_OTLP_TRACES_ENDPOINT` (Phoenix's OTLP/HTTP receiver) and
`TRACE_CONTENT` (`full` or `redacted`, spec.md §9).
"""

from __future__ import annotations

import atexit
import logging
import os
import re
import time
import uuid
from pathlib import Path
from typing import Literal

from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from opentelemetry import trace
from opentelemetry.context import Context
from pydantic import BaseModel

from support_assistant import tracing
from support_assistant.llm import Gateway, MissingVirtualKey, RealProfileOff, UpstreamError
from support_assistant.logs import configure_logging, log_event, request_id_var
from support_assistant.workflow import (
    Result,
    Ticket,
    WorkflowConfigError,
    active_release,
    analyze,
    load_workflows,
    run_workflow,
)

REQUEST_ID_HEADER = "X-Request-ID"
# A caller may narrow one request's trace content to `redacted` (spec.md §9).
TRACE_CONTENT_HEADER = "X-Trace-Content"
# A caller's request ID is kept only if it looks like an identifier.
REQUEST_ID_RE = re.compile(r"^[A-Za-z0-9._:-]{1,128}$")
DEFAULT_KEYS_FILE = "/run/keys/virtual-keys.env"
DEFAULT_WORKFLOWS_FILE = "/run/config/app-workflows.yaml"
DEFAULT_RELEASE_FILE = "/run/config/app-release"
# Root span attribute naming the configuration a workflow request used (spec.md §7.3).
WORKFLOW_CONFIG_ATTR = "app.workflow_config"
# Above the gateway's worst case for one request, so the client gets the
# gateway's answer, not this timeout: up to 6 upstream calls of 5 s each
# (spec.md §6.4) plus LiteLLM's backoff per deployment of 1 s, 1 s and 2 s
# (the last one after the final try), each plus up to 0.75 s jitter:
# 30 + 2 x 5.25 = 40.5 s, measured 41 s. 50 s leaves a margin of about 9 s.
DEFAULT_LLM_TIMEOUT_S = 50.0
# What the caller of client `real` reads when the stand runs the offline profile (§8.3).
REAL_PROFILE_OFF_MESSAGE = (
    "Профиль real выключен: стенд запущен без реальной модели. "
    "Запустите make up PROFILE=real, чтобы обратиться к реальной LLM."
)


class AnalyzeRequest(BaseModel):
    ticket_id: str
    text: str
    model: str | None = None
    client: (
        Literal[
            "alpha",
            "beta",
            "cost-baseline",
            "cost-context",
            "cost-optimized",
            "cost-models",
            "real",
        ]
        | None
    ) = None


class WorkflowRequest(AnalyzeRequest):
    # A name of config/app-workflows.yaml (spec.md §7.3), checked against the file;
    # absent, the active release of `.app-release` is used.
    mode: str | None = None


def response_body(request_id: str, result: Result) -> dict[str, object]:
    return {
        "request_id": request_id,
        "category": result.classification.category,
        "priority": result.classification.priority,
        "summary": result.classification.summary,
        "suggested_reply": result.suggested_reply,
        "model": result.model,
        "usage": {
            "prompt_tokens": result.prompt_tokens,
            "completion_tokens": result.completion_tokens,
        },
        "cost_usd": result.cost_usd,
        "gateway": result.gateway,
    }


def error_response(status: int, request_id: str, type_: str, **fields: object) -> JSONResponse:
    """Error body with type and ids only: no message that could quote a prompt."""
    body = {"error": {"type": type_, **fields, "request_id": request_id}}
    return JSONResponse(body, status_code=status)


def create_app(
    gateway: Gateway,
    workflows_file: Path,
    trace_content: str = tracing.FULL,
    release_file: Path | None = None,
) -> FastAPI:
    """The app; `workflows_file` holds the workflow configurations and `release_file` the
    name of the active release (spec.md §7.3), `trace_content` is the server's content
    policy of spans (spec.md §9)."""
    app = FastAPI(title="support-assistant", docs_url=None, redoc_url=None, openapi_url=None)

    @app.middleware("http")
    async def request_context(request: Request, call_next):
        """Request ID in, out and in every log line; app bugs become a bare 500."""
        given = request.headers.get(REQUEST_ID_HEADER, "")
        request_id = given if REQUEST_ID_RE.match(given) else str(uuid.uuid4())
        token = request_id_var.set(request_id)
        # A repeated header is redacted if any of its values asks for it (spec.md §9).
        requested = request.headers.getlist(TRACE_CONTENT_HEADER) or [None]
        policies = {tracing.request_content_policy(trace_content, v) for v in requested}
        policy = tracing.REDACTED if tracing.REDACTED in policies else tracing.FULL
        policy_token = tracing.content_policy_var.set(policy)
        # The Compose healthcheck calls /health every few seconds: not logged, not traced.
        if request.url.path == "/health":
            response = await call_next(request)
            response.headers[REQUEST_ID_HEADER] = request_id
            tracing.content_policy_var.reset(policy_token)
            request_id_var.reset(token)
            return response
        started = time.perf_counter()
        # Root span of the request's trace (spec.md §7.1, §10). It always starts a new
        # trace: a caller's traceparent is not followed, so one request is one trace.
        with gateway.tracer.start_as_current_span(
            f"{request.method} {request.url.path}",
            context=Context(),
            kind=trace.SpanKind.SERVER,
            attributes={
                tracing.SPAN_KIND: tracing.CHAIN,
                tracing.REQUEST_ID_ATTR: request_id,
                tracing.CONTENT_ATTR: policy,
                "http.request.method": request.method,
                "url.path": request.url.path,
            },
            record_exception=False,
            set_status_on_exception=False,
        ) as span:
            try:
                response = await call_next(request)
            except Exception as exc:
                # The exception message may quote request data: log its class only.
                log_event("app_error", logging.ERROR, error=type(exc).__name__)
                response = error_response(500, request_id, "internal_error")
            response.headers[REQUEST_ID_HEADER] = request_id
            span.set_attribute("http.response.status_code", response.status_code)
            if response.status_code >= 500:
                span.set_status(trace.StatusCode.ERROR, f"HTTP {response.status_code}")
            log_event(
                "request",
                method=request.method,
                path=request.url.path,
                duration_ms=round((time.perf_counter() - started) * 1000, 1),
                status=response.status_code,
            )
        tracing.content_policy_var.reset(policy_token)
        request_id_var.reset(token)
        return response

    @app.exception_handler(UpstreamError)
    async def upstream_failed(request: Request, exc: UpstreamError) -> JSONResponse:
        """Gateway or provider failure, gateway refusal, unparseable answer → 502."""
        return error_response(
            502,
            request_id_var.get() or "",
            "upstream_error",
            upstream_status=exc.upstream_status,
            upstream_type=exc.upstream_type,
        )

    @app.exception_handler(MissingVirtualKey)
    async def no_virtual_key(request: Request, exc: MissingVirtualKey) -> JSONResponse:
        """The app's own setup is incomplete (no seeded key yet): an app error, not upstream."""
        log_event("missing_virtual_key", logging.ERROR, client=str(exc))
        return error_response(500, request_id_var.get() or "", "missing_virtual_key")

    @app.exception_handler(RealProfileOff)
    async def real_profile_off(request: Request, exc: RealProfileOff) -> JSONResponse:
        """Client `real` without REAL_APP_KEY: the offline profile runs. Refused as such,
        never served by another key or a mock (spec.md §8.3)."""
        log_event("real_profile_off", logging.WARNING, client=str(exc))
        return error_response(
            503, request_id_var.get() or "", "real_profile_off", message=REAL_PROFILE_OFF_MESSAGE
        )

    @app.exception_handler(WorkflowConfigError)
    async def bad_workflows(request: Request, exc: WorkflowConfigError) -> JSONResponse:
        """The workflow configuration file is unreadable: the app's own setup is broken."""
        log_event("workflow_config_error", logging.ERROR, error=str(exc))
        return error_response(500, request_id_var.get() or "", "workflow_config_error")

    @app.get("/health")
    def health() -> dict[str, str]:
        return {"status": "ok"}

    @app.post("/analyze")
    def post_analyze(body: AnalyzeRequest) -> dict[str, object]:
        request_id = request_id_var.get() or ""
        ticket = Ticket(body.ticket_id, body.text, body.client or "alpha")
        return response_body(request_id, analyze(gateway, ticket, body.model, request_id))

    @app.post("/analyze/workflow")
    def post_workflow(body: WorkflowRequest) -> dict[str, object]:
        request_id = request_id_var.get() or ""
        # The root span of the request is the current span here (the steps are its
        # children); it names the configuration actually used (spec.md §7.3).
        root = trace.get_current_span()
        configs = load_workflows(workflows_file)
        mode = body.mode if body.mode is not None else active_release(release_file, configs)
        config = configs.get(mode)
        if config is None and body.mode is None:
            # The fallback configuration itself is missing: the app's setup is broken.
            raise WorkflowConfigError(f"no workflow {mode!r}")
        if config is None:
            # An unknown name is the caller's mistake: 422 like any invalid body (§7.3).
            raise RequestValidationError(
                [
                    {
                        "type": "enum",
                        "loc": ("body", "mode"),
                        "msg": f"Input should be one of {', '.join(configs)}",
                        "input": body.mode,
                    }
                ]
            )
        root.set_attribute(WORKFLOW_CONFIG_ATTR, config.name)
        ticket = Ticket(body.ticket_id, body.text, body.client or "alpha")
        result = run_workflow(gateway, ticket, config, request_id)
        return {**response_body(request_id, result), "release": config.name}

    return app


def app_from_env() -> FastAPI:
    configure_logging()
    # Fails on a value other than full or redacted: the app does not start on a typo.
    trace_content = tracing.content_policy(os.environ.get("TRACE_CONTENT"))
    # Phoenix's OTLP/HTTP receiver (spec.md §10); unset, spans are made and dropped.
    provider = tracing.otlp_tracer_provider(os.environ.get("OTEL_EXPORTER_OTLP_TRACES_ENDPOINT"))
    # Spans still in the batch leave before the process exits.
    atexit.register(provider.shutdown)
    gateway = Gateway(
        base_url=os.environ["LITELLM_BASE_URL"],
        keys_file=Path(os.environ.get("VIRTUAL_KEYS_FILE", DEFAULT_KEYS_FILE)),
        timeout_s=float(os.environ.get("LLM_TIMEOUT_S", DEFAULT_LLM_TIMEOUT_S)),
        tracer=provider.get_tracer(tracing.TRACER_NAME),
    )
    workflows_file = Path(os.environ.get("APP_WORKFLOWS_FILE", DEFAULT_WORKFLOWS_FILE))
    release_file = Path(os.environ.get("APP_RELEASE_FILE", DEFAULT_RELEASE_FILE))
    return create_app(gateway, workflows_file, trace_content, release_file)
