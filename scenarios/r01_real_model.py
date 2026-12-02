"""R01 the same request on a real model (spec.md §8.3, D17; owner, stage D demo).

Optional, only in the real profile (`make up PROFILE=real`): the request of D01 goes
through the same app, the same gateway path with a virtual key (`real-app`, client
`real`), and leaves the same trace and spend, but the model behind the gateway is a real
one (`support-real`). Act 1 is `/analyze` on `support-real`; act 2 is the workflow with
both steps on `support-real` (configuration `real` of config/app-workflows.yaml).

R01 is not in the scenario registry: not in e2e, `make demo-outputs` or any required
test (invariant 4). Its setup refuses unless the gateway serves `support-real`; nothing
here starts the real profile. The check is structural (200, model group, spend of
`real-app` grew, a trace exists), never the label: a real model's answer may vary.
Frames are D01's, along the "Реальная LLM" node, with captions that name what this run
shows differently from the mock.
"""

from __future__ import annotations

import time
from collections.abc import Mapping
from typing import Any

from scenarios import common, stand
from scenarios import d01_happy_path as d01
from scenarios import frames as fr
from scenarios.common import Failure, Result

ID = "R01"
TITLE = "Реальная модель: тот же запрос"
GOAL = (
    "Тот же запрос, что в D01, но за шлюзом — реальная LLM: то же приложение, тот же путь "
    "через шлюз с виртуальным ключом, тот же trace и тот же учёт. Отличаются время, "
    "токены, сам ответ и то, где лежит настоящий счёт."
)
STEPS = (
    "Шлюз обслуживает support-real (make up PROFILE=real); ключ real-app на месте (seed).",
    "POST /analyze: обращение T-01 от клиента real (ключ real-app), модель support-real.",
    "POST /analyze/workflow с конфигурацией real: classify и respond на support-real, "
    "контекст клиента по категории.",
    "Расход ключа real-app до и после каждого запроса; trace каждого запроса читаем из "
    "Phoenix по request ID.",
)
EXPECTATIONS = {
    "analyze": "/analyze отвечает 200, шлюз провёл запрос через группу support-real",
    "workflow": "/analyze/workflow отвечает 200 с черновиком ответа, группа support-real",
    "spend": "расход ключа real-app в шлюзе вырос после каждого запроса",
    "traces": "у каждого запроса есть trace в Phoenix с вызовом модели (llm.chat)",
}
HOW_TO_READ = (
    "Проверка структурная: путь, учёт и trace. Категорию с разметкой сверяем для зала, "
    "но в вердикт не берём: ответ реальной модели может меняться от запуска к запуску.",
    "Стоимость — в тестовых ценах стенда (заданы в конфигурации шлюза); настоящий счёт за "
    "вызовы — во внешнем шлюзе курса, по ключу курса.",
    "Если модель обернула JSON в ```json, приложение его принимает; если JSON сломан — "
    "502 bad_output. Как в D13: правильность решает проверка приложения, а не HTTP 200.",
)
TICKET = d01.TICKET
CLIENT = "real"
KEY_ALIAS = stand.REAL_KEY.alias
KEY_ENV = stand.REAL_KEY.env_name
REAL_MODEL = stand.REAL_MODEL
# The workflow configuration with both steps on support-real (config/app-workflows.yaml).
WORKFLOW_MODE = "real"
ROUTE = d01.Route(deployment="real", key=KEY_ALIAS)
PROFILE_OFF = (
    "Профиль real выключен: шлюз не обслуживает support-real. "
    "R01 показывается после make up PROFILE=real."
)
IMITATION = None
ACTS = (
    common.Act(
        name="1 · Классификация на реальной модели",
        question="Что изменится, если за шлюзом вместо mock окажется настоящая модель: "
        "путь, ключ, trace, время, токены, стоимость?",
        ticket=TICKET,
        keys=("analyze", "spend", "traces"),
        team="team-real (ключ real-app)",
        model=REAL_MODEL,
        call="POST /analyze",
        wait="ожидание trace в Phoenix (до 15 с)",
    ),
    common.Act(
        name="2 · Полный ответ на реальной модели",
        question="Два вызова реальной модели подряд: сколько займёт черновик ответа и "
        "совпадёт ли он с прошлым запуском?",
        ticket=TICKET,
        keys=("workflow", "spend", "traces"),
        team="team-real (ключ real-app)",
        model=f"{REAL_MODEL} + {REAL_MODEL} (real)",
        call="POST /analyze/workflow (real)",
        wait="ожидание trace в Phoenix (до 15 с)",
    ),
)


def served() -> bool:
    """The gateway lists the real profile's model."""
    gateway, mock = stand.connect()
    try:
        return REAL_MODEL in gateway.model_names()
    finally:
        gateway.close()
        mock.close()


def setup() -> None:
    """Refuses in the offline profile; otherwise the seeded keys, real-app among them."""
    if not served():
        raise stand.StandError(PROFILE_OFF)
    common.ensure_seed()


# How far below before + cost_usd the written spend may be and still count as the whole
# call logged: the gateway and the app round the cost on their own (T4 is 1e-9).
SPEND_TOLERANCE = 1e-9


def _spend(s: common.Stand) -> float | None:
    key = s.keys.get(KEY_ENV)
    return s.gateway.key_info(key)["spend"] if key else None


def _wait_spend(s: common.Stand, before: float | None, call: Mapping[str, Any]) -> Result:
    """real-app's spend once the gateway has logged the whole call: one request may be
    several model calls (the workflow makes two) and the gateway writes them in batches
    (S7), so the first growth is not the end. Polls until spend reaches before + the
    app's cost_usd (to SPEND_TOLERANCE) or the spend wait passes; records the value
    actually read and whether it reached the target (None when there is no target)."""
    cost = fr.body_of(call).get("cost_usd") if call.get("status") == 200 else None
    if before is None or call.get("status") != 200:
        return {"before": before, "after": before, "target": None, "complete": None}
    if not isinstance(cost, int | float) or isinstance(cost, bool):
        after = common.poll(lambda: _spend(s), lambda v: v is not None and v > before)
        return {"before": before, "after": after, "target": None, "complete": None}
    target = before + cost
    after = common.poll(
        lambda: _spend(s), lambda v: v is not None and v >= target - SPEND_TOLERANCE
    )
    complete = isinstance(after, int | float) and after >= target - SPEND_TOLERANCE
    return {"before": before, "after": after, "target": target, "complete": complete}


def run_act(k: int, state: Result) -> Result:
    """Act 1: one /analyze on support-real; act 2: one workflow `real`. Each records how
    long the app call took, real-app's spend before and after it, and its trace."""
    ticket = common.fixture(TICKET)
    body = {"ticket_id": TICKET, "text": ticket["text"], "client": CLIENT}
    name, path, extra, spans = (
        ("analyze", "/analyze", {"model": REAL_MODEL}, stand.ANALYZE_TRACE_SPANS)
        if k == 0
        else ("workflow", "/analyze/workflow", {"mode": WORKFLOW_MODE}, stand.WORKFLOW_TRACE_SPANS)
    )
    with common.connect() as s:
        before = _spend(s)
        started = time.perf_counter()
        call = s.app_post(path, {**body, **extra})
        call["duration_ms"] = round((time.perf_counter() - started) * 1000, 1)
        state[name] = call
        spend = _wait_spend(s, before, call)
    state.setdefault("spend", {})[name] = spend
    state.setdefault("traces", {})[name] = d01._trace(call, spans)
    return common.act_result(ACTS, k, state)


def run() -> Result:
    return common.run_acts(run_act, len(ACTS))


# --- frames ---------------------------------------------------------------------------


def _label_line(body: Mapping[str, Any]) -> str:
    """The answer against the fixture's label, for the room (not the verdict)."""
    labels = common.fixture(TICKET)
    got = (body.get("category"), body.get("priority"))
    want = (labels["category"], labels["priority"])
    verdict = "совпала" if got == want else "не совпала"
    return (
        f"разметка {TICKET}: {want[0]}/{want[1]}, модель ответила {fr.text(got[0])}/"
        f"{fr.text(got[1])} — {verdict}"
    )


def _outcome(call: Mapping[str, Any]) -> str:
    """What the employee got, in the words of §8.3: the label check for a 200, the app's
    own refusal for an answer that did not parse, the gateway's error otherwise."""
    status, body = call.get("status"), fr.body_of(call)
    if status == 200:
        return (
            f"Сотрудник получает HTTP 200; {_label_line(body)}. Ответ может меняться от "
            "запуска к запуску: правильность решает проверка приложения, не HTTP 200"
        )
    error = fr.app_error(call)
    if error.get("upstream_type") == "bad_output":
        return (
            f"Сотрудник получает HTTP {fr.text(status)} bad_output: модель вернула не тот "
            "JSON (обёртку ```json приложение принимает, сломанный JSON — нет). Как в D13, "
            "решает проверка приложения"
        )
    kind = error.get("upstream_type") or error.get("type")
    return f"Сотрудник получает HTTP {fr.text(status)}: {fr.text(kind)}"


def _tokens(usage: Mapping[str, Any] | None) -> str:
    usage = usage or {}
    return f"{fr.text(usage.get('prompt_tokens'))}/{fr.text(usage.get('completion_tokens'))}"


def _cost_note(cost: Any) -> str:
    return f"стоимость {fr.usd(cost)} в тестовых ценах стенда, настоящий счёт — во внешнем шлюзе"


def _spend_frame(act: Result, name: str) -> fr.Frame:
    spend = (act.get("spend") or {}).get(name) or {}
    before, after = spend.get("before"), spend.get("after")
    grew = isinstance(before, int | float) and isinstance(after, int | float) and after > before
    partial = (
        f"; шлюз записал ещё не весь запрос: ждали {fr.usd(spend.get('target'))}, "
        f"прочитано {fr.usd(after)}"
        if spend.get("complete") is False
        else ""
    )
    return fr.frame(
        f"Учёт в шлюзе: расход ключа {KEY_ALIAS} {fr.usd(before)} → {fr.usd(after)} "
        f"({'вырос' if grew else 'не вырос'}){partial}, как у любого ключа стенда; это "
        "тестовые цены, реальный счёт по ключу курса — во внешнем шлюзе",
        packet="gw_pg",
        lit=["gw_pg"],
        nodes={"pg": "active"},
        badges={
            "pg": (
                f"+{fr.usd(after - before)}" if grew else "+$0",
                "info" if grew and spend.get("complete") is not False else "warn",
            )
        },
        cards=[("расход real-app", fr.usd(after), "")],
    )


def frames(act: Result) -> list[fr.Frame]:
    """D01's frames along the real model (spec.md §8.3): the same hops, the "Реальная
    LLM" node instead of the mock, captions with this run's time, tokens, answer and
    cost, then real-app's spend."""
    if act["act"] == 0:
        call = act["analyze"]
        body = fr.body_of(call)
        took = fr.seconds(call.get("duration_ms"))
        group = (body.get("gateway") or {}).get("model_group") or body.get("model")
        out = d01.frames_analyze(
            act,
            ROUTE,
            captions={
                "call": f"Шлюз проверяет ключ {KEY_ALIAS} и модель {fr.text(group)} и "
                "отправляет запрос реальной LLM (через внешний шлюз курса)",
                "answer": f"Реальная LLM отвечает шлюзу; весь запрос занял {took} — "
                "сравните с mock в D01",
                "app": f"Шлюз возвращает ответ приложению: токенов {_tokens(body.get('usage'))} "
                f"посчитала настоящая модель; {_cost_note(body.get('cost_usd'))}",
                "employee": _outcome(call),
            },
            extra={
                "answer": {
                    "badges": {"real": (took, "info")},
                    "cards": [("время запроса", took, "")],
                }
            },
        )
        return [*out, _spend_frame(act, "analyze")]
    call = act["workflow"]
    body = fr.body_of(call)
    took = fr.seconds(call.get("duration_ms"))
    steps = fr.workflow_calls(
        (((act.get("traces") or {}).get("workflow") or {}).get("spans")) or []
    )
    classify = (steps.get("classify") or {}).get("call") or {}
    respond = (steps.get("respond") or {}).get("call") or {}

    def span_tokens(span: Mapping[str, Any]) -> str:
        return f"{fr.text(span.get('prompt_tokens'))}/{fr.text(span.get('completion_tokens'))}"

    out = d01.frames_workflow(
        act,
        ROUTE,
        captions={
            "classify_call": f"Шлюз отправляет classify ({fr.text(classify.get('model'))}) "
            "реальной LLM",
            "classify_answer": "Реальная LLM отвечает: категория и приоритет; токенов "
            f"{span_tokens(classify)} — настоящие, не synthetic usage mock",
            "respond_call": f"Шлюз отправляет respond ({fr.text(respond.get('model'))}) "
            "реальной LLM",
            "respond_answer": "Реальная LLM отвечает черновиком; токенов "
            f"{span_tokens(respond)}. Текст черновика от запуска к запуску разный",
            "respond_app": f"Шлюз возвращает черновик приложению; весь workflow занял {took}; "
            f"{_cost_note(body.get('cost_usd'))}",
            "employee": _outcome(call),
        },
        extra={
            "classify_answer": {
                "badges": {"real": (fr.text(classify.get("model")), "info")},
                "cards": [("classify: токенов", span_tokens(classify), "")],
            },
            "respond_answer": {
                "badges": {"real": (fr.text(respond.get("model")), "info")},
                "cards": [("respond: токенов", span_tokens(respond), "")],
            },
            "respond_app": {
                "badges": {"real": (took, "info")},
                "cards": [("время workflow", took, "")],
            },
        },
    )
    return [*out, _spend_frame(act, "workflow")]


# --- verdict and output -----------------------------------------------------------------


def _group(call: Mapping[str, Any]) -> Any:
    return (fr.body_of(call).get("gateway") or {}).get("model_group")


def check(result: Result) -> list[Failure]:
    """Structural (spec.md §8.3): 200, path through support-real, real-app's spend grew,
    a trace with a model call exists. The label is not checked."""
    failures: list[Failure] = []
    for name in ("analyze", "workflow"):
        call = result.get(name) or {}
        got = (call.get("status"), _group(call))
        if got != (200, REAL_MODEL):
            failures.append(Failure(name, f"получено {got}, ожидалось (200, {REAL_MODEL!r})"))
        elif name == "workflow" and not fr.body_of(call).get("suggested_reply"):
            failures.append(Failure(name, "нет черновика ответа"))
        spend = (result.get("spend") or {}).get(name) or {}
        before, after = spend.get("before"), spend.get("after")
        if not (
            isinstance(before, int | float) and isinstance(after, int | float) and after > before
        ):
            failures.append(Failure("spend", f"{name}: расход {KEY_ALIAS} {before} → {after}"))
        trace = (result.get("traces") or {}).get(name) or {}
        llm = [s for s in trace.get("spans") or [] if s.get("name") == "llm.chat"]
        if not (trace.get("trace_id") and llm):
            failures.append(
                Failure("traces", f"{name}: trace {trace.get('trace_id')!r}, llm.chat {len(llm)}")
            )
    return failures


def reset() -> None:
    common.reset_stand()


def report(result: Result) -> list[str]:
    rows = []
    for name, path in (("analyze", "/analyze"), ("workflow", "/analyze/workflow")):
        call = result.get(name) or {}
        body = fr.body_of(call)
        usage = body.get("usage") or {}
        rows.append(
            [
                path,
                call.get("status"),
                _group(call),
                usage.get("prompt_tokens"),
                usage.get("completion_tokens"),
                common.usd(body.get("cost_usd")),
                fr.seconds(call.get("duration_ms")),
            ]
        )
    lines = common.table(["Вызов", "HTTP", "Группа", "Вход", "Выход", "Стоимость", "Время"], rows)
    lines.append("")
    for name in ("analyze", "workflow"):
        call = result.get(name) or {}
        if call.get("status") == 200:
            lines.append(f"{name}: {_label_line(fr.body_of(call))} (не входит в вердикт)")
        spend = (result.get("spend") or {}).get(name) or {}
        partial = (
            f" (шлюз записал ещё не весь запрос: ждали {fr.usd(spend.get('target'))})"
            if spend.get("complete") is False
            else ""
        )
        lines.append(
            f"{name}: расход {KEY_ALIAS} {fr.usd(spend.get('before'))} → "
            f"{fr.usd(spend.get('after'))}{partial}"
        )
    lines.append("Стоимость — в тестовых USD стенда; настоящий счёт — во внешнем шлюзе курса.")
    return lines


def links(base: dict[str, str]) -> list[tuple[str, str]]:
    return [
        (f"Admin UI gateway, раздел Logs: вызовы {KEY_ALIAS}", f"{base['gateway']}/ui"),
        ("Phoenix: trace запроса", base["phoenix"]),
    ]
