"""D09 cost optimization: cheaper models and trimmed context, measured (PRD §5, FR-07,
spec.md §6.1, §7.1, S9, §13 V9).

The 16 fixtures go through `/analyze/workflow` in `baseline` (both calls on
`support-premium`, the whole customer history) and in `optimized` (classify on
`support-fast`, respond on `support-smart`, history of the ticket's category). Each
configuration runs on its own key (spec.md §5, refinement of 2026-11-14): `cost-baseline`,
`cost-optimized`, `cost-context`, `cost-models`, so the four sit side by side in the
Admin UI by key, none shares another's one-minute window, and the scenario needs no reset
between acts. Cost is the gateway's (`x-litellm-response-cost` summed by the app, then
the keys' spend); accuracy is measured against the fixture labels. The gateway's cache
(V9) is told, not shown (intent session3-ab-pairs, Sc3-3): the scenario has no cache act.

Acts 3 and 4 change one parameter of baseline at a time (spec.md §8.2, §7.3; program,
session 3, "Изменить один параметр", "стоимость успешной задачи"): `context-only` keeps
baseline's models and trims the context, `models-only` keeps baseline's full context and
takes optimized's models. For every act the output gives tokens, the gateway's cost,
accuracy, cost per correct answer (cost ÷ correctly classified tickets) and the sum of
the app's response times. A «Сравнение» table is shown after act 2 (baseline against
optimized) and after act 4 (all four configurations).
"""

from __future__ import annotations

import textwrap
import time
from collections.abc import Mapping
from typing import Any

from scenarios import common, stand
from scenarios import frames as fr
from scenarios.common import Failure, Result

ID = "D09"
TITLE = "Оптимизация стоимости: дешёвые модели и короткий контекст"
GOAL = (
    "Тот же workflow в разных конфигурациях: baseline (всё на support-premium, вся история "
    "клиента), optimized (support-fast + support-smart, история только по категории) и по "
    "одному параметру за раз — только контекст (context-only), только модели "
    "(models-only). Стоимость считает gateway, точность измеряется по разметке фикстур, "
    "стоимость успешной задачи — стоимость на один верный ответ."
)
STEPS = (
    "Сброс стенда (make reset): расход ключей = базовый трафик seed, у ключей cost-* — 0.",
    "Каждая конфигурация идёт своим ключом: cost-baseline, cost-optimized, cost-context, "
    "cost-models (бюджет 100.00, лимит 60 rpm у каждого), поэтому в Admin UI их расход "
    "стоит рядом, а минутные окна не пересекаются.",
    "Ключ cost-baseline (team-beta): 16 обращений из фикстур через POST /analyze/workflow "
    "в режиме baseline.",
    "Ключ cost-optimized (team-alpha): те же 16 обращений в режиме optimized; ожидание, "
    "пока gateway запишет расход ключей (пишет пачками раз в 1–6 с).",
    "Ключ cost-context (team-beta): 16 обращений в context-only — модели baseline, контекст "
    "только по категории; ожидание записи расхода.",
    "Ключ cost-models (team-alpha): 16 обращений в models-only — контекст baseline (вся "
    "история), модели optimized; ожидание записи расхода.",
)
EXPECTATIONS = {
    "served": "все 64 вызова workflow обслужены (200), модель ответа — по режиму, "
    "стоимость от gateway есть у каждого",
    "call_cost": "стоимость baseline = токены × цены support-premium; optimized — между "
    "ценами support-fast и support-smart (точность 1e-9)",
    "accuracy": "baseline: 16 из 16 по разметке; optimized: 13 из 16, ошибки ровно "
    "T-04, T-09, T-13 (классификация support-fast, spec §6.1)",
    "table": "токены, стоимость, точность и стоимость верного ответа каждой конфигурации "
    "равны ожидаемой таблице",
    "cheaper": "optimized дешевле baseline",
    "one_parameter": "context-only (меняется только контекст): дешевле baseline, выход и "
    "точность как у baseline; models-only (меняются только модели): дешевле baseline, "
    "точность ниже — ошибки дают модели, а не контекст",
    "spend": "до прогона расход каждого ключа cost-* равен 0 (состояние seed); "
    "прирост = сумма стоимостей его вызовов",
}
HOW_TO_READ = (
    "Стоимость — сумма x-litellm-response-cost gateway по вызовам режима; прирост "
    "расхода ключа в gateway подтверждает её. Суммы в тестовых USD.",
    "Точность — доля обращений, где и категория, и приоритет совпали с разметкой "
    "фикстуры. Три ошибки optimized — от support-fast на шаге classify.",
    "Эти три ошибки заданы в таблице ответов mock (spec.md §6.2), а не измерены: это "
    "иллюстрация компромисса цены и качества, а не оценка качества реальной модели.",
    "В optimized контекст режется по категории, которую дала модель: при ошибке "
    "классификации ответ строится по чужой части истории клиента.",
    "Время — сумма времени ответа приложения по 16 вызовам. Mock отвечает без задержки, "
    "поэтому разница во времени здесь не свойство моделей; на реальном провайдере "
    "большие модели и длинный контекст отвечают дольше.",
    "Кэш gateway в сценарии не показан: он включается только по запросу (cache: "
    "use-cache), приложение его не просит, поэтому в режимах выше кэша нет.",
    "Изменить один параметр (занятие 3): context-only отличается от baseline только "
    "контекстом, models-only — только моделями. Короткий и избыточный контекст — как "
    "контекст влияет на расход и результат: context-only снижает входные токены и "
    "стоимость, точность та же. Сравнение версий — как обнаружить ухудшение качества: "
    "models-only дешевле в разы, но точность падает, и это видно только по разметке.",
    "Стоимость успешной задачи — стоимость прогона, делённая на число верных ответов: "
    "дешёвая конфигурация с ошибками платит ещё и за ответы, которые придётся переделать. "
    "Сравнивайте качество, время и стоимость верного ответа вместе.",
    "Каждая конфигурация — свой ключ: в Admin UI gateway (Virtual Keys, Usage, Logs) "
    "расход cost-baseline, cost-optimized, cost-context и cost-models стоит рядом и равен "
    "стоимостям таблицы.",
)
# Each configuration runs on its own key (spec.md §5, refinement of 2026-11-14): 16
# workflows are 32 gateway calls, within one key's 60 rpm, and the four keys' spend sits
# side by side in the Admin UI. The app's client of a key is its alias (§7.1).
# mode -> (app client, key alias, team, classify model, respond model) (spec.md §7.3).
MODES = {
    "baseline": (
        "cost-baseline",
        "cost-baseline",
        "team-beta",
        "support-premium",
        "support-premium",
    ),
    "optimized": (
        "cost-optimized",
        "cost-optimized",
        "team-alpha",
        "support-fast",
        "support-smart",
    ),
    "context-only": (
        "cost-context",
        "cost-context",
        "team-beta",
        "support-premium",
        "support-premium",
    ),
    "models-only": ("cost-models", "cost-models", "team-alpha", "support-fast", "support-smart"),
}
# Context each configuration sends to respond (spec.md §7.3), in Russian for the output.
CONTEXT = {
    "baseline": "вся история",
    "optimized": "по категории",
    "context-only": "по категории",
    "models-only": "вся история",
}
# The act of each mode.
ACT_MODES = {0: "baseline", 1: "optimized", 2: "context-only", 3: "models-only"}
# The modes of acts 1-2; act 2 waits for their spend.
FIRST_MODES = ("baseline", "optimized")
# Fixtures each mode classifies wrong: support-fast's three deliberate errors (§6.1).
FAST_MISSES = ("T-04", "T-09", "T-13")
MISSES = {
    "baseline": (),
    "optimized": FAST_MISSES,
    "context-only": (),
    "models-only": FAST_MISSES,
}
# The expected table of T15 (spec.md §11): totals of the 16 workflows per mode, from the
# mock's deterministic usage (§6.3) and the gateway's costs at the test prices (§6.1).
EXPECTED = {
    "baseline": {
        "prompt_tokens": 7221,
        "completion_tokens": 2181,
        "cost_usd": 27.189,
        "correct": 16,
    },
    "optimized": {
        "prompt_tokens": 4295,
        "completion_tokens": 1005,
        "cost_usd": 1.8915,
        "correct": 13,
    },
    # Measured at step 15 (spec.md §8.2, T26), to be recorded in S9.
    "context-only": {
        "prompt_tokens": 4299,
        "completion_tokens": 2181,
        "cost_usd": 22.806,
        "correct": 16,
    },
    "models-only": {
        "prompt_tokens": 7220,
        "completion_tokens": 1005,
        "cost_usd": 2.769,
        "correct": 13,
    },
}
# Cost per correct answer of each mode: cost / correct of the table above (T26).
EXPECTED_PER_CORRECT = {
    "baseline": 1.6993125,
    "optimized": 0.1455,
    "context-only": 1.425375,
    "models-only": 0.213,
}
CALLS_PER_MODE = 16


def setup() -> None:
    common.reset_stand()


IMITATION = "Ошибки классификации заданы в mock-провайдере"
SPEND_WAIT = "ожидание записи расхода ключа в шлюзе (1–6 с)"
ACTS = (
    common.Act(
        name="1 · baseline",
        question="16 обращений: всё на support-premium и вся история клиента. Сколько это "
        "стоит и сколько ответов верны?",
        ticket="T-01",
        keys=("modes",),
        team="team-beta (ключ cost-baseline)",
        model="support-premium + support-premium",
        call="POST /analyze/workflow (baseline), 16 раз",
    ),
    common.Act(
        name="2 · optimized",
        question="Те же 16: дешёвая модель на classify, короткий контекст. Насколько "
        "дешевле — и чем за это платим?",
        ticket="T-01",
        keys=("modes",),
        team="team-alpha (ключ cost-optimized)",
        model="support-fast + support-smart",
        call="POST /analyze/workflow (optimized), 16 раз",
        wait=SPEND_WAIT,
    ),
    common.Act(
        name="3 · Только контекст",
        question="Модели baseline, а контекст — только по категории обращения. Сколько "
        "сэкономит один этот параметр — и пострадает ли точность?",
        ticket="T-01",
        keys=("modes",),
        team="team-beta (ключ cost-context)",
        model="support-premium + support-premium",
        call="POST /analyze/workflow (context-only), 16 раз",
        wait=SPEND_WAIT,
    ),
    common.Act(
        name="4 · Только модели",
        question="Контекст baseline, а модели — дешёвые. Что изменится: стоимость, точность, "
        "стоимость верного ответа?",
        ticket="T-01",
        keys=("modes",),
        team="team-alpha (ключ cost-models)",
        model="support-fast + support-smart",
        call="POST /analyze/workflow (models-only), 16 раз",
        wait=SPEND_WAIT,
    ),
)


def _mode_run(s: common.Stand, mode: str) -> dict:
    """The 16 fixtures through the workflow in one mode, with that mode's key."""
    client, alias, team, _classify, _respond = MODES[mode]
    key = s.keys[stand.KEYS_BY_ALIAS[alias].env_name]
    info = s.gateway.key_info(key)
    entry = {
        "mode": mode,
        "client": client,
        "alias": alias,
        "team_id": team,
        "max_budget": info.get("max_budget"),
        "spend_before": info.get("spend"),
        "calls": [],
    }
    for ticket in common.fixtures():
        body = {
            "ticket_id": ticket["ticket_id"],
            "text": ticket["text"],
            "client": client,
            "mode": mode,
        }
        started = time.perf_counter()
        call = s.app_post("/analyze/workflow", body)
        duration_ms = round((time.perf_counter() - started) * 1000, 1)
        answer = call["body"]
        error = answer.get("error") if common.error_type(answer) else None
        entry["calls"].append(
            {
                "ticket_id": ticket["ticket_id"],
                "status": call["status"],
                "model": answer.get("model"),
                "category": answer.get("category"),
                "priority": answer.get("priority"),
                "usage": answer.get("usage"),
                "cost_usd": answer.get("cost_usd"),
                "error": error.get("upstream_type") if error else None,
                "duration_ms": duration_ms,
            }
        )
    return entry


def _one_parameter_run(s: common.Stand, mode: str) -> dict:
    """Acts 3 and 4: one mode's 16 workflows, then the key's spend once the gateway has
    written it (S7)."""
    entry = _mode_run(s, mode)
    alias = MODES[mode][1]
    key = s.keys[stand.KEYS_BY_ALIAS[alias].env_name]
    target = (entry["spend_before"] or 0.0) + summary({"modes": [entry]}, mode)["cost_usd"]
    entry["spend_after"] = common.poll(
        lambda: s.gateway.key_info(key)["spend"],
        lambda spend: stand.costs_equal(spend, target),
    )
    return entry


def run_act(k: int, state: Result) -> Result:
    """Act 1: baseline; act 2: optimized, then the written spend of both keys; act 3:
    context-only; act 4: models-only. Each mode on its own key, so no act resets."""
    with common.connect() as s:
        if k in (2, 3):
            state.setdefault("modes", []).append(_one_parameter_run(s, ACT_MODES[k]))
            return common.act_result(ACTS, k, state)
        state.setdefault("modes", []).append(_mode_run(s, ACT_MODES[k]))
        if k == 0:
            return common.act_result(ACTS, k, state)
        keys = {mode: s.keys[stand.KEYS_BY_ALIAS[MODES[mode][1]].env_name] for mode in FIRST_MODES}
        targets = {
            entry["mode"]: (entry["spend_before"] or 0.0) + key_cost(state, entry["mode"])
            for entry in state["modes"]
            if entry["mode"] in FIRST_MODES
        }

        def read() -> dict[str, float]:
            return {mode: s.gateway.key_info(key)["spend"] for mode, key in keys.items()}

        def done(spend: dict[str, float]) -> bool:
            return all(stand.costs_equal(spend[mode], t) for mode, t in targets.items())

        spend = common.poll(read, done)
        for entry in state["modes"]:
            if entry["mode"] in FIRST_MODES:
                entry["spend_after"] = spend[entry["mode"]]
    return common.act_result(ACTS, k, state)


def run() -> Result:
    return common.run_acts(run_act, len(ACTS))


def frames(act: Result) -> list[fr.Frame]:
    """Act 1: baseline's series with cost and accuracy; acts 2-4: one mode's series, its
    comparison with baseline and the spend the gateway wrote (act 2: of both keys)."""
    k = act["act"]
    mode = ACT_MODES[k]
    if k == 0:
        return _frames_mode(act, mode)
    spent = FIRST_MODES if k == 1 else (mode,)
    return _frames_mode(act, mode) + _frames_spend(act, spent)


def _frames_mode(act: Result, mode: str) -> list[fr.Frame]:
    entry = mode_entry(act, mode)
    calls = entry.get("calls") or []
    totals = summary(act, mode)
    _client, alias, team, classify_model, respond_model = MODES[mode]
    last = calls[-1] if calls else {}
    served = sum(1 for c in calls if c.get("status") == 200)
    misses = ", ".join(totals["misses"]) or "нет"
    out = fr.series(
        [
            ("send", "client_app", False),
            ("gateway", "app_gw", False),
            ("call", "gw_primary", False),
        ],
        {
            "send": f"{team}, режим {mode}: сотрудник отправляет {len(calls)} обращений одно за "
            "другим",
            "gateway": f"Приложение ведёт каждое через workflow с ключом {alias}: classify на "
            f"{classify_model}, контекст клиента ({CONTEXT[mode]}), respond на {respond_model}",
            "call": f"Шлюз отправляет вызовы classify ({classify_model}) и respond "
            f"({respond_model}) каждого обращения на primary",
            "counter": f"{served} из {len(calls)} обслужено: стоимость "
            f"{fr.usd(totals['cost_usd'])}, токенов {totals['prompt_tokens']}/"
            f"{totals['completion_tokens']}; последнее ({fr.text(last.get('ticket_id'))}) — "
            f"HTTP {fr.text(last.get('status'))}",
        },
        counter=f"{served} из {len(calls)}",
        view=fr.brief_view(last, None, counter=f"{served} из {len(calls)}"),
        status=last.get("status"),
        extra={
            "gateway": {"badges": {"gw": (alias, "info")}},
            "counter": {
                "nodes": {"gw": "ok"},
                "badges": {"gw": (f"200 × {served}", "ok")},
                "cards": [
                    ("обращений", f"{served}/{len(calls)}", "ok"),
                    (f"стоимость {mode}", fr.usd(totals["cost_usd"]), ""),
                    (
                        "токенов вход/выход",
                        f"{totals['prompt_tokens']}/{totals['completion_tokens']}",
                        "",
                    ),
                ],
            },
        },
    )
    out += [
        fr.frame(
            f"После ответов — точность по разметке фикстур: {totals['correct']} из "
            f"{len(calls)}; ошибки: {misses}. Стоимость верного ответа "
            f"{fr.usd(totals['per_correct'])}",
            nodes={"app": "ok"},
            badges={
                "app": (
                    f"верно {totals['correct']}/{len(calls)}",
                    "ok" if not totals["misses"] else "warn",
                )
            },
            cards=[
                (
                    "верных ответов",
                    f"{totals['correct']}/{len(calls)}",
                    "ok" if not totals["misses"] else "warn",
                ),
                ("за верный ответ", fr.usd(totals["per_correct"]), ""),
            ],
        ),
    ]
    if mode != "baseline" and mode_entry(act, "baseline"):
        base = summary(act, "baseline")
        if base["cost_usd"]:
            share = totals["cost_usd"] / base["cost_usd"]
            what = {
                "optimized": "",
                "context-only": " (меняется только контекст)",
                "models-only": " (меняются только модели)",
            }[mode]
            errors = len(totals["misses"])
            price = (
                f"Цена — {errors} {fr.plural(errors, 'ошибка', 'ошибки', 'ошибок')} классификации"
                if errors
                else "Точность та же"
            )
            out.append(
                fr.frame(
                    f"{mode}{what} стоит {fr.usd(totals['cost_usd'])} против "
                    f"{fr.usd(base['cost_usd'])} у baseline — {share:.0%} от цены. {price}; "
                    f"верный ответ — {fr.usd(totals['per_correct'])} против "
                    f"{fr.usd(base['per_correct'])}",
                    nodes={"app": "ok"},
                    cards=[
                        ("стоимость baseline", fr.usd(base["cost_usd"]), ""),
                        (f"стоимость {mode}", fr.usd(totals["cost_usd"]), "ok"),
                        ("доля от baseline", f"{share:.0%}", "ok"),
                        ("верный ответ baseline", fr.usd(base["per_correct"]), ""),
                    ],
                )
            )
    return out


def _frames_spend(act: Result, modes: tuple[str, ...]) -> list[fr.Frame]:
    """Acts 2-4: the wait for the keys' spend and the spend the gateway wrote."""
    written = []
    for mode in modes:
        entry = mode_entry(act, mode)
        before, after = entry.get("spend_before"), entry.get("spend_after")
        grown = (
            after - before
            if isinstance(after, int | float) and isinstance(before, int | float)
            else None
        )
        written.append((entry.get("alias"), before, after, grown))
    return [
        fr.wait_step(
            SPEND_WAIT,
            why="шлюз пишет расход в PostgreSQL пакетами",
            nodes={"pg": "active"},
        ),
        fr.frame(
            "После ответов — расход записан: "
            + "; ".join(
                f"{alias} {fr.usd(before)} → {fr.usd(after)} (+{fr.usd(grown)})"
                for alias, before, after, grown in written
            )
            + ". Admin UI, Virtual Keys: расход ключей cost-* рядом",
            packet="gw_pg",
            lit=["gw_pg"],
            nodes={"pg": "active"},
            badges={
                "pg": (
                    " · ".join(f"{alias} +{fr.usd(grown)}" for alias, _b, _a, grown in written),
                    "info",
                )
            },
            cards=[(f"расход {alias}", fr.usd(after), "") for alias, _b, after, _g in written],
        ),
    ]


# --- figures of a result (also used by the report) -------------------------


def mode_entry(result: Result, mode: str) -> dict:
    for entry in result.get("modes", []):
        if entry.get("mode") == mode:
            return entry
    return {}


def mode_calls(result: Result, mode: str) -> list[dict]:
    return mode_entry(result, mode).get("calls", [])


def summary(result: Result, mode: str) -> dict[str, Any]:
    """Totals of one mode: tokens, gateway cost, measured time, label matches."""
    labels = {f["ticket_id"]: (f["category"], f["priority"]) for f in common.fixtures()}
    calls = mode_calls(result, mode)
    served = [c for c in calls if c.get("status") == 200]
    misses = sorted(
        c["ticket_id"]
        for c in served
        if (c.get("category"), c.get("priority")) != labels.get(c["ticket_id"])
    )
    correct = len(served) - len(misses)
    cost = sum(c.get("cost_usd") or 0.0 for c in served)
    return {
        "calls": len(calls),
        "prompt_tokens": sum((c.get("usage") or {}).get("prompt_tokens") or 0 for c in served),
        "completion_tokens": sum(
            (c.get("usage") or {}).get("completion_tokens") or 0 for c in served
        ),
        "cost_usd": cost,
        "duration_ms": round(sum(c.get("duration_ms") or 0.0 for c in calls), 1),
        "correct": correct,
        "misses": misses,
        "per_correct": cost_per_correct(cost, correct),
    }


def cost_per_correct(cost: float, correct: int) -> float | None:
    """Cost of a successful task (program, session 3): the run's cost divided by the
    correctly classified tickets; None when none is correct."""
    return cost / correct if correct > 0 else None


def key_cost(result: Result, mode: str) -> float:
    """Gateway cost of what the run sent with the mode's key: its workflows."""
    return summary(result, mode)["cost_usd"]


# --- check ---------------------------------------------------------------------


def check(result: Result) -> list[Failure]:
    failures: list[Failure] = []
    labels = {f["ticket_id"]: f for f in common.fixtures()}
    totals = {mode: summary(result, mode) for mode in MODES}

    for mode, (*_who, classify_model, respond_model) in MODES.items():
        calls = mode_calls(result, mode)
        bad = [
            f"{c.get('ticket_id')}: {c.get('status')} {c.get('error') or c.get('model')}"
            for c in calls
            if c.get("status") != 200
            or c.get("model") != respond_model
            or c.get("cost_usd") is None
        ]
        if (
            len(calls) != CALLS_PER_MODE
            or bad
            or {c.get("ticket_id") for c in calls} != set(labels)
        ):
            failures.append(Failure("served", f"{mode}: {len(calls)} вызовов; {bad[:3]}"))

        for c in calls:
            if c.get("status") != 200 or c.get("cost_usd") is None:
                continue
            low = stand.expected_cost(classify_model, c["usage"])
            high = stand.expected_cost(respond_model, c["usage"])
            low, high = min(low, high), max(low, high)
            cost = c["cost_usd"]
            if not (cost >= low - 1e-9 and cost <= high + 1e-9):
                failures.append(
                    Failure(
                        "call_cost",
                        f"{mode} {c['ticket_id']}: {cost} вне [{low:.9f}, {high:.9f}]",
                    )
                )
            elif classify_model == respond_model and not stand.costs_equal(cost, high):
                failures.append(
                    Failure("call_cost", f"{mode} {c['ticket_id']}: {cost} ≠ {high:.9f}")
                )

        got = totals[mode]["misses"]
        if got != sorted(MISSES[mode]):
            failures.append(
                Failure(
                    "accuracy",
                    f"{mode}: ошибки {got or 'нет'}, ожидались {list(MISSES[mode]) or 'нет'}",
                )
            )

        want = EXPECTED[mode]
        have = totals[mode]
        mismatched = [
            f"{field} {have[field]} ≠ {want[field]}"
            for field in ("prompt_tokens", "completion_tokens", "correct")
            if have[field] != want[field]
        ]
        if not stand.costs_equal(have["cost_usd"], want["cost_usd"]):
            mismatched.append(f"cost_usd {have['cost_usd']:.9f} ≠ {want['cost_usd']:.9f}")
        per_correct = have["per_correct"]
        if per_correct is None or not stand.costs_equal(per_correct, EXPECTED_PER_CORRECT[mode]):
            mismatched.append(f"per_correct {per_correct} ≠ {EXPECTED_PER_CORRECT[mode]}")
        if mismatched:
            failures.append(Failure("table", f"{mode}: {'; '.join(mismatched)}"))

    baseline, optimized = totals["baseline"]["cost_usd"], totals["optimized"]["cost_usd"]
    if not 0 < optimized < baseline:
        failures.append(Failure("cheaper", f"optimized {optimized:.6f}, baseline {baseline:.6f}"))
    failures += check_one_parameter(totals)

    spent = [(MODES[mode][1], mode_entry(result, mode), key_cost(result, mode)) for mode in MODES]
    for alias, entry, cost in spent:
        before, after = entry.get("spend_before"), entry.get("spend_after")
        expected_before = stand.BASELINE_SPEND.get(alias, 0.0)
        if before is None or not stand.costs_equal(before, expected_before):
            failures.append(
                Failure("spend", f"{alias}: до прогона {before}, ожидалось {expected_before}")
            )
        elif after is None or not stand.costs_equal(after - before, cost):
            failures.append(
                Failure("spend", f"{alias}: {before} → {after}, сумма вызовов {cost:.9f}")
            )
    return failures


def check_one_parameter(totals: Mapping[str, Mapping[str, Any]]) -> list[Failure]:
    """Acts 3-4 against baseline: the context alone cuts input tokens and cost and keeps
    output and accuracy; the models alone cut cost and lose accuracy (spec.md §8.2)."""
    base, ctx, mdl = totals["baseline"], totals["context-only"], totals["models-only"]
    problems = []
    if not (
        0 < ctx["cost_usd"] < base["cost_usd"]
        and ctx["prompt_tokens"] < base["prompt_tokens"]
        and ctx["completion_tokens"] == base["completion_tokens"]
        and ctx["correct"] == base["correct"]
    ):
        problems.append(
            f"context-only: {ctx['cost_usd']:.6f}, токены {ctx['prompt_tokens']}/"
            f"{ctx['completion_tokens']}, верно {ctx['correct']}; baseline {base['cost_usd']:.6f}, "
            f"{base['prompt_tokens']}/{base['completion_tokens']}, {base['correct']}"
        )
    if not (0 < mdl["cost_usd"] < base["cost_usd"] and mdl["correct"] < base["correct"]):
        problems.append(
            f"models-only: {mdl['cost_usd']:.6f}, верно {mdl['correct']}; baseline "
            f"{base['cost_usd']:.6f}, {base['correct']}"
        )
    return [Failure("one_parameter", p) for p in problems]


def reset() -> None:
    common.reset_stand()


# --- output --------------------------------------------------------------------


def report(result: Result) -> list[str]:
    totals = {mode: summary(result, mode) for mode in MODES}
    lines = common.table(
        ["Конфигурация", "classify → respond", "Контекст respond", "Ключ"],
        [
            [mode, f"{short(cl)} → {short(rs)}", CONTEXT[mode], alias]
            for mode, (_client, alias, _team, cl, rs) in MODES.items()
        ],
    )
    c = comparison(result)
    lines += ["", c.title, "", *c.table(), ""]
    for note in c.notes:
        lines += textwrap.wrap(note, 72, initial_indent="  ", subsequent_indent="  ")
    lines += [
        "",
        "Модели — support-*. Суммы в тестовых USD; «За верный» — стоимость прогона,",
        "делённая на число верных ответов (стоимость успешной задачи).",
        "Время ответа приложения по 16 вызовам, с:",
        "  "
        + ", ".join(f"{mode} {totals[mode]['duration_ms'] / 1000:.2f}" for mode in MODES)
        + ".",
    ]
    labels = {f["ticket_id"]: f for f in common.fixtures()}
    by_ticket = {c["ticket_id"]: c for c in mode_calls(result, "optimized")}
    misses = totals["optimized"]["misses"]
    if misses:
        lines += ["", "Ошибки классификации optimized (ожидалось → получено):"]
        for tid in misses:
            want, got = labels[tid], by_ticket[tid]
            lines.append(
                f"  {tid}: {want['category']}/{want['priority']} → "
                f"{got.get('category')}/{got.get('priority')}"
            )
    lines.append("")
    for entry in result.get("modes", []):
        lines.append(
            f"Расход {entry.get('alias')} после {entry.get('mode')}: "
            f"{common.usd(entry.get('spend_after'))} из бюджета "
            f"{common.usd(entry.get('max_budget'))}."
        )
    lines += [
        "Admin UI gateway, Virtual Keys: расход четырёх ключей cost-* стоит",
        "рядом и равен стоимостям конфигураций в таблице.",
    ]
    return lines


# The acts compared (Sc3-3, Sab-5): baseline and optimized after act 2, then the
# decomposition by one parameter after act 4; one table, the acts not yet run as dashes.
COMPARISON_ACTS = (0, 1, 2, 3)
COMPARISON_SHOWN_AFTER = (1, 3)
COMPARISON_HEADERS = (
    "Акт",
    "Конфигурация",
    "Вход",
    "Выход",
    "Стоимость",
    "Верно",
    "За верный",
    "Ошибки",
)


def comparison(result: Result) -> common.Comparison:
    """The four configurations side by side (Sc3-3, Sab-5), from the observed workflows:
    tokens, gateway cost, correct of 16, cost per correct answer and the tickets answered
    against the labels. An act not yet run is a row of dashes; each note needs the acts it
    speaks of and says only what their rows show."""
    rows = []
    totals = {}
    for k, mode in ACT_MODES.items():
        if not mode_entry(result, mode):
            rows.append(common.not_run_row(str(k + 1), len(COMPARISON_HEADERS)))
            continue
        t = totals[mode] = summary(result, mode)
        rows.append(
            [
                str(k + 1),
                mode,
                t["prompt_tokens"],
                t["completion_tokens"],
                f"{t['cost_usd']:.6f}",
                f"{t['correct']}/{t['calls']}",
                f"{t['per_correct']:.6f}" if t["per_correct"] is not None else common.NOT_RUN,
                ",".join(t["misses"]) or "нет",
            ]
        )
    notes = []
    base = totals.get("baseline")
    opt = totals.get("optimized")
    if base and opt:
        worse = sorted(set(opt["misses"]) - set(base["misses"]))
        if 0 < opt["cost_usd"] < base["cost_usd"]:
            price = (
                f"optimized дешевле baseline в {base['cost_usd'] / opt['cost_usd']:.1f}× "
                f"(экономия {common.usd(base['cost_usd'] - opt['cost_usd'])})"
            )
        else:
            price = (
                f"optimized не дешевле baseline: {opt['cost_usd']:.6f} против "
                f"{base['cost_usd']:.6f}"
            )
        notes.append(
            f"{price}, точность {opt['correct']}/{opt['calls']} против "
            f"{base['correct']}/{base['calls']}; ухудшились: {', '.join(worse) or 'нет'}."
        )
    for mode, what, expected, effect in (
        ("context-only", "только контекст", 0, "контекст меняет только стоимость"),
        ("models-only", "только модели", -1, "точность меняют модели"),
    ):
        t = totals.get(mode)
        if not (base and t and base["cost_usd"]):
            continue
        share = t["cost_usd"] / base["cost_usd"]
        accuracy = (t["correct"] > base["correct"]) - (t["correct"] < base["correct"])
        if share >= 1 or accuracy != expected:
            effect = "картина не та, что показывает акт; вывода нет"
        notes.append(
            f"{mode} ({what}): {share:.0%} стоимости baseline, точность "
            f"{t['correct']}/{t['calls']} — {effect}."
        )
    ran = tuple(mode for mode in ACT_MODES.values() if mode in totals)
    if len(ran) == len(ACT_MODES):
        # Owner remark 2026-12-02: point to the session 3 deck slide with the 2x2 matrix.
        notes.append(MATRIX_NOTE)
    if len(ran) > 1:
        notes.append(_keys_note(ran))
    return common.Comparison(
        "Сравнение: baseline, optimized и по одному параметру",
        COMPARISON_HEADERS,
        rows,
        tuple(notes),
    )


MATRIX_NOTE = (
    "Матрица 2×2 (модели × контекст) и выбор с учётом цены ошибки — в презентации "
    "занятия 3, слайд «Две замены: куда ушли деньги и куда ушла точность»."
)


def _keys_note(modes: tuple[str, ...]) -> str:
    """The keys the configurations ran on, from MODES: the one difference besides the
    configuration itself."""
    keys = ", ".join(f"{mode} — {MODES[mode][1]} ({MODES[mode][2]})" for mode in modes)
    return f"Кроме конфигурации, отличается ключ: каждая идёт своим ключом cost-*: {keys}."


def short(model: str) -> str:
    return model.removeprefix("support-")


def links(base: dict[str, str]) -> list[tuple[str, str]]:
    ui = f"{base['gateway']}/ui"
    return [
        (
            "Admin UI gateway, Virtual Keys: расход cost-baseline, cost-optimized, cost-context "
            "и cost-models рядом; Logs: вызовы каждого ключа по моделям",
            ui,
        ),
        (
            "Phoenix, проект support-assistant: трассы baseline и optimized, токены на шаге "
            "respond",
            base["phoenix"],
        ),
    ]
