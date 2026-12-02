"""D11 alerts: the gateway's own alerts arrive at the local receiver (PRD §5, FR-06,
spec.md §6.5, §11 T13, V5).

Three acts, each one cause and the alert it produces, read back from the alert receiver
(`GET /alerts`, the same alerts `make logs-alerts` prints):

1. slow: the mock adds 3.5 s to `support-fast`; one `/analyze` request of team-alpha is
   served, slower than the gateway's 3 s threshold → `llm_too_slow`;
2. errors: the mock fails every `support-fast` call with 500; the app returns 502
   `upstream_error` after the gateway's retries → `llm_exceptions`;
3. budget: a key `alert-budget-demo` with a budget smaller than one call is spent; the
   next call is refused 429 `budget_exceeded` → `budget_alerts` "Budget Crossed".

The budget act is the last one: its refusal also produces an `llm_exceptions` alert,
which must not land in the errors act. An act counts only the alerts of its type that
arrived after it started (receiver ids). No secret of the stand may appear in any alert.
"""

from __future__ import annotations

import re
import time
from collections.abc import Mapping, Sequence
from typing import Any

from scenarios import common, stand
from scenarios import frames as fr
from scenarios.common import Failure, Result

ID = "D11"
TITLE = "Алерты: медленный запрос, сбой провайдера, исчерпанный бюджет"
CLIENT = "alpha"
CLIENT_KEY = "alpha-app"
MODEL = "support-fast"
TICKET = "T-07"
# spec.md §6.5: llm_too_slow above 3 s (config/litellm.yaml alerting_threshold).
THRESHOLD_S = 3
LATENCY_MS = 3500
FAILURE_STATUS = 500
BUDGET_ALIAS = "alert-budget-demo"
BUDGET_TEAM = "team-alpha"
BUDGET_MODEL = "support-smart"
# One classify call of T-07 on support-smart costs 0.0552 (tests/integration/test_budgets.py),
# so the first call crosses this budget and the second is refused.
BUDGET = 0.05
MAX_BUDGET_CALLS = 3
# The gateway queues alerts and sends them every second (compose.yaml,
# DEFAULT_FLUSH_INTERVAL_SECONDS); an alert is awaited this long at most.
ALERT_WAIT_S = 8.0
POLL_INTERVAL_S = 0.25
# The mock's error text (mock-provider), carried into the gateway's exception alert.
INJECTED = "Injected provider failure"
# What each act's alert must say: alert type, level, and texts it must contain.
ALERT_RULES: dict[str, tuple[str, str, tuple[str, ...]]] = {
    "slow": ("llm_too_slow", "Low", (MODEL, CLIENT_KEY, f"Alerting threshold: {THRESHOLD_S}s")),
    "errors": ("llm_exceptions", "High", (MODEL, INJECTED)),
    "budget": ("budget_alerts", "High", (BUDGET_ALIAS, "Budget Crossed")),
}
# Values of the stand that no alert may carry (invariant 1): the provider key, the
# gateway's master and salt keys (from .env) and every virtual key in use.
SECRET_ENV = ("MOCK_PROVIDER_KEY", "LITELLM_MASTER_KEY", "LITELLM_SALT_KEY")
MESSAGE_RE = re.compile(r"Message: (.+)")

GOAL = (
    "Gateway сам сообщает о проблемах: медленный ответ, сбой провайдера, исчерпанный "
    "бюджет приходят алертами в локальный приёмник (аналог канала в Slack)."
)
STEPS = (
    "Ключи демо-команд на месте (seed), mock-провайдер в ok; запоминаем последний алерт приёмника.",
    f"Акт 1 — медленный провайдер: +{LATENCY_MS} мс к {MODEL}. Запрос приложения "
    f"team-alpha (POST /analyze, client {CLIENT}, model {MODEL}).",
    f"Акт 2 — сбой провайдера: {MODEL} отвечает {FAILURE_STATUS} на каждый вызов. Тот же "
    "запрос через приложение.",
    f"Акт 3 — бюджет: ключ {BUDGET_ALIAS} с бюджетом {BUDGET}, запросы к {BUDGET_MODEL} "
    "через gateway, пока gateway не откажет.",
    "После каждого акта — ожидание алерта в приёмнике (gateway отправляет их раз в 1 с).",
)
EXPECTATIONS = {
    "slow": f"акт 1: запрос обслужен (200) медленнее {THRESHOLD_S} с; в приёмнике ровно один "
    f"алерт llm_too_slow (Low) с моделью {MODEL} и ключом {CLIENT_KEY}",
    "errors": f"акт 2: приложение отвечает 502 upstream_error (от gateway {FAILURE_STATUS}); "
    f"в приёмнике ровно один алерт llm_exceptions (High) об ошибке {MODEL}",
    "budget": "акт 3: первый запрос обслужен и пересёк бюджет, следующий — 429 "
    f"budget_exceeded; в приёмнике ровно один алерт budget_alerts (High) «Budget Crossed» "
    f"для {BUDGET_ALIAS}",
    "secrets": "ни в одном алерте нет ключа провайдера, master- и salt-ключей gateway и "
    "виртуальных ключей",
}
HOW_TO_READ = (
    "Алерты отправляет сам gateway (config/litellm.yaml, general_settings.alerting): это "
    "его штатные Slack-уведомления, адрес вебхука — локальный приёмник alert-receiver. "
    "Приложение об алертах ничего не знает.",
    f"Порог медленного ответа — {THRESHOLD_S} с (alerting_threshold). Алерт о сбое "
    "приходит один на запрос клиента, не на каждый повтор gateway.",
    "Алерт о бюджете приходит, когда gateway проверяет ключ перед следующим запросом и "
    "видит расход не меньше бюджета; повторный алерт по тому же ключу — не раньше чем "
    "через budget_alert_ttl (60 с на стенде).",
    "Отказ по бюджету gateway считает ещё и ошибкой запроса: в приёмнике рядом будет "
    "алерт llm_exceptions «Budget has been exceeded».",
    "Текст алерта о медленном ответе содержит первые 100 символов запроса — в реальной "
    "системе это персональные данные в канале алертов.",
    "Все алерты: make logs-alerts (одна JSON-строка на алерт) или GET /alerts приёмника.",
)


def setup() -> None:
    common.ensure_seed()


# --- run ----------------------------------------------------------------------


def last_alert_id(alerts: Sequence[Mapping[str, Any]]) -> int:
    return max((a.get("id") or 0 for a in alerts), default=0)


def summarize(alert: Mapping[str, Any], marks: Sequence[str]) -> dict[str, Any]:
    """What a check needs from one received alert: type, level, batch count, which of the
    expected texts it holds; plus its message line for the output (volatile)."""
    text = alert.get("text") or ""
    message = MESSAGE_RE.search(text)
    return {
        "alert_type": alert.get("alert_type"),
        "level": alert.get("level"),
        "count": alert.get("count"),
        "marks": {mark: mark in text for mark in marks},
        "alert_text": (message.group(1) if message else text.splitlines()[0])[:160],
    }


def _await_alerts(receiver: stand.AlertReceiver, act: str, after: int) -> dict[str, Any]:
    """Alerts of the act's type that arrived after id `after`, once one has arrived or the
    wait is over, and how long that took."""
    alert_type, _level, marks = ALERT_RULES[act]
    started = time.monotonic()
    while True:
        alerts = [a for a in receiver.alerts(alert_type) if (a.get("id") or 0) > after]
        if alerts or time.monotonic() - started > ALERT_WAIT_S:
            break
        time.sleep(POLL_INTERVAL_S)
    return {
        "alerts": [summarize(a, marks) for a in alerts],
        "duration_ms": round((time.monotonic() - started) * 1000),
    }


def _app_call(s: common.Stand) -> dict[str, Any]:
    ticket = common.fixture(TICKET)
    body = {"ticket_id": TICKET, "text": ticket["text"], "client": CLIENT, "model": MODEL}
    started = time.monotonic()
    call = s.app_post("/analyze", body)
    elapsed = time.monotonic() - started
    body = call["body"]
    error = body.get("error") if isinstance(body.get("error"), Mapping) else {}
    return {
        "status": call["status"],
        "model": body.get("model"),
        "error_type": error.get("type"),
        "upstream_status": error.get("upstream_status"),
        "slower_than_threshold": elapsed > THRESHOLD_S,
        "duration_ms": round(elapsed * 1000),
    }


def _gateway_call(s: common.Stand, key: str) -> dict[str, Any]:
    ticket = common.fixture(TICKET)
    response = s.gateway.chat(key, BUDGET_MODEL, stand.classify_prompt(TICKET, ticket["text"]))
    cost = response.headers.get("x-litellm-response-cost")
    return {
        "status": response.status_code,
        "cost_usd": float(cost) if cost is not None and response.status_code == 200 else None,
        "error_type": common.error_type(response.json()),
    }


def _act_slow(s: common.Stand, receiver: stand.AlertReceiver) -> dict[str, Any]:
    after = last_alert_id(receiver.alerts())
    s.mock.set_mode("primary", mode="latency", latency_ms=LATENCY_MS, model=MODEL)
    try:
        call = _app_call(s)
    finally:
        s.mock.reset()
    return {"latency_ms": LATENCY_MS, "call": call, **_await_alerts(receiver, "slow", after)}


def _act_errors(s: common.Stand, receiver: stand.AlertReceiver) -> dict[str, Any]:
    after = last_alert_id(receiver.alerts())
    s.mock.set_mode("primary", mode="error", status=FAILURE_STATUS, model=MODEL)
    try:
        before = s.mock.counters()["primary"]
        call = _app_call(s)
        # The gateway's tries of this one request, read from the mock (spec.md §8.1).
        now = s.mock.counters()["primary"]
    finally:
        s.mock.reset()
    call.pop("slower_than_threshold")
    tries = {name: now[name] - before[name] for name in ("requests", "injected")}
    return {
        "status": FAILURE_STATUS,
        "call": call,
        "mock": {"primary": tries},
        **_await_alerts(receiver, "errors", after),
    }


def _act_budget(s: common.Stand, receiver: stand.AlertReceiver) -> tuple[dict[str, Any], str]:
    after = last_alert_id(receiver.alerts())
    s.gateway.key_delete(row["token"] for row in s.gateway.keys(alias=BUDGET_ALIAS))
    spec = stand.KeySpec(BUDGET_ALIAS, BUDGET_TEAM, (BUDGET_MODEL,), BUDGET, 60, "")
    key = s.gateway.key_generate(spec)
    calls: list[dict[str, Any]] = []
    while len(calls) < MAX_BUDGET_CALLS:
        calls.append(_gateway_call(s, key))
        if calls[-1]["status"] != 200:
            break
    act = {"alias": BUDGET_ALIAS, "max_budget": BUDGET, "calls": calls}
    return {**act, **_await_alerts(receiver, "budget", after)}, key


def secrets_in(texts: Sequence[str], secrets: Mapping[str, str]) -> list[str]:
    """Names of the secrets whose value appears in any of the texts."""
    return sorted(
        name for name, value in secrets.items() if value and any(value in t for t in texts)
    )


IMITATION = "Имитация задержки и сбоя: mock-провайдер"
ACTS = (
    common.Act(
        name="1 · Медленный ответ",
        question=f"Провайдер стал отвечать за {LATENCY_MS / 1000:.1f} с. Узнает ли об этом "
        "кто-нибудь, кроме сотрудника?".replace(".", ",", 1),
        ticket=TICKET,
        keys=("slow",),
        team=f"team-alpha (ключ {CLIENT_KEY})",
        model=MODEL,
        call="POST /analyze (client alpha)",
        wait="ожидание алерта в приёмнике (до 8 с)",
    ),
    common.Act(
        name="2 · Сбой провайдера",
        question="Провайдер отвечает ошибкой на каждый вызов. Сколько алертов придёт — "
        "по одному на повтор или один?",
        ticket=TICKET,
        keys=("errors",),
        team=f"team-alpha (ключ {CLIENT_KEY})",
        model=MODEL,
        call="POST /analyze (client alpha)",
        wait="ожидание алерта в приёмнике (до 8 с)",
    ),
    common.Act(
        name="3 · Бюджет",
        question="Ключ с крошечным бюджетом. Когда придёт алерт — при пересечении или при отказе?",
        ticket=TICKET,
        keys=("budget", "alerts_seen", "secrets_in_alerts"),
        team=f"team-alpha (ключ {BUDGET_ALIAS}, бюджет {BUDGET})",
        model=BUDGET_MODEL,
        call="POST /v1/chat/completions шлюза (напрямую), пока не откажет",
        direct=True,
        wait="ожидание алерта в приёмнике (до 8 с)",
    ),
)


def run_act(k: int, state: Result) -> Result:
    receiver = stand.connect_alerts()
    try:
        with common.connect() as s:
            if k == 0:
                s.mock.reset()
                state["slow"] = _act_slow(s, receiver)
            elif k == 1:
                state["errors"] = _act_errors(s, receiver)
            else:
                budget, budget_key = _act_budget(s, receiver)
                state["budget"] = budget
                secrets = {name: s.env.get(name, "") for name in SECRET_ENV}
                secrets |= {f"virtual key {name}": value for name, value in s.keys.items()}
                secrets[f"virtual key {BUDGET_ALIAS}"] = budget_key
                texts = [a.get("text") or "" for a in receiver.alerts()]
                state["alerts_seen"] = bool(texts)
                state["secrets_in_alerts"] = secrets_in(texts, secrets)
    finally:
        receiver.close()
    return common.act_result(ACTS, k, state)


def run() -> Result:
    return common.run_acts(run_act, len(ACTS))


def _crossed(call: Mapping[str, Any], act: Mapping[str, Any]) -> bool | None:
    cost, budget = call.get("cost_usd"), act.get("max_budget")
    if not isinstance(cost, int | float) or not isinstance(budget, int | float):
        return None
    return cost >= budget


def frames(act: Result) -> list[fr.Frame]:
    """The cause of the act on the request path, then the alert the receiver got."""
    k = act["act"]
    name = ACTS[k].keys[0]
    data = act[name]
    alerts = data.get("alerts") or []
    out: list[fr.Frame] = []
    if k < 2:
        call = data.get("call") or {}
        status = call.get("status")
        cause = (
            f"Mock: +{fr.text(data.get('latency_ms'))} мс к {MODEL}"
            if k == 0
            else f"Mock: {fr.text(data.get('status'))} на каждый вызов {MODEL}"
        )
        badge = (cause.removeprefix("Mock: "), "warn" if k == 0 else "err")
        primary = "cool" if k == 0 else "err"
        out.append(
            fr.frame(
                f"{cause}: так настроен mock-провайдер перед запросом",
                nodes={"primary": primary},
                badges={"primary": badge},
            )
        )
        captions = {
            "send": f"Сотрудник отправляет обращение {TICKET}",
            "gateway": f"Приложение идёт в шлюз с ключом {CLIENT_KEY}, модель {MODEL}",
            "call": "Шлюз отправляет запрос на primary",
        }
        if status == 200:
            out += fr.request(
                fr.app_call_path(),
                {
                    **captions,
                    "answer": f"Primary отвечает с задержкой: HTTP 200 через "
                    f"{fr.seconds(call.get('duration_ms'))}",
                    "app": "Шлюз возвращает ответ приложению; ответ медленнее порога шлюза: "
                    f"{fr.text(call.get('slower_than_threshold'))}",
                    "employee": f"Сотрудник получает HTTP 200 через "
                    f"{fr.seconds(call.get('duration_ms'))}",
                },
                view=fr.brief_view(call, TICKET),
                status=status,
                extra={
                    "call": {"nodes": {"primary": primary}, "badges": {"primary": badge}},
                    "answer": {
                        "nodes": {"primary": primary},
                        "badges": {"gw": (fr.seconds(call.get("duration_ms")), "warn")},
                    },
                    "employee": {
                        "cards": [
                            ("HTTP сотруднику", status, "ok"),
                            ("время ответа", fr.seconds(call.get("duration_ms")), "warn"),
                        ]
                    },
                },
            )
        else:
            upstream = fr.text(call.get("upstream_status"))
            tries = fr.counted(data.get("mock") or {}, "primary")
            tries_badge = fr.counter_badge(data.get("mock") or {}, "primary") or (upstream, "err")
            out += fr.request(
                [
                    ("send", "client_app", False),
                    ("gateway", "app_gw", False),
                    ("call", "gw_primary", False),
                    ("failed", "gw_primary", True),
                    ("app", "app_gw", True),
                    ("employee", "client_app", True),
                ],
                {
                    **captions,
                    "failed": _failed_caption(upstream, tries),
                    "app": f"Шлюз сдаётся и отвечает приложению {upstream}",
                    "employee": f"Приложение отвечает {fr.text(status)} "
                    f"{fr.text(call.get('error_type'))}",
                },
                view=fr.brief_view(call, TICKET),
                status=status,
                extra={
                    "call": {"nodes": {"primary": primary}, "badges": {"primary": badge}},
                    "failed": {
                        "err": ["gw_primary"],
                        "nodes": {"primary": "err"},
                        "badges": {"primary": tries_badge},
                        "cards": [("вызовов провайдера", tries[0], "err")],
                    },
                    "app": {
                        "err": ["app_gw"],
                        "nodes": {"gw": "err", "primary": "err"},
                        "badges": {"primary": tries_badge, "gw": (upstream, "err")},
                    },
                    "employee": {
                        "err": ["client_app"],
                        "nodes": {"gw": "err", "primary": "err", "app": "err"},
                        "badges": {"primary": tries_badge, "gw": (upstream, "err")},
                        "cards": [("HTTP сотруднику", status, "err")],
                    },
                },
            )
    else:
        calls = data.get("calls") or []
        out.append(
            fr.frame(
                f"{fr.DIRECT.capitalize()}: ключ {data.get('alias')} с бюджетом "
                f"{fr.text(data.get('max_budget'))}, модель {BUDGET_MODEL}",
                nodes={"gw": "active"},
                badges={"gw": ("напрямую", "info")},
            )
        )
        for n, call in enumerate(calls, 1):
            status = call.get("status")
            cards = [("запрос", f"{n}/{len(calls)}", ""), ("HTTP", status, fr.http_kind(status))]
            if status == 200:
                out += fr.request(
                    fr.direct_path(),
                    {
                        "call": f"Запрос {n}: шлюз отправляет его на primary",
                        "answer": f"Запрос {n}: HTTP 200, стоимость {fr.usd(call.get('cost_usd'))} "
                        f"— расход не меньше бюджета: {fr.text(_crossed(call, data))}",
                    },
                    view=fr.direct_view(call, TICKET),
                    status=status,
                    extra={
                        "answer": {
                            "badges": {"gw": (fr.usd(call.get("cost_usd")), "warn")},
                            "cards": cards,
                        }
                    },
                )
            else:
                refusal = f"{fr.text(status)} {fr.text(call.get('error_type'))}"
                out.append(
                    fr.frame(
                        f"Запрос {n}: шлюз отказывает сам — {refusal}",
                        nodes={"gw": "err", "primary": "idle"},
                        badges={"gw": (refusal, "err")},
                        cards=cards,
                        view=fr.direct_view(call, TICKET),
                    )
                )
    first = alerts[0] if alerts else {}
    label = f"{fr.text(first.get('alert_type'))} · {fr.text(first.get('level'))}"
    out.append(
        fr.wait_step(
            ACTS[k].wait,
            why="шлюз отправляет алерты из очереди раз в секунду",
            nodes={"alerts": "active"},
        )
    )
    out.append(
        fr.frame(
            (
                f"После ответа: шлюз сам отправил алерт в приёмник через "
                f"{fr.seconds(data.get('duration_ms'))}: "
                f"{label}. Текст: {fr.text(first.get('alert_text'))}"
            )
            if alerts
            else "Алерт в приёмник не пришёл",
            packet="gw_alerts" if alerts else None,
            lit=["gw_alerts"] if alerts else [],
            nodes={"alerts": "err" if alerts else "idle"},
            badges={"alerts": (label if alerts else "0", "err" if alerts else "warn")},
            cards=[("алертов этого типа", len(alerts), "warn" if alerts else "")],
        )
    )
    if k == 2:
        found = act.get("secrets_in_alerts")
        out.append(
            fr.frame(
                "Ни в одном алерте нет ключей стенда"
                if found == []
                else f"В алертах найдены секреты: {', '.join(found or ['нет данных'])}",
                nodes={"alerts": "ok" if found == [] else "err"},
                badges={
                    "alerts": (f"секретов: {len(found or [])}", "ok" if found == [] else "err")
                },
                cards=[("секретов в алертах", len(found) if found is not None else None, "ok")],
            )
        )
    return out


def _failed_caption(upstream: str, tries: tuple[Any, Any]) -> str:
    """What the primary did with the request: the gateway's tries from the mock's
    counters when the act recorded them."""
    requests, injected = tries
    if not isinstance(requests, int):
        return f"Primary отвечает ошибкой {upstream}; шлюз повторяет по своим настройкам"
    return (
        f"Primary отвечает ошибкой {upstream}: шлюз сделал {fr.calls(requests)} — первый и "
        f"{requests - 1} {fr.plural(requests - 1, 'повтор', 'повтора', 'повторов')}, "
        f"сбоев {fr.text(injected)}"
    )


# --- check --------------------------------------------------------------------


def alert_problem(act: str, alerts: Sequence[Mapping[str, Any]]) -> str:
    """Why `alerts` are not exactly one alert of the act's type, level and texts, or ""."""
    alert_type, level, marks = ALERT_RULES[act]
    if len(alerts) != 1:
        return f"алертов {alert_type}: {len(alerts)}, ожидался один"
    alert = alerts[0]
    got = (alert.get("alert_type"), alert.get("level"), alert.get("count"))
    if got != (alert_type, level, 1):
        return f"алерт {got[0]}, уровень {got[1]}, в пачке {got[2]}"
    missing = [m for m in marks if not (alert.get("marks") or {}).get(m)]
    if missing:
        return f"в тексте алерта нет: {', '.join(missing)}"
    return ""


def _check_slow(act: Mapping[str, Any]) -> list[Failure]:
    call = act.get("call") or {}
    got = (call.get("status"), call.get("model"), call.get("slower_than_threshold"))
    if got != (200, MODEL, True):
        problem = f"запрос: HTTP {got[0]}, модель {got[1]}, медленнее порога: {got[2]}"
    else:
        problem = alert_problem("slow", act.get("alerts") or [])
    return [Failure("slow", problem)] if problem else []


def _check_errors(act: Mapping[str, Any]) -> list[Failure]:
    call = act.get("call") or {}
    got = (call.get("status"), call.get("error_type"), call.get("upstream_status"))
    if got != (502, "upstream_error", FAILURE_STATUS):
        problem = f"запрос: HTTP {got[0]} {got[1]} (gateway {got[2]})"
    else:
        problem = alert_problem("errors", act.get("alerts") or [])
    return [Failure("errors", problem)] if problem else []


def _check_budget(act: Mapping[str, Any]) -> list[Failure]:
    calls = act.get("calls") or []
    shape = [(c.get("status"), c.get("error_type")) for c in calls]
    first_cost = calls[0].get("cost_usd") if calls else None
    if shape != [(200, None), (429, "budget_exceeded")] or not (
        isinstance(first_cost, int | float) and first_cost >= (act.get("max_budget") or 0)
    ):
        problem = f"ответы {shape}, стоимость первого {first_cost}, бюджет {act.get('max_budget')}"
    else:
        problem = alert_problem("budget", act.get("alerts") or [])
    return [Failure("budget", problem)] if problem else []


def check(result: Result) -> list[Failure]:
    failures = _check_slow(result.get("slow") or {})
    failures += _check_errors(result.get("errors") or {})
    failures += _check_budget(result.get("budget") or {})
    found = result.get("secrets_in_alerts")
    if not result.get("alerts_seen") or found != []:
        detail = f"найдены: {', '.join(found)}" if found else "алертов не получено"
        failures.append(Failure("secrets", detail))
    return failures


def reset() -> None:
    common.reset_stand()


# --- output -------------------------------------------------------------------


def _answer(call: Mapping[str, Any]) -> str:
    if call.get("status") == 200:
        return "200"
    if call.get("upstream_status"):
        return f"{call.get('status')} {call.get('error_type')} (gateway {call['upstream_status']})"
    return f"{call.get('status')} {call.get('error_type')}"


def _short(text: str, width: int = 66) -> str:
    """An alert's message on one output line (the output is read over Zoom)."""
    text = text.replace("`", "")
    return text if len(text) <= width else text[: width - 1] + "…"


def _alert_lines(act: Mapping[str, Any]) -> list[str]:
    alerts = act.get("alerts") or []
    if not alerts:
        return [f"  алерт: не пришёл за {ALERT_WAIT_S:.0f} с"]
    lines = []
    for alert in alerts:
        lines.append(
            f"  алерт: {alert.get('alert_type')} ({alert.get('level')}), "
            f"через {act.get('duration_ms')} мс"
        )
        lines.append(f"    «{_short(alert.get('alert_text') or '')}»")
    return lines


def _tries(act: Mapping[str, Any]) -> str:
    requests, injected = fr.counted(act.get("mock") or {}, "primary")
    return "—" if requests is None else f"{requests} ({injected})"


def report(result: Result) -> list[str]:
    slow, errors, budget = result["slow"], result["errors"], result["budget"]
    call = slow.get("call") or {}
    lines = [
        f"Акт 1 — +{slow.get('latency_ms')} мс к {MODEL}:",
        f"  запрос приложения: {_answer(call)} за {call.get('duration_ms')} мс",
    ]
    lines += _alert_lines(slow)
    lines += [
        "",
        f"Акт 2 — {MODEL} отвечает {errors.get('status')}:",
        f"  запрос приложения: {_answer(errors.get('call') or {})}",
        f"  вызовов провайдера (сбоев): {_tries(errors)}",
    ]
    lines += _alert_lines(errors)
    answers = ", ".join(_answer(c) for c in budget.get("calls") or [])
    lines += [
        "",
        f"Акт 3 — ключ {budget.get('alias')}, бюджет {budget.get('max_budget')}:",
        f"  запросы через gateway: {answers or '—'}",
    ]
    lines += _alert_lines(budget)
    found = result.get("secrets_in_alerts") or []
    lines += ["", f"Секреты в текстах алертов: {', '.join(found) if found else 'нет'}"]
    return lines


def links(base: dict[str, str]) -> list[tuple[str, str]]:
    return [
        ("Алерты в приёмнике (JSON)", f"{base['alerts']}/alerts"),
        ("Лог приёмника: одна строка на алерт", "make logs-alerts"),
        (
            "Admin UI gateway: Logs — медленный, сбойный и отклонённый запросы",
            f"{base['gateway']}/ui",
        ),
    ]
