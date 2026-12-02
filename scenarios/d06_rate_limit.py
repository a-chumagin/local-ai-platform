"""D06 limits on a key, by requests and by budget: the same burst without a limit, with
an rpm limit and with a budget (PRD §5, FR-02, FR-04, spec.md §5, §11 T11, S7; intent
session3-ab-pairs, Sc3-2; intent session3-limits-one-scenario, Sl-1, Sl-2).

A series of three acts, apple to apple: each sends the same burst of 20 identical
classify requests (T-06) straight to the gateway on `support-premium`, each on its own
key that the act issues on team-beta with `support-premium` only. The keys differ only
in the limit: act 1 has 60 rpm and no budget, act 2 has 5 rpm, act 3 has 60 rpm and a
budget. Act 2 sends back to back: 5 are served, the rest refused with 429
`throttling_error`. Act 3 sends one after another and waits for the key's written spend
(S7) before each next request, so the refusal point is deterministic: the request that
crosses the budget is served, the rest refused with 429 `budget_exceeded`. Every act
counts the calls that reached the mock provider and reads the key's written spend.
Two cases share act 1 (Sl-1): «по запросам» compares acts 1 and 2 (its table after act
2), «по бюджету» acts 1 and 3 (its table after act 3).

Act 3 ends with the user's view (Sl-2): after the gateway's refusals, the same ticket goes
through the app (`POST /analyze`, client `beta`) on the act's key `d06-budget`, which the
app lends for that one request (`stand.app_key_lent`: the app has no client of its own
for a scenario key); the gateway refuses it, the app answers 502 `upstream_error` with
the gateway's `budget_exceeded`, and the provider sees nothing.

The keys are issued anew by each act (an earlier key of the same alias is deleted
first), so each starts with an empty rpm window and zero spend; `make reset` deletes them
with every other key of team-beta.

Setup restarts the gateway (`stand.restart_gateway`, about 12 s): without Redis (S2) the
rpm windows live in the gateway's bounded in-memory usage cache, which the scenarios run
before D06 can leave full, and a full cache evicts a fresh rpm window right after it is
written, so act 2 would not be limited (observed after D14, 2026-12-01). The restart
empties it whatever ran before.
"""

from __future__ import annotations

import textwrap
import time
from collections.abc import Mapping
from typing import Any

from scenarios import common, stand
from scenarios import frames as fr
from scenarios.common import Failure, Result

ID = "D06"
TITLE = "Лимиты ключа: по запросам и по бюджету"
TEAM = "team-beta"
MODEL = "support-premium"
TICKET = "T-06"
# The burst of every act (Sc3-2).
BURST = 20
RPM_LIMIT = 5
# Act 3's budget, test USD. One classify call of T-06 on support-premium costs 0.4395 on
# the stand (probe of 2026-12-01), so the 4th request crosses it: 4 served, 16 refused,
# about 20 s with the spend waits (Sc3-2: 3-6 served).
BUDGET = 1.50
# (Result field, key alias, rpm limit, budget) of each act; only the limit differs.
RUNS = (
    ("unlimited", "d06-no-limit", 60, None),
    ("rpm", "d06-rpm-5", RPM_LIMIT, None),
    ("budget", "d06-budget", 60, BUDGET),
)
ALIASES = tuple(alias for _f, alias, _r, _b in RUNS)
# The app client whose key slot carries d06-budget for act 3's app request (Sl-2): team-beta's
# app, allowed support-premium; its seeded key is put back right after the request.
APP_CLIENT = "beta"
APP_KEY_ENV = "BETA_KEY"
LIMIT_HEADERS = (
    "x-ratelimit-api_key-limit-requests",
    "x-ratelimit-api_key-remaining-requests",
    "retry-after",
)
GOAL = (
    "Ограничения стоят на ключе, и шлюз отказывает сам, до провайдера: лимит частоты "
    "защищает от всплеска, бюджет — от перерасхода. Оба отказа — 429, различаются типом."
)
STEPS = (
    "Перезапуск gateway (около 12 с): пустая память счётчиков лимитов, что бы ни "
    "запускали до D06; сброс режима mock-провайдера в ok; ключи демо-команд на месте (seed).",
    f"Каждый акт выпускает свой ключ {TEAM} только на {MODEL} и шлёт {BURST} одинаковых "
    f"запросов ({TICKET}, classify) напрямую в gateway; ключи отличаются только лимитом.",
    f"Акт 1: 60 rpm без бюджета. Акт 2: {RPM_LIMIT} rpm без бюджета, запросы подряд.",
    f"Акт 3: 60 rpm, бюджет {BUDGET:.2f}; запросы по одному, перед каждым следующим — "
    "ожидание записи расхода ключа (1–6 с).",
    "В каждом акте: сколько вызовов дошло до mock-провайдера и какой расход записал gateway.",
    f"Конец акта 3: то же обращение {TICKET} через приложение (POST /analyze, клиент "
    f"{APP_CLIENT}) на ключе {RUNS[2][1]} — что увидит пользователь.",
    "Случай «по запросам» — акты 1 и 2, случай «по бюджету» — акты 1 и 3: у каждого своя "
    "таблица сравнения.",
)
EXPECTATIONS = {
    "keys": f"три ключа {TEAM} только на {MODEL}; отличаются только лимитом: 60 rpm, "
    f"{RPM_LIMIT} rpm, 60 rpm с бюджетом {BUDGET:.2f}",
    "unlimited": f"акт 1: все {BURST} запросов — 200",
    "rpm": f"акт 2: первые {RPM_LIMIT} — 200 (лимит {RPM_LIMIT}, остаток "
    f"{RPM_LIMIT - 1}…0 в x-ratelimit-*), остальные — 429 throttling_error с retry-after",
    "budget": "акт 3: 200, пока расход ниже бюджета, запрос, пересёкший бюджет, обслужен; "
    "остальные — 429 budget_exceeded",
    "provider": "в каждом акте до провайдера дошли только обслуженные запросы: отказы — в gateway",
    "spend": "записанный расход каждого ключа = сумма стоимостей его обслуженных запросов",
    "app": f"акт 3: тот же запрос через приложение на ключе {RUNS[2][1]} — 502 upstream_error "
    "с типом шлюза 429 budget_exceeded; до провайдера не дошёл",
}
HOW_TO_READ = (
    "Лимит частоты (rpm) и бюджет задаются на ключе (gateway state), а не в приложении.",
    "429 throttling_error — «слишком часто»: клиент ждёт retry-after секунд. "
    "429 budget_exceeded — «деньги кончились»: повтор не поможет.",
    "Gateway сверяет бюджет перед запросом с уже записанным расходом: запрос, пересёкший "
    "бюджет, обслужен и оплачен, бюджет превышен на стоимость одного запроса.",
    "Лимиты частоты хранятся в памяти одного экземпляра gateway (без Redis, S2); окно — "
    "одна минута.",
    "Пользователь приложения видит отказ по бюджету как 502 upstream_error: приложение "
    "передаёт тип ошибки шлюза (budget_exceeded), сам отказ — шлюза.",
)


def setup() -> None:
    # The rpm windows must not be evicted from a cache earlier scenarios filled (module
    # docstring); the restart comes first, as seed and key deletion need the gateway.
    stand.restart_gateway()
    common.ensure_seed()
    with common.connect() as s:
        # Keys of an earlier run; each act issues its own anew.
        s.gateway.key_delete(_tokens(s))


def _tokens(s: common.Stand) -> set[str]:
    return {row["token"] for alias in ALIASES for row in s.gateway.keys(alias=alias)}


def _call(s: common.Stand, key: str) -> dict[str, Any]:
    ticket = common.fixture(TICKET)
    response = s.gateway.chat(key, MODEL, stand.classify_prompt(TICKET, ticket["text"]))
    cost = response.headers.get("x-litellm-response-cost")
    return {
        "status": response.status_code,
        "error_type": common.error_type(response.json()),
        "cost_usd": float(cost) if cost is not None and response.status_code == 200 else None,
        "headers": {h: response.headers.get(h) for h in LIMIT_HEADERS},
    }


def _act(s: common.Stand, alias: str, rpm: int, budget: float | None) -> dict[str, Any]:
    """Issue the act's key, send the burst, then read the provider's count and the key's
    written spend. With a budget the requests wait for the written spend one by one."""
    s.gateway.key_delete(row["token"] for row in s.gateway.keys(alias=alias))
    key = s.gateway.key_generate(stand.KeySpec(alias, TEAM, (MODEL,), budget, rpm, ""))
    info = s.gateway.key_info(key)
    started = time.monotonic()
    before = s.mock_requests()["primary"]
    calls: list[dict[str, Any]] = []
    spend = 0.0
    # The request after which the written spend did not arrive in time; the act stops
    # there, as the refusal point would no longer be deterministic (S7).
    spend_wait_timeout: int | None = None
    for n in range(1, BURST + 1):
        call = _call(s, key)
        calls.append(call)
        if call["cost_usd"] is not None:
            spend += call["cost_usd"]
            if budget is not None and n < BURST:
                # S7: the gateway checks the budget against the spend it has written.
                written = common.poll(
                    lambda: s.gateway.key_info(key)["spend"],
                    lambda v, want=spend: stand.costs_equal(v, want),
                )
                if not stand.costs_equal(written, spend):
                    spend_wait_timeout = n
                    break
    provider = s.mock_requests()["primary"] - before
    written = common.poll(
        lambda: s.gateway.key_info(key)["spend"], lambda v: stand.costs_equal(v, spend)
    )
    app = _app_call(s, key) if budget is not None else None
    return {
        "alias": alias,
        "team_id": info.get("team_id"),
        "models": info.get("models"),
        "rpm_limit": info.get("rpm_limit"),
        "max_budget": info.get("max_budget"),
        "calls": calls,
        "provider_calls": provider,
        "spend": written,
        "spend_wait_timeout": spend_wait_timeout,
        **({"app": app} if app is not None else {}),
        "duration_ms": round((time.monotonic() - started) * 1000),
    }


def _app_call(s: common.Stand, key: str) -> dict[str, Any]:
    """The same ticket through the app on the act's key (Sl-2): what the user sees, and
    how many calls reached the provider meanwhile."""
    ticket = common.fixture(TICKET)
    body = {"ticket_id": TICKET, "text": ticket["text"], "client": APP_CLIENT, "model": MODEL}
    before = s.mock_requests()["primary"]
    with stand.app_key_lent(APP_KEY_ENV, key):
        call = s.app_post("/analyze", body)
    error = fr.app_error(call)
    return {
        "ticket_id": TICKET,
        "status": call["status"],
        "error_type": error.get("type"),
        "upstream_status": error.get("upstream_status"),
        "upstream_type": error.get("upstream_type"),
        "provider_calls": s.mock_requests()["primary"] - before,
    }


IMITATION = None
CALL = f"POST /v1/chat/completions шлюза (напрямую), {BURST} раз"
ACTS = (
    common.Act(
        name="1 · Без ограничений",
        question=f"{BURST} запросов подряд, ограничений нет. Сколько дойдёт до провайдера?",
        ticket=TICKET,
        keys=("unlimited",),
        team=f"{TEAM} (ключ {ALIASES[0]}: 60 rpm, без бюджета)",
        model=MODEL,
        call=CALL,
        direct=True,
    ),
    common.Act(
        name=f"2 · Лимит по запросам: {RPM_LIMIT} в минуту",
        question=f"Та же пачка, лимит {RPM_LIMIT} запросов в минуту. Что с остальными "
        f"{BURST - RPM_LIMIT} — и дойдут ли они до провайдера?",
        ticket=TICKET,
        keys=("rpm",),
        team=f"{TEAM} (ключ {ALIASES[1]}: {RPM_LIMIT} rpm, без бюджета)",
        model=MODEL,
        call=CALL + " подряд",
        direct=True,
    ),
    common.Act(
        name=f"3 · Лимит по бюджету: {BUDGET:.2f}",
        question=f"Та же пачка, у ключа бюджет {BUDGET:.2f}. Когда придёт отказ — и что "
        "увидит пользователь приложения?",
        ticket=TICKET,
        keys=("budget",),
        team=f"{TEAM} (ключ {ALIASES[2]}: 60 rpm, бюджет {BUDGET:.2f})",
        model=MODEL,
        call=CALL + f" по одному; затем POST /analyze приложения (клиент {APP_CLIENT})",
        direct=True,
        wait="ожидание записи расхода перед каждым следующим запросом (1–6 с)",
    ),
)


def run_act(k: int, state: Result) -> Result:
    field, alias, rpm, budget = RUNS[k]
    with common.connect() as s:
        state[field] = _act(s, alias, rpm, budget)
    return common.act_result(ACTS, k, state)


def run() -> Result:
    return common.run_acts(run_act, len(ACTS))


# --- figures of a result ---------------------------------------------------------------


def served(entry: Mapping[str, Any]) -> int:
    """Requests served (200) before the first refusal."""
    n = 0
    for call in entry.get("calls") or []:
        if call.get("status") != 200:
            break
        n += 1
    return n


def statuses(entry: Mapping[str, Any]) -> tuple[int, int]:
    """(served, refused) of the act's calls by status: 200 and anything else."""
    calls = entry.get("calls") or []
    ok = sum(1 for c in calls if c.get("status") == 200)
    return ok, len(calls) - ok


def cost(entry: Mapping[str, Any]) -> float:
    return sum(c.get("cost_usd") or 0.0 for c in entry.get("calls") or [])


def refusals(entry: Mapping[str, Any]) -> list[str]:
    """The distinct refusals of the act as "status error_type", in order of appearance."""
    out: list[str] = []
    for c in entry.get("calls") or []:
        if c.get("status") != 200:
            label = f"{c.get('status')} {c.get('error_type') or '—'}"
            if label not in out:
                out.append(label)
    return out


def limit_label(entry: Mapping[str, Any]) -> str:
    """The key's limits as the gateway holds them."""
    budget = entry.get("max_budget")
    if isinstance(budget, int | float):
        money = f"бюджет {budget:.2f}"
    else:
        money = "без бюджета" if budget is None else f"бюджет {fr.text(budget)}"
    return f"{fr.text(entry.get('rpm_limit'))} rpm, {money}"


def retry_after(entry: Mapping[str, Any]) -> str | None:
    for c in entry.get("calls") or []:
        if value := (c.get("headers") or {}).get("retry-after"):
            return value
    return None


# --- frames ----------------------------------------------------------------------------


def frames(act: Result) -> list[fr.Frame]:
    """The key and its limit, the served requests as one counter step, the refused ones
    as one step, then the mock's count and the key's written spend (spec.md §8.1, rule 4)."""
    field, alias, _rpm, budget = RUNS[act["act"]]
    entry = act.get(field) or {}
    calls = entry.get("calls") or []
    ok = served(entry)
    out = [
        fr.frame(
            f"{fr.DIRECT.capitalize()}: новый ключ {alias} ({limit_label(entry)}), "
            f"{len(calls)} одинаковых запросов",
            nodes={"gw": "active"},
            badges={"gw": (limit_label(entry), "info")},
        )
    ]
    if ok:
        last = calls[ok - 1]
        headers = last.get("headers") or {}
        caption = f"Запросы 1–{ok}: HTTP 200, шлюз пропускает их к провайдеру"
        if headers.get(LIMIT_HEADERS[1]) is not None:
            caption += f"; после последнего у ключа осталось {headers[LIMIT_HEADERS[1]]}"
        if budget is not None:
            caption += f"; расход {fr.usd(cost(entry))} при бюджете {fr.text(budget)}"
        out += fr.series(
            [("call", "gw_primary", False)],
            {
                "call": f"Запросы 1–{ok}: шлюз отправляет их на primary ({MODEL})",
                "counter": caption,
            },
            counter=f"{ok} из {len(calls)}",
            view=fr.direct_view(last, TICKET, counter=f"запросы 1–{ok} из {len(calls)}"),
            status=last.get("status"),
            extra={
                "counter": {
                    "badges": {"primary": (f"200 × {ok}", "ok")},
                    "cards": [("обслужено", f"{ok}/{len(calls)}", "ok")],
                }
            },
        )
        if budget is not None:
            out.append(
                fr.wait_step(
                    ACTS[2].wait or "",
                    why="шлюз сверяет бюджет с уже записанным расходом",
                    nodes={"pg": "active"},
                )
            )
    if len(calls) > ok:
        first = calls[ok]
        status = first.get("status")
        kinds = ", ".join(refusals(entry))
        retry = fr.text((first.get("headers") or {}).get(LIMIT_HEADERS[2]))
        out.append(
            fr.frame(
                f"Запросы {ok + 1}–{len(calls)}: шлюз отказывает сам — {kinds}"
                + (f", retry-after {retry} с" if retry != "—" else "")
                + ". Провайдер их не видит",
                nodes={"gw": fr.http_kind(status), "primary": "idle"},
                badges={
                    "gw": (kinds, "err"),
                    "primary": (f"200 × {ok}", "ok"),
                },
                cards=[("отказано", f"{len(calls) - ok}/{len(calls)}", "err")],
                view=fr.direct_view(first, TICKET, counter=f"запрос {ok + 1} из {len(calls)}"),
            )
        )
    provider = entry.get("provider_calls")
    out.append(
        fr.frame(
            f"После серии: до mock-провайдера дошло {fr.calls(provider)}, шлюз записал "
            f"расход {alias} {fr.usd(entry.get('spend'))}",
            packet="gw_pg",
            lit=["gw_pg"],
            nodes={"primary": "ok", "pg": "active"},
            badges={"primary": (fr.calls(provider), "ok")},
            cards=[
                ("дошло до провайдера", provider, ""),
                (f"расход {alias}", fr.usd(entry.get("spend")), ""),
            ],
        )
    )
    if entry.get("app") is not None:
        out += _app_frames(alias, entry["app"])
    return out


def _app_frames(alias: str, app: Mapping[str, Any]) -> list[fr.Frame]:
    """Act 3's app request (Sl-2): the employee sends the same ticket through the app on
    the act's key. Drawn from what was observed: the gateway's refusal (its status and
    type) and how many calls reached the provider; an answer the gateway let through is
    drawn as a request to primary. Each frame is marked `path: app`, so the panel drops
    the act's "direct to gateway" tag on them."""
    status = app.get("status")
    upstream_type = app.get("upstream_type")
    upstream = f"{fr.text(app.get('upstream_status'))} {fr.text(upstream_type)}"
    reached = app.get("provider_calls")
    shown = f"{fr.text(status)} {fr.text(app.get('error_type'))}"
    send = (
        f"Через приложение: сотрудник {TEAM} отправляет то же обращение "
        f"{fr.text(app.get('ticket_id'))} (POST /analyze)"
    )
    gateway = f"Приложение идёт в шлюз с ключом {alias}"
    provider_card = ("дошло до провайдера", reached, "ok" if reached == 0 else "err")
    if app.get("upstream_status") is not None:
        why = ": бюджет ключа исчерпан" if upstream_type == "budget_exceeded" else ""
        went = (
            "до провайдера запрос не идёт"
            if reached == 0
            else f"до провайдера всё же дошло {fr.calls(reached)}"
        )
        out = fr.request(
            fr.refused_path(),
            {
                "send": send,
                "gateway": gateway,
                "refused": f"Шлюз отказывает {upstream}{why}, {went} (+{fr.calls(reached)})",
                "employee": f"Сотрудник получает {shown} с типом шлюза {fr.text(upstream_type)}",
            },
            view=fr.brief_view(app, TICKET),
            status=status,
            extra={
                "gateway": {"badges": {"gw": (alias, "info")}},
                "refused": {
                    "err": ["app_gw"],
                    "nodes": {"gw": "err", "primary": "idle" if reached == 0 else "active"},
                    "badges": {"gw": (upstream, "err")},
                },
                "employee": {
                    "err": ["client_app"],
                    "nodes": {"gw": "err", "app": fr.http_kind(status)},
                    "badges": {"gw": (upstream, "err"), "app": (fr.text(status), "err")},
                    "cards": [("HTTP сотруднику", status, fr.http_kind(status)), provider_card],
                },
            },
        )
    else:
        out = fr.request(
            fr.app_call_path(),
            {
                "send": send,
                "gateway": gateway,
                "call": f"Шлюз пропускает запрос к primary ({MODEL})",
                "answer": f"Провайдер отвечает (+{fr.calls(reached)})",
                "app": "Шлюз возвращает ответ приложению",
                "employee": f"Сотрудник получает HTTP {fr.text(status)}",
            },
            view=fr.brief_view(app, TICKET),
            status=status,
            extra={
                "gateway": {"badges": {"gw": (alias, "info")}},
                "employee": {
                    "cards": [("HTTP сотруднику", status, fr.http_kind(status)), provider_card],
                },
            },
        )
    for frame in out:
        frame["path"] = "app"
    return out


# --- check -----------------------------------------------------------------------------


def check(result: Result) -> list[Failure]:
    failures: list[Failure] = []
    for field, alias, rpm, budget in RUNS:
        entry = result.get(field)
        if entry is None:
            failures.append(Failure("keys", f"нет результата акта с ключом {alias}"))
            continue
        got = (
            entry.get("alias"),
            entry.get("team_id"),
            entry.get("models"),
            entry.get("rpm_limit"),
            entry.get("max_budget"),
        )
        if got != (alias, TEAM, [MODEL], rpm, budget):
            failures.append(Failure("keys", f"ключ акта: {got}"))
        calls = entry.get("calls") or []
        timeout = entry.get("spend_wait_timeout")
        if timeout is not None:
            failures.append(
                Failure(
                    field,
                    f"{alias}: расход после запроса {timeout} не записан за "
                    f"{stand.SPEND_WAIT_S:g} с; акт остановлен, точка отказа не определена",
                )
            )
        else:
            failures += _check_statuses(field, calls, budget)
        ok, _refused = statuses(entry)
        if entry.get("provider_calls") != ok:
            failures.append(
                Failure(
                    "provider",
                    f"{alias}: вызовов провайдера {entry.get('provider_calls')}, ответов 200 {ok}",
                )
            )
        missing = [
            n for n, c in enumerate(calls, 1) if c.get("status") == 200 and not c.get("cost_usd")
        ]
        spend = entry.get("spend")
        if missing or spend is None or not stand.costs_equal(spend, cost(entry)):
            failures.append(
                Failure(
                    "spend",
                    f"{alias}: расход {spend}, сумма стоимостей {cost(entry):.9f}; "
                    f"без стоимости: {missing}",
                )
            )
        if budget is not None:
            failures += _check_app(alias, entry.get("app"))
    return failures


def _check_app(alias: str, app: Mapping[str, Any] | None) -> list[Failure]:
    """Sl-2: the app request on the exhausted key is the gateway's refusal as the app
    passes it on, and it never reached the provider."""
    if app is None:
        return [Failure("app", f"{alias}: нет запроса через приложение")]
    got = tuple(app.get(k) for k in ("status", "error_type", "upstream_status", "upstream_type"))
    failures = []
    if got != (502, "upstream_error", 429, "budget_exceeded"):
        failures.append(Failure("app", f"{alias}: приложение ответило {got}"))
    if app.get("provider_calls") != 0:
        failures.append(Failure("app", f"{alias}: до провайдера дошло {app.get('provider_calls')}"))
    return failures


def _check_statuses(field: str, calls: list[dict[str, Any]], budget: float | None) -> list[Failure]:
    if len(calls) != BURST:
        return [Failure(field, f"запросов в акте: {len(calls)}, ожидалось {BURST}")]
    got = [(c.get("status"), c.get("error_type")) for c in calls]
    if field == "unlimited":
        if got != [(200, None)] * BURST:
            return [Failure(field, f"получено {_counts(got)}")]
        return []
    if field == "rpm":
        failures = []
        headers = [
            (
                c.get("status"),
                (c.get("headers") or {}).get(LIMIT_HEADERS[0]),
                (c.get("headers") or {}).get(LIMIT_HEADERS[1]),
            )
            for c in calls[:RPM_LIMIT]
        ]
        want = [(200, str(RPM_LIMIT), str(RPM_LIMIT - 1 - n)) for n in range(RPM_LIMIT)]
        if headers != want:
            failures.append(Failure(field, f"первые {RPM_LIMIT}: {headers}"))
        bad = [
            n
            for n, c in enumerate(calls[RPM_LIMIT:], RPM_LIMIT + 1)
            if (c.get("status"), c.get("error_type")) != (429, "throttling_error")
            or not _positive((c.get("headers") or {}).get(LIMIT_HEADERS[2]))
        ]
        if bad:
            failures.append(Failure(field, f"не 429 throttling_error с retry-after: {bad}"))
        return failures
    # budget: served while the spend before the request is below the budget.
    ok = 0
    spent = 0.0
    while ok < len(calls) and spent < (budget or 0.0):
        if got[ok] != (200, None) or calls[ok].get("cost_usd") is None:
            break
        spent += calls[ok]["cost_usd"]
        ok += 1
    if spent < (budget or 0.0) or ok == 0:
        return [Failure(field, f"обслужено {ok}, расход {spent:.6f} не дошёл до бюджета {budget}")]
    rest = got[ok:]
    if not rest:
        return [
            Failure(
                field,
                f"обслужены все {ok} (расход {spent:.6f}), отказа budget_exceeded нет",
            )
        ]
    if rest != [(429, "budget_exceeded")] * len(rest):
        return [
            Failure(
                field,
                f"после {ok} обслуженных (расход {spent:.6f}) получено {_counts(rest)}",
            )
        ]
    return []


def _positive(value: Any) -> bool:
    return isinstance(value, str) and value.isdigit() and int(value) > 0


def _counts(got: list[tuple[Any, Any]]) -> str:
    counts: dict[str, int] = {}
    for status, error in got:
        label = f"{status} {error}" if error else str(status)
        counts[label] = counts.get(label, 0) + 1
    return ", ".join(f"{label} × {n}" for label, n in counts.items())


def reset() -> None:
    common.reset_stand()


# --- output ----------------------------------------------------------------------------

# The acts compared (Sc3-2, Sab-5) and the two cases (Sl-1): the act a table is shown
# after -> the case's name and the acts of its rows. Act 1 is shared.
COMPARISON_ACTS = (0, 1, 2)
COMPARISON_SHOWN_AFTER = (1, 2)
COMPARISON_CASES = {1: ("по запросам", (0, 1)), 2: ("по бюджету", (0, 2))}
COMPARISON_HEADERS = (
    "Акт",
    "Ограничение",
    "Обслужено",
    "Отказано",
    "Тип отказа",
    "До провайдера",
    "Расход",
)


def comparison(result: Result, after_act: int = COMPARISON_SHOWN_AFTER[-1]) -> common.Comparison:
    """The table of the case shown after act `after_act` (Sl-1): «по запросам» (acts 1, 2)
    after act 2, «по бюджету» (acts 1, 3) after act 3; from the observed results only: an
    act not yet run is a row of dashes; a note is written only when the rows it needs
    exist."""
    case, acts = COMPARISON_CASES[after_act]
    rows = []
    for k in acts:
        field = RUNS[k][0]
        entry = result.get(field)
        if entry is None:
            rows.append(common.not_run_row(str(k + 1), len(COMPARISON_HEADERS)))
            continue
        ok, refused = statuses(entry)
        spend = entry.get("spend")
        rows.append(
            [
                str(k + 1),
                limit_label(entry),
                ok,
                refused,
                ", ".join(refusals(entry)) or "—",
                entry.get("provider_calls"),
                f"{spend:.4f}" if isinstance(spend, int | float) else "—",
            ]
        )
    return common.Comparison(
        f"Сравнение «{case}»: та же пачка из {BURST}, отличается только лимит ключа",
        COMPARISON_HEADERS,
        rows,
        tuple(_notes(result, acts)),
    )


def _notes(result: Result, acts: tuple[int, int]) -> list[str]:
    base, limited = (result.get(RUNS[k][0]) for k in acts)
    rpm, budget = result.get("rpm"), result.get("budget")
    by_budget = acts[1] == 2
    ran = [e for e in (base, limited) if e is not None]
    notes: list[str] = []
    if base and limited:
        what = "бюджетом" if by_budget else "только лимитом частоты"
        notes.append(
            f"Акты 1 и {acts[1] + 1} отличаются {what} ключа: обслужено "
            f"{statuses(base)[0]} и {statuses(limited)[0]} из {BURST}."
        )
    if [e for e in ran if statuses(e)[1]]:
        if all(e.get("provider_calls") == statuses(e)[0] for e in ran):
            notes.append(
                "Отказанные запросы до провайдера не дошли: вызовов провайдера столько же, "
                "сколько ответов 200, — и они ничего не стоят."
            )
        else:
            notes.append("Вызовов провайдера не столько, сколько ответов 200: см. строки.")
    if not by_budget:
        if rpm and refusals(rpm):
            notes.append(
                f"Отказ — {refusals(rpm)[0]}: «слишком часто», повторить через retry-after "
                f"{fr.text(retry_after(rpm))} с."
            )
        return notes
    if rpm and budget and refusals(rpm) and refusals(budget):
        a, b = refusals(rpm)[0], refusals(budget)[0]
        if a.split()[0] == b.split()[0]:
            notes.append(
                f"Оба отказа — HTTP {a.split()[0]}; различает их тип ошибки: {a.split()[-1]} "
                f"(повторить через retry-after {fr.text(retry_after(rpm))} с) и "
                f"{b.split()[-1]} (повтор не поможет)."
            )
        else:
            notes.append(f"Отказы разные: {a} и {b}.")
    if budget:
        spend, limit = budget.get("spend"), budget.get("max_budget")
        if isinstance(spend, int | float) and isinstance(limit, int | float) and spend > limit:
            notes.append(
                f"Запрос, пересёкший бюджет, обслужен: расход {spend:.4f} при бюджете {limit:.2f}."
            )
        if app := budget.get("app"):
            notes.append(
                f"Через приложение тот же запрос {fr.text(app.get('ticket_id'))}: пользователь "
                f"получил {fr.text(app.get('status'))} {fr.text(app.get('error_type'))} "
                f"(шлюз: {fr.text(app.get('upstream_status'))} "
                f"{fr.text(app.get('upstream_type'))}); до провайдера дошло "
                f"{fr.calls(app.get('provider_calls'))}."
            )
        notes.append(
            "Кроме лимита, акт 3 отличается порядком отправки: запросы по одному, перед "
            "каждым следующим — ожидание записанного расхода ключа (шлюз сверяет бюджет с "
            "записанным расходом); акт 1 шлёт подряд."
        )
    return notes


def report(result: Result) -> list[str]:
    lines = [
        f"Команда {TEAM}, модель {MODEL}, {BURST} одинаковых запросов {TICKET} напрямую",
        "в gateway; у каждого акта свой ключ. В конце акта 3 — тот же запрос через",
        "приложение.",
        "",
    ]
    for after_act in COMPARISON_SHOWN_AFTER:
        c = comparison(result, after_act)
        lines += [c.title, "", *c.table(), ""]
        for note in c.notes:
            lines += textwrap.wrap(note, 72, initial_indent="  ", subsequent_indent="  ")
        lines.append("")
    rpm = result.get("rpm") or {}
    if rpm:
        remaining = [
            fr.text((call.get("headers") or {}).get(LIMIT_HEADERS[1]))
            for call in (rpm.get("calls") or [])[:RPM_LIMIT]
        ]
        lines += textwrap.wrap(
            f"Акт 2: остаток лимита после запросов 1–{RPM_LIMIT}: {', '.join(remaining)}; "
            f"retry-after в отказе: {fr.text(retry_after(rpm))} с.",
            76,
        )
    budget = result.get("budget") or {}
    if budget:
        costs = [
            f"{call['cost_usd']:.4f}"
            for call in budget.get("calls") or []
            if call.get("cost_usd") is not None
        ]
        lines += textwrap.wrap(
            f"Акт 3: стоимость обслуженных запросов: {', '.join(costs) or '—'}.", 76
        )
    lines += [
        "Обслужено — ответов 200, отказано — остальные; «До провайдера» — вызовов,",
        "дошедших до mock-провайдера; расход — записанный gateway, тестовые USD.",
    ]
    return lines


def links(base: dict[str, str]) -> list[tuple[str, str]]:
    return [
        ("Admin UI gateway: Virtual Keys — лимит и бюджет ключей d06-*", f"{base['gateway']}/ui"),
        ("Счётчики mock-провайдера", f"{base['mock']}/control"),
        ("Логи приложения: 502 upstream_error с budget_exceeded", "make logs-app"),
    ]
