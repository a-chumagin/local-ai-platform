"""D01 happy path: one request through app → gateway → mock (PRD §5, FR-01, FR-02).

One `/analyze` and one `/analyze/workflow` (mode `optimized`) as team-alpha.
The result holds what the app returned and the mock's request counters;
`check` compares them with the fixture labels and the test prices of
spec.md §6.1.
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

from scenarios import common, stand
from scenarios import frames as fr
from scenarios.common import Failure, Result

ID = "D01"
TITLE = "Happy path: запрос проходит через gateway"
GOAL = (
    "Приложение обращается к LLM только через gateway с виртуальным ключом; "
    "gateway считает токены и стоимость, ответ приходит от mock-провайдера."
)
STEPS = (
    "Сброс режима mock-провайдера в ok; ключи демо-команд на месте (seed).",
    "POST /analyze: обращение T-01 от team-alpha, модель по умолчанию support-smart.",
    "POST /analyze/workflow в режиме optimized: classify на support-fast, "
    "контекст клиента, respond на support-smart.",
    "Счётчики запросов mock-провайдера до и после каждого вызова; trace каждого запроса "
    "читаем из Phoenix по request ID.",
)
EXPECTATIONS = {
    "analyze": "/analyze отвечает 200: категория и приоритет совпадают с разметкой T-01, "
    "модель support-smart",
    "analyze_cost": "стоимость /analyze = токены × тестовые цены support-smart (точность 1e-9)",
    "workflow": "/analyze/workflow отвечает 200: та же разметка, есть предложенный ответ, "
    "модель ответа support-smart",
    "workflow_cost": "стоимость workflow лежит между ценой всех токенов по support-fast "
    "и по support-smart",
    "request_id": "у каждого ответа свой request ID, он же в заголовке X-Request-ID",
    "mock": "до mock-провайдера дошли ровно 1 + 2 вызова (primary)",
}
HOW_TO_READ = (
    "Категория и приоритет — ответ mock-провайдера, прошедший через gateway и приложение.",
    "Токены — synthetic usage провайдера; стоимость посчитал gateway по тестовым ценам "
    "(заголовок x-litellm-response-cost), приложение цен не знает.",
    "По request ID запрос находится в логах приложения (make logs-app).",
)
TICKET = "T-01"
CLIENT = "alpha"
ANALYZE_MODEL = "support-smart"
# Models of the optimized workflow: classify, respond (spec.md §7.1).
WORKFLOW_MODELS = ("support-fast", "support-smart")
UUID_RE = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$")


def setup() -> None:
    common.ensure_seed()


IMITATION = None
ACTS = (
    common.Act(
        name="1 · Классификация (/analyze)",
        question="Через какие компоненты пройдёт одно обращение, сколько раз шлюз вызовет "
        "провайдера и какие следы останутся?",
        ticket=TICKET,
        keys=("analyze", "mock_requests", "traces"),
        team="team-alpha (ключ alpha-app)",
        model=ANALYZE_MODEL,
        call="POST /analyze",
        wait="ожидание trace в Phoenix (до 15 с)",
    ),
    common.Act(
        name="2 · Полный ответ (workflow)",
        question="Теперь нужен черновик ответа клиенту. Сколько вызовов модели понадобится "
        "и на каких моделях?",
        ticket=TICKET,
        keys=("workflow", "mock_requests", "traces"),
        team="team-alpha (ключ alpha-app)",
        model=" + ".join(WORKFLOW_MODELS) + " (optimized)",
        call="POST /analyze/workflow (optimized)",
        wait="ожидание trace в Phoenix (до 15 с)",
    ),
)
# Span attributes D01 reads from a trace: the step, the model and tokens of a call, the
# number of context records the app loaded (spec.md §7.1, §10).
SPAN_FIELDS = {
    "step": "app.step",
    "model": "llm.model_name",
    "prompt_tokens": "llm.token_count.prompt",
    "completion_tokens": "llm.token_count.completion",
    "records": "app.context.records",
}


def run_act(k: int, state: Result) -> Result:
    """Act 1: one /analyze; act 2: one optimized workflow. Each records the mock's
    counters after it and reads its trace back from Phoenix."""
    ticket = common.fixture(TICKET)
    body = {"ticket_id": TICKET, "text": ticket["text"], "client": CLIENT}
    name, path, extra, spans = (
        ("analyze", "/analyze", {}, stand.ANALYZE_TRACE_SPANS)
        if k == 0
        else ("workflow", "/analyze/workflow", {"mode": "optimized"}, stand.WORKFLOW_TRACE_SPANS)
    )
    with common.connect() as s:
        if k == 0:
            state["mock_requests"] = [s.mock_requests()]
        state[name] = s.app_post(path, {**body, **extra})
        state["mock_requests"].append(s.mock_requests())
    state.setdefault("traces", {})[name] = _trace(state[name], spans)
    return common.act_result(ACTS, k, state)


def _trace(call: Result, min_spans: int) -> Result:
    """The request's trace as Phoenix shows it: id, link and its spans in tree order with
    the attributes the map draws (no durations: they differ between runs)."""
    request_id = fr.body_of(call).get("request_id")
    phoenix = stand.connect_phoenix()
    try:
        trace_id, spans = (
            phoenix.wait_for_trace(request_id, min_spans) if request_id else (None, [])
        )
        trace_url = phoenix.trace_url(trace_id) if trace_id else None
    finally:
        phoenix.close()
    return {
        "trace_id": trace_id,
        "trace_url": trace_url,
        "spans": [_span_view(depth, span) for depth, span in common.span_tree(spans)],
    }


def _span_view(depth: int, span: dict) -> dict:
    attributes = span.get("attributes") or {}
    return {
        "name": span["name"],
        "depth": depth,
        **{field: attributes.get(name) for field, name in SPAN_FIELDS.items()},
    }


def run() -> Result:
    return common.run_acts(run_act, len(ACTS))


def frames(act: Result) -> list[fr.Frame]:
    """Act 1: the /analyze request hop by hop; act 2: the workflow, call by call (spec.md
    §8.1, order of frames). Values come from the app's answer, the mock's counters and
    the trace read back from Phoenix."""
    return frames_analyze(act) if act["act"] == 0 else frames_workflow(act)


@dataclass(frozen=True)
class Route:
    """Where the request of D01's frames goes: the deployment node and the virtual key.
    R01 draws the same frames on the real model (spec.md §8.3); it has no mock counters,
    so its captions and badges of the deployment's steps come as overrides."""

    deployment: str = "primary"
    key: str = "alpha-app"


MOCK_ROUTE = Route()
Overrides = Mapping[str, Any]


def _merge(base: dict, more: Overrides | None) -> dict:
    """`base` with the steps of `more` replacing its entries (captions or step extras)."""
    return {**base, **dict(more or {})}


def _delta(counters: list, i: int) -> int | None:
    """Calls that reached the primary between counter readings i and i + 1."""
    try:
        return counters[i + 1]["primary"] - counters[i]["primary"]
    except (IndexError, KeyError, TypeError):
        return None


def frames_analyze(
    act: Result,
    route: Route = MOCK_ROUTE,
    captions: Overrides | None = None,
    extra: Overrides | None = None,
) -> list[fr.Frame]:
    """The /analyze request along `route`; `captions` and `extra` replace D01's caption
    or extras of a step."""
    analyze = act["analyze"]
    a, status = fr.body_of(analyze), analyze.get("status")
    calls = _delta(act.get("mock_requests") or [], 0) if route == MOCK_ROUTE else None
    group = (a.get("gateway") or {}).get("model_group") or a.get("model")
    trace = (act.get("traces") or {}).get("analyze") or {}
    spans = trace.get("spans") or []
    view = fr.app_view(analyze, TICKET, trace_url=trace.get("trace_url"))
    told = {
        "send": f"Сотрудник отправляет обращение {TICKET} в приложение: POST /analyze",
        "gateway": f"Приложение идёт в шлюз со своим виртуальным ключом {route.key}. "
        "Ключа провайдера у приложения нет",
        "call": f"Шлюз проверяет ключ и модель {fr.text(group)}, отправляет запрос на primary",
        "answer": f"Primary отвечает шлюзу: {fr.calls(calls)} провайдера за это обращение",
        "app": f"Шлюз возвращает ответ приложению; стоимость {fr.usd(a.get('cost_usd'))} "
        "посчитал шлюз по токенам",
        "employee": f"Сотрудник получает HTTP {fr.text(status)}: категория, приоритет, "
        "краткое содержание. Черновика ответа /analyze не пишет",
    }
    shown = {
        "gateway": {"badges": {"gw": (route.key, "info")}},
        "answer": {
            "badges": {"primary": (f"+{fr.calls(calls)}", "info")},
            "cards": [("вызовов провайдера", calls, "")],
        },
        "app": {
            "cards": [
                ("стоимость", fr.usd(a.get("cost_usd")), ""),
                ("токенов вход/выход", _tokens(a), ""),
            ]
        },
        "employee": {
            "badges": {"app": (fr.text(status), fr.http_kind(status))},
            "cards": [("HTTP сотруднику", status, fr.http_kind(status))],
        },
    }
    out = fr.request(
        fr.app_call_path(route.deployment),
        _merge(told, captions),
        view=view,
        status=status,
        extra=_merge(shown, extra),
    )
    out.append(
        fr.wait_step(
            ACTS[0].wait,
            why="приложение и шлюз отправляют span в Phoenix пакетами, поиск trace повторяется",
            nodes={"phoenix": "active"},
        )
    )
    out.append(
        fr.frame(
            f"Следы запроса: trace в Phoenix — {len(spans)} span, "
            f"{fr.calls(_llm_calls(spans))} модели (llm.chat); токены и стоимость — в "
            "PostgreSQL шлюза. Откройте Phoenix и Admin UI",
            packet="app_phoenix",
            lit=["app_phoenix", "gw_phoenix", "gw_pg"],
            nodes={"phoenix": "active", "pg": "active"},
            badges={
                "phoenix": (f"{len(spans)} span · {_llm_calls(spans)} LLM", "info"),
                "pg": (fr.usd(a.get("cost_usd")), "info"),
            },
            cards=[("span в trace", len(spans), "")],
        )
    )
    return out


def frames_workflow(
    act: Result,
    route: Route = MOCK_ROUTE,
    captions: Overrides | None = None,
    extra: Overrides | None = None,
) -> list[fr.Frame]:
    """The workflow request along `route`, call by call; `captions` and `extra` replace
    D01's caption or extras of a step."""
    workflow = act["workflow"]
    w, status = fr.body_of(workflow), workflow.get("status")
    counters = act.get("mock_requests") or []
    calls = (
        _delta(counters, len(counters) - 2) if len(counters) >= 2 and route == MOCK_ROUTE else None
    )
    traces = act.get("traces") or {}
    trace = traces.get("workflow") or {}
    spans = trace.get("spans") or []
    steps = fr.workflow_calls(spans)
    classify = (steps.get("classify") or {}).get("call") or {}
    respond = (steps.get("respond") or {}).get("call") or {}
    records = ((steps.get("load_context") or {}).get("step") or {}).get("records")
    view = fr.app_view(workflow, TICKET, trace_url=trace.get("trace_url"))
    noun = (
        fr.plural(records, "запись", "записи", "записей") if isinstance(records, int) else "записей"
    )

    def tokens(span: dict) -> str:
        return f"{fr.text(span.get('prompt_tokens'))}/{fr.text(span.get('completion_tokens'))}"

    told = {
        "send": f"Сотрудник отправляет то же обращение {TICKET}, теперь за черновиком "
        "ответа: POST /analyze/workflow",
        "classify_gateway": f"Шаг 1, classify: приложение идёт в шлюз за моделью "
        f"{fr.text(classify.get('model'))}",
        "classify_call": f"Шлюз отправляет classify ({fr.text(classify.get('model'))}) на primary",
        "classify_answer": f"Primary отвечает: категория и приоритет; токенов {tokens(classify)}",
        "classify_app": "Шлюз возвращает результат classify приложению",
        "context": f"Шаг 2: приложение само загружает контекст клиента — {fr.text(records)} "
        f"{noun} его категории. Шлюз и провайдер в этом не участвуют",
        "respond_gateway": f"Шаг 3, respond: приложение снова идёт в шлюз, модель "
        f"{fr.text(respond.get('model'))}",
        "respond_call": f"Шлюз отправляет respond ({fr.text(respond.get('model'))}) на primary",
        "respond_answer": f"Primary отвечает черновиком ответа; токенов {tokens(respond)}",
        "respond_app": "Шлюз возвращает черновик приложению. За обращение до провайдера "
        f"дошло {fr.calls(calls)}",
        "employee": f"Сотрудник получает HTTP {fr.text(status)}: категория, приоритет и "
        f"черновик ответа; стоимость обоих вызовов {fr.usd(w.get('cost_usd'))}",
    }
    shown = {
        "classify_gateway": {"badges": {"gw": (route.key, "info")}},
        "classify_answer": {
            "badges": {"primary": (fr.text(classify.get("model")), "info")},
            "cards": [("classify: токенов", tokens(classify), "")],
        },
        "context": {
            "badges": {"app": (f"контекст: {fr.text(records)} {noun}", "info")},
            "cards": [("записей контекста", records, "")],
        },
        "respond_answer": {
            "badges": {"primary": (fr.text(respond.get("model")), "info")},
            "cards": [("respond: токенов", tokens(respond), "")],
        },
        "respond_app": {
            "badges": {"primary": (f"+{fr.calls(calls)}", "info")},
            "cards": [("вызовов провайдера", calls, "")],
        },
        "employee": {
            "badges": {"app": (fr.text(status), fr.http_kind(status))},
            "cards": [
                ("HTTP сотруднику", status, fr.http_kind(status)),
                ("стоимость", fr.usd(w.get("cost_usd")), ""),
            ],
        },
    }
    out = fr.request(
        fr.workflow_path(route.deployment),
        _merge(told, captions),
        view=view,
        status=status,
        extra=_merge(shown, extra),
    )
    before = (traces.get("analyze") or {}).get("spans") or []
    named = [name for name in ("classify", "load_context", "respond") if name in steps]
    out.append(
        fr.wait_step(
            ACTS[1].wait,
            why="приложение и шлюз отправляют span в Phoenix пакетами, поиск trace повторяется",
            nodes={"phoenix": "active"},
        )
    )
    out.append(
        fr.frame(
            f"Phoenix: один trace на обращение — {len(spans)} span, шаги "
            f"{' → '.join(named) or '—'}, {fr.calls(_llm_calls(spans))} модели; "
            f"у /analyze из акта 1 — {len(before)} span, {fr.calls(_llm_calls(before))}. "
            "Откройте trace в Phoenix",
            packet="app_phoenix",
            lit=["app_phoenix", "gw_phoenix"],
            nodes={"phoenix": "active"},
            badges={"phoenix": (f"{len(spans)} span · {_llm_calls(spans)} LLM", "info")},
            cards=[
                ("span: workflow", len(spans), ""),
                ("span: /analyze", len(before), ""),
            ],
        )
    )
    return out


def _llm_calls(spans: list) -> int:
    """Model calls the app made in a trace: its `llm.chat` spans."""
    return sum(1 for span in spans if span.get("name") == "llm.chat")


def _tokens(body: dict) -> str:
    usage = body.get("usage") or {}
    return f"{fr.text(usage.get('prompt_tokens'))}/{fr.text(usage.get('completion_tokens'))}"


def check(result: Result) -> list[Failure]:
    labels = common.fixture(TICKET)
    failures: list[Failure] = []
    analyze, workflow = result["analyze"], result["workflow"]

    a = analyze.get("body") or {}
    got = (analyze.get("status"), a.get("category"), a.get("priority"), a.get("model"))
    want = (200, labels["category"], labels["priority"], ANALYZE_MODEL)
    if got != want:
        failures.append(Failure("analyze", f"получено {got}, ожидалось {want}"))
    else:
        cost, usage = a.get("cost_usd"), a.get("usage") or {}
        expected = stand.expected_cost(ANALYZE_MODEL, usage)
        if cost is None or not stand.costs_equal(cost, expected) or expected <= 0:
            failures.append(
                Failure("analyze_cost", f"cost_usd {cost}, по токенам {usage} — {expected:.9f}")
            )

    w = workflow.get("body") or {}
    got = (workflow.get("status"), w.get("category"), w.get("priority"), w.get("model"))
    want = (200, labels["category"], labels["priority"], WORKFLOW_MODELS[1])
    if got != want or not w.get("suggested_reply"):
        failures.append(Failure("workflow", f"получено {got}, ответ {w.get('suggested_reply')!r}"))
    else:
        cost, usage = w.get("cost_usd"), w.get("usage") or {}
        low, high = sorted(stand.expected_cost(m, usage) for m in WORKFLOW_MODELS)
        if cost is None or not (low - 1e-9 <= cost <= high + 1e-9) or cost <= 0:
            failures.append(
                Failure("workflow_cost", f"cost_usd {cost} вне [{low:.9f}, {high:.9f}]")
            )

    ids = []
    for name, call in (("/analyze", analyze), ("/analyze/workflow", workflow)):
        rid = (call.get("body") or {}).get("request_id")
        if not (rid and UUID_RE.match(rid) and call.get("request_id_header") == rid):
            failures.append(
                Failure(
                    "request_id",
                    f"{name}: тело {rid!r}, заголовок {call.get('request_id_header')!r}",
                )
            )
        ids.append(rid)
    if ids[0] == ids[1]:
        failures.append(Failure("request_id", f"оба ответа с одним request ID {ids[0]!r}"))

    counters = result["mock_requests"]
    deltas = [counters[i + 1]["primary"] - counters[i]["primary"] for i in range(2)]
    backup = counters[-1]["backup"] - counters[0]["backup"]
    if deltas != [1, 2] or backup != 0:
        failures.append(Failure("mock", f"primary +{deltas[0]} и +{deltas[1]}, backup +{backup}"))
    return failures


def reset() -> None:
    common.reset_stand()


def report(result: Result) -> list[str]:
    rows = []
    for name, call in (("/analyze", result["analyze"]), ("/analyze/workflow", result["workflow"])):
        body = call.get("body") or {}
        usage = body.get("usage") or {}
        rows.append(
            [
                name,
                call.get("status"),
                body.get("category"),
                body.get("priority"),
                body.get("model"),
                usage.get("prompt_tokens"),
                usage.get("completion_tokens"),
                common.usd(body.get("cost_usd")),
            ]
        )
    lines = common.table(
        ["Вызов", "HTTP", "Категория", "Приоритет", "Модель", "Вход", "Выход", "Стоимость"], rows
    )
    lines.append("")
    for name, call in (("/analyze", result["analyze"]), ("/analyze/workflow", result["workflow"])):
        lines.append(f"Request ID {name}: {(call.get('body') or {}).get('request_id')}")
    counters = result["mock_requests"]
    lines.append(
        "Запросов к mock-провайдеру (primary): " + " → ".join(str(c["primary"]) for c in counters)
    )
    lines.append("Стоимость — в тестовых USD; Вход/Выход — токены.")
    return lines


def links(base: dict[str, str]) -> list[tuple[str, str]]:
    return [
        ("Admin UI gateway, раздел Logs: два вызова alpha-app", f"{base['gateway']}/ui"),
        ("Логи приложения с request ID", "make logs-app"),
    ]
