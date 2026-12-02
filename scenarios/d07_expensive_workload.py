"""D07 expensive workload: the same task at a different cost (PRD §5, FR-02, spec.md §6.1,
S6, S7; intent session3-ab-pairs, Sc3-1).

A pair of acts, apple to apple: the 16 fixtures go through `/analyze` on one key,
`beta-app` (client beta, team-beta), in the same order; act 1 on `support-premium`,
act 2 on `support-fast`. Only the model differs. Each act's result holds the app's
answers and the key's and team's spend and the key's spend logs after the gateway has
written them; `check` compares them with each other and with the test prices, and
`comparison` puts both acts side by side.
"""

from __future__ import annotations

import textwrap
from typing import Any

from scenarios import common, stand
from scenarios import frames as fr
from scenarios.common import Failure, Result

ID = "D07"
TITLE = "Дорогая нагрузка: одна задача, две модели"
GOAL = (
    "Одна и та же пачка обращений через одно приложение, один ключ и одну команду стоит "
    "по-разному на разных моделях; gateway считает токены и стоимость каждого вызова."
)
STEPS = (
    "Сброс стенда (make reset): расход ключей = базовый трафик seed.",
    "Акт 1: ключ beta-app (team-beta), 16 обращений из фикстур через POST /analyze на "
    "support-premium; ожидание записи расхода.",
    "Акт 2: тот же ключ, те же 16 обращений в том же порядке на support-fast; ожидание "
    "записи расхода.",
    "Gateway пишет расход и spend logs пачками раз в 1–6 с; сценарий ждёт записи.",
    "Сравнение: токены и стоимость каждого акта из ответов, spend logs и /key/info gateway.",
)
EXPECTATIONS = {
    "served": "в каждом акте 16 вызовов обслужены (200) на запрошенной модели",
    "call_cost": "стоимость каждого вызова = токены × тестовые цены модели (точность 1e-9)",
    "tokens": "входных токенов в обоих актах поровну: промпт тот же",
    "ratio": "premium дороже fast больше чем в 10 раз",
    "spend": "до акта 1 расход beta-app равен базовому трафику seed; прирост за каждый "
    "акт = сумма его стоимостей, за оба — их сумма",
    "team": "расход team-beta вырос за каждый акт на ту же сумму, за оба — на их сумму",
    "logs": "в spend logs gateway по 16 успешных записей на модель акта; токены и "
    "стоимость совпадают с ответами",
    "budget": "beta-app остаётся в пределах бюджета 50.00",
}
HOW_TO_READ = (
    "Оба акта — один ключ beta-app, одна команда team-beta, те же 16 обращений через "
    "приложение; отличается только модель.",
    "Токены вход/выход — из ответов приложения (их подтверждают spend logs); стоимость — "
    "расчёт gateway по тестовым ценам. Суммы в тестовых USD.",
    "Входных токенов поровну: промпт тот же. Разница — в цене за токен и в длине "
    "ответа premium-модели.",
    "Остаток бюджета beta-app — сколько ещё таких прогонов выдержит ключ "
    "(бюджет — сценарий D06, акт 3).",
)
# The one key, client and team of both acts (Sc3-1).
CLIENT, ALIAS, TEAM = "beta", "beta-app", "team-beta"
# (Result field, model) of each act, in order.
RUNS = (("premium", "support-premium"), ("fast", "support-fast"))
MODELS = dict(RUNS)
CALLS_PER_RUN = 16
# Premium must cost more than this many times fast (Sc3-1).
MIN_RATIO = 10


def setup() -> None:
    common.reset_stand()


IMITATION = None
SPEND_WAIT = "ожидание записи расхода и spend logs в шлюзе (1–6 с)"
ACTS = (
    common.Act(
        name="1 · Premium",
        question="16 обращений через приложение на support-premium. Сколько стоит пачка?",
        ticket="T-01",
        keys=("premium",),
        team="team-beta (ключ beta-app)",
        model="support-premium",
        call="POST /analyze, 16 раз",
        wait=SPEND_WAIT,
    ),
    common.Act(
        name="2 · Fast",
        question="Те же 16 обращений, тот же ключ — только модель support-fast. Во сколько "
        "раз будет разница в цене?",
        ticket="T-01",
        # Premium too: the act's last step compares the two runs.
        keys=("premium", "fast"),
        team="team-beta (ключ beta-app)",
        model="support-fast",
        call="POST /analyze, 16 раз",
        wait=SPEND_WAIT,
    ),
)


def _run(s: common.Stand, model: str) -> dict[str, Any]:
    """The 16 fixtures through `/analyze` on `model` with beta-app, then the key's and the
    team's spend and the key's spend logs of that model once the gateway has written
    them (S7)."""
    key = s.keys[stand.KEYS_BY_ALIAS[ALIAS].env_name]
    info = s.gateway.key_info(key)
    entry: dict[str, Any] = {
        "client": CLIENT,
        "alias": ALIAS,
        "team_id": TEAM,
        "model": model,
        "max_budget": info.get("max_budget"),
        "spend_before": info.get("spend"),
        "team_spend_before": (s.gateway.team_info(TEAM) or {}).get("spend"),
        "calls": [],
    }
    for ticket in common.fixtures():
        body = {
            "ticket_id": ticket["ticket_id"],
            "text": ticket["text"],
            "client": CLIENT,
            "model": model,
        }
        call = s.app_post("/analyze", body)
        answer = call["body"]
        entry["calls"].append(
            {
                "ticket_id": ticket["ticket_id"],
                "status": call["status"],
                "model": answer.get("model"),
                # The model group that served the call, as the gateway named it.
                "model_group": (answer.get("gateway") or {}).get("model_group"),
                "usage": answer.get("usage"),
                "cost_usd": answer.get("cost_usd"),
                "error": answer.get("error", {}).get("upstream_type")
                if "error" in answer
                else None,
            }
        )
    cost = run_cost(entry)
    target = (entry["spend_before"] or 0.0) + cost
    team_target = (entry["team_spend_before"] or 0.0) + cost
    token = stand.key_hash(key)

    def read() -> tuple[float, float | None, list[dict]]:
        logs = [
            row
            for row in s.gateway.spend_logs(api_key=token)
            if row.get("model_group") == model and row.get("status") == "success"
        ]
        team = (s.gateway.team_info(TEAM) or {}).get("spend")
        return s.gateway.key_info(key)["spend"], team, logs

    def done(value: tuple[float, float | None, list[dict]]) -> bool:
        spend, team, logs = value
        return (
            stand.costs_equal(spend, target)
            and team is not None
            and stand.costs_equal(team, team_target)
            and len(logs) >= CALLS_PER_RUN
        )

    spend, team, logs = common.poll(read, done)
    entry["spend_after"] = spend
    entry["team_spend_after"] = team
    entry["logs"] = {
        "count": len(logs),
        "prompt_tokens": sum(row.get("prompt_tokens") or 0 for row in logs),
        "completion_tokens": sum(row.get("completion_tokens") or 0 for row in logs),
        "spend": sum(row.get("spend") or 0.0 for row in logs),
    }
    return entry


def run_act(k: int, state: Result) -> Result:
    """Act 1: the batch on support-premium; act 2: the same batch on support-fast."""
    field, model = RUNS[k]
    with common.connect() as s:
        state[field] = _run(s, model)
    return common.act_result(ACTS, k, state)


def run() -> Result:
    return common.run_acts(run_act, len(ACTS))


# --- figures of a result ---------------------------------------------------------------


def run_cost(entry: dict) -> float:
    return sum(c.get("cost_usd") or 0.0 for c in entry.get("calls", []))


def run_tokens(entry: dict) -> tuple[int, int]:
    """Input and output tokens of the served calls, as the app answered them."""
    served = [c for c in entry.get("calls", []) if c.get("status") == 200]
    return (
        sum((c.get("usage") or {}).get("prompt_tokens") or 0 for c in served),
        sum((c.get("usage") or {}).get("completion_tokens") or 0 for c in served),
    )


def served_by(call: dict) -> str | None:
    """The model that answered a call: the gateway's model group of the response (the app's
    `model` field echoes the request)."""
    return call.get("model_group")


def answered(entry: dict) -> str:
    """The model(s) that actually answered the act's calls."""
    models = sorted({str(served_by(c)) for c in entry.get("calls", [])})
    return ",".join(models) or common.NOT_RUN


def grown(entry: dict, field: str = "spend") -> float | None:
    before, after = entry.get(f"{field}_before"), entry.get(f"{field}_after")
    if isinstance(before, int | float) and isinstance(after, int | float):
        return after - before
    return None


# --- frames ----------------------------------------------------------------------------


def frames(act: Result) -> list[fr.Frame]:
    """The act's series with its counter and cost, the wait, the spend the gateway wrote;
    act 2 ends on the comparison with act 1."""
    field, model = RUNS[act["act"]]
    entry = act.get(field) or {}
    calls = entry.get("calls") or []
    served = [c for c in calls if c.get("status") == 200]
    cost = run_cost(entry)
    last = calls[-1] if calls else {}
    out = fr.series(
        [
            ("send", "client_app", False),
            ("gateway", "app_gw", False),
            ("call", "gw_primary", False),
        ],
        {
            "send": f"{TEAM}: сотрудник отправляет {len(calls)} обращений подряд, каждое на "
            f"{model}",
            "gateway": f"Приложение отправляет каждое в шлюз с ключом {ALIAS}",
            "call": f"Шлюз отправляет каждое на primary ({model})",
            "counter": f"{len(served)} из {len(calls)} обслужено, стоимость пачки "
            f"{fr.usd(cost)}; последнее ({fr.text(last.get('ticket_id'))}) — HTTP "
            f"{fr.text(last.get('status'))}",
        },
        counter=f"{len(served)} из {len(calls)}",
        view=fr.brief_view(last, None, counter=f"{len(served)} из {len(calls)}"),
        status=last.get("status"),
        extra={
            "gateway": {"badges": {"gw": (ALIAS, "info")}},
            "counter": {
                "badges": {"gw": (f"200 × {len(served)}", "ok")},
                "cards": [
                    ("обращений", f"{len(served)}/{len(calls)}", "ok"),
                    (f"стоимость {model}", fr.usd(cost), ""),
                ],
            },
        },
    )
    logs = entry.get("logs") or {}
    out.append(
        fr.wait_step(
            SPEND_WAIT,
            why="шлюз пишет расход в PostgreSQL пакетами раз в секунду",
            nodes={"pg": "active"},
        )
    )
    cards = [
        (f"{ALIAS}: spend logs {model}", f"{fr.text(logs.get('count'))} записей", ""),
        (f"расход {ALIAS}", fr.usd(entry.get("spend_after")), ""),
        (f"расход {TEAM}", f"+{fr.usd(grown(entry, 'team_spend'))}", ""),
    ]
    premium, fast = act.get("premium"), act.get("fast")
    caption = (
        f"После пачки: шлюз записал расход {ALIAS} и team-beta и spend logs. Откройте "
        "Admin UI: Usage и Logs"
    )
    if premium and fast and run_cost(fast):
        ratio = run_cost(premium) / run_cost(fast)
        cards.append(("premium дороже fast", f"в {ratio:.1f} раза".replace(".", ","), "warn"))
        caption += f". Premium дороже fast в {ratio:.1f}×".replace(".", ",")
    out.append(
        fr.frame(
            caption,
            packet="gw_pg",
            lit=["gw_pg"],
            nodes={"pg": "active"},
            badges={"pg": (f"{ALIAS} +{fr.usd(grown(entry))}", "info")},
            cards=cards,
        )
    )
    return out


# --- check -----------------------------------------------------------------------------


def check(result: Result) -> list[Failure]:
    failures: list[Failure] = []
    for field, model in RUNS:
        entry = result.get(field)
        if entry is None:
            failures.append(Failure("served", f"нет результата акта {model}"))
            continue
        calls = entry.get("calls", [])
        bad = [
            f"{c['ticket_id']}: {c['status']} {c.get('error') or served_by(c)}"
            for c in calls
            if c.get("status") != 200 or served_by(c) != model
        ]
        if len(calls) != CALLS_PER_RUN or bad or entry.get("alias") != ALIAS:
            failures.append(
                Failure(
                    "served", f"{model} ({entry.get('alias')}): {len(calls)} вызовов; {bad[:3]}"
                )
            )

        for c in calls:
            if c.get("status") != 200:
                continue
            expected = stand.expected_cost(model, c["usage"])
            if c.get("cost_usd") is None or not stand.costs_equal(c["cost_usd"], expected):
                failures.append(
                    Failure(
                        "call_cost",
                        f"{model} {c['ticket_id']}: {c.get('cost_usd')} ≠ {expected:.9f}",
                    )
                )

        cost = run_cost(entry)
        key_grown, team_grown = grown(entry), grown(entry, "team_spend")
        if key_grown is None or not stand.costs_equal(key_grown, cost):
            failures.append(
                Failure(
                    "spend",
                    f"{model}: {entry.get('spend_before')} → {entry.get('spend_after')}, "
                    f"сумма вызовов {cost:.9f}",
                )
            )
        if team_grown is None or not stand.costs_equal(team_grown, cost):
            failures.append(
                Failure(
                    "team",
                    f"{model}: {TEAM} {entry.get('team_spend_before')} → "
                    f"{entry.get('team_spend_after')}, сумма вызовов {cost:.9f}",
                )
            )

        logs = entry.get("logs") or {}
        prompt, completion = run_tokens(entry)
        got = (logs.get("count"), logs.get("prompt_tokens"), logs.get("completion_tokens"))
        want = (CALLS_PER_RUN, prompt, completion)
        if got != want or not stand.costs_equal(logs.get("spend") or 0.0, cost):
            failures.append(
                Failure(
                    "logs",
                    f"{model}: записей и токенов {got}, в ответах {want}; "
                    f"стоимость {logs.get('spend')} против {cost:.9f}",
                )
            )

        after, budget = entry.get("spend_after"), entry.get("max_budget")
        if after is None or budget is None or not after < budget:
            failures.append(Failure("budget", f"{model}: расход {after}, бюджет {budget}"))

    premium, fast = result.get("premium"), result.get("fast")
    if premium and fast:
        baseline = stand.BASELINE_SPEND[ALIAS]
        start, end = premium.get("spend_before"), fast.get("spend_after")
        total = run_cost(premium) + run_cost(fast)
        if start is None or not stand.costs_equal(start, baseline):
            failures.append(Failure("spend", f"до акта 1 {start}, ожидалось {baseline}"))
        elif end is None or not stand.costs_equal(end - start, total):
            failures.append(
                Failure("spend", f"{ALIAS}: {start} → {end}, сумма двух актов {total:.9f}")
            )
        team_start, team_end = premium.get("team_spend_before"), fast.get("team_spend_after")
        if not (
            isinstance(team_start, int | float)
            and isinstance(team_end, int | float)
            and stand.costs_equal(team_end - team_start, total)
        ):
            failures.append(
                Failure(
                    "team",
                    f"{TEAM} за оба акта: {team_start} → {team_end}, сумма двух актов {total:.9f}",
                )
            )
        if run_tokens(premium)[0] != run_tokens(fast)[0]:
            failures.append(
                Failure(
                    "tokens",
                    f"вход premium {run_tokens(premium)[0]}, fast {run_tokens(fast)[0]}",
                )
            )
        if not run_cost(premium) > MIN_RATIO * run_cost(fast) > 0:
            failures.append(
                Failure("ratio", f"premium {run_cost(premium):.6f}, fast {run_cost(fast):.6f}")
            )
    return failures


def reset() -> None:
    common.reset_stand()


# --- output ----------------------------------------------------------------------------

# The pair compared (Sc3-1, Sab-5): act 1 premium, act 2 fast.
COMPARISON_ACTS = (0, 1)
COMPARISON_HEADERS = (
    "Акт",
    "Модель",
    "Вызовов",
    "Вход",
    "Выход",
    "Стоимость",
    "За обращение",
)


def comparison(result: Result) -> common.Comparison:
    """Both acts side by side (Sc3-1, Sab-5), from the app's answers: the same key, team
    and tickets, only the model differs. An act not yet run is a row of dashes; the notes
    need both acts and say only what the rows show."""
    rows = []
    for n, (field, _model) in enumerate(RUNS, start=1):
        entry = result.get(field)
        if entry is None:
            rows.append(common.not_run_row(str(n), len(COMPARISON_HEADERS)))
            continue
        calls = entry.get("calls") or []
        served = sum(1 for c in calls if c.get("status") == 200)
        prompt, completion = run_tokens(entry)
        cost = run_cost(entry)
        rows.append(
            [
                str(n),
                answered(entry),
                f"{served}/{len(calls)}",
                prompt,
                completion,
                f"{cost:.6f}",
                f"{cost / len(calls):.6f}" if calls else common.NOT_RUN,
            ]
        )
    notes = []
    premium, fast = result.get("premium"), result.get("fast")
    if premium and fast:
        p_in, f_in = run_tokens(premium)[0], run_tokens(fast)[0]
        if p_in == f_in:
            notes.append(f"Входных токенов поровну ({p_in}): промпт тот же, ключ тот же.")
        else:
            notes.append(f"Входных токенов не поровну: premium {p_in}, fast {f_in}.")
        if run_cost(fast):
            ratio = run_cost(premium) / run_cost(fast)
            notes.append(
                f"Premium дороже fast в {ratio:.1f}× на тех же 16 обращениях: "
                "разница — в цене за токен и в длине ответа."
            )
    return common.Comparison(
        f"Сравнение: акт 1 и акт 2 — ключ {ALIAS}, отличается только модель",
        COMPARISON_HEADERS,
        rows,
        tuple(notes),
    )


def report(result: Result) -> list[str]:
    lines = [f"Ключ {ALIAS}, клиент {CLIENT}, команда {TEAM}; те же 16 обращений.", ""]
    c = comparison(result)
    lines += [c.title, "", *c.table(), ""]
    for note in c.notes:
        lines += textwrap.wrap(note, 72, initial_indent="  ", subsequent_indent="  ")
    lines.append("")
    for field, model in RUNS:
        entry = result.get(field) or {}
        logs = entry.get("logs") or {}
        budget, after = entry.get("max_budget"), entry.get("spend_after")
        left = common.usd(budget - after) if budget is not None and after is not None else "—"
        lines += [
            f"После {model}: spend logs {logs.get('count')} записей на "
            f"{common.usd(logs.get('spend'))};",
            f"  расход {ALIAS} {common.usd(after)}, остаток бюджета {left}; "
            f"{TEAM} +{common.usd(grown(entry, 'team_spend'))}.",
        ]
    lines += [
        "Расход ключа — всего, вместе с базовым трафиком seed. Суммы в тестовых",
        "USD; «За обращение» — стоимость акта, делённая на число обращений.",
    ]
    return lines


def links(base: dict[str, str]) -> list[tuple[str, str]]:
    ui = f"{base['gateway']}/ui"
    return [
        ("Admin UI gateway, Teams: расход team-beta", ui),
        ("Admin UI gateway, Logs: 32 вызова beta-app с токенами и стоимостью", ui),
        ("Admin UI gateway, Virtual Keys: расход и бюджет beta-app", ui),
    ]
