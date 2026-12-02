"""What the assistant does with a ticket (spec.md §7.1).

`analyze` is one LLM call: classify. `run_workflow` is three steps,
classify → load customer context → respond, each a separate function so
that tracing (plan.md step 5) can wrap every step in its own span.

Prompts start with the header lines the provider side reads
(`task: classify|respond`, `ticket_id: T-NN`, spec.md §6.2).
"""

from __future__ import annotations

import json
import logging
import re
import time
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path

import yaml
from opentelemetry.trace import Span, StatusCode

from support_assistant import tracing
from support_assistant.context import customer_history
from support_assistant.llm import ROUTING_HEADERS, Completion, Gateway, UpstreamError
from support_assistant.logs import log_event

CATEGORIES = ("booking", "payment", "account", "technical")
PRIORITIES = ("high", "medium", "low")
# /analyze without a model: one every demo key may use (spec.md §5).
DEFAULT_MODEL = "support-smart"
# Fields of the response's `gateway` object (spec.md §7.1).
ROUTING_FIELDS = tuple(ROUTING_HEADERS)
# Context policies of a workflow configuration (spec.md §7.3): the customer's whole
# history, or only the records of the category classify returned.
CONTEXT_POLICIES = ("full", "category")
# A whole answer wrapped in one Markdown code fence, ```json or bare ```, as a real model
# often sends it (spec.md §8.3); text around the fence is not unwrapped.
FENCE_RE = re.compile(r"\A\s*```(?:json)?[ \t]*\n(.*?)\n?[ \t]*```\s*\Z", re.S | re.I)


class WorkflowConfigError(Exception):
    """The workflow configuration file is missing or malformed: an app error, not the
    caller's."""


@dataclass(frozen=True)
class WorkflowConfig:
    """One named workflow configuration (spec.md §7.3)."""

    name: str
    classify_model: str
    respond_model: str
    context: str


def load_workflows(path: Path) -> dict[str, WorkflowConfig]:
    """The configurations of `config/app-workflows.yaml`, read anew on every call so an
    edit takes effect without a restart (spec.md §7.3)."""
    try:
        data = yaml.safe_load(path.read_text(encoding="utf-8"))
    except (OSError, yaml.YAMLError) as exc:
        raise WorkflowConfigError(type(exc).__name__) from None
    entries = data.get("workflows") if isinstance(data, dict) else None
    if not isinstance(entries, dict) or not entries:
        raise WorkflowConfigError("no workflows")
    configs: dict[str, WorkflowConfig] = {}
    for name, entry in entries.items():
        if not isinstance(entry, dict):
            raise WorkflowConfigError(f"workflow {name!r} is not a mapping")
        fields = {k: entry.get(k) for k in ("classify_model", "respond_model", "context")}
        if (
            set(entry) != set(fields)
            or not all(isinstance(v, str) and v for v in fields.values())
            or fields["context"] not in CONTEXT_POLICIES
        ):
            raise WorkflowConfigError(f"workflow {name!r} is malformed")
        configs[str(name)] = WorkflowConfig(str(name), **fields)
    return configs


# The configuration used when a workflow request names none and the active release is
# absent or unknown (spec.md §7.3).
DEFAULT_RELEASE = "baseline"
# Configurations that are never a release: `real` belongs to the real profile (spec.md
# §8.3) and runs only when a request names it as `mode`; in `.app-release` it is unknown.
NOT_RELEASES = frozenset({"real"})


def active_release(path: Path | None, configs: dict[str, WorkflowConfig]) -> str:
    """The active release (spec.md §7.3): the name in `.app-release`, read anew on every
    request; absent, empty, not a name of `configs` or one of NOT_RELEASES → `baseline`,
    logged."""
    try:
        name = path.read_text(encoding="utf-8").strip() if path is not None else ""
    except OSError:
        name = ""
    if name in configs and name not in NOT_RELEASES:
        return name
    reason = "absent" if not name else "unknown"
    log_event("app_release_fallback", logging.WARNING, release=DEFAULT_RELEASE, reason=reason)
    return DEFAULT_RELEASE


@dataclass(frozen=True)
class Ticket:
    ticket_id: str
    text: str
    client: str


@dataclass(frozen=True)
class Classification:
    category: str
    priority: str
    summary: str


@dataclass
class Result:
    """The answer of /analyze and /analyze/workflow; usage and cost summed over the calls."""

    classification: Classification
    suggested_reply: str | None
    model: str
    calls: list[Completion] = field(default_factory=list)

    @property
    def prompt_tokens(self) -> int:
        return sum(c.prompt_tokens for c in self.calls)

    @property
    def completion_tokens(self) -> int:
        return sum(c.completion_tokens for c in self.calls)

    @property
    def cost_usd(self) -> float | None:
        """Sum of the gateway's per-call costs; unknown if any call had no cost header."""
        costs = [c.cost_usd for c in self.calls]
        return None if any(c is None for c in costs) else sum(costs)

    @property
    def gateway(self) -> dict[str, str | None]:
        """Routing headers of the last gateway call (spec.md §7.1), null when absent."""
        routing = self.calls[-1].routing if self.calls else {}
        return {name: routing.get(name) for name in ROUTING_FIELDS}


# --- prompts --------------------------------------------------------------


def classify_messages(ticket: Ticket) -> list[dict[str, str]]:
    instructions = (
        "Ты — ассистент службы поддержки туристического сервиса. "
        "Определи категорию и приоритет обращения и кратко его перескажи. "
        f"Категории: {', '.join(CATEGORIES)}. Приоритеты: {', '.join(PRIORITIES)}. "
        'Ответь только JSON: {"category": ..., "priority": ..., "summary": ...}.'
    )
    prompt = f"task: classify\nticket_id: {ticket.ticket_id}\n\nОбращение клиента:\n{ticket.text}"
    return [{"role": "system", "content": instructions}, {"role": "user", "content": prompt}]


def respond_messages(
    ticket: Ticket, classification: Classification, history: list[dict[str, str]]
) -> list[dict[str, str]]:
    instructions = (
        "Ты — ассистент службы поддержки туристического сервиса. "
        "Предложи короткий вежливый ответ клиенту с учётом его истории обращений. "
        'Ответь только JSON: {"suggested_reply": ...}.'
    )
    records = "\n".join(f"- {r['date']} [{r['category']}] {r['note']}" for r in history)
    prompt = (
        f"task: respond\nticket_id: {ticket.ticket_id}\n"
        f"category: {classification.category}\npriority: {classification.priority}\n\n"
        f"История клиента:\n{records or '- нет записей'}\n\n"
        f"Обращение клиента:\n{ticket.text}"
    )
    return [{"role": "system", "content": instructions}, {"role": "user", "content": prompt}]


def parse_answer(completion: Completion) -> dict[str, object]:
    """The model's JSON object, also when the whole answer is one ```json fence (§8.3);
    anything else is `bad_output` (spec.md §7.1)."""
    fenced = FENCE_RE.match(completion.content)
    try:
        answer = json.loads(fenced.group(1) if fenced else completion.content)
    except ValueError:
        raise UpstreamError(200, "bad_output") from None
    if not isinstance(answer, dict):
        raise UpstreamError(200, "bad_output")
    return answer


# --- steps ----------------------------------------------------------------


def classify(
    gateway: Gateway, ticket: Ticket, model: str, request_id: str
) -> tuple[Classification, Completion]:
    completion = gateway.complete(
        client=ticket.client,
        model=model,
        messages=classify_messages(ticket),
        request_id=request_id,
    )
    answer = parse_answer(completion)
    category, priority, summary = (answer.get(k) for k in ("category", "priority", "summary"))
    if category not in CATEGORIES or priority not in PRIORITIES or not isinstance(summary, str):
        raise UpstreamError(200, "bad_output")
    return Classification(category, priority, summary), completion


def load_customer_context(ticket: Ticket, category: str | None) -> list[dict[str, str]]:
    """Synthetic history of the ticket's customer: all records, or one category's."""
    return customer_history(ticket.ticket_id, category)


def respond(
    gateway: Gateway,
    ticket: Ticket,
    classification: Classification,
    history: list[dict[str, str]],
    model: str,
    request_id: str,
) -> tuple[str, Completion]:
    completion = gateway.complete(
        client=ticket.client,
        model=model,
        messages=respond_messages(ticket, classification, history),
        request_id=request_id,
    )
    reply = parse_answer(completion).get("suggested_reply")
    if not isinstance(reply, str):
        raise UpstreamError(200, "bad_output")
    return reply, completion


# --- operations -----------------------------------------------------------


def _step_done(step: str, started: float, **fields: object) -> None:
    duration_ms = round((time.perf_counter() - started) * 1000, 1)
    log_event("workflow_step", step=step, duration_ms=duration_ms, status="ok", **fields)


@contextmanager
def _step_span(gateway: Gateway, step: str, **attributes: str | int) -> Iterator[Span]:
    """A span per workflow step (spec.md §10); ids and numbers only, no ticket text,
    whatever the content policy (§9).
    A failed step is marked by its error type; the exception message may quote the
    prompt and is not recorded."""
    with gateway.tracer.start_as_current_span(
        step,
        attributes={tracing.SPAN_KIND: tracing.CHAIN, "app.step": step, **attributes},
        record_exception=False,
        set_status_on_exception=False,
    ) as span:
        try:
            yield span
        except UpstreamError as exc:
            span.set_status(StatusCode.ERROR, f"upstream_error {exc.upstream_type}")
            raise
        except Exception as exc:
            span.set_status(StatusCode.ERROR, type(exc).__name__)
            raise


def analyze(gateway: Gateway, ticket: Ticket, model: str | None, request_id: str) -> Result:
    """POST /analyze: one classify call."""
    model = model or DEFAULT_MODEL
    with _step_span(gateway, "classify", **{"app.ticket_id": ticket.ticket_id, "app.model": model}):
        classification, call = classify(gateway, ticket, model, request_id)
    return Result(classification, None, call.model, [call])


def run_workflow(
    gateway: Gateway, ticket: Ticket, config: WorkflowConfig, request_id: str
) -> Result:
    """POST /analyze/workflow: classify → load context → respond, on the models and with
    the context of one workflow configuration (spec.md §7.3).

    `baseline` sends the customer's whole history to the premium model;
    `optimized` classifies on the fast model and sends only the records of
    the ticket's category to the smart model.
    """
    classify_model, respond_model = config.classify_model, config.respond_model

    started = time.perf_counter()
    ids = {"app.ticket_id": ticket.ticket_id, "app.mode": config.name}
    with _step_span(gateway, "classify", **ids, **{"app.model": classify_model}):
        classification, classify_call = classify(gateway, ticket, classify_model, request_id)
    _step_done("classify", started, model=classify_model)

    started = time.perf_counter()
    with _step_span(gateway, "load_context", **ids) as span:
        category = classification.category if config.context == "category" else None
        history = load_customer_context(ticket, category)
        span.set_attribute("app.context.records", len(history))
    _step_done("load_context", started, records=len(history))

    started = time.perf_counter()
    with _step_span(gateway, "respond", **ids, **{"app.model": respond_model}):
        reply, respond_call = respond(
            gateway, ticket, classification, history, respond_model, request_id
        )
    _step_done("respond", started, model=respond_model)

    return Result(classification, reply, respond_model, [classify_call, respond_call])
