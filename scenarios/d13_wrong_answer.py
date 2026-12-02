"""D13 HTTP 200, but wrong: a technically successful answer with the wrong content
(spec.md §8.2, §6.1, §11 T24; program, session 2, "Неверный результат при HTTP 200").

Act 1: `/analyze` on T-04 with `support-fast` through the app. The mock's answer table
holds a declared misclassification of T-04 for `support-fast` (spec.md §6.1, scripted,
invariant 3): the app answers 200 with a category that differs from the fixture's label.
Act 2: the same ticket on `support-smart` answers 200 with the label's category and
priority. The check of the answer against the label is the "проверка ответа": the HTTP
status says nothing about it.
"""

from __future__ import annotations

import textwrap
from collections.abc import Mapping
from typing import Any

from scenarios import common
from scenarios import frames as fr
from scenarios.common import Failure, Result

ID = "D13"
TITLE = "200, но неверно: технически успешный ответ с неверным содержанием"
TICKET = "T-04"
CLIENT = "alpha"
WRONG_MODEL, RIGHT_MODEL = "support-fast", "support-smart"
# Russian names of the categories and priorities, as the demo page shows them.
CATEGORY_RU = {
    "booking": "бронирование",
    "payment": "оплата",
    "account": "аккаунт",
    "technical": "техническая проблема",
}
PRIORITY_RU = {"high": "высокий", "medium": "средний", "low": "низкий"}
GOAL = (
    "Запрос прошёл без единой ошибки: HTTP 200, токены, стоимость — а категория обращения "
    "неверная. Технический мониторинг этого не видит; видит только проверка ответа по "
    "разметке."
)
STEPS = (
    "Ключи демо-команд на месте (seed); mock-провайдер в ok.",
    f"Акт 1 — POST /analyze: обращение {TICKET} от team-alpha на {WRONG_MODEL}; ответ "
    "сверяем с разметкой фикстуры (категория и приоритет).",
    f"Акт 2 — то же обращение на {RIGHT_MODEL}; та же проверка.",
)
EXPECTATIONS = {
    "http_ok": "оба ответа — HTTP 200 без ошибки, со стоимостью от шлюза",
    "wrong": f"акт 1: категория ответа {WRONG_MODEL} не совпала с разметкой {TICKET}",
    "right": f"акт 2: категория и приоритет ответа {RIGHT_MODEL} совпали с разметкой",
}
HOW_TO_READ = (
    "Неверный результат при HTTP 200 — почему технического мониторинга недостаточно "
    "(занятие 2): статус, время ответа, токены и стоимость у обоих запросов нормальные; "
    "ошибку видно только при сравнении содержания с ожидаемым.",
    "Проверка ответа здесь — сравнение категории и приоритета с разметкой фикстуры "
    "(scenarios/fixtures/requests.json). В эксплуатации её роль играют выборочная "
    "проверка, отзывы сотрудников и оценочный набор.",
    f"Неверный ответ {WRONG_MODEL} на {TICKET} задан в таблице ответов mock-провайдера "
    "(одна из трёх объявленных ошибок, spec.md §6.1), а не измерен на настоящей модели: "
    "это иллюстрация, а не оценка качества модели.",
)


def setup() -> None:
    common.ensure_seed()


IMITATION = "Неверный ответ задан в таблице mock-провайдера"
ACTS = (
    common.Act(
        name="1 · Дешёвая модель",
        question="Ответ пришёл: HTTP 200, без ошибок, быстро и дёшево. Всё в порядке?",
        ticket=TICKET,
        keys=("fast",),
        team="team-alpha (ключ alpha-app)",
        model=WRONG_MODEL,
        call="POST /analyze (client alpha)",
    ),
    common.Act(
        name="2 · Модель умнее",
        question="То же обращение на другой модели. Чем отличаются ответы — и где это видно?",
        ticket=TICKET,
        keys=("smart",),
        team="team-alpha (ключ alpha-app)",
        model=RIGHT_MODEL,
        call="POST /analyze (client alpha)",
    ),
)


def run_act(k: int, state: Result) -> Result:
    """One /analyze call on the act's model, with the fixture's label next to it."""
    model, name = (WRONG_MODEL, "fast") if k == 0 else (RIGHT_MODEL, "smart")
    fixture = common.fixture(TICKET)
    body = {"ticket_id": TICKET, "text": fixture["text"], "model": model, "client": CLIENT}
    with common.connect() as s:
        call = s.app_post("/analyze", body)
    state[name] = {
        "model": model,
        "call": call,
        "label": {"category": fixture["category"], "priority": fixture["priority"]},
    }
    return common.act_result(ACTS, k, state)


def run() -> Result:
    return common.run_acts(run_act, len(ACTS))


# --- figures of a result ---------------------------------------------------------------


def verdict(entry: Mapping[str, Any]) -> dict[str, Any]:
    """The check of one answer against the label: which fields match."""
    body = fr.body_of(entry.get("call") or {})
    label = entry.get("label") or {}
    return {
        "category": body.get("category"),
        "priority": body.get("priority"),
        "category_ok": body.get("category") == label.get("category"),
        "priority_ok": body.get("priority") == label.get("priority"),
    }


def ru(value: Any, names: Mapping[str, str]) -> str:
    return names.get(value, fr.text(value)) if isinstance(value, str) else fr.text(value)


# --- frames ----------------------------------------------------------------------------


def frames(act: Result) -> list[fr.Frame]:
    name = "fast" if act["act"] == 0 else "smart"
    entry = act[name]
    call = entry.get("call") or {}
    status = call.get("status")
    body = fr.body_of(call)
    label = entry.get("label") or {}
    v = verdict(entry)
    model = entry.get("model")
    got = f"{ru(v['category'], CATEGORY_RU)} / {ru(v['priority'], PRIORITY_RU)}"
    want = f"{ru(label.get('category'), CATEGORY_RU)} / {ru(label.get('priority'), PRIORITY_RU)}"
    out = fr.request(
        fr.app_call_path(),
        {
            "send": f"Сотрудник отправляет обращение {TICKET}: модель {fr.text(model)}",
            "gateway": "Приложение передаёт запрос в шлюз (ключ alpha-app)",
            "call": f"Шлюз отправляет classify ({fr.text(model)}) на primary",
            "answer": f"Primary отвечает без ошибки: категория «{ru(v['category'], CATEGORY_RU)}»",
            "app": "Шлюз возвращает ответ приложению: HTTP 200, токены и стоимость на месте",
            "employee": f"Сотрудник получает ответ: HTTP {fr.text(status)}, "
            f"стоимость {fr.usd(body.get('cost_usd'))} — по техническим признакам всё в порядке",
        },
        view=fr.app_view(call, TICKET),
        status=status,
        extra={
            "answer": {"badges": {"primary": (f"{fr.text(status)} · без сбоя", "ok")}},
            "employee": {
                "cards": [
                    ("HTTP сотруднику", status, fr.http_kind(status)),
                    ("стоимость", fr.usd(body.get("cost_usd")), ""),
                ]
            },
        },
    )
    ok = v["category_ok"] and v["priority_ok"]
    if not v["category_ok"]:
        caption = (
            f"Проверка ответа: категория не совпала с разметкой — модель «{got}», "
            f"разметка «{want}». HTTP {fr.text(status)} об этом ничего не говорит"
        )
    elif not v["priority_ok"]:
        caption = (
            f"Проверка ответа: категория совпала, приоритет нет — модель «{got}», разметка «{want}»"
        )
    else:
        caption = f"Проверка ответа: категория и приоритет совпали с разметкой — «{want}»"
    out.append(
        fr.frame(
            caption,
            nodes={"client": "ok" if ok else "err"},
            badges={
                "client": ("проверка: верно" if ok else "проверка: неверно", "ok" if ok else "err")
            },
            cards=[
                ("ответ модели", got, "ok" if ok else "err"),
                ("по разметке", want, ""),
                ("проверка ответа", "совпало" if ok else "не совпало", "ok" if ok else "err"),
            ],
        )
    )
    return out


# --- check -----------------------------------------------------------------------------


def check(result: Result) -> list[Failure]:
    failures: list[Failure] = []
    entries = {name: result.get(name) or {} for name in ("fast", "smart")}
    for entry in entries.values():
        call = entry.get("call") or {}
        body = fr.body_of(call)
        if call.get("status") != 200 or body.get("cost_usd") is None or not body.get("category"):
            failures.append(
                Failure(
                    "http_ok",
                    f"{entry.get('model')}: HTTP {call.get('status')}, "
                    f"стоимость {body.get('cost_usd')}, ошибка {fr.app_error(call).get('type')}",
                )
            )
    fast = verdict(entries["fast"])
    if (entries["fast"].get("call") or {}).get("status") != 200 or fast["category_ok"]:
        failures.append(
            Failure(
                "wrong",
                f"категория {fast['category']}, разметка "
                f"{(entries['fast'].get('label') or {}).get('category')}",
            )
        )
    smart = verdict(entries["smart"])
    if not (smart["category_ok"] and smart["priority_ok"]):
        failures.append(
            Failure(
                "right",
                f"ответ {smart['category']}/{smart['priority']}, разметка "
                f"{entries['smart'].get('label')}",
            )
        )
    return failures


def reset() -> None:
    common.reset_stand()


# --- output ----------------------------------------------------------------------------


def report(result: Result) -> list[str]:
    rows = []
    for name in ("fast", "smart"):
        entry = result.get(name) or {}
        call = entry.get("call") or {}
        body = fr.body_of(call)
        label = entry.get("label") or {}
        v = verdict(entry)
        rows.append(
            [
                entry.get("model"),
                call.get("status"),
                common.usd(body.get("cost_usd")),
                f"{v['category']}/{v['priority']}",
                f"{label.get('category')}/{label.get('priority')}",
                "совпало" if v["category_ok"] and v["priority_ok"] else "НЕ совпало",
            ]
        )
    # The ticket text is longer than a line of the terminal shared over Zoom (§8).
    lines = textwrap.wrap(f"Обращение {TICKET}: «{common.fixture(TICKET)['text']}»", 78) + [""]
    lines += common.table(["Модель", "HTTP", "Стоимость", "Ответ", "Разметка", "Проверка"], rows)
    lines += [
        "",
        "У обоих ответов HTTP 200 и стоимость от шлюза: технически оба успешны.",
    ]
    return lines


def links(base: dict[str, str]) -> list[tuple[str, str]]:
    return [
        (
            "Admin UI gateway, Logs: оба запроса успешны (200), ошибок нет",
            f"{base['gateway']}/ui",
        ),
        (
            "Phoenix, проект support-assistant: в trace ответа support-fast нет ошибки — "
            "неверную категорию видно только в содержании",
            base["phoenix"],
        ),
    ]
