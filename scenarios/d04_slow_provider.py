"""D04 slow step: the slow step of a workflow is found from its trace, and the trace
tells a slow provider from a slow gateway (PRD §5, FR-03, spec.md §11 T7).

Act 1, slow provider: the mock's control API adds latency to the primary deployment
for one model only, the model of the `classify` step of the optimized workflow. One
workflow request goes through the app; its trace is read back from Phoenix by the
request ID. The result holds the app's answer, the mock's control state after the
call and the spans of the trace with the durations Phoenix shows; `check` finds the
slowest step from those durations.

Act 2, slow gateway: the provider is fast, the real gateway container is frozen
(`docker compose pause`) for PAUSE_MS while the same request goes through the app.
Nothing is imitated: the gateway process really does not run, as in a stop-the-world
pause or a starved host. The first gateway call of the workflow, `classify`, waits:
the same step as in act 1, so the two traces compare branch by branch. The trace
shows the app's model call long and the gateway's own spans short: the time was lost
before the gateway took the request.
"""

from __future__ import annotations

import textwrap
from collections.abc import Mapping, Sequence
from typing import Any

from scenarios import common, stand
from scenarios import frames as fr
from scenarios.common import Failure, Result

ID = "D04"
TITLE = "Медленный шаг: провайдер или шлюз — находим по trace"
LATENCY_MS = 1500
# Act 2: how long the gateway container is frozen, and the bounds the trace must show:
# the app's model call waits at least PAUSE_MS less the start-up slack, the gateway's
# own span stays under GATEWAY_OWN_MS.
PAUSE_MS = 1500
PAUSE_SLACK_MS = 150
GATEWAY_OWN_MS = 300
# Models of the optimized workflow: classify, respond (spec.md §7.1). Both acts slow
# down `classify`: act 1 by latency on its model, act 2 because it is the first
# gateway call of the workflow (owner, 2026-11-18: one step to compare).
SLOW_MODEL, RESPOND_MODEL = "support-fast", "support-smart"
SLOW_STEP = "classify"
STEP_NAMES = ("classify", "load_context", "respond")
TICKET = "T-03"
CLIENT = "alpha"
GOAL = (
    "Один шаг workflow стал медленным. По request ID находим trace в Phoenix и по "
    "длительностям span видим, какой шаг и какой вызов модели заняли время, и кто "
    "виноват: провайдер (акт 1) или шлюз (акт 2)."
)
STEPS = (
    "Сброс режима mock-провайдера в ok; ключи демо-команд на месте (seed).",
    f"Control API mock-провайдера: задержка {LATENCY_MS} мс на primary только для модели "
    f"{SLOW_MODEL} — её вызывает шаг classify режима optimized.",
    f"POST /analyze/workflow в режиме optimized: обращение {TICKET} от team-alpha.",
    "Задержка снимается (режим ok); trace запроса ищем в Phoenix по request ID "
    "и читаем длительность каждого span.",
    f"Акт 2: провайдер быстрый, контейнер шлюза заморожен на {PAUSE_MS} мс "
    "(docker compose pause litellm); тот же запрос, trace из Phoenix.",
    "Сравниваем ветку медленного шага в двух trace: llm.chat приложения против "
    "litellm_proxy_request и litellm_request шлюза.",
)
EXPECTATIONS = {
    "workflow": f"/analyze/workflow отвечает 200, модель ответа {RESPOND_MODEL}",
    "injected": f"задержка {LATENCY_MS} мс стояла только на {SLOW_MODEL} и сработала "
    "ровно на одном вызове из двух",
    "trace": "trace запроса найден в Phoenix по request ID: span приложения и gateway, "
    f"всего {stand.WORKFLOW_TRACE_SPANS}",
    "slowest": f"самый медленный шаг — classify: не короче {LATENCY_MS} мс, "
    "load_context и respond — быстрее задержки",
    "provider": f"под classify время ушло на вызов {SLOW_MODEL} через gateway: "
    f"span приложения и span gateway не короче {LATENCY_MS} мс",
    "gateway_workflow": "акт 2: /analyze/workflow отвечает 200, провайдер без задержки "
    "(0 задержанных вызовов из 2)",
    "gateway_trace": "акт 2: trace запроса найден в Phoenix по request ID, всего "
    f"{stand.WORKFLOW_TRACE_SPANS} span",
    "gateway_gap": f"акт 2: самый медленный шаг — {SLOW_STEP} (первый вызов шлюза): "
    f"llm.chat не короче {PAUSE_MS - PAUSE_SLACK_MS} мс, а litellm_proxy_request "
    f"шлюза короче {GATEWAY_OWN_MS} мс — время потеряно до шлюза",
}
HOW_TO_READ = (
    "Длительность span — время, которое Phoenix видит у шага; самый медленный путь "
    "идёт от корня через самый долгий дочерний span на каждом уровне.",
    "llm.chat — вызов модели со стороны приложения; litellm_proxy_request и "
    "litellm_request — тот же вызов внутри gateway. Если они почти равны, время ушло "
    "у провайдера, а не в приложении (акт 1).",
    "Если llm.chat долгий, а litellm_proxy_request короткий, приложение ждало, пока "
    "шлюз возьмёт запрос: шлюз завис или перегружен, очередь, сеть между приложением "
    "и шлюзом (акт 2). Если litellm_proxy_request долгий, а litellm_request короткий, "
    "время ушло внутри шлюза до вызова провайдера (проверки ключа, лимиты, guardrails).",
    "Суммы токенов и стоимости, которые Phoenix показывает для trace, примерно втрое больше "
    "реальных: один и тот же вызов модели виден в span приложения (llm.chat) и в двух "
    "span gateway. Стоимость каждого отдельного span верна; источник правды о расходах — "
    "gateway (spend, x-litellm-response-cost), ограничение L4.",
)


def setup() -> None:
    common.ensure_seed()
    with common.connect() as s:
        s.mock.set_mode("primary", mode="latency", latency_ms=LATENCY_MS, model=SLOW_MODEL)


IMITATION = (
    "Акт 1 — задержка mock-провайдера; акт 2 — настоящая пауза контейнера шлюза "
    "(docker compose pause)"
)
ACTS = (
    common.Act(
        name="1 · Медленный провайдер",
        question="Один из шагов workflow стал медленным. Как найти, какой — и виновато ли "
        "приложение?",
        ticket=TICKET,
        keys=("workflow", "mock", "trace_id", "trace_url", "spans"),
        team="team-alpha (ключ alpha-app)",
        model=f"{SLOW_MODEL} + {RESPOND_MODEL} (optimized)",
        call="POST /analyze/workflow (optimized)",
        wait="ожидание trace в Phoenix (до 15 с)",
    ),
    common.Act(
        name="2 · Медленный шлюз",
        question="Снова медленно, но провайдер в порядке. Чем этот trace отличается от "
        "первого и как понять, что тормозит шлюз?",
        ticket=TICKET,
        keys=("gateway",),
        team="team-alpha (ключ alpha-app)",
        model=f"{SLOW_MODEL} + {RESPOND_MODEL} (optimized)",
        call="POST /analyze/workflow (optimized)",
        wait="ожидание trace в Phoenix (до 15 с)",
    ),
)


def _body() -> dict[str, Any]:
    ticket = common.fixture(TICKET)
    return {"ticket_id": TICKET, "text": ticket["text"], "client": CLIENT, "mode": "optimized"}


def _read_trace(workflow: Mapping[str, Any]) -> dict[str, Any]:
    """The request's trace from Phoenix, found by its request ID."""
    request_id = (workflow.get("body") or {}).get("request_id")
    phoenix = stand.connect_phoenix()
    try:
        trace_id, spans = (None, [])
        if request_id:
            trace_id, spans = phoenix.wait_for_trace(request_id, stand.WORKFLOW_TRACE_SPANS)
        trace_url = phoenix.trace_url(trace_id) if trace_id else None
    finally:
        phoenix.close()
    return {
        "trace_id": trace_id,
        "trace_url": trace_url,
        "spans": [_span_view(depth, span) for depth, span in common.span_tree(spans)],
    }


def run_act(k: int, state: Result) -> Result:
    if k == 1:
        state["gateway"] = _run_gateway_act()
        return common.act_result(ACTS, k, state)
    body = _body()
    with common.connect() as s:
        try:
            workflow = s.app_post("/analyze/workflow", body)
            primary = s.mock.state()["deployments"]["primary"]
        finally:
            # The latency is for this one request; the trace stays to be looked at.
            s.mock.set_mode("primary", mode="ok")
    mock = {k: primary.get(k) for k in ("mode", "latency_ms", "model", "requests", "injected")}
    state.update({"workflow": workflow, "mock": mock, **_read_trace(workflow)})
    return common.act_result(ACTS, k, state)


def _run_gateway_act() -> dict[str, Any]:
    """Act 2: the provider in `ok` with zero counters, the gateway frozen for PAUSE_MS
    from just before the request; the gateway runs again whatever happens."""
    body = _body()
    with common.connect() as s:
        s.mock.reset()
        with stand.gateway_frozen(PAUSE_MS / 1000):
            workflow = s.app_post("/analyze/workflow", body)
        primary = s.mock.state()["deployments"]["primary"]
    mock = {k: primary.get(k) for k in ("mode", "requests", "injected")}
    return {"workflow": workflow, "pause_ms": PAUSE_MS, "mock": mock, **_read_trace(workflow)}


def run() -> Result:
    return common.run_acts(run_act, len(ACTS))


def frames(act: Result) -> list[fr.Frame]:
    """The workflow's path, the delay (the mock's latency or the gateway's pause), and
    the slow step read from the trace's span durations."""
    if act.get("act") == 1:
        return _frames_gateway(act["gateway"])
    return _frames_provider(act)


def _frames_provider(act: Mapping[str, Any]) -> list[fr.Frame]:
    workflow, mock, spans = act["workflow"], act.get("mock") or {}, act.get("spans") or []
    status = workflow.get("status")
    view = fr.app_view(workflow, TICKET, trace_url=act.get("trace_url"))
    latency = f"+{fr.text(mock.get('latency_ms'))} мс · {fr.text(mock.get('model'))}"
    path = slowest_path(spans)
    out = [
        fr.frame(
            f"Mock-провайдер настроен: задержка {fr.text(mock.get('latency_ms'))} мс на primary "
            f"только для {fr.text(mock.get('model'))}",
            nodes={"primary": "cool"},
            badges={"primary": (latency, "warn")},
        ),
    ]
    steps = fr.workflow_calls(spans)
    classify = steps.get("classify") or {}
    respond = steps.get("respond") or {}
    context = steps.get("load_context") or {}

    def model(step: dict) -> str:
        return fr.text((step.get("call") or {}).get("model"))

    def took(step: dict) -> str:
        return fr.seconds((step.get("step") or {}).get("duration_ms"))

    out += fr.request(
        fr.workflow_path(),
        {
            "send": f"Сотрудник отправляет обращение {TICKET}: workflow optimized",
            "classify_gateway": f"Шаг classify: приложение идёт в шлюз, модель {model(classify)}",
            "classify_call": f"Шлюз отправляет classify ({model(classify)}) на primary; mock "
            f"держит ответ {fr.text(mock.get('latency_ms'))} мс",
            "classify_answer": f"Primary отвечает с задержкой: шаг classify занял {took(classify)}",
            "classify_app": "Шлюз возвращает результат classify приложению",
            "context": f"Приложение загружает контекст клиента: {took(context)}, без шлюза",
            "respond_gateway": f"Шаг respond: приложение идёт в шлюз, модель {model(respond)}",
            "respond_call": f"Шлюз отправляет respond ({model(respond)}) на primary",
            "respond_answer": f"Primary отвечает быстро: шаг respond занял {took(respond)}. "
            f"Задержано вызовов: {fr.text(mock.get('injected'))} из "
            f"{fr.text(mock.get('requests'))}",
            "respond_app": "Шлюз возвращает ответ приложению",
            "employee": f"Сотрудник получает ответ (HTTP {fr.text(status)}) — медленно, но без "
            "ошибки",
        },
        view=view,
        status=status,
        extra={
            "send": {"nodes": {"primary": "cool"}, "badges": {"primary": (latency, "warn")}},
            "classify_call": {
                "nodes": {"primary": "cool"},
                "badges": {"primary": (latency, "warn")},
            },
            "classify_answer": {
                "badges": {"primary": (f"classify {took(classify)}", "warn")},
            },
            "context": {"badges": {"app": (f"load_context {took(context)}", "info")}},
            "respond_answer": {
                "badges": {
                    "primary": (f"задержано {fr.text(mock.get('injected'))}", "warn"),
                },
                "cards": [
                    ("вызовов провайдера", mock.get("requests"), ""),
                    ("из них с задержкой", mock.get("injected"), "warn"),
                ],
            },
            "employee": {"cards": [("HTTP сотруднику", status, fr.http_kind(status))]},
        },
    )
    if len(path) > 1:
        step, root = path[1], path[0]
        out.append(
            fr.wait_step(
                ACTS[0].wait,
                why="приложение и шлюз отправляют span в Phoenix пакетами, поиск trace повторяется",
                nodes={"phoenix": "active"},
            )
        )
        out.append(
            fr.frame(
                f"Trace в Phoenix: {len(spans)} span. Самый медленный шаг — {step['name']}: "
                f"{fr.text(step['duration_ms'])} мс из {fr.text(root['duration_ms'])} мс",
                packet="app_phoenix",
                lit=["app_phoenix", "gw_phoenix"],
                nodes={"phoenix": "active"},
                badges={"phoenix": (f"{step['name']} {fr.seconds(step['duration_ms'])}", "warn")},
                cards=[
                    ("span в trace", len(spans), ""),
                    (f"шаг {step['name']}", fr.seconds(step["duration_ms"]), "warn"),
                ],
            )
        )
        leaf = path[-1]
        out.append(
            fr.frame(
                f"Под шагом {step['name']} время ушло на {leaf['name']} "
                f"({fr.text(leaf['model'])}): {fr.text(leaf['duration_ms'])} мс — у провайдера, "
                "а не в приложении. Откройте trace в Phoenix",
                lit=["app_phoenix", "gw_phoenix"],
                nodes={"phoenix": "ok", "primary": "cool"},
                badges={
                    "phoenix": (f"{leaf['name']} {fr.seconds(leaf['duration_ms'])}", "warn"),
                    "primary": (latency, "warn"),
                },
                cards=[("самый медленный span", fr.seconds(leaf["duration_ms"]), "warn")],
            )
        )
    else:
        out.append(
            fr.frame(
                "Trace в Phoenix не найден",
                nodes={"phoenix": "err"},
                badges={"phoenix": (f"span: {len(spans)}", "err")},
            )
        )
    return out


def _frames_gateway(act: Mapping[str, Any]) -> list[fr.Frame]:
    workflow, spans = act["workflow"], act.get("spans") or []
    status = workflow.get("status")
    pause = f"пауза {fr.seconds(act.get('pause_ms'))}"
    view = fr.app_view(workflow, TICKET, trace_url=act.get("trace_url"))
    steps = fr.workflow_calls(spans)
    classify, respond = steps.get("classify") or {}, steps.get("respond") or {}
    context = steps.get("load_context") or {}

    def took(step: dict) -> str:
        return fr.seconds((step.get("step") or {}).get("duration_ms"))

    frozen = {"nodes": {"gw": "cool"}, "badges": {"gw": (pause, "warn")}}
    out = [
        fr.frame(
            f"Провайдер без задержки. Контейнер шлюза заморожен (docker compose pause) на "
            f"{fr.text(act.get('pause_ms'))} мс: процесс LiteLLM стоит, соединения ждут",
            **frozen,
        )
    ]
    out += fr.request(
        fr.workflow_path(),
        {
            "send": f"Сотрудник отправляет обращение {TICKET}: workflow optimized",
            "classify_gateway": "Шаг classify: приложение отправляет запрос в шлюз — шлюз "
            "заморожен, запрос ждёт",
            "classify_call": "Шлюз оттаял и сразу отправляет classify на primary",
            "classify_answer": f"Primary отвечает быстро; шаг classify всё равно занял "
            f"{took(classify)}",
            "classify_app": "Шлюз возвращает результат classify приложению",
            "context": f"Приложение загружает контекст клиента: {took(context)}, без шлюза",
            "respond_gateway": "Шаг respond: шлюз уже работает",
            "respond_call": "Шлюз отправляет respond на primary",
            "respond_answer": f"Primary отвечает: шаг respond занял {took(respond)}",
            "respond_app": "Шлюз возвращает ответ приложению",
            "employee": f"Сотрудник получает ответ (HTTP {fr.text(status)}) — медленно, но без "
            "ошибки",
        },
        view=view,
        status=status,
        extra={
            "send": frozen,
            "classify_gateway": frozen,
            "classify_answer": {"badges": {"primary": (took(classify), "ok")}},
            "context": {"badges": {"app": (f"load_context {took(context)}", "info")}},
            "respond_answer": {"badges": {"primary": (took(respond), "ok")}},
            "employee": {"cards": [("HTTP сотруднику", status, fr.http_kind(status))]},
        },
    )
    branch = slow_branch(spans)
    if branch:
        out.append(
            fr.wait_step(
                ACTS[1].wait,
                why="приложение и шлюз отправляют span в Phoenix пакетами, поиск trace повторяется",
                nodes={"phoenix": "active"},
            )
        )
        llm, proxy = branch["llm.chat"], branch["litellm_proxy_request"]
        out.append(
            fr.frame(
                f"Trace в Phoenix: самый медленный шаг — {branch['step']['name']}, "
                f"{fr.text(branch['step']['duration_ms'])} мс. Под ним llm.chat "
                f"{fr.text(llm['duration_ms'])} мс, а litellm_proxy_request шлюза — "
                f"{fr.text(proxy['duration_ms'])} мс",
                packet="app_phoenix",
                lit=["app_phoenix", "gw_phoenix"],
                nodes={"phoenix": "active"},
                badges={"phoenix": (f"разрыв {fr.seconds(branch['gap_ms'])}", "warn")},
                cards=[
                    ("llm.chat (приложение)", fr.seconds(llm["duration_ms"]), "warn"),
                    ("litellm_proxy_request (шлюз)", fr.seconds(proxy["duration_ms"]), "ok"),
                ],
            )
        )
        out.append(
            fr.frame(
                f"Приложение ждало {fr.text(branch['gap_ms'])} мс, пока шлюз возьмёт запрос; "
                "сам шлюз и провайдер отработали быстро. В акте 1 span шлюза были почти равны "
                "llm.chat — там виноват провайдер. Откройте оба trace в Phoenix",
                lit=["app_phoenix", "gw_phoenix"],
                nodes={"phoenix": "ok", "gw": "cool"},
                badges={"gw": (f"ждали {fr.seconds(branch['gap_ms'])}", "warn")},
                cards=[("потеряно до шлюза", fr.seconds(branch["gap_ms"]), "warn")],
            )
        )
    else:
        out.append(
            fr.frame(
                "Trace в Phoenix не найден",
                nodes={"phoenix": "err"},
                badges={"phoenix": (f"span: {len(spans)}", "err")},
            )
        )
    return out


def slow_branch(spans: Sequence[Mapping[str, Any]]) -> dict[str, Any] | None:
    """The slowest step and the spans of its model call on the slowest path: the app's
    `llm.chat`, the gateway's `litellm_proxy_request` and `litellm_request`, and the gap
    between the app's call and the gateway's own span (time before the gateway took
    the request). None when the path does not reach both spans."""
    path = slowest_path(spans)
    by_name = {s["name"]: s for s in path[2:]}
    llm, proxy = by_name.get("llm.chat"), by_name.get("litellm_proxy_request")
    if len(path) < 2 or llm is None or proxy is None:
        return None
    return {
        "step": path[1],
        "llm.chat": llm,
        "litellm_proxy_request": proxy,
        "litellm_request": by_name.get("litellm_request"),
        "gap_ms": round(llm["duration_ms"] - proxy["duration_ms"], 1),
    }


def _span_view(depth: int, span: Mapping[str, Any]) -> dict[str, Any]:
    """What the report and the check need of one span: its place in the tree, its
    step or model, and the duration Phoenix shows."""
    attributes = span.get("attributes") or {}
    return {
        "name": span["name"],
        "depth": depth,
        "step": attributes.get("app.step"),
        "model": attributes.get("llm.model_name"),
        "duration_ms": common.span_duration_ms(span),
    }


def slowest_path(spans: Sequence[Mapping[str, Any]]) -> list[Mapping[str, Any]]:
    """From the root down, the slowest child at each level (spans in tree order)."""
    path: list[Mapping[str, Any]] = []
    index = 0 if spans and spans[0]["depth"] == 0 else None
    while index is not None:
        path.append(spans[index])
        depth = spans[index]["depth"]
        children = []
        for i in range(index + 1, len(spans)):
            if spans[i]["depth"] <= depth:
                break
            if spans[i]["depth"] == depth + 1:
                children.append(i)
        index = max(children, key=lambda i: spans[i]["duration_ms"]) if children else None
    return path


def check(result: Result) -> list[Failure]:
    failures: list[Failure] = []
    workflow = result["workflow"]
    body = workflow.get("body") or {}
    got = (workflow.get("status"), body.get("model"))
    if got != (200, RESPOND_MODEL) or not body.get("suggested_reply"):
        failures.append(
            Failure("workflow", f"получено {got}, ответ {body.get('suggested_reply')!r}")
        )

    mock = result["mock"]
    got = (mock.get("mode"), mock.get("latency_ms"), mock.get("model"))
    calls = (mock.get("injected"), mock.get("requests"))
    if got != ("latency", LATENCY_MS, SLOW_MODEL) or calls != (1, 2):
        failures.append(
            Failure("injected", f"режим {got}, задержано {calls[0]} из {calls[1]} вызовов")
        )

    spans = result["spans"]
    root = spans[0] if spans else {}
    if (
        not result.get("trace_id")
        or len(spans) != stand.WORKFLOW_TRACE_SPANS
        or root.get("name") != "POST /analyze/workflow"
    ):
        failures.append(
            Failure(
                "trace",
                f"trace {result.get('trace_id')}, span: {len(spans)}, корень {root.get('name')!r}",
            )
        )
        return failures

    steps = {s["name"]: s["duration_ms"] for s in spans if s["depth"] == 1}
    path = slowest_path(spans)
    slow_step = path[1]["name"] if len(path) > 1 else None
    others = [steps.get(name) for name in STEP_NAMES if name != SLOW_STEP]
    if (
        set(steps) != set(STEP_NAMES)
        or slow_step != SLOW_STEP
        or steps[SLOW_STEP] < LATENCY_MS
        or any(d is None or d >= LATENCY_MS for d in others)
    ):
        failures.append(Failure("slowest", f"длительности шагов, мс: {steps}"))

    under = path[2:]
    llm = next((s for s in under if s["name"] == "llm.chat"), None)
    gateway = next((s for s in under if s["name"] == "litellm_request"), None)
    if (
        llm is None
        or gateway is None
        or llm["model"] != SLOW_MODEL
        or min(llm["duration_ms"], gateway["duration_ms"]) < LATENCY_MS
    ):
        seen = [(s["name"], s["model"], s["duration_ms"]) for s in under]
        failures.append(Failure("provider", f"путь под шагом: {seen}"))
    return failures + _check_gateway(result.get("gateway") or {})


def _check_gateway(act: Mapping[str, Any]) -> list[Failure]:
    failures: list[Failure] = []
    workflow = act.get("workflow") or {}
    mock = act.get("mock") or {}
    got = (workflow.get("status"), mock.get("mode"), mock.get("injected"), mock.get("requests"))
    if got != (200, "ok", 0, 2):
        failures.append(Failure("gateway_workflow", f"HTTP, режим mock, задержано, вызовов: {got}"))
    spans = act.get("spans") or []
    root = spans[0] if spans else {}
    if (
        not act.get("trace_id")
        or len(spans) != stand.WORKFLOW_TRACE_SPANS
        or root.get("name") != "POST /analyze/workflow"
    ):
        failures.append(
            Failure(
                "gateway_trace",
                f"trace {act.get('trace_id')}, span: {len(spans)}, корень {root.get('name')!r}",
            )
        )
        return failures
    branch = slow_branch(spans)
    seen = (
        None
        if branch is None
        else (
            branch["step"]["name"],
            branch["llm.chat"]["duration_ms"],
            branch["litellm_proxy_request"]["duration_ms"],
        )
    )
    if (
        seen is None
        or seen[0] != SLOW_STEP
        or seen[1] < PAUSE_MS - PAUSE_SLACK_MS
        or seen[2] >= GATEWAY_OWN_MS
    ):
        failures.append(
            Failure("gateway_gap", f"шаг, llm.chat мс, litellm_proxy_request мс: {seen}")
        )
    return failures


def reset() -> None:
    stand.thaw_gateway()
    common.reset_stand()


def report(result: Result) -> list[str]:
    body = result["workflow"].get("body") or {}
    lines = [
        f"Request ID: {body.get('request_id')}",
        "Trace в Phoenix:",
        f"  {result.get('trace_url') or 'не найден'}",
        "",
    ]
    rows = [
        ["  " * s["depth"] + s["name"], s["model"] or "", s["duration_ms"]] for s in result["spans"]
    ]
    lines += common.table(["Span", "Модель", "мс"], rows)
    path = slowest_path(result["spans"])
    if len(path) > 1:
        lines += [
            "",
            "Самый медленный путь:",
            "  " + " → ".join(s["name"] for s in path),
            f"Самый медленный шаг: {path[1]['name']} — {path[1]['duration_ms']} мс "
            f"из {path[0]['duration_ms']} мс запроса",
            f"Самый медленный span под ним: {path[-1]['name']} ({path[-1]['model']}) — "
            f"{path[-1]['duration_ms']} мс",
        ]
    mock = result["mock"]
    lines += [
        "",
        f"Задержка mock-провайдера: {mock.get('latency_ms')} мс для {mock.get('model')}, "
        f"задержано вызовов: {mock.get('injected')} из {mock.get('requests')}",
        f"Стоимость запроса по gateway: {common.usd(body.get('cost_usd'))} тестовых USD",
    ]
    gateway = result.get("gateway") or {}
    gw_body = (gateway.get("workflow") or {}).get("body") or {}
    gw_mock = gateway.get("mock") or {}
    lines += [
        "",
        f"Акт 2 · Медленный шлюз: контейнер litellm заморожен на {gateway.get('pause_ms')} мс",
        f"Request ID: {gw_body.get('request_id')}",
        "Trace в Phoenix:",
        f"  {gateway.get('trace_url') or 'не найден'}",
        "",
    ]
    rows = [
        ["  " * s["depth"] + s["name"], s["model"] or "", s["duration_ms"]]
        for s in gateway.get("spans") or []
    ]
    lines += common.table(["Span", "Модель", "мс"], rows)
    lines += [
        "",
        f"Провайдер: задержано вызовов {gw_mock.get('injected')} из {gw_mock.get('requests')}",
        "",
    ]
    c = comparison(result)
    lines += [c.title, "", *c.table(), ""]
    for note in c.notes:
        lines += textwrap.wrap(note, 72, initial_indent="  ", subsequent_indent="  ")
    return lines


# The pair compared (Sab-5): the slow provider and the slow gateway.
COMPARISON_ACTS = (0, 1)
COMPARISON_HEADERS = ("Акт", "Шаг", "llm.chat", "proxy_request", "litellm_request", "до шлюза")


def _note_provider(branch: Mapping[str, Any] | None) -> str:
    """Act 1's note: the diagnosis only when the gateway's spans are as long as the
    app's call and both carry the injected delay (spec.md §8.1, invariant 3)."""
    if branch is None:
        return "Акт 1: trace не дошёл до llm.chat и span шлюза — вывода нет."
    llm = branch["llm.chat"]["duration_ms"]
    proxy = branch["litellm_proxy_request"]["duration_ms"]
    if min(llm, proxy) >= LATENCY_MS and branch["gap_ms"] < GATEWAY_OWN_MS:
        return "Акт 1: span шлюза почти равны llm.chat — время ушло у провайдера."
    return (
        f"Акт 1: llm.chat {llm} мс, proxy_request {proxy} мс, до шлюза {branch['gap_ms']} мс "
        "— картина не та, что показывает акт; вывода нет, откройте trace."
    )


def _note_gateway(branch: Mapping[str, Any] | None) -> str:
    """Act 2's note: the diagnosis only when the app's call waited out the pause and the
    gateway's own span stayed short (spec.md §8.1, invariant 3)."""
    if branch is None:
        return "Акт 2: trace не дошёл до llm.chat и span шлюза — вывода нет."
    llm = branch["llm.chat"]["duration_ms"]
    proxy = branch["litellm_proxy_request"]["duration_ms"]
    if llm >= PAUSE_MS - PAUSE_SLACK_MS and proxy < GATEWAY_OWN_MS:
        return (
            "Акт 2: llm.chat долгий, span шлюза короткие — время потеряно до того, как шлюз "
            "взял запрос (шлюз завис, очередь, сеть)."
        )
    return (
        f"Акт 2: llm.chat {llm} мс, proxy_request {proxy} мс, до шлюза {branch['gap_ms']} мс "
        "— картина не та, что показывает акт; вывода нет, откройте trace."
    )


def comparison(result: Result) -> common.Comparison:
    """The branch of the slowest step in both acts, ms (Sab-5): the one source of the
    table for the report and the demo page; an act not yet run, or whose trace does not
    reach both spans, is a row of dashes. Each act that ran adds a note: the diagnosis
    when its numbers show it, otherwise what was observed."""
    rows = []
    notes = []
    gateway = result.get("gateway")
    for label, ran, spans, note in (
        ("1 провайдер", "workflow" in result, result.get("spans") or [], _note_provider),
        ("2 шлюз", gateway is not None, (gateway or {}).get("spans") or [], _note_gateway),
    ):
        branch = slow_branch(spans)
        if ran:
            notes.append(note(branch))
        if branch is None:
            rows.append(common.not_run_row(label, len(COMPARISON_HEADERS)))
            continue
        request = branch["litellm_request"] or {}
        rows.append(
            [
                label,
                branch["step"]["name"],
                branch["llm.chat"]["duration_ms"],
                branch["litellm_proxy_request"]["duration_ms"],
                request.get("duration_ms", "—"),
                branch["gap_ms"],
            ]
        )
    return common.Comparison(
        "Сравнение: ветка самого медленного шага, мс", COMPARISON_HEADERS, rows, tuple(notes)
    )


def links(base: dict[str, str]) -> list[tuple[str, str]]:
    return [
        ("Phoenix, проект support-assistant: trace по ссылке выше", base["phoenix"]),
        ("Логи приложения: длительность каждого шага (workflow_step)", "make logs-app"),
    ]
