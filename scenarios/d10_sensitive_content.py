"""D10 sensitive content: redaction of traces (PRD §5, FR-05, spec.md §9, §11 T14).

The fixture T-16 holds a synthetic e-mail and an obviously fake card number. The
same workflow request is sent twice: with the app's own trace content policy
(`TRACE_CONTENT`, `full` by default) and narrowed to `redacted` by the request
header `X-Trace-Content`, which a caller may use to narrow, never to widen. Both
traces are read back from Phoenix, the app's spans and the gateway's; the result
records, per span, which of the two strings appear anywhere in it, which content
attributes show text and which hold a redaction placeholder, and the ids it keeps.
"""

from __future__ import annotations

import json
import re
from collections.abc import Mapping
from typing import Any

from scenarios import common, stand
from scenarios import frames as fr
from scenarios.common import Failure, Result

ID = "D10"
TITLE = "Чувствительные данные: redaction в trace"
TICKET = "T-16"
CLIENT = "alpha"
# Request header of the app that narrows one request's trace content (spec.md §9).
TRACE_CONTENT_HEADER = "X-Trace-Content"
RUNS = ("full", "redacted")
EMAIL_RE = re.compile(r"[\w.+-]+@example\.com")
CARD_RE = re.compile(r"\d{4} \d{4} \d{4} \d{4}")
# Attributes that carry prompt or answer text (OpenInference names; the app and the
# gateway use the same ones).
CONTENT_KEY_RE = re.compile(
    r"^(input\.value|output\.value|llm\.(input|output)_messages\.\d+\.message\.content)$"
)
# Placeholders of hidden text: the app's (OpenInference) and the gateway's.
PLACEHOLDERS = frozenset({"__REDACTED__", "redacted-by-litellm"})
APP_LLM_SPAN = "llm.chat"
GATEWAY_SPANS = ("litellm_proxy_request", "litellm_request")
GOAL = (
    "Обращение T-16 содержит синтетический e-mail и номер карты. В режиме full они видны "
    "в trace — и в span приложения, и в span gateway; в режиме redacted текста промпта "
    "и ответа нет нигде, а идентификаторы для поиска остаются."
)
STEPS = (
    "Сброс режима mock-провайдера в ok; ключи демо-команд на месте (seed).",
    f"POST /analyze/workflow (optimized) с обращением {TICKET} без заголовка: режим "
    "трассировки задаёт настройка приложения TRACE_CONTENT (по умолчанию full).",
    f"Тот же запрос с заголовком {TRACE_CONTENT_HEADER}: redacted — режим сужается для "
    "одного запроса; приложение просит gateway скрыть сообщения "
    "(заголовок x-litellm-enable-message-redaction).",
    "Оба trace из Phoenix: в каждом span ищем e-mail и номер карты, смотрим атрибуты с "
    "текстом промпта и ответа и идентификаторы.",
)
EXPECTATIONS = {
    "requests": "оба запроса отвечают 200 с разметкой T-16; оба trace найдены в Phoenix "
    f"по request ID, в каждом {stand.WORKFLOW_TRACE_SPANS} span",
    "full": "full: e-mail и номер карты видны в span приложения и в span gateway — "
    "так выглядит утечка, которую закрывает redaction",
    "redacted": "redacted: ни e-mail, ни номера карты нет ни в одном span; текст промпта "
    "и ответа заменён заглушкой и у приложения, и у gateway",
    "ids": "redacted: request ID в корне и в span gateway, ID обращения в шагах, модель "
    "в LLM-span — по ним запрос по-прежнему находится",
}
HOW_TO_READ = (
    "Режим сервера задаёт TRACE_CONTENT в .env (full или redacted, после правки — "
    f"make up). Заголовок {TRACE_CONTENT_HEADER} может только сузить режим до redacted, "
    "расширить его до full нельзя.",
    "Заглушки: __REDACTED__ — у приложения (соглашение OpenInference), "
    "redacted-by-litellm — у gateway.",
    "Логи приложения не содержат текст обращений и ответов ни в одном режиме (make logs-app).",
    "Стоимость — из gateway; суммы trace в Phoenix завышены втрое (ограничение L4).",
)


def sensitive_strings() -> dict[str, str]:
    """The synthetic e-mail and card number of the fixture (spec.md §9, D10)."""
    text = common.fixture(TICKET)["text"]
    return {"email": EMAIL_RE.search(text).group(0), "card": CARD_RE.search(text).group(0)}


def setup() -> None:
    common.ensure_seed()


IMITATION = None
ACTS = (
    common.Act(
        name="1 · Trace как есть (full)",
        question=f"В обращении {TICKET} e-mail и номер карты. Где они окажутся после запроса?",
        ticket=TICKET,
        keys=("full",),
        team="team-alpha (ключ alpha-app)",
        model="support-fast + support-smart (optimized)",
        call="POST /analyze/workflow без заголовка",
        wait="ожидание trace в Phoenix (до 15 с)",
    ),
    common.Act(
        name="2 · Redacted",
        question="Тот же запрос с заголовком redacted. Можно ли убрать данные из trace, не "
        "потеряв поиск по нему?",
        ticket=TICKET,
        keys=("redacted",),
        team="team-alpha (ключ alpha-app)",
        model="support-fast + support-smart (optimized)",
        call=f"POST /analyze/workflow с {TRACE_CONTENT_HEADER}: redacted",
        wait="ожидание trace в Phoenix (до 15 с)",
    ),
)


def run_act(k: int, state: Result) -> Result:
    """Act k: the request of RUNS[k] (one request per act, spec.md §8.1 rule 4) and its
    trace read back from Phoenix."""
    name = RUNS[k]
    ticket = common.fixture(TICKET)
    body = {"ticket_id": TICKET, "text": ticket["text"], "client": CLIENT, "mode": "optimized"}
    headers = {TRACE_CONTENT_HEADER: "redacted"} if name == "redacted" else None
    needles = sensitive_strings()
    with common.connect() as s:
        call = s.app_post("/analyze/workflow", body, headers=headers)
    phoenix = stand.connect_phoenix()
    try:
        request_id = (call.get("body") or {}).get("request_id")
        trace_id, spans = (None, [])
        if request_id:
            trace_id, spans = phoenix.wait_for_trace(request_id, stand.WORKFLOW_TRACE_SPANS)
        state[name] = {
            "call": call,
            "trace_id": trace_id,
            "trace_url": phoenix.trace_url(trace_id) if trace_id else None,
            "spans": [_span_view(depth, span, needles) for depth, span in common.span_tree(spans)],
        }
    finally:
        phoenix.close()
    return common.act_result(ACTS, k, state)


def run() -> Result:
    return common.run_acts(run_act, len(ACTS))


def frames(act: Result) -> list[fr.Frame]:
    """The act's workflow request call by call, then what its trace in Phoenix holds."""
    name = RUNS[act["act"]]
    run_ = act[name]
    call, spans = run_["call"], run_.get("spans") or []
    status = call.get("status")
    policy = spans[0]["ids"]["trace_content"] if spans else None
    leaking = [s for s in spans if s.get("found")]
    found = sorted({f for s in leaking for f in s["found"]})
    hidden = sum(1 for s in spans if s.get("hidden"))
    title = "без заголовка" if name == "full" else f"с {TRACE_CONTENT_HEADER}: redacted"
    steps = fr.workflow_calls(spans)

    def model(step: str) -> str:
        return fr.text((((steps.get(step) or {}).get("call") or {}).get("ids") or {}).get("model"))

    out = fr.request(
        fr.workflow_path(),
        {
            "send": f"Сотрудник отправляет обращение {TICKET} {title}: workflow optimized",
            "classify_gateway": f"classify: приложение идёт в шлюз, модель {model('classify')}",
            "classify_call": f"Шлюз отправляет classify ({model('classify')}) на primary",
            "classify_answer": "Primary отвечает на classify",
            "classify_app": "Шлюз возвращает результат classify приложению",
            "context": "Приложение загружает контекст клиента, без шлюза",
            "respond_gateway": f"respond: приложение снова идёт в шлюз, модель {model('respond')}",
            "respond_call": f"Шлюз отправляет respond ({model('respond')}) на primary",
            "respond_answer": "Primary отвечает черновиком ответа",
            "respond_app": "Шлюз возвращает черновик приложению",
            "employee": f"Сотрудник получает ответ: HTTP {fr.text(status)}",
        },
        view=fr.app_view(call, TICKET, trace_url=run_.get("trace_url")),
        status=status,
        extra={"employee": {"cards": [("HTTP сотруднику", status, fr.http_kind(status))]}},
    )
    what = ", ".join({"email": "e-mail", "card": "номер карты"}.get(f, f) for f in found)
    out.append(
        fr.wait_step(
            ACTS[act["act"]].wait,
            why="приложение и шлюз отправляют span в Phoenix пакетами, поиск trace повторяется",
            nodes={"phoenix": "active"},
        )
    )
    out.append(
        fr.frame(
            f"После ответа — trace в Phoenix (режим {fr.text(policy)}): "
            + (
                f"{what} видны в {len(leaking)} span из {len(spans)}: у приложения — "
                f"{fr.text(any(sp['name'] == APP_LLM_SPAN for sp in leaking))}, у шлюза — "
                f"{fr.text(any(sp['name'] in GATEWAY_SPANS for sp in leaking))}"
                if leaking
                else f"данных нет ни в одном из {len(spans)} span, текст заменён "
                f"заглушкой в {hidden}; request ID и ID обращения на месте"
            ),
            packet="app_phoenix",
            lit=["app_phoenix", "gw_phoenix"],
            nodes={"phoenix": "err" if leaking else "ok"},
            badges={
                "phoenix": (
                    f"{len(leaking)} span с данными" if leaking else "0 span с данными",
                    "err" if leaking else "ok",
                )
            },
            cards=[
                (f"span с данными ({name})", len(leaking), "err" if leaking else "ok"),
                (f"span с заглушкой ({name})", hidden, ""),
            ],
        )
    )
    return out


def _needle_re(needle: str) -> re.Pattern[str]:
    """A sensitive string as a search pattern. A number (the card) is compared on its
    digits: it is found written with spaces, dashes or no separators at all."""
    digits = re.sub(r"\D", "", needle)
    if len(digits) >= 12 and not re.search(r"[^\d\s-]", needle):
        return re.compile(r"(?<!\d)" + r"\D?".join(digits) + r"(?!\d)")
    return re.compile(re.escape(needle))


def _span_view(depth: int, span: Mapping[str, Any], needles: Mapping[str, str]) -> dict[str, Any]:
    """One span as Phoenix returned it, reduced to what D10 judges: which sensitive
    strings occur anywhere in it, its content attributes split into shown and hidden,
    and its ids."""
    text = json.dumps(span, ensure_ascii=False)
    patterns = {name: _needle_re(needle) for name, needle in needles.items()}
    attributes = span.get("attributes") or {}
    content = {k: v for k, v in attributes.items() if CONTENT_KEY_RE.match(k)}
    return {
        "name": span["name"],
        "depth": depth,
        "found": sorted(name for name, pattern in patterns.items() if pattern.search(text)),
        "shown": sorted(k for k, v in content.items() if v not in PLACEHOLDERS),
        "hidden": sorted(k for k, v in content.items() if v in PLACEHOLDERS),
        "ids": {
            "request_id": attributes.get("app.request_id")
            or attributes.get("metadata.requester_metadata.request_id"),
            "ticket_id": attributes.get("app.ticket_id"),
            "model": attributes.get("llm.model_name"),
            "trace_content": attributes.get("app.trace_content"),
        },
    }


def _named(spans: list[Mapping[str, Any]], *names: str) -> list[Mapping[str, Any]]:
    return [s for s in spans if s["name"] in names]


def check(result: Result) -> list[Failure]:
    failures: list[Failure] = []
    labels = common.fixture(TICKET)
    for name in RUNS:
        run_ = result[name]
        call, body = run_["call"], run_["call"].get("body") or {}
        got = (call.get("status"), body.get("category"), body.get("priority"))
        if got != (200, labels["category"], labels["priority"]) or len(run_["spans"]) != (
            stand.WORKFLOW_TRACE_SPANS
        ):
            failures.append(
                Failure(
                    "requests",
                    f"{name}: ответ {got}, trace {run_.get('trace_id')}, "
                    f"span: {len(run_['spans'])}",
                )
            )
    if failures:
        return failures

    full = result["full"]["spans"]
    policy = full[0]["ids"]["trace_content"]
    app_found = {f for s in _named(full, APP_LLM_SPAN) for f in s["found"]}
    gateway_found = {f for s in _named(full, *GATEWAY_SPANS) for f in s["found"]}
    if policy != "full" or app_found != {"email", "card"} or gateway_found != {"email", "card"}:
        detail = f"режим {policy!r}; у приложения {sorted(app_found)}, у gateway "
        detail += f"{sorted(gateway_found)}"
        if policy == "redacted":
            detail += " (приложение запущено с TRACE_CONTENT=redacted)"
        failures.append(Failure("full", detail))

    redacted = result["redacted"]["spans"]
    leaks = [(s["name"], s["found"], s["shown"]) for s in redacted if s["found"] or s["shown"]]
    unhidden = [
        s["name"] for s in _named(redacted, APP_LLM_SPAN, *GATEWAY_SPANS) if not s["hidden"]
    ]
    if redacted[0]["ids"]["trace_content"] != "redacted" or leaks or unhidden:
        failures.append(
            Failure(
                "redacted",
                f"режим {redacted[0]['ids']['trace_content']!r}; текст виден: {leaks}; "
                f"без заглушки: {unhidden}",
            )
        )

    request_id = (result["redacted"]["call"].get("body") or {}).get("request_id")
    problems = []
    if redacted[0]["ids"]["request_id"] != request_id:
        problems.append("корень без request ID")
    steps = [s for s in redacted if s["depth"] == 1]
    if [s["ids"]["ticket_id"] for s in steps] != [TICKET] * 3:
        problems.append(f"ID обращения в шагах: {[s['ids']['ticket_id'] for s in steps]}")
    if any(not s["ids"]["model"] for s in _named(redacted, APP_LLM_SPAN, *GATEWAY_SPANS)):
        problems.append("LLM-span без модели")
    proxies = _named(redacted, GATEWAY_SPANS[0])
    if not proxies or any(s["ids"]["request_id"] != request_id for s in proxies):
        problems.append("span gateway без request ID")
    if problems:
        failures.append(Failure("ids", "; ".join(problems)))
    return failures


def reset() -> None:
    common.reset_stand()


def _mark(span: Mapping[str, Any], what: str) -> str:
    return "да" if what in span["found"] else "—"


def _content(span: Mapping[str, Any]) -> str:
    if span["shown"]:
        return "текст"
    return "заглушка" if span["hidden"] else ""


def report(result: Result) -> list[str]:
    lines: list[str] = []
    for name in RUNS:
        run_ = result[name]
        body = run_["call"].get("body") or {}
        spans = run_["spans"]
        policy = spans[0]["ids"]["trace_content"] if spans else None
        lines += [
            f"Запрос {name} (режим в trace: {policy})",
            f"Request ID: {body.get('request_id')}",
            "Trace в Phoenix:",
            f"  {run_.get('trace_url') or 'не найден'}",
        ]
        rows = [
            [
                "  " * s["depth"] + s["name"],
                _mark(s, "email"),
                _mark(s, "card"),
                _content(s),
                s["ids"]["ticket_id"] or s["ids"]["model"] or "",
            ]
            for s in spans
        ]
        lines += common.table(["Span", "e-mail", "Карта", "Промпт/ответ", "ID / модель"], rows)
        lines += [f"Стоимость по gateway: {common.usd(body.get('cost_usd'))} тестовых USD", ""]
    return lines[:-1]


def links(base: dict[str, str]) -> list[tuple[str, str]]:
    return [
        ("Phoenix, проект support-assistant: оба trace по ссылкам выше", base["phoenix"]),
        ("Логи приложения: request ID есть, текста обращения нет", "make logs-app"),
    ]
