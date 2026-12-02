"""D02 multiple clients: each team has its own virtual key (PRD §5, FR-01, FR-02, FR-05).

The same request is sent through the app as team-alpha and as team-beta,
once on the default model and once on `support-premium`, which only beta
may use (spec.md §5). The result holds the gateway's key records, the app's
answers and the gateway's spend per key and team before and after.
"""

from __future__ import annotations

from scenarios import common, stand
from scenarios import frames as fr
from scenarios.common import Failure, Result

ID = "D02"
TITLE = "Несколько клиентов: у каждой команды свой виртуальный ключ"
GOAL = (
    "Две команды ходят через одно приложение и один gateway, но с разными ключами: "
    "у каждой свой список моделей и свой учёт расходов."
)
STEPS = (
    "Сброс стенда (make reset): ключи выпущены заново, расход = базовый трафик seed.",
    "Ключи alpha-app и beta-app читаются из gateway: команда, модели, бюджет.",
    "Один и тот же запрос T-03 через POST /analyze от team-alpha и от team-beta "
    "на модели по умолчанию support-smart.",
    "Тот же запрос на support-premium от обеих команд.",
    "Ожидание, пока gateway запишет расход (пишет пачками раз в 1–6 с).",
)
EXPECTATIONS = {
    "distinct_keys": "у команд разные ключи, каждый привязан к своей команде",
    "models": "модели ключей как в модели доступа: alpha — fast и smart, beta — все три",
    "same_request": "одинаковый запрос даёт обеим командам одинаковый ответ, токены и стоимость",
    "premium": "support-premium: alpha получает отказ 403 key_model_access_denied "
    "(приложение отвечает 502), beta — ответ 200",
    "spend_before": "до запросов расход каждого ключа равен базовому трафику seed",
    "spend": "прирост расхода каждого ключа = сумма стоимостей его успешных вызовов, "
    "чужие вызовы в него не попали",
    "team_spend": "расход команды в gateway равен расходу её ключа",
}
HOW_TO_READ = (
    "Ключ виден только в маскированном виде, как в Admin UI; сами ключи лежат в .env.keys.",
    "Отказ alpha на support-premium — решение gateway по списку моделей ключа; "
    "приложение передаёт его как 502 с upstream_type: отказ касается прав самого "
    "приложения, а не того, кто его вызвал.",
    "Расход считается отдельно по каждому ключу и команде: это основа chargeback.",
)
TICKET = "T-03"
DEFAULT_MODEL = "support-smart"
PREMIUM = "support-premium"
# (app client, key alias, team) of spec.md §5.
CLIENTS = (("alpha", "alpha-app", "team-alpha"), ("beta", "beta-app", "team-beta"))
# Models each key may use, spec.md §5 (step 3 refinement for team-beta).
ALLOWED = {
    "alpha-app": ["support-fast", "support-smart"],
    "beta-app": ["support-fast", "support-premium", "support-smart"],
}


def setup() -> None:
    common.reset_stand()


IMITATION = None


def _act(team: int, model: str) -> common.Act:
    client, alias, name = CLIENTS[team]
    first = model == DEFAULT_MODEL
    questions = {
        (0, True): f"Команда alpha отправит обращение на {DEFAULT_MODEL}. Через какой ключ "
        "оно пойдёт и что ответит шлюз?",
        (0, False): f"Та же команда alpha просит {PREMIUM}. Пропустит ли шлюз?",
        (1, True): f"Команда beta отправит тот же запрос на {DEFAULT_MODEL}. Будет ли ответ "
        "тем же? Чей расход вырастет?",
        (1, False): f"Команда beta просит {PREMIUM}. Чем её ключ отличается от ключа alpha?",
    }
    last = team == len(CLIENTS) - 1 and not first
    return common.Act(
        name=f"{2 * team + (1 if first else 2)} · {name}: {model}",
        question=questions[(team, first)],
        ticket=TICKET,
        keys=("clients",),
        team=f"{name} (ключ {alias})",
        model=model,
        call=f"POST /analyze (client {client})",
        wait="ожидание записи расхода в шлюзе (1–6 с)" if last else None,
    )


# One request per act (spec.md §8.1, order of frames, rule 4): each team on the default
# model, then on support-premium.
ACTS = tuple(
    _act(team, model) for team in range(len(CLIENTS)) for model in (DEFAULT_MODEL, PREMIUM)
)


def _key_entry(s: common.Stand, client: str, alias: str) -> dict:
    """Key record of one team from the gateway, before its calls."""
    rows = s.gateway.keys(alias=alias)
    key = s.keys[stand.KEYS_BY_ALIAS[alias].env_name]
    info = s.gateway.key_info(key)
    return {
        "client": client,
        "alias": alias,
        "keys_with_alias": len(rows),
        "token": rows[0]["token"] if rows else None,
        "key_name": info.get("key_name"),
        "team_id": info.get("team_id"),
        "models": sorted(info.get("models") or []),
        "max_budget": info.get("max_budget"),
        "spend_before": info.get("spend"),
        "calls": [],
    }


def run_act(k: int, state: Result) -> Result:
    """Act k: one call of team k // 2, on the default model (even k, which first reads the
    team's key) or on support-premium (odd k); the last act also waits for the spend of
    every team to be written."""
    team, premium = divmod(k, 2)
    client, alias, _team = CLIENTS[team]
    ticket = common.fixture(TICKET)
    body = {"ticket_id": TICKET, "text": ticket["text"], "client": client}
    model = PREMIUM if premium else DEFAULT_MODEL
    with common.connect() as s:
        clients = state.setdefault("clients", [])
        if not premium:
            clients.append(_key_entry(s, client, alias))
        entry = clients[team]
        entry["calls"].append({"model": model, **s.app_post("/analyze", {**body, "model": model})})
        if k == len(ACTS) - 1:
            for entry_, (_c, alias_, team_) in zip(clients, CLIENTS, strict=True):
                _wait_spend(s, entry_, s.keys[stand.KEYS_BY_ALIAS[alias_].env_name], team_)
    return common.act_result(ACTS, k, state)


def _wait_spend(s: common.Stand, entry: dict, key: str, team: str) -> None:
    served = [c["body"].get("cost_usd") or 0.0 for c in entry["calls"] if c["status"] == 200]
    target = (entry["spend_before"] or 0.0) + sum(served)

    def read() -> tuple[float, float]:
        return s.gateway.key_info(key)["spend"], s.gateway.team_info(team)["spend"]

    def done(v: tuple[float, float]) -> bool:
        return stand.costs_equal(v[0], target) and stand.costs_equal(v[1], target)

    entry["spend_after"], entry["team_spend"] = common.poll(read, done)


def run() -> Result:
    return common.run_acts(run_act, len(ACTS))


def frames(act: Result) -> list[fr.Frame]:
    """Map of the act's one call; the last act adds the spend of both teams."""
    k = act["act"]
    team, premium = divmod(k, 2)
    _client, alias, name = CLIENTS[team]
    model = PREMIUM if premium else DEFAULT_MODEL
    entry = next((c for c in act["clients"] if c.get("alias") == alias), {})
    out = _call_frames(entry, _call(entry, model), alias, name, model)
    if k == len(ACTS) - 1:
        rows = [c for c in act["clients"] if c.get("spend_after") is not None]
        badges = []
        cards = []
        for c in rows:
            grown = (c.get("spend_after") or 0.0) - (c.get("spend_before") or 0.0)
            badges.append(f"{c['alias']} +{fr.usd(grown)}")
            cards.append((f"расход {c['alias']}: прирост", f"+{fr.usd(grown)}", ""))
        out.append(
            fr.wait_step(
                ACTS[k].wait,
                why="шлюз пишет расход в PostgreSQL пакетами раз в секунду",
                nodes={"pg": "active"},
            )
        )
        out.append(
            fr.frame(
                "После ответа: шлюз записал расход отдельно по каждому ключу и команде — "
                "основа chargeback. Откройте Admin UI: Virtual Keys и Teams",
                packet="gw_pg",
                lit=["gw_pg"],
                nodes={"pg": "active"},
                badges={"pg": (" · ".join(badges) or "—", "info")},
                cards=cards,
            )
        )
    return out


def _call_frames(entry: dict, call: dict, alias: str, team: str, model: str) -> list[fr.Frame]:
    """One app call hop by hop: the gateway's decision by the key's models and what the
    employee gets."""
    status = call.get("status")
    models = entry.get("models") or []
    send = f"{team}: сотрудник отправляет обращение {TICKET}, модель {model}"
    gateway = (
        f"Приложение идёт в шлюз с ключом {alias}. Шлюз знает команду ключа "
        f"({fr.text(entry.get('team_id'))}) и его модели: {', '.join(models) or '—'}"
    )
    gateway_extra = {
        "badges": {"gw": (alias, "info")},
        "cards": [("моделей у ключа", len(models), "")],
    }
    view = fr.app_view(call, TICKET)
    if status == 200:
        cost = fr.usd(fr.body_of(call).get("cost_usd"))
        return fr.request(
            fr.app_call_path(),
            {
                "send": send,
                "gateway": gateway,
                "call": f"{model} есть в списке ключа {alias}: шлюз отправляет запрос провайдеру",
                "answer": "Primary отвечает шлюзу",
                "app": f"Шлюз возвращает ответ приложению и записывает стоимость {cost} "
                f"на ключ {alias}",
                "employee": f"Сотрудник получает HTTP {status}: категория и приоритет",
            },
            view=view,
            status=status,
            extra={
                "gateway": gateway_extra,
                "answer": {"badges": {"primary": ("200", "ok")}},
                "app": {"cards": [("стоимость", cost, "")]},
                "employee": {"cards": [("HTTP сотруднику", status, "ok")]},
            },
        )
    error = fr.app_error(call)
    refusal = f"{fr.text(error.get('upstream_status'))} {fr.text(error.get('upstream_type'))}"
    return fr.request(
        fr.refused_path(),
        {
            "send": send,
            "gateway": gateway,
            "refused": f"{model} нет в списке ключа {alias}: шлюз отказывает {refusal}. "
            "До провайдера запрос не дошёл",
            "employee": f"Приложение отвечает {fr.text(status)} {fr.text(error.get('type'))}: "
            "отказ касается прав самого приложения, а не сотрудника",
        },
        view=view,
        status=status,
        extra={
            "gateway": gateway_extra,
            "refused": {
                "err": ["app_gw"],
                "nodes": {"gw": "err"},
                "badges": {"gw": (refusal, "err")},
            },
            "employee": {
                "err": ["client_app"],
                "nodes": {"gw": "err", "app": "err"},
                "badges": {"gw": (refusal, "err"), "app": (fr.text(status), "err")},
                "cards": [("HTTP сотруднику", status, "err"), ("отказ шлюза", refusal, "err")],
            },
        },
    )


def check(result: Result) -> list[Failure]:
    labels = common.fixture(TICKET)
    failures: list[Failure] = []
    clients = {c["alias"]: c for c in result["clients"]}
    alpha, beta = clients.get("alpha-app"), clients.get("beta-app")
    if alpha is None or beta is None:
        return [Failure("distinct_keys", f"в результате клиенты {sorted(clients)}")]

    tokens = [alpha.get("token"), beta.get("token")]
    teams = [alpha.get("team_id"), beta.get("team_id")]
    counts = [alpha.get("keys_with_alias"), beta.get("keys_with_alias")]
    if None in tokens or tokens[0] == tokens[1] or counts != [1, 1]:
        same = "да" if tokens[0] == tokens[1] else "нет"
        failures.append(Failure("distinct_keys", f"ключей по alias {counts}, совпадают: {same}"))
    if teams != ["team-alpha", "team-beta"]:
        failures.append(Failure("distinct_keys", f"команды ключей {teams}"))

    for alias, allowed in ALLOWED.items():
        if clients[alias].get("models") != allowed:
            failures.append(Failure("models", f"{alias}: {clients[alias].get('models')}"))

    answers = []
    for c in (alpha, beta):
        call = _call(c, DEFAULT_MODEL)
        body = call.get("body") or {}
        answers.append(
            (
                call.get("status"),
                body.get("category"),
                body.get("priority"),
                body.get("model"),
                body.get("usage"),
                body.get("cost_usd"),
            )
        )
    if answers[0] != answers[1] or answers[0][:4] != (
        200,
        labels["category"],
        labels["priority"],
        DEFAULT_MODEL,
    ):
        failures.append(Failure("same_request", f"alpha {answers[0]}, beta {answers[1]}"))

    a_premium, b_premium = _call(alpha, PREMIUM), _call(beta, PREMIUM)
    a_error = (a_premium.get("body") or {}).get("error") or {}
    got = (
        a_premium.get("status"),
        a_error.get("type"),
        a_error.get("upstream_status"),
        a_error.get("upstream_type"),
    )
    if got != (502, "upstream_error", 403, "key_model_access_denied"):
        failures.append(Failure("premium", f"alpha: {got}"))
    b_body = b_premium.get("body") or {}
    if (b_premium.get("status"), b_body.get("model")) != (200, PREMIUM):
        failures.append(Failure("premium", f"beta: HTTP {b_premium.get('status')}"))

    for c in (alpha, beta):
        baseline = stand.BASELINE_SPEND[c["alias"]]
        before, after = c.get("spend_before"), c.get("spend_after")
        if before is None or not stand.costs_equal(before, baseline):
            failures.append(
                Failure("spend_before", f"{c['alias']}: {before}, ожидалось {baseline}")
            )
        served = 0.0
        for call in c.get("calls", []):
            if call.get("status") != 200:
                continue
            body = call.get("body") or {}
            cost, expected = body.get("cost_usd"), stand.expected_cost(call["model"], body["usage"])
            if cost is None or not stand.costs_equal(cost, expected):
                failures.append(
                    Failure("spend", f"{c['alias']} {call['model']}: {cost} ≠ {expected:.9f}")
                )
                cost = cost or 0.0
            served += cost
        if before is None or after is None or not stand.costs_equal(after - before, served):
            failures.append(
                Failure("spend", f"{c['alias']}: {before} → {after}, вызовы на {served:.9f}")
            )
        if c.get("team_spend") is None or after is None:
            failures.append(Failure("team_spend", f"{c['alias']}: нет данных"))
        elif not stand.costs_equal(c["team_spend"], after):
            failures.append(
                Failure("team_spend", f"{c['team_id']}: {c['team_spend']}, ключ {after}")
            )
    return failures


def _budget(client: dict) -> str:
    budget = client.get("max_budget")
    return "—" if budget is None else f"{budget:.2f}"


def _call(client: dict, model: str) -> dict:
    return next((c for c in client.get("calls", []) if c.get("model") == model), {})


def reset() -> None:
    common.reset_stand()


def report(result: Result) -> list[str]:
    keys = [
        [c["team_id"], c["alias"], c["key_name"], ", ".join(c["models"]), _budget(c)]
        for c in result["clients"]
    ]
    lines = common.table(["Команда", "Ключ", "Маска", "Модели", "Бюджет"], keys)
    lines.append("")
    calls = []
    for c in result["clients"]:
        for call in c["calls"]:
            body = call.get("body") or {}
            error = body.get("error") or {}
            outcome = body.get("category") or error.get("upstream_type")
            calls.append(
                [
                    c["alias"],
                    call["model"],
                    call["status"],
                    outcome,
                    common.usd(body.get("cost_usd")),
                ]
            )
    lines += common.table(["Ключ", "Модель", "HTTP", "Ответ/отказ", "Стоимость"], calls)
    lines.append("")
    spend = [
        [
            c["alias"],
            common.usd(c["spend_before"]),
            common.usd(c["spend_after"]),
            common.usd((c["spend_after"] or 0) - (c["spend_before"] or 0)),
            common.usd(c["team_spend"]),
        ]
        for c in result["clients"]
    ]
    lines += common.table(["Ключ", "Расход до", "Расход после", "Прирост", "Расход команды"], spend)
    lines.append("Суммы — в тестовых USD, из gateway (/key/info, /team/info).")
    return lines


def links(base: dict[str, str]) -> list[tuple[str, str]]:
    ui = f"{base['gateway']}/ui"
    return [
        ("Admin UI gateway, Virtual Keys: два ключа и их расход", ui),
        ("Admin UI gateway, Teams: team-alpha и team-beta", ui),
    ]
