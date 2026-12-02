"""D05 provider outage: retry, fallback, bounded failure and recovery (PRD §5, FR-04,
spec.md §6.4, §11 T8, T9, T12, invariant 5).

The mock's control API breaks the deployments of `support-smart` in four acts, one
client request each, with the mock's counters zeroed before every act:

1. transient: the primary fails the next two requests and then answers; the gateway's
   retries heal the call;
2. primary down: every try of the primary fails; the gateway falls back to the backup
   deployment and the client still gets its answer;
3. the same request as act 2 with one body field more, `disable_fallbacks: true`
   (intent session2-ab-pairs, Sab-1, Sab-4): the gateway gives up after the primary's
   tries and answers 503, the backup is never called. Act 2 leaves the primary one
   failure from cooldown (§6.4: the fail count lasts `cooldown_time` after the last
   failure), so the act first waits that count out; without the wait the gateway would
   cool the primary down on the first try and answer 429 instead;
4. both down: the request goes through the app, which returns 502 `upstream_error`;
   the mock counts at most (1 + 2) + (1 + 2) = 6 upstream calls.

Act 5, recovery, is self-contained (spec.md §8.1, page review): it first waits out the
fail count act 4 left (as act 3 does for act 2's), so it starts from the same gateway
every run; then the primary fails again and requests go until one reaches the backup
without a call to the primary, so the gateway has the primary in cooldown; then the
mock is fixed and requests are repeated until the primary answers. While it is in
cooldown the backup serves them; the time from the fix to the primary's answer is the
measured recovery time.

Acts 1, 2, 3 and the recovery call the gateway directly with the `alpha-app` key, so
the result holds the gateway's routing headers; act 4 calls the app, as a client would.
"""

from __future__ import annotations

import json
import textwrap
import time
from collections.abc import Mapping
from typing import Any

from scenarios import common, stand
from scenarios import frames as fr
from scenarios.common import Failure, Result

ID = "D05"
# Report lines are printed with a 2-space indent and fit 78 columns.
REPORT_WIDTH = 76
TITLE = "Отказ провайдера: retry, fallback, ограниченный отказ, восстановление"
MODEL = "support-smart"
BACKUP_GROUP = "support-smart-backup"
TICKET = "T-05"
KEY = "ALPHA_KEY"
CLIENT = "alpha"
TRANSIENT_FAILURES = 2
FAILURE_STATUS = 503
# Recovery polls the primary this long at most: the cooldown and a margin.
RECOVERY_WAIT_S = stand.COOLDOWN_S + 10
POLL_INTERVAL_S = 1.0
# Act 3 waits until the fail count earlier failing requests left on the primary has
# expired: it lasts the cooldown after the last failure (spec.md §6.4), plus a margin.
FAIL_COUNT_WAIT_S = stand.COOLDOWN_S + 1
NO_FALLBACK = {"disable_fallbacks": True}
# Act 5 sends failing requests until the gateway cuts one short: fewer than 1 + retries
# calls of the primary, because the gateway has put it into cooldown (as in act 4). On
# the stand that is the third request from a primary out of cooldown; each request is
# bounded by invariant 5.
MAX_OUTAGE_CALLS = 4
TRIES = 1 + stand.RETRIES
GOAL = (
    "Провайдер отказывает. Gateway повторяет запрос (retry), переключается на резервный "
    "deployment (fallback), а когда отказали оба — возвращает ошибку за ограниченное "
    "число вызовов. После восстановления основной deployment снова отвечает."
)
STEPS = (
    "Сброс режима mock-провайдера в ok; ключи демо-команд на месте (seed); основной "
    "deployment не в cooldown.",
    f"Акт 1 — кратковременный сбой: primary отвечает {FAILURE_STATUS} на "
    f"{TRANSIENT_FAILURES} запроса, затем ok. Запрос к {MODEL} через gateway (alpha-app).",
    f"Акт 2 — primary лежит: {FAILURE_STATUS} на каждый запрос. Тот же запрос через gateway.",
    f"Акт 3 — тот же запрос, резерв выключен: mock как в акте 2 ({FAILURE_STATUS} на каждый "
    "запрос к primary), запрос акта 2 плюс одно поле тела disable_fallbacks: true. Перед "
    f"запросом — ожидание, пока шлюз забудет сбои акта 2 (до {FAIL_COUNT_WAIT_S} с).",
    f"Акт 4 — лежат оба deployment: {FAILURE_STATUS} на primary и backup. "
    "POST /analyze через приложение.",
    f"Акт 5 — восстановление: primary снова отвечает {FAILURE_STATUS}; запросы через "
    f"gateway, пока шлюз не оборвёт запрос раньше {TRIES} попыток на primary (primary в "
    "cooldown, запрос обслуживает backup). Затем mock-провайдер в ok и запросы раз в "
    "секунду, пока не ответит primary.",
)
EXPECTATIONS = {
    "transient": f"акт 1: ответ 200 от primary после {stand.RETRIES} повторов "
    f"(x-litellm-attempted-retries: {stand.RETRIES}), backup не вызывался",
    "fallback": f"акт 2: ответ 200 от backup ({BACKUP_GROUP}, "
    f"x-litellm-attempted-fallbacks: 1); primary получил {TRIES} вызова, backup — 1",
    "no_fallback": f"акт 3: тот же запрос, что в акте 2, с disable_fallbacks: true — шлюз "
    f"отвечает {FAILURE_STATUS} (ответ провайдера, без fallback); primary получил {TRIES} "
    "вызова, backup — 0; заголовка x-litellm-attempted-fallbacks нет; запрос отличается от "
    "акта 2 только этим полем",
    "bounded": "акт 4: приложение отвечает 502 upstream_error; вызовов провайдера "
    f"не больше {stand.MAX_UPSTREAM_CALLS} (не больше {TRIES} на каждый deployment)",
    "recovery": "акт 5: сбои выводят primary в cooldown — шлюз обрывает запрос раньше "
    f"{TRIES} попыток на primary и его обслуживает backup; пока primary в cooldown, "
    "отвечает backup; после починки mock primary "
    f"снова отвечает 200 без fallback — не позже чем через {RECOVERY_WAIT_S} с "
    f"(cooldown {stand.COOLDOWN_S} с)",
}
HOW_TO_READ = (
    "Политика надёжности задана только в gateway (config/litellm.yaml, router_settings): "
    f"таймаут {stand.UPSTREAM_TIMEOUT_S} с на вызов, {stand.RETRIES} повтора на группу "
    f"моделей, fallback {MODEL} → {BACKUP_GROUP}, cooldown {stand.COOLDOWN_S} с. "
    "Приложение само не повторяет (max_retries=0).",
    "Счётчики mock-провайдера — сколько запросов реально дошло до каждого deployment; "
    "«сбоев» — сколько из них mock провалил намеренно. Счётчики обнуляются перед каждым "
    "актом.",
    "Акты 2 и 3 — пара «яблоко к яблоку»: тот же ключ alpha-app, модель, обращение и "
    "режим mock; отличается только поле disable_fallbacks. Fallback покупает 200 вместо "
    f"{FAILURE_STATUS} ценой ещё одного вызова провайдера — другого deployment.",
    "Gateway считает сбойные запросы к primary (allowed_fails 2), счёт живёт cooldown "
    f"{stand.COOLDOWN_S} с после последнего сбоя; следующий сбой выводит primary в "
    f"cooldown — шлюз обрывает попытки на primary раньше {TRIES} и больше его не вызывает "
    "(акт 5), а если нет и резерва, ошибка клиенту — all_deployments_in_cooldown. Поэтому "
    "перед актом 3 сценарий ждёт, пока шлюз забудет сбои акта 2: иначе primary ушёл бы в "
    "cooldown на первой попытке и сравнение было бы не с актом 2. Граница в 6 вызовов не "
    "превышается ни в каком случае (инвариант 5).",
    "Пока primary в cooldown, запросы обслуживает backup — это видно по заголовку "
    "x-litellm-model-api-base при восстановлении.",
)


def setup() -> None:
    common.ensure_seed()
    # A fail count left by an earlier pick of D05 (stopped after act 2, say) would let
    # act 2 meet a gateway that act 3, which waits it out, does not (apple to apple).
    _wait_fail_count_out(whole_if_unknown=False)
    with common.connect() as s:
        # A cooldown left by an earlier run would change the counters of the acts.
        _until_primary(s, s.keys[KEY], RECOVERY_WAIT_S)
        s.mock.reset()


def gateway_call(
    s: common.Stand, key: str, extra: Mapping[str, Any] | None = None
) -> dict[str, Any]:
    """One classify call to the gateway as the client sees it: status, routing headers,
    the model of the answer or the error type, and the mock deployment that answered.
    `extra` adds body fields to the request (act 3: `disable_fallbacks`)."""
    ticket = common.fixture(TICKET)
    started = time.monotonic()
    response = s.gateway.chat(
        key, MODEL, stand.classify_prompt(TICKET, ticket["text"]), extra=extra
    )
    duration_ms = round((time.monotonic() - started) * 1000)
    body = response.json()
    headers = {h: response.headers.get(h) for h in stand.ROUTING_HEADERS}
    return {
        # The JSON body exactly as it was posted (the key travels in a header and is not
        # kept): acts 2 and 3 must differ only in `disable_fallbacks` (Sab-1).
        "sent": json.loads(response.request.content),
        "status": response.status_code,
        "headers": headers,
        "served_by": stand.served_by(headers["x-litellm-model-api-base"]),
        "model": body.get("model") if response.status_code == 200 else None,
        "error_type": common.error_type(body),
        "duration_ms": duration_ms,
    }


def _until_primary(
    s: common.Stand, key: str, wait_s: float
) -> tuple[dict[str, Any], int, list[dict[str, Any]]]:
    """Repeat the call until the primary answers or `wait_s` passes; the last call, the
    number of calls made and the calls before the last one."""
    deadline = time.monotonic() + wait_s
    before: list[dict[str, Any]] = []
    while True:
        call = gateway_call(s, key)
        if call["served_by"] == "primary" or time.monotonic() > deadline:
            return call, len(before) + 1, before
        before.append(call)
        time.sleep(POLL_INTERVAL_S)


# When the last request that made the primary fail ended (monotonic clock of this
# process): act 3 waits the fail count out from there. None until such a request.
_last_failure: dict[str, float | None] = {"at": None}


def _failed_now() -> None:
    _last_failure["at"] = time.monotonic()


def _wait_fail_count_out(whole_if_unknown: bool = True) -> int:
    """Sleep until the fail count earlier acts left on the primary has expired
    (FAIL_COUNT_WAIT_S after the last failing request); the time slept, in ms. If this
    process has not seen a failing request (a restart of the panel, a fresh CLI run), act 3
    waits the whole count out, since act 2 has just failed; setup and acts 1–2 do not
    wait, since nothing they could compare against has failed yet."""
    started = time.monotonic()
    last = _last_failure["at"]
    if last is None and not whole_if_unknown:
        return 0
    remaining = FAIL_COUNT_WAIT_S if last is None else last + FAIL_COUNT_WAIT_S - started
    if remaining > 0:
        time.sleep(remaining)
    return round((time.monotonic() - started) * 1000)


def _into_cooldown(s: common.Stand, key: str) -> dict[str, Any]:
    """With the primary failing, send requests until the gateway stops trying the
    primary within one (it put the primary into cooldown), at most MAX_OUTAGE_CALLS: each
    call and how many calls of the primary it made, read from the mock's counters before
    and after it."""
    calls: list[dict[str, Any]] = []
    while len(calls) < MAX_OUTAGE_CALLS:
        before = s.mock.counters()["primary"]
        call = gateway_call(s, key)
        after = s.mock.counters()["primary"]
        call["primary_calls"] = after["requests"] - before["requests"]
        call["primary_failed"] = after["injected"] - before["injected"]
        calls.append(call)
        if call["primary_calls"] < TRIES:
            break
    return {"calls": calls, "mock": s.mock.counters()}


def _recover(s: common.Stand, key: str) -> dict[str, Any]:
    """Act 5: put the primary into cooldown with failing requests, fix the mock, and poll
    until the primary answers; the wait is measured from the fix."""
    try:
        s.mock.reset()
        s.mock.set_mode("primary", **_FAILING)
        outage = _into_cooldown(s, key)
    finally:
        s.mock.reset()
    fixed = time.monotonic()
    final, polls, meanwhile = _until_primary(s, key, RECOVERY_WAIT_S)
    return {
        "outage": outage,
        "call": final,
        "polls": polls,
        # The first poll the cooldown answered and who answered the polls before the
        # primary; their number varies between runs, their kind does not.
        "meanwhile": meanwhile[0] if meanwhile else None,
        "meanwhile_served": sorted({c.get("served_by") or "—" for c in meanwhile}),
        "duration_ms": round((time.monotonic() - fixed) * 1000),
        # Only the primary's counters: the backup's depend on how many polls fell
        # into the cooldown, which varies between runs.
        "mock": {"primary": s.mock.counters()["primary"]},
    }


IMITATION = "Имитация сбоя: mock-провайдер"
RECOVERY_FRESH_WAIT = f"ожидание, пока шлюз забудет сбои акта 4 (до {FAIL_COUNT_WAIT_S} с)"
_FAILING = {"mode": "error", "status": FAILURE_STATUS}
_DIRECT_SETTINGS = {
    "team": "team-alpha (ключ alpha-app)",
    "model": MODEL,
    "call": "POST /v1/chat/completions шлюза (напрямую)",
    "direct": True,
}
ACTS = (
    common.Act(
        name="1 · Кратковременный сбой",
        question=f"Primary дважды ответит {FAILURE_STATUS}, потом заработает. Что увидит клиент?",
        ticket=TICKET,
        keys=("transient",),
        **_DIRECT_SETTINGS,
    ),
    common.Act(
        name="2 · Primary лежит",
        question="Primary не отвечает совсем. Получит ли клиент ответ? Какой ценой?",
        ticket=TICKET,
        keys=("fallback",),
        **_DIRECT_SETTINGS,
    ),
    common.Act(
        name="3 · Тот же запрос, резерв выключен",
        question="Тот же запрос, что в акте 2, но с disable_fallbacks: true. Что получит "
        "клиент и сколько вызовов будет у primary и backup?",
        ticket=TICKET,
        keys=("no_fallback",),
        wait=f"ожидание, пока шлюз забудет сбои акта 2 (до {FAIL_COUNT_WAIT_S} с)",
        **_DIRECT_SETTINGS,
    ),
    common.Act(
        name="4 · Лежат оба",
        question="Не отвечают ни primary, ни backup. Сколько вызовов сделает шлюз, "
        "прежде чем сдаться?",
        ticket=TICKET,
        keys=("bounded",),
        team="team-alpha (ключ alpha-app)",
        model=MODEL,
        call="POST /analyze (client alpha)",
    ),
    common.Act(
        name="5 · Восстановление",
        question="Провайдер починился. Когда запросы снова пойдут на primary?",
        ticket=TICKET,
        keys=("recovery",),
        wait=f"ожидание выхода primary из cooldown (до {stand.COOLDOWN_S} с), запросы раз в "
        "секунду",
        **_DIRECT_SETTINGS,
    ),
)


def run_act(k: int, state: Result) -> Result:
    """One act; the mock's counters are zeroed before each, and the mock is back to `ok`
    after the failing acts whatever happens."""
    with common.connect() as s:
        key = s.keys[KEY]
        if k == 4:
            # Act 4's failures leave the primary a fail count (and a cooldown) that
            # expire a fixed time after it; act 4 lasts 10-11 s, close to that, so
            # without the wait the outage below took 3 or 4 requests to cool the
            # primary down depending on act 4's length (observed 2026-11-24, gap
            # 0-5 s: 4 requests, 7-9 s: 3). Waited out, it starts clean every run.
            waited = _wait_fail_count_out()
            try:
                state["recovery"] = {"wait": {"duration_ms": waited}, **_recover(s, key)}
            finally:
                _failed_now()
            return common.act_result(ACTS, k, state)
        # Acts 2 and 3 start from the same gateway: no fail count left on the primary that
        # their failing request could push into cooldown (§6.4). Act 2 waits only for a
        # failure this process saw (a repeated act 2), act 3 for act 2's.
        waited = _wait_fail_count_out(whole_if_unknown=k == 2) if k in (1, 2) else None
        # Act 1's retries heal the call: a request answered 200 by the primary leaves no
        # fail count (act 2 right after it gets its full tries), so it does not make the
        # next act wait.
        healed = False
        try:
            s.mock.reset()
            if k == 0:
                s.mock.set_mode("primary", **_FAILING, fail_first_n=TRANSIENT_FAILURES)
                state["transient"] = {"call": gateway_call(s, key), "mock": s.mock.counters()}
                call = state["transient"]["call"]
                healed = (call.get("status"), call.get("served_by")) == (200, "primary")
            elif k == 1:
                s.mock.set_mode("primary", **_FAILING)
                state["fallback"] = {"call": gateway_call(s, key), "mock": s.mock.counters()}
            elif k == 2:
                s.mock.set_mode("primary", **_FAILING)
                state["no_fallback"] = {
                    "wait": {"duration_ms": waited},
                    "call": gateway_call(s, key, NO_FALLBACK),
                    "mock": s.mock.counters(),
                }
            else:
                s.mock.set_mode("primary", **_FAILING)
                s.mock.set_mode("backup", **_FAILING)
                ticket = common.fixture(TICKET)
                body = {
                    "ticket_id": TICKET,
                    "text": ticket["text"],
                    "model": MODEL,
                    "client": CLIENT,
                }
                started = time.monotonic()
                app_call = s.app_post("/analyze", body)
                app_call["duration_ms"] = round((time.monotonic() - started) * 1000)
                state["bounded"] = {"call": app_call, "mock": s.mock.counters()}
        finally:
            s.mock.reset()
            if not healed:
                _failed_now()
    return common.act_result(ACTS, k, state)


def run() -> Result:
    return common.run_acts(run_act, len(ACTS))


def frames(act: Result) -> list[fr.Frame]:
    """The act's path from the gateway's headers and the mock's counters."""
    k = act["act"]
    name = ACTS[k].keys[0]
    return {
        0: _frames_transient,
        1: _frames_fallback,
        2: _frames_no_fallback,
        3: _frames_bounded,
        4: _frames_recovery,
    }[k](act[name])


def _start_direct(extra: str) -> fr.Frame:
    return fr.frame(
        f"{fr.DIRECT.capitalize()} с ключом alpha-app, модель {MODEL}. {extra}",
        nodes={"gw": "active"},
        badges={"gw": ("напрямую", "info")},
    )


def _headers(call: Mapping[str, Any]) -> Mapping[str, Any]:
    headers = call.get("headers")
    return headers if isinstance(headers, Mapping) else {}


def _frames_transient(act: Mapping[str, Any]) -> list[fr.Frame]:
    call, mock = act["call"], act.get("mock") or {}
    headers = _headers(call)
    requests, injected = fr.counted(mock, "primary")
    retries = headers.get("x-litellm-attempted-retries")
    served = call.get("served_by") or "primary"
    status = call.get("status")
    edge = fr.DEPLOYMENT_EDGE.get(served, "gw_primary")
    failed = f"сбой {fr.text(injected)}/{fr.text(requests)}"
    out = [_start_direct(f"Mock: primary отвечает {FAILURE_STATUS} на первые запросы.")]
    out += fr.request(
        [
            ("call", "gw_primary", False),
            ("failed", "gw_primary", True),
            ("retry", edge, False),
            ("answer", edge, True),
        ],
        {
            "call": "Шлюз отправляет запрос на primary",
            "failed": f"Primary отвечает сбоем: {fr.text(injected)} "
            f"{fr.plural(injected if isinstance(injected, int) else 0, 'раз', 'раза', 'раз')} "
            "подряд — шлюз сам повторяет запрос (retry)",
            "retry": f"Вызов {fr.text(requests)} из {fr.text(requests)}: шлюз повторяет запрос "
            f"на {served}",
            "answer": f"Ответил {served}: HTTP {fr.text(status)} после {fr.text(retries)} "
            "повторов. Клиент получает обычный ответ и о сбое не знает — он виден только в "
            "заголовках шлюза и счётчиках mock",
        },
        view=fr.direct_view(call, TICKET),
        status=status,
        extra={
            "failed": {
                "err": ["gw_primary"],
                "nodes": {"primary": "err"},
                "badges": {"primary": (failed, "err")},
                "cards": [("сбоев primary", injected, "err")],
            },
            "retry": {"badges": {"primary": (failed, "err"), "gw": ("retry", "info")}},
            "answer": {
                "badges": {
                    served: (f"{fr.text(status)} · {fr.calls(requests)}", "ok"),
                    "gw": (f"retries {fr.text(retries)}", "info"),
                },
                "cards": [
                    ("HTTP клиенту", status, fr.http_kind(status)),
                    ("вызовов провайдера", requests, ""),
                    ("retries", retries, "warn"),
                    ("fallbacks", headers.get("x-litellm-attempted-fallbacks"), ""),
                ],
            },
        },
    )
    return out


def _frames_fallback(act: Mapping[str, Any]) -> list[fr.Frame]:
    call, mock = act["call"], act.get("mock") or {}
    headers = _headers(call)
    p_req, p_inj = fr.counted(mock, "primary")
    b_req, b_inj = fr.counted(mock, "backup")
    status, served = call.get("status"), call.get("served_by")
    total = (p_req or 0) + (b_req or 0)
    group = headers.get("x-litellm-model-group")
    fallbacks = headers.get("x-litellm-attempted-fallbacks")
    p_badge = (f"сбой {fr.text(p_inj)}/{fr.text(p_req)}", "err")
    edge = fr.DEPLOYMENT_EDGE.get(served or "", "gw_backup")
    out = [_start_direct(f"Mock: primary отвечает {FAILURE_STATUS} на каждый запрос.")]
    out += fr.request(
        [
            ("call", "gw_primary", False),
            ("failed", "gw_primary", True),
            ("fallback", edge, False),
            ("answer", edge, True),
        ],
        {
            "call": f"Шлюз отправляет запрос на primary: {fr.calls(p_req)} с повторами",
            "failed": f"Primary: все {fr.text(p_inj)} из {fr.calls(p_req)} провалились",
            "fallback": f"Fallback: шлюз переключается на группу {fr.text(group)} и "
            f"отправляет запрос на {fr.text(served)}",
            "answer": f"Ответил {fr.text(served)}: HTTP {fr.text(status)}. Цена — "
            f"{fr.calls(total)} провайдера вместо одного и выше задержка; ответила другая "
            "группа моделей, fallback тоже нужно проверять",
        },
        view=fr.direct_view(call, TICKET),
        status=status,
        extra={
            "failed": {
                "err": ["gw_primary"],
                "nodes": {"primary": "err"},
                "badges": {"primary": p_badge},
                "cards": [("вызовов провайдера", p_req, "")],
            },
            "fallback": {
                "badges": {"primary": p_badge, "gw": (f"fallbacks {fr.text(fallbacks)}", "info")},
                "nodes": {"primary": "err"},
                "cards": [("fallbacks", fallbacks, "warn")],
            },
            "answer": {
                "nodes": {"primary": "err"},
                "badges": {
                    "primary": p_badge,
                    served or "backup": (
                        f"{fr.text(status)} · {fr.calls(b_req)}",
                        "ok" if not b_inj else "err",
                    ),
                },
                "cards": [
                    ("HTTP клиенту", status, fr.http_kind(status)),
                    ("вызовов провайдера", total, ""),
                    ("fallbacks", fallbacks, "warn"),
                    ("время ответа", fr.seconds(call.get("duration_ms")), ""),
                ],
            },
        },
    )
    return out


def _frames_no_fallback(act: Mapping[str, Any]) -> list[fr.Frame]:
    """Act 3: the wait that clears act 2's fail count (it happened first), then the same
    direct request as act 2 that the gateway answers with the primary's error."""
    call, mock = act["call"], act.get("mock") or {}
    headers = _headers(call)
    p_req, p_inj = fr.counted(mock, "primary")
    b_req, _ = fr.counted(mock, "backup")
    status = call.get("status")
    total = (p_req or 0) + (b_req or 0)
    p_badge = (f"сбой {fr.text(p_inj)}/{fr.text(p_req)}", "err")
    # The body fields beyond act 2's request (model, prompt, max_tokens).
    sent = {
        k: v
        for k, v in (call.get("sent") or {}).items()
        if k not in ("model", "messages", "max_tokens")
    }
    flag = ", ".join(f"{k}: {str(v).lower()}" for k, v in sent.items()) or "—"
    out: list[fr.Frame] = []
    waited = fr.seconds((act.get("wait") or {}).get("duration_ms"))
    out.append(
        fr.wait_step(
            ACTS[2].wait or "",
            why=f"ждали {waited}: акт 2 оставил у primary счёт сбоев, с ним шлюз вывел бы "
            "primary в cooldown на первой же попытке, и запрос был бы уже не тем же, что в "
            "акте 2",
            nodes={"gw": "active"},
        )
    )
    out.append(
        _start_direct(
            f"Mock: primary отвечает {FAILURE_STATUS} на каждый запрос, как в акте 2. "
            f"Запрос тот же, в теле одно новое поле — {flag}."
        )
    )
    out += fr.request(
        [("call", "gw_primary", False), ("answer", "gw_primary", True)],
        {
            "call": f"Шлюз отправляет запрос на primary: {fr.calls(p_req)} с повторами",
            "answer": f"Primary: все {fr.text(p_inj)} из {fr.calls(p_req)} провалились. "
            f"Резерв выключен ({flag}) — шлюз не идёт на backup ({fr.calls(b_req)}) и "
            f"отвечает клиенту HTTP {fr.text(status)}: ошибка провайдера доходит до клиента",
        },
        view=fr.direct_view(call, TICKET),
        status=status,
        extra={
            "answer": {
                "err": ["gw_primary"],
                "nodes": {"primary": "err", "gw": fr.http_kind(status)},
                "badges": {
                    "primary": p_badge,
                    "backup": (f"не вызывался · {fr.calls(b_req)}", "info"),
                    "gw": ("fallback выключен", "warn"),
                },
                "cards": [
                    ("HTTP клиенту", status, fr.http_kind(status)),
                    ("вызовов провайдера", total, ""),
                    ("fallbacks", headers.get("x-litellm-attempted-fallbacks"), ""),
                    ("время ответа", fr.seconds(call.get("duration_ms")), ""),
                ],
            },
        },
    )
    return out


def _frames_bounded(act: Mapping[str, Any]) -> list[fr.Frame]:
    call, mock = act["call"], act.get("mock") or {}
    p_req, p_inj = fr.counted(mock, "primary")
    b_req, b_inj = fr.counted(mock, "backup")
    error = fr.app_error(call)
    status = call.get("status")
    total = (p_req or 0) + (b_req or 0)
    upstream = f"{fr.text(error.get('upstream_status'))} {fr.text(error.get('upstream_type'))}"
    cooled = isinstance(p_req, int) and p_req < TRIES
    p_state = "cool" if cooled else "err"
    p_badge = (
        f"cooldown · {fr.calls(p_req)}" if cooled else f"сбой {fr.text(p_inj)}/{fr.text(p_req)}",
        "warn" if cooled else "err",
    )
    b_badge = (f"сбой {fr.text(b_inj)}/{fr.text(b_req)}", "err")
    primary_caption = (
        f"Primary: {fr.calls(p_req)} и сбой. После сбоев прошлого акта шлюз держит его в "
        f"cooldown ({stand.COOLDOWN_S} с) и больше не вызывает"
        if cooled
        else f"Primary: {fr.calls(p_req)}, все провалились"
    )
    failed_primary = {"err": ["gw_primary"], "nodes": {"primary": p_state}}
    out = [
        fr.frame(
            f"Mock настроен: primary и backup отвечают {FAILURE_STATUS} на каждый вызов",
            nodes={"primary": "err", "backup": "err"},
        )
    ]
    out += fr.request(
        [
            ("send", "client_app", False),
            ("gateway", "app_gw", False),
            ("primary", "gw_primary", False),
            ("primary_failed", "gw_primary", True),
            ("backup", "gw_backup", False),
            ("backup_failed", "gw_backup", True),
            ("app", "app_gw", True),
            ("employee", "client_app", True),
        ],
        {
            "send": f"Сотрудник отправляет обращение {TICKET}",
            "gateway": "Приложение идёт в шлюз с ключом alpha-app",
            "primary": "Шлюз отправляет запрос на primary",
            "primary_failed": primary_caption,
            "backup": "Fallback: шлюз отправляет запрос на backup",
            "backup_failed": f"Backup: {fr.calls(b_req)}, сбоев {fr.text(b_inj)}",
            "app": f"Шлюз сдаётся и отвечает приложению {upstream}",
            "employee": f"Приложение отвечает {fr.text(status)} {fr.text(error.get('type'))}: "
            f"виноват провайдер, а не приложение. Вызовов {total} при границе "
            f"{stand.MAX_UPSTREAM_CALLS}",
        },
        view=fr.app_view(call, TICKET),
        status=status,
        extra={
            "primary_failed": {
                **failed_primary,
                "badges": {"primary": p_badge},
                "cards": [("вызовов провайдера", p_req, "")],
            },
            "backup": {"nodes": {"primary": p_state}, "badges": {"primary": p_badge}},
            "backup_failed": {
                "err": ["gw_backup"],
                "nodes": {"primary": p_state, "backup": "err"},
                "badges": {"primary": p_badge, "backup": b_badge},
                "cards": [("вызовов провайдера", total, "")],
            },
            "app": {
                "err": ["app_gw"],
                "nodes": {"gw": "err", "primary": p_state, "backup": "err"},
                "badges": {"primary": p_badge, "backup": b_badge, "gw": (upstream, "err")},
            },
            "employee": {
                "err": ["client_app"],
                "nodes": {"gw": "err", "primary": p_state, "backup": "err", "app": "err"},
                "badges": {
                    "primary": p_badge,
                    "backup": b_badge,
                    "gw": (upstream, "err"),
                    "app": (fr.text(status), "err"),
                },
                "cards": [
                    ("HTTP сотруднику", status, "err"),
                    (f"вызовов провайдера (граница {stand.MAX_UPSTREAM_CALLS})", total, ""),
                    ("ответ шлюза", upstream, "err"),
                    ("время до ошибки", fr.seconds(call.get("duration_ms")), ""),
                ],
            },
        },
    )
    return out


def _outage_group(calls: list[dict[str, Any]], first: int) -> list[fr.Frame]:
    """Failing requests that each tried the primary in full and fell back, told as one
    request with a count (§8.1, rule 2): one request or several identical ones."""
    last = calls[-1]
    n = len(calls)
    names = f"Запрос {first}" if n == 1 else f"Запросы {first}–{first + n - 1}"
    tried = last.get("primary_calls")
    served, status = last.get("served_by"), last.get("status")
    edge = fr.DEPLOYMENT_EDGE.get(served or "", "gw_backup")
    failed = (f"сбой {fr.text(last.get('primary_failed'))}/{fr.text(tried)}", "err")
    if n > 1:
        failed = (f"{failed[0]} ×{n}", "err")
    counter = None if n == 1 else names.lower()
    frames_ = fr.request(
        [
            ("call", "gw_primary", False),
            ("failed", "gw_primary", True),
            ("fallback", edge, False),
            ("answer", edge, True),
        ],
        {
            "call": f"{names}: шлюз отправляет на primary",
            "failed": f"{names}: primary — {'' if n == 1 else 'по '}{fr.calls(tried)}"
            f"{'' if n == 1 else ' на каждый'}, все со сбоем; шлюз ещё не вывел его в cooldown",
            "fallback": f"{names}: fallback на {fr.text(served)}",
            "answer": f"{names}: ответил {fr.text(served)}, HTTP {fr.text(status)}",
        },
        view=fr.direct_view(last, TICKET, **({} if n == 1 else {"counter": f"запросов: {n}"})),
        status=status,
        counter=counter,
        extra={
            "failed": {
                "err": ["gw_primary"],
                "nodes": {"primary": "err"},
                "badges": {"primary": failed},
            },
            "fallback": {"nodes": {"primary": "err"}, "badges": {"primary": failed}},
            "answer": {
                "nodes": {"primary": "err"},
                "badges": {
                    "primary": failed,
                    served or "backup": (f"{fr.text(status)} · {fr.calls(n)}", "ok"),
                },
                "cards": [(f"вызовов primary, {names.lower()}", (tried or 0) * n, "err")],
            },
        },
    )
    return frames_


def _cut_short(c: Mapping[str, Any], n: int) -> list[fr.Frame]:
    """A request the gateway cut short: fewer than 1 + retries calls of the primary
    (none when it was already cooling), then the backup; the primary is in cooldown."""
    status, served = c.get("status"), c.get("served_by")
    edge = fr.DEPLOYMENT_EDGE.get(served or "", "gw_backup")
    tried = c.get("primary_calls")
    cool = ("cooldown", "warn")
    answered = {
        served or "backup": (fr.text(status), fr.http_kind(status)),
        "gw": (f"запрос {n}", "info"),
    }
    answer = (
        f"Запрос {n}: ответил {fr.text(served)}, HTTP {fr.text(status)} — клиент получил "
        "ответ, primary в cooldown"
    )
    if tried:
        failed = (f"сбой {fr.text(c.get('primary_failed'))}/{fr.text(tried)}", "err")
        hops = [
            ("call", "gw_primary", False),
            ("failed", "gw_primary", True),
            ("fallback", edge, False),
            ("answer", edge, True),
        ]
        captions = {
            "call": f"Запрос {n}: шлюз отправляет его на primary",
            "failed": f"Запрос {n}: primary — {fr.calls(tried)} со сбоем вместо {TRIES}: шлюз "
            f"обрывает попытки — primary выведен в cooldown (до {stand.COOLDOWN_S} с)",
            "fallback": f"Запрос {n}: fallback на {fr.text(served)}",
            "answer": answer,
        }
        extra = {
            "failed": {
                "err": ["gw_primary"],
                "nodes": {"primary": "err"},
                "badges": {"primary": failed},
            },
            "fallback": {"nodes": {"primary": "cool"}, "badges": {"primary": cool}},
            "answer": {
                "nodes": {"primary": "cool"},
                "badges": {"primary": cool, **answered},
                "cards": [(f"вызовов primary, запрос {n}", tried, "warn")],
            },
        }
    else:
        hops = [("call", edge, False), ("answer", edge, True)]
        captions = {
            "call": f"Запрос {n}: primary уже в cooldown после прошлых сбоев — шлюз его не "
            f"вызывает и сразу отправляет запрос на {fr.text(served)}",
            "answer": answer,
        }
        extra = {
            "call": {"nodes": {"primary": "cool"}, "badges": {"primary": cool}},
            "answer": {
                "nodes": {"primary": "cool"},
                "badges": {"primary": cool, **answered},
                "cards": [(f"вызовов primary, запрос {n}", 0, "")],
            },
        }
    return fr.request(hops, captions, view=fr.direct_view(c, TICKET), status=status, extra=extra)


def _frames_recovery(act: Mapping[str, Any]) -> list[fr.Frame]:
    outage = act.get("outage") or {}
    calls = outage.get("calls") or []
    call = act["call"]
    polls = act.get("polls")
    served, status = call.get("served_by"), call.get("status")
    waited = fr.seconds(act.get("duration_ms"))
    cool = ("cooldown", "warn")
    out: list[fr.Frame] = []
    if act.get("wait") is not None:
        out.append(
            fr.wait_step(
                RECOVERY_FRESH_WAIT,
                why=f"ждали {fr.seconds(act['wait'].get('duration_ms'))}: акт 4 оставил у "
                "primary счёт сбоев; ожидание убирает зависимость от того, сколько длился "
                "акт 4, поэтому число запросов до cooldown одинаково в каждом прогоне",
                nodes={"gw": "active"},
            )
        )
    out.append(_start_direct(f"Mock: primary снова отвечает {FAILURE_STATUS} на каждый запрос."))
    # Consecutive requests that tried the primary in full are alike: one step with a
    # count (rule 2). The request the gateway cut short is told on its own.
    run: list[dict[str, Any]] = []
    for n, c in enumerate(calls, 1):
        if c.get("primary_calls") == TRIES:
            run.append(c)
            continue
        if run:
            out += _outage_group(run, n - len(run))
            run = []
        out += _cut_short(c, n)
    if run:
        out += _outage_group(run, len(calls) - len(run) + 1)
    out.append(
        fr.wait_step(
            ACTS[4].wait,
            why="mock уже починили, но шлюз этого не знает и вернётся к primary, только "
            "когда закончится cooldown",
            nodes={"primary": "cool", "gw": "active"},
            badges={"primary": cool, "gw": ("напрямую", "info")},
        )
    )
    meanwhile = act.get("meanwhile")
    if isinstance(polls, int) and polls > 1 and isinstance(meanwhile, Mapping):
        m_served = meanwhile.get("served_by")
        m_edge = fr.DEPLOYMENT_EDGE.get(m_served or "", "gw_backup")
        count = polls - 1
        out += fr.series(
            [("call", m_edge, False)],
            {
                "call": f"Запросы 1–{count} после починки: primary ещё в cooldown, шлюз "
                f"отправляет их на {fr.text(m_served)}",
                "counter": f"Запросы 1–{count}: ответил {fr.text(m_served)} "
                f"(HTTP {fr.text(meanwhile.get('status'))}) — primary ещё в cooldown",
            },
            counter=f"запросы 1–{count}",
            view=fr.direct_view(meanwhile, TICKET, counter=f"запросов на backup: {count}"),
            status=meanwhile.get("status"),
            extra={
                "call": {"nodes": {"primary": "cool"}, "badges": {"primary": cool}},
                "counter": {
                    "nodes": {"primary": "cool"},
                    "badges": {
                        "primary": cool,
                        m_served or "backup": (f"200 · {fr.calls(count)}", "ok"),
                    },
                    "cards": [("запросов на backup после починки", count, "warn")],
                },
            },
        )
    out += fr.request(
        fr.direct_path(served if served in fr.DEPLOYMENT_EDGE else "primary"),
        {
            "call": f"Запрос {fr.text(polls)}: cooldown закончился, шлюз отправляет его на "
            f"{fr.text(served)}",
            "answer": f"Запрос {fr.text(polls)}: ответил {fr.text(served)} (HTTP "
            f"{fr.text(status)}) через {waited} после починки mock — столько primary был "
            "недоступен клиентам после починки",
        },
        view=fr.direct_view(call, TICKET),
        status=status,
        extra={
            "answer": {
                "badges": {served or "primary": (fr.text(status), fr.http_kind(status))},
                "cards": [
                    ("HTTP клиенту", status, fr.http_kind(status)),
                    ("запросов после починки", polls, ""),
                    ("время от починки до primary", waited, "warn"),
                    (
                        "fallbacks последнего",
                        _headers(call).get("x-litellm-attempted-fallbacks"),
                        "",
                    ),
                ],
            },
        },
    )
    return out


def _counts(act: Mapping[str, Any], deployment: str) -> tuple[Any, Any]:
    counters = (act.get("mock") or {}).get(deployment) or {}
    return counters.get("requests"), counters.get("injected")


def check(result: Result) -> list[Failure]:
    failures: list[Failure] = []

    act = result["transient"]
    call = act["call"]
    headers = call.get("headers") or {}
    got = (
        call.get("status"),
        call.get("served_by"),
        headers.get("x-litellm-attempted-retries"),
        headers.get("x-litellm-attempted-fallbacks"),
        _counts(act, "primary"),
        _counts(act, "backup")[0],
    )
    want = (200, "primary", str(stand.RETRIES), "0", (TRIES, TRANSIENT_FAILURES), 0)
    if got != want:
        failures.append(Failure("transient", f"получено {got}, ожидалось {want}"))

    act = result["fallback"]
    call = act["call"]
    headers = call.get("headers") or {}
    got = (
        call.get("status"),
        call.get("served_by"),
        call.get("model"),
        headers.get("x-litellm-model-group"),
        headers.get("x-litellm-attempted-fallbacks"),
        _counts(act, "primary"),
        _counts(act, "backup"),
    )
    want = (200, "backup", MODEL, BACKUP_GROUP, "1", (TRIES, TRIES), (1, 0))
    if got != want:
        failures.append(Failure("fallback", f"получено {got}, ожидалось {want}"))

    act = result["no_fallback"]
    call = act["call"]
    headers = call.get("headers") or {}
    got = (
        call.get("status"),
        call.get("served_by"),
        headers.get("x-litellm-attempted-fallbacks"),
        _counts(act, "primary"),
        _counts(act, "backup")[0],
    )
    want = (FAILURE_STATUS, None, None, (TRIES, TRIES), 0)
    if got != want:
        failures.append(Failure("no_fallback", f"получено {got}, ожидалось {want}"))
    # Apple to apple: the request of act 3 is act 2's plus the one flag, nothing else.
    sent = call.get("sent") or {}
    sent_2 = result["fallback"]["call"].get("sent") or {}
    if not sent_2 or set(NO_FALLBACK) & set(sent_2) or sent != {**sent_2, **NO_FALLBACK}:
        failures.append(
            Failure(
                "no_fallback",
                f"запрос акта 3 {sent} отличается от запроса акта 2 {sent_2} не только "
                "полем disable_fallbacks",
            )
        )

    act = result["bounded"]
    call = act["call"]
    primary, backup = _counts(act, "primary"), _counts(act, "backup")
    counts = [primary[0], backup[0]]
    if (
        (call.get("status"), common.error_type(call.get("body"))) != (502, "upstream_error")
        or any(not isinstance(n, int) for n in counts)
        or sum(counts) > stand.MAX_UPSTREAM_CALLS
        or not (1 <= primary[0] <= TRIES and 1 <= backup[0] <= TRIES)
        or primary[1] != primary[0]
        or backup[1] != backup[0]
    ):
        failures.append(
            Failure(
                "bounded",
                f"HTTP {call.get('status')}, ошибка {common.error_type(call.get('body'))}, "
                f"вызовов primary/backup (сбоев): {primary}/{backup}",
            )
        )

    act = result["recovery"]
    outage = (act.get("outage") or {}).get("calls") or []
    cooled = outage[-1] if outage else {}
    got_outage = (cooled.get("status"), cooled.get("served_by"), cooled.get("primary_calls"))
    cut_short = isinstance(got_outage[2], int) and got_outage[2] < TRIES
    if (
        got_outage[:2] != (200, "backup")
        or not cut_short
        or any(c.get("primary_calls") != TRIES for c in outage[:-1])
        or any(c.get("primary_failed") != c.get("primary_calls") for c in outage)
    ):
        failures.append(
            Failure(
                "recovery",
                f"сбои не вывели primary в cooldown: последний запрос {got_outage}, "
                f"вызовов primary по запросам {[c.get('primary_calls') for c in outage]}",
            )
        )
    meanwhile = act.get("meanwhile") or {}
    if (meanwhile.get("status"), act.get("meanwhile_served")) != (200, ["backup"]):
        failures.append(
            Failure(
                "recovery",
                f"пока primary в cooldown: HTTP {meanwhile.get('status')}, отвечали "
                f"{act.get('meanwhile_served')}, ожидался backup",
            )
        )
    call = act["call"]
    headers = call.get("headers") or {}
    got = (
        call.get("status"),
        call.get("served_by"),
        headers.get("x-litellm-attempted-fallbacks"),
        _counts(act, "primary")[1],
    )
    waited = act.get("duration_ms")
    if (
        got != (200, "primary", "0", 0)
        or not isinstance(waited, int | float)
        or waited > (RECOVERY_WAIT_S + 15) * 1000
    ):
        failures.append(Failure("recovery", f"получено {got}, ожидание {waited} мс"))
    return failures


def reset() -> None:
    common.reset_stand()


def _served(call: Mapping[str, Any]) -> str:
    return call.get("served_by") or "—"


def _cell(act: Mapping[str, Any], deployment: str) -> str:
    requests, injected = _counts(act, deployment)
    return "—" if requests is None else f"{requests}/{injected}"


def report(result: Result) -> list[str]:
    rows = []
    for label, name in (
        ("1 сбой", "transient"),
        ("2 primary", "fallback"),
        ("3 без резерва", "no_fallback"),
        ("5 восст.", "recovery"),
    ):
        act = result[name]
        call = act["call"]
        headers = call.get("headers") or {}
        rows.append(
            [
                label,
                call.get("status"),
                _served(call),
                headers.get("x-litellm-attempted-retries") or "—",
                headers.get("x-litellm-attempted-fallbacks") or "—",
                _cell(act, "primary"),
                _cell(act, "backup"),
            ]
        )
    act = result["bounded"]
    rows.insert(
        3,
        [
            "4 оба",
            act["call"].get("status"),
            "—",
            "—",
            "—",
            _cell(act, "primary"),
            _cell(act, "backup"),
        ],
    )
    lines = ["Счётчики mock: вызовов/из них сбоев; retries и fallbacks — заголовки gateway.", ""]
    lines += common.table(
        ["Акт", "HTTP", "Ответил", "retries", "fallbacks", "primary", "backup"], rows
    )
    lines += ["", *_comparison(result)]
    lines += ["", "Заголовки gateway:"]
    for label, name in (
        ("акт 1", "transient"),
        ("акт 2", "fallback"),
        ("акт 3", "no_fallback"),
        ("восст.", "recovery"),
    ):
        headers = result[name]["call"].get("headers") or {}
        lines.append(f"  {label}:")
        lines += [f"    {h}: {headers.get(h)}" for h in stand.ROUTING_HEADERS]
    body = result["bounded"]["call"].get("body") or {}
    error = body.get("error") if isinstance(body.get("error"), Mapping) else {}
    calls = sum(_counts(result["bounded"], d)[0] or 0 for d in ("primary", "backup"))
    outage = (result["recovery"].get("outage") or {}).get("calls") or []
    lines += [
        "",
        f"Акт 4, ответ приложения: HTTP {result['bounded']['call'].get('status')} "
        f"{error.get('type')}",
        f"  от gateway: {error.get('upstream_status')} {error.get('upstream_type')}",
        f"  вызовов провайдера: {calls} (граница {stand.MAX_UPSTREAM_CALLS})",
        "",
        "Акт 5, вывод primary в cooldown: вызовов primary по запросам "
        f"{[c.get('primary_calls') for c in outage]}",
        f"Восстановление после починки mock: запросов {result['recovery'].get('polls')}, "
        f"{result['recovery'].get('duration_ms')} мс до ответа primary",
    ]
    return lines


# The pair of acts compared (Sab-1, Sab-5): act 2 and act 3, the same request.
COMPARISON_ACTS = (1, 2)
COMPARISON_HEADERS = (
    "Акт",
    "disable_fallbacks",
    "HTTP",
    "Кто ответил",
    "primary",
    "backup",
    "Время",
)


def comparison(result: Result) -> common.Comparison:
    """Acts 2 and 3 side by side (Sab-1, Sab-5): the same request, only
    `disable_fallbacks` differs; the note says what the fallback bought and what it cost.
    An act not yet run is a row of dashes and adds no note."""
    rows = []
    for label, name in (("2", "fallback"), ("3", "no_fallback")):
        act = result.get(name)
        if act is None:
            rows.append(common.not_run_row(label, len(COMPARISON_HEADERS)))
            continue
        call = act["call"]
        flag = (call.get("sent") or {}).get("disable_fallbacks")
        rows.append(
            [
                label,
                "true" if flag is True else "—",
                call.get("status"),
                call.get("served_by") or "никто",
                _counts(act, "primary")[0],
                _counts(act, "backup")[0],
                fr.seconds(call.get("duration_ms")),
            ]
        )
    two, three = result.get("fallback"), result.get("no_fallback")
    notes = []
    if two is not None and three is not None:
        notes.append(_takeaway(two, three))
    if three is not None:
        waited = fr.seconds((three.get("wait") or {}).get("duration_ms"))
        notes.append(f"Перед актом 3 ждали, пока шлюз забудет сбои акта 2: {waited}.")
    return common.Comparison(
        "Сравнение: акт 2 и акт 3 — отличается только disable_fallbacks",
        COMPARISON_HEADERS,
        rows,
        tuple(notes),
    )


def _takeaway(two: Mapping[str, Any], three: Mapping[str, Any]) -> str:
    calls_2 = sum(_counts(two, d)[0] or 0 for d in ("primary", "backup"))
    calls_3 = sum(_counts(three, d)[0] or 0 for d in ("primary", "backup"))
    status_2, status_3 = two["call"].get("status"), three["call"].get("status")
    primary_2, backup_2 = _counts(two, "primary")[0], _counts(two, "backup")[0]
    primary_3, backup_3 = _counts(three, "primary")[0], _counts(three, "backup")[0]
    # The takeaway only when the observations show it (spec.md §8.1, invariant 3): act 2
    # answered 200 by the backup after the primary's full tries, act 3 answered the
    # provider's 503 after the same tries without reaching the backup, so the one call
    # more of act 2 is the backup's.
    if (status_2, two["call"].get("served_by"), primary_2, backup_2) == (
        200,
        "backup",
        TRIES,
        1,
    ) and (status_3, primary_3, backup_3) == (FAILURE_STATUS, TRIES, 0):
        return (
            f"Fallback купил {status_2} вместо {status_3} ценой ещё одного вызова — "
            f"к другому deployment ({calls_2} против {calls_3})."
        )
    return (
        f"Сравнение не показало эффекта fallback: акт 2 — HTTP {status_2} "
        f"(ответил {two['call'].get('served_by') or 'никто'}, вызовов primary "
        f"{fr.text(primary_2)}, backup {fr.text(backup_2)}), акт 3 — HTTP {status_3} "
        f"(вызовов primary {fr.text(primary_3)}, backup {fr.text(backup_3)}). Проверьте "
        "стенд и запустите сценарий снова."
    )


def _comparison(result: Result) -> list[str]:
    """The comparison as the CLI prints it: title, table, notes wrapped to the report."""
    c = comparison(result)
    lines = [c.title, *c.table()]
    for note in c.notes:
        lines += textwrap.wrap(note, REPORT_WIDTH)
    return lines


def links(base: dict[str, str]) -> list[tuple[str, str]]:
    return [
        ("Admin UI gateway: Logs — запросы с retry и fallback", f"{base['gateway']}/ui"),
        ("Счётчики mock-провайдера", f"{base['mock']}/control"),
        ("Логи приложения: ошибка upstream_error акта 4", "make logs-app"),
    ]
