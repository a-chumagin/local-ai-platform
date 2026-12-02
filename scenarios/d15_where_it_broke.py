"""D15 where it broke: the traces of one request (intent session2-ab-pairs, Sab-2,
Sab-3, Sab-6; spec.md §7.3, §8.2, §10 V6; program, session 2, "Ошибка зависимости").

One request, four acts: `POST /analyze/workflow` through the app, client `alpha`, ticket
T-01, mode `optimized` (classify on `support-fast`, respond on `support-smart`), each act
with its own X-Request-ID. The only variable is the state of one component (apple to
apple): the request body is recorded per act and `check` holds it equal.

Act 1, everything works: the mock in `ok`; 200 and a trace without an ERROR span.
Act 2, a dependency fails: the mock's primary answers 503 on `support-fast` only (no
fallback group, so no cooldown, §6.4); the gateway tries 1 + 2 times, the app answers
502 `upstream_error`; the trace is red from the root down to the gateway's spans under
`classify`, and `load_context` and `respond` are never reached. The mock is reset after
the act whatever happens.
Act 3, the application fails: config/app-workflows.yaml is overwritten in place with
invalid YAML for one request (`stand.workflows_broken`, Sab-3) and restored right after
it; the app answers its real 500 `workflow_config_error`, makes no provider call, and its
trace is the root span alone, ERROR. Nothing in the app is imitated (invariant 3).
Act 4, the gateway dies after forwarding (Sab-6): the one extra condition is the mock's
latency on `support-fast`, so the request waits at the provider; as soon as the mock's
counter shows it arrived, the gateway container is killed (`docker compose kill`). The
app answers 502 `upstream_error` with `upstream_type` `connection_error` and no
`upstream_status`; the trace has the root, classify and llm.chat, all ERROR, and no
gateway span; the gateway's spend logs (Admin UI → Logs) have no record of the call the
provider got. The gateway is started again and waited for, and the mock reset, whatever
happens; `setup()` and `reset()` heal a gateway or mock an interrupted run left behind.

Acts 5-7 (intent d15-more-failures, Smf-1…Smf-4), the same request again:
Act 5, the gateway is down before the request: the gateway container is killed, then the
request is sent; the same 502 `connection_error` as act 4, but the provider gets no call.
The gateway is started again and waited for whatever happens.
Act 6, the provider answers 200 with garbage: the mock's primary answers `support-fast`
with a valid completion whose content is not JSON (mode `malformed`, an imitation); the
gateway passes it on, the app answers 502 `bad_output` with upstream status 200. The mock
is reset after the act whatever happens.
Act 7, the gateway refuses by the key's limit: the `alpha-app` key's `rpm_limit` is set
to 0 through `/key/update` (its token unchanged), the gateway answers the app 429 itself
and the provider gets no call; the limit is set back to the seed value whatever happens,
and `setup()` and `reset()` set it back after an interrupted run. The key and its hash
are never recorded or printed (invariant 1).
"""

from __future__ import annotations

import contextlib
import re
import textwrap
import time
import uuid
from collections.abc import Mapping, Sequence
from concurrent.futures import Future, ThreadPoolExecutor
from typing import Any

import httpx
import yaml

from scenarios import common, stand
from scenarios import frames as fr
from scenarios.common import Failure, Result

ID = "D15"
TITLE = "Где сломалось: одна жалоба — разные причины"
TICKET = "T-01"
CLIENT = "alpha"
MODE = "optimized"
PATH = "/analyze/workflow"
CLASSIFY_MODEL, RESPOND_MODEL = "support-fast", "support-smart"
STEP_NAMES = ("classify", "load_context", "respond")
GATEWAY_SPANS = ("litellm_proxy_request", "litellm_request")
FAILURE_STATUS = 503
TRIES = 1 + stand.RETRIES
# Act 3: what the workflow file holds for one request; a YAML parser rejects it.
BROKEN_YAML = b"# D15, act 3: broken on purpose, restored after one request\nworkflows: [\n"
# Act 4 (Sab-6): the mock's latency on the classify model, the one extra condition, long
# enough for the gateway to be killed while the request waits at the provider; how long
# the act waits for the mock to count the request before it gives up killing.
LATENCY_MS = 4000
ARRIVAL_WAIT_S = 10.0
DOWN_TYPE = "connection_error"
# Act 6 (Smf-3): the mock's mode that answers 200 with content that is not JSON, and what
# the app makes of it (spec.md §7.1).
MALFORMED = "malformed"
GARBAGE_TYPE = "bad_output"
# Act 7 (Smf-4): the key whose limit is lowered, the limit set (0 refuses even the first
# request of an empty window, observed 3 of 3; 1 depends on the window), the gateway's
# status and the app's type for it.
LIMITED_KEY = stand.KEYS_BY_ALIAS[f"{CLIENT}-app"]
LIMIT_RPM = 0
LIMIT_STATUS = 429
LIMIT_TYPE = "throttling_error"
# Spans each act's trace waits for in Phoenix: the full workflow; the root, classify,
# its LLM call and the gateway's two spans; the root alone; the root, classify and its
# LLM call (the dead gateway exports nothing); the same for act 5; the root, classify,
# its LLM call and the gateway's two spans for act 6; act 7's observed shape, the root,
# classify, its LLM call and two pairs of gateway spans (LiteLLM 1.108.5, 2026-11-24).
TRACE_SPANS = {
    "ok": stand.WORKFLOW_TRACE_SPANS,
    "dependency": 5,
    "app_failure": 1,
    "gateway_down": 3,
    "gateway_gone": 3,
    "garbage": 5,
    "limit": 7,
}
ACT_KEYS = (
    "ok",
    "dependency",
    "app_failure",
    "gateway_down",
    "gateway_gone",
    "garbage",
    "limit",
)
GOAL = (
    "Один и тот же запрос семь раз: всё в порядке, сломалась зависимость (провайдер), "
    "сломалось само приложение (файл конфигурации), упал шлюз, уже отправив запрос "
    "провайдеру, шлюз лежал ещё до запроса, провайдер ответил 200, но мусором, шлюз "
    "отказал по лимиту ключа. По HTTP-статусу, типу ошибки, trace в Phoenix и счётчику "
    "вызовов провайдера видно, где искать причину: 502 и красные span шлюза — у "
    "зависимости, 500 и одинокий красный корень — в приложении, connection_error без span "
    "шлюза — пропал сам шлюз, upstream_status 200 при зелёном шлюзе — сломан ответ модели, "
    "429 при нуле вызовов провайдера — отказал сам шлюз."
)
STEPS = (
    "Шлюз запущен и готов (если прошлый прогон оборвался в акте 4 или 5), лимит ключа "
    f"alpha-app снова {LIMITED_KEY.rpm_limit} в минуту (если оборвался акт 7), сброс "
    "режима mock-провайдера в ok; ключи демо-команд на месте (seed).",
    f"Во всех актах один запрос: POST {PATH}, клиент {CLIENT} (ключ alpha-app), обращение "
    f"{TICKET}, режим {MODE} (classify на {CLASSIFY_MODEL}, respond на {RESPOND_MODEL}); "
    "у каждого акта свой X-Request-ID.",
    "Акт 1 — mock в режиме ok; trace запроса читаем из Phoenix по request ID.",
    f"Акт 2 — control API mock-провайдера: primary отвечает {FAILURE_STATUS} только для "
    f"{CLASSIFY_MODEL} (имитация сбоя провайдера); тот же запрос, счётчик mock и trace. "
    "Mock — снова ok.",
    "Акт 3 — config/app-workflows.yaml перезаписан на месте невалидным YAML (настоящая "
    "ошибка конфигурации, не имитация); тот же запрос; файл сразу восстановлен; trace.",
    f"Акт 4 — единственное дополнительное условие: mock отвечает {CLASSIFY_MODEL} с "
    f"задержкой {LATENCY_MS} мс. Тот же запрос; как только счётчик mock показал, что "
    "запрос у провайдера, контейнер шлюза убит (docker compose kill); ответ приложения; "
    "шлюз запущен снова (docker compose start, ожидание /health/readiness), mock — снова "
    "ok; записи шлюза в Admin UI → Logs (spend logs) и trace.",
    "Акт 5 — контейнер шлюза убит (docker compose kill) до запроса; тот же запрос; ответ "
    "приложения и счётчик mock; шлюз запущен снова и готов; trace.",
    f"Акт 6 — control API mock-провайдера: primary отвечает {CLASSIFY_MODEL} кодом 200, "
    f"но текстом вместо JSON (режим {MALFORMED}, имитация); тот же запрос, счётчик mock и "
    "trace. Mock — снова ok.",
    f"Акт 7 — лимит ключа alpha-app снижен до {LIMIT_RPM} запросов в минуту через API "
    "шлюза (/key/update, ключ тот же); тот же запрос, счётчик mock и trace; лимит сразу "
    f"возвращён на {LIMITED_KEY.rpm_limit}.",
    "Сравниваем семь исходов: HTTP, тип ошибки, span в trace и span с ERROR, span шлюза, "
    "вызовы провайдера.",
)
EXPECTATIONS = {
    "same_request": f"во всех семи актах один и тот же запрос: POST {PATH}, те же клиент, "
    "обращение и режим; у каждого акта свой request ID",
    "ok": f"акт 1: 200, модель ответа {RESPOND_MODEL}; 2 вызова провайдера без сбоя",
    "ok_trace": f"акт 1: trace найден в Phoenix, {stand.WORKFLOW_TRACE_SPANS} span: корень, "
    f"три шага, под classify и respond по llm.chat ({CLASSIFY_MODEL} и {RESPOND_MODEL}) "
    "со span шлюза под ним; ни одного с ERROR",
    "dependency": f"акт 2: 502 upstream_error с upstream_status {FAILURE_STATUS}; "
    f"{TRIES} вызова провайдера (1 + {stand.RETRIES} повтора), все со сбоем; backup не "
    "вызывался",
    "dependency_trace": "акт 2: в trace корень, classify и llm.chat с ERROR (llm.chat несёт "
    f"app.upstream_status {FAILURE_STATUS}), под ним ровно один litellm_proxy_request и "
    f"один litellm_request, тоже с ERROR ({TRIES} попытки — один span); load_context и "
    "respond не начинались",
    "app_failure": "акт 3: 500 workflow_config_error; ни одного вызова провайдера",
    "app_trace": "акт 3: trace — один корневой span с ERROR «HTTP 500»: ни шагов, ни "
    "llm.chat, ни span шлюза",
    "restored": "после акта 3 config/app-workflows.yaml побайтно тот же, что до него",
    "gateway_down": f"акт 4: mock отвечает {CLASSIFY_MODEL} с задержкой {LATENCY_MS} мс; "
    "шлюз убит после того, как запрос дошёл до провайдера, и раньше его ответа; 502 "
    f"upstream_error с upstream_type {DOWN_TYPE} и без upstream_status; 1 вызов "
    "провайдера (mock внёс только задержку); backup не вызывался",
    "gateway_down_trace": "акт 4: в trace ровно корень, classify и llm.chat, все с ERROR "
    f"(llm.chat — {DOWN_TYPE}, app.upstream_status 0: статуса нет); span шлюза нет",
    "gateway_log": "акт 4: в логах шлюза (Admin UI → Logs, spend logs) записи об этом "
    "запросе нет — вызов провайдера не учтён",
    "gateway_back": "после акта 4 шлюз снова запущен и готов (/health/readiness), mock "
    "снова в режиме ok",
    "gateway_gone": "акт 5: шлюз убит до запроса и не отвечал на /health/readiness; 502 "
    f"upstream_error с upstream_type {DOWN_TYPE} и без upstream_status; 0 вызовов "
    "провайдера; после акта шлюз снова запущен и готов",
    "gateway_gone_trace": "акт 5: в trace ровно корень, classify и llm.chat, все с ERROR "
    f"(llm.chat — {DOWN_TYPE}, без upstream_status); span шлюза нет",
    "garbage": f"акт 6: mock отвечает {CLASSIFY_MODEL} кодом 200 не-JSON (режим "
    f"{MALFORMED}); 502 upstream_error с upstream_status 200 и upstream_type "
    f"{GARBAGE_TYPE}; 1 вызов провайдера (на 200 нет ни повтора, ни fallback); backup не "
    "вызывался",
    "garbage_trace": "акт 6: в trace корень, classify, llm.chat и под ним "
    "litellm_proxy_request и litellm_request; с ERROR только корень («HTTP 502») и "
    f"classify («upstream_error {GARBAGE_TYPE}»), llm.chat и span шлюза без ERROR",
    "limit": f"акт 7: rpm_limit ключа alpha-app выставлен в {LIMIT_RPM} (/key/update, "
    f"ключ тот же); 502 upstream_error с upstream_status {LIMIT_STATUS} и upstream_type "
    f"{LIMIT_TYPE}; 0 вызовов провайдера",
    "limit_trace": "акт 7: в trace корень, classify и llm.chat (app.upstream_status "
    f"{LIMIT_STATUS}), под llm.chat хотя бы одна пара litellm_proxy_request → "
    "litellm_request; все span с ERROR",
    "limit_restored": f"после акта 7 rpm_limit ключа alpha-app снова {LIMITED_KEY.rpm_limit}, "
    "ключ тот же (токен не изменился)",
}
HOW_TO_READ = (
    "Запрос во всех актах один и тот же; меняется только состояние одного компонента. "
    "Поэтому разница в ответе и в trace — это и есть урок.",
    "502 upstream_error с полями upstream_status и upstream_type и красные span шлюза "
    "(litellm_proxy_request, litellm_request) — сломалась зависимость: смотрите провайдера "
    "и шлюз, а не код приложения (акт 2).",
    "500 и один красный корневой span без шагов и без шлюза — сломалось само приложение "
    "раньше, чем дошло до модели: смотрите приложение, его конфигурацию и логи (акт 3).",
    f"Три попытки шлюза к провайдеру в Phoenix видны как один span litellm_request с ERROR, "
    f"а не как три: число попыток — в счётчике mock-провайдера ({TRIES}) и в заголовках "
    "шлюза (x-litellm-attempted-retries), наблюдение на LiteLLM 1.108.5.",
    "Статус span: ERROR — span записал ошибку; OK ставит шлюз своим span; UNSET у span "
    "приложения — статус не выставлен, ошибки не было.",
    "В акте 2 после ошибки classify шаги load_context и respond не начинались: trace "
    "показывает, где запрос остановился.",
    f"502 upstream_error с upstream_type {DOWN_TYPE} и без upstream_status — ответа не "
    "пришло вообще: пропал сам шлюз (акт 4). Провайдер вызов получил (и выставил бы "
    "счёт), но ни trace (span шлюза нет), ни логи шлюза (Admin UI → Logs) его не "
    "показывают — пробел наблюдаемости. Сравните с актом 3: там span шлюза тоже нет, но "
    "и вызовов провайдера 0.",
    "Акт 5 против акта 4: ответ тот же — 502 upstream_error, connection_error, без "
    "upstream_status — и trace того же вида (корень, classify, llm.chat, span шлюза "
    "нет). Различает их только счётчик провайдера: в акте 4 вызов дошёл до провайдера, "
    "в акте 5 шлюз лежал до запроса и вызовов 0. По ответу и trace не понять, был ли "
    "вызов (и счёт) у провайдера.",
    "Акт 6: провайдер ответил 200, span шлюза зелёные (OK), llm.chat без ошибки — а "
    "приложение красное: classify и корень с ERROR, 502 upstream_error с "
    f"upstream_status 200 и upstream_type {GARBAGE_TYPE}. Доступность в порядке, сломан "
    "формат ответа модели; на 200 шлюз не повторяет и не переключается на backup.",
    f"Акт 7: {LIMIT_STATUS} вернул сам шлюз — сработал лимит ключа (rpm_limit "
    f"{LIMIT_RPM}), вызовов провайдера 0; span шлюза есть и все с ERROR, приложение "
    f"отвечает 502 с upstream_status {LIMIT_STATUS} и upstream_type {LIMIT_TYPE}. "
    "Сколько пар span шлюза записал отказ — в выводе акта.",
    "Сбой провайдера в акте 2 и ответ-мусор в акте 6 — имитация (mock-провайдер); "
    "испорченный файл в акте 3 — настоящая ошибка конфигурации, приложение отвечает на "
    "неё так же, как ответило бы в эксплуатации. Файл восстановлен сразу после запроса.",
    "В акте 4 ничего не имитируется: процесс шлюза действительно убит; от mock только "
    f"задержка {LATENCY_MS} мс, чтобы шлюз упал, пока запрос у провайдера. Шлюз "
    "запущен снова сразу после ответа приложения.",
    "В актах 5 и 7 тоже ничего не имитируется: в акте 5 шлюз убит по-настоящему и "
    "запущен снова после ответа; в акте 7 лимит выставлен настоящему ключу через API "
    f"шлюза и сразу возвращён на {LIMITED_KEY.rpm_limit}, ключ не меняется.",
)
IMITATION = (
    "Акт 2 — имитация сбоя провайдера (mock-провайдер); акт 3 — настоящая ошибка "
    "конфигурации приложения; акт 4 — настоящее падение шлюза (docker compose kill), "
    f"от mock только задержка {LATENCY_MS} мс; акт 5 — настоящее падение шлюза до "
    f"запроса; акт 6 — имитация ответа-мусора (mock-провайдер, режим {MALFORMED}); акт 7 — "
    "настоящий лимит ключа в шлюзе (/key/update)"
)
_SETTINGS = {
    "ticket": TICKET,
    "team": "team-alpha (ключ alpha-app)",
    "model": f"{CLASSIFY_MODEL} + {RESPOND_MODEL} ({MODE})",
    "call": f"POST {PATH} ({MODE})",
    "wait": "ожидание trace в Phoenix (до 15 с)",
}
ACTS = (
    common.Act(
        name="1 · Всё в порядке",
        question=f"Обычный запрос {TICKET}. Как выглядит его trace, когда всё работает?",
        keys=("ok",),
        **_SETTINGS,
    ),
    common.Act(
        name="2 · Сбой зависимости",
        question=f"Провайдер отвечает {FAILURE_STATUS} на модель шага classify. Что получит "
        "сотрудник — и где в trace видно, кто виноват?",
        keys=("dependency",),
        **_SETTINGS,
    ),
    common.Act(
        name="3 · Сбой приложения",
        question="Провайдер в порядке, но сломан файл конфигурации приложения. Чем этот "
        "ответ и этот trace отличаются от акта 2?",
        keys=("app_failure",),
        **_SETTINGS,
    ),
    common.Act(
        name="4 · Сбой шлюза после отправки",
        question="Шлюз отправил запрос провайдеру и упал, не дождавшись ответа. Что получит "
        "сотрудник, что останется в trace и в логах шлюза — и узнает ли кто-нибудь, что "
        "провайдер вызов получил?",
        keys=("gateway_down",),
        **{
            **_SETTINGS,
            "wait": "перезапуск шлюза и ожидание готовности (до 90 с)",
        },
    ),
    common.Act(
        name="5 · Шлюз упал до отправки",
        question="Шлюз лежит ещё до запроса. Чем ответ и trace отличаются от акта 4 — и "
        "сколько вызовов на этот раз получил провайдер?",
        keys=("gateway_gone",),
        **{
            **_SETTINGS,
            "wait": "перезапуск шлюза и ожидание готовности (до 90 с)",
        },
    ),
    common.Act(
        name="6 · Провайдер ответил 200, но мусором",
        question="Провайдер ответил 200, но вместо JSON — просто текст. Что получит "
        "сотрудник и какие span в trace станут красными?",
        keys=("garbage",),
        **_SETTINGS,
    ),
    common.Act(
        name="7 · Шлюз отказал по лимиту",
        question=f"У ключа команды лимит {LIMIT_RPM} запросов в минуту. Кто откажет — шлюз "
        "или провайдер — и как это видно в trace и в счётчике провайдера?",
        keys=("limit",),
        **_SETTINGS,
    ),
)


def setup() -> None:
    _heal()
    common.ensure_seed()


def reset() -> None:
    """Heal what an interrupted run left, then the shared reset. A limit that could not be
    put back in place does not stop the reset: `make reset` reissues the demo keys with
    their seed limits, and the error goes on only if the alpha key is still wrong after
    it (Smf-4)."""
    failed = _heal(defer_limit=True)
    common.reset_stand()
    if failed is not None and not limit_at_seed():
        raise failed


def _heal(*, defer_limit: bool = False) -> Exception | None:
    """What an interrupted run may have left (Sab-3, Sab-6, Smf-4): the workflow file
    broken, the gateway stopped (acts 4, 5) or frozen, the alpha key's limit lowered (act
    7); the mock's latency or mode is reset after this by ensure_seed or reset_stand. If
    any of it fails (the app's view of the file, the gateway's start, the limit), the
    gateway is still healed and the mock reset before the error goes on, since setup and
    reset stop there. With `defer_limit` (reset) a failed limit restore is returned, not
    raised, for the caller to decide after its own reset."""
    restored = stand.restore_workflows()
    try:
        try:
            if restored:
                stand.wait_app_sees(stand.APP_WORKFLOWS_FILE.read_bytes())
        finally:
            stand.heal_gateway()
        try:
            restore_limit()
        except Exception as exc:
            if not defer_limit:
                raise
            return exc
    except BaseException:
        with contextlib.suppress(Exception), common.connect() as s:
            s.mock.reset()
        raise
    return None


def _key_state(gateway: stand.Gateway, token: str) -> dict[str, Any]:
    """The alpha key as the gateway's database holds it (`/key/list`; `/key/info` gives no
    token): how many keys carry its alias, its rpm limit, and whether its token is still
    the one in .env.keys. Never the token itself (invariant 1)."""
    rows = gateway.keys(alias=LIMITED_KEY.alias)
    row = rows[0] if len(rows) == 1 else {}
    return {
        "rows": len(rows),
        "rpm_limit": row.get("rpm_limit"),
        "same_key": bool(row) and row.get("token") == token,
    }


def restore_limit() -> bool:
    """Put the alpha key's rpm limit back to its seed value in place (`/key/update`, the
    token kept, Smf-4) when an interrupted act 7 left it lowered; True if it did. A key
    that is missing, duplicated or not the one in .env.keys is left to seed, and a stand
    that is not up is left to the stand guard that runs next (as heal_gateway does)."""
    if not stand.ENV_FILE.is_file():
        return False
    try:
        with common.connect() as s:
            value = s.keys.get(LIMITED_KEY.env_name)
            if not value:
                return False
            token = stand.key_hash(value)
            state = _key_state(s.gateway, token)
            if not state["same_key"] or state["rpm_limit"] == LIMITED_KEY.rpm_limit:
                return False
            s.gateway.key_update(token, rpm_limit=LIMITED_KEY.rpm_limit)
            # Success is what the gateway holds afterwards, not the update's status.
            after = _key_state(s.gateway, token)
            if (after["same_key"], after["rpm_limit"]) != (True, LIMITED_KEY.rpm_limit):
                raise stand.StandError(
                    f"лимит ключа {LIMITED_KEY.alias} не вернулся: rpm_limit "
                    f"{after['rpm_limit']} после /key/update; make reset"
                )
            return True
    except httpx.TransportError:
        return False


def limit_at_seed() -> bool:
    """The alpha key as `.env.keys` holds it is the gateway's one key with that alias, at
    its seed rpm limit (Smf-4); False when that cannot be read."""
    try:
        with common.connect() as s:
            value = s.keys.get(LIMITED_KEY.env_name)
            if not value:
                return False
            state = _key_state(s.gateway, stand.key_hash(value))
    except (httpx.TransportError, stand.StandError):
        return False
    return (state["rows"], state["same_key"], state["rpm_limit"]) == (
        1,
        True,
        LIMITED_KEY.rpm_limit,
    )


def _body() -> dict[str, Any]:
    ticket = common.fixture(TICKET)
    return {"ticket_id": TICKET, "text": ticket["text"], "client": CLIENT, "mode": MODE}


def _send(s: common.Stand, act: str) -> dict[str, Any]:
    """The one request of every act with its own request ID, and what it sent."""
    request_id = f"d15-{act}-{uuid.uuid4().hex[:12]}"
    body = _body()
    call = s.app_post(PATH, body, {"X-Request-ID": request_id})
    return {"sent": {"path": PATH, "body": body}, "request_id": request_id, "call": call}


def _read_trace(request_id: str, min_spans: int) -> dict[str, Any]:
    """The request's trace from Phoenix, found by its request ID."""
    phoenix = stand.connect_phoenix()
    try:
        trace_id, spans = phoenix.wait_for_trace(request_id, min_spans)
        trace_url = phoenix.trace_url(trace_id) if trace_id else None
    finally:
        phoenix.close()
    return {
        "trace_id": trace_id,
        "trace_url": trace_url,
        "spans": [_span_view(depth, span) for depth, span in common.span_tree(spans)],
    }


def _span_view(depth: int, span: Mapping[str, Any]) -> dict[str, Any]:
    """What the report and the check need of one span: its place in the tree, its status
    as Phoenix shows it, its model and the upstream error the app recorded on it."""
    attributes = span.get("attributes") or {}
    return {
        "name": span["name"],
        "depth": depth,
        "status": span.get("status_code"),
        "message": _safe(span.get("status_message")),
        "model": attributes.get("llm.model_name"),
        "upstream_status": attributes.get("app.upstream_status"),
        "upstream_type": attributes.get("app.upstream_type"),
        # The gateway's exception class on its own spans (ProxyRateLimitError in act 7).
        "error_type": _safe(attributes.get("error.type")),
        "duration_ms": common.span_duration_ms(span),
    }


# A virtual key or its stored hash: the gateway's 429 message names the key's hash
# (Smf-4 probe), so no span text that holds one is recorded (invariant 1).
SECRET = re.compile(r"sk-[A-Za-z0-9_-]{8,}|\b[0-9a-f]{64}\b")
HIDDEN = "текст шлюза скрыт: в нём ключ"


def _safe(text: Any) -> str | None:
    """A span's text as recorded: None when empty, a fixed caption when it holds a key or
    a key's hash."""
    if not text:
        return None
    return HIDDEN if SECRET.search(str(text)) else str(text)


def run_act(k: int, state: Result) -> Result:
    key = ACT_KEYS[k]
    with common.connect() as s:
        s.mock.reset()
        if k == 0:
            entry = _send(s, key)
        elif k == 1:
            try:
                s.mock.set_mode(
                    "primary", mode="error", status=FAILURE_STATUS, model=CLASSIFY_MODEL
                )
                entry = _send(s, key)
                primary = s.mock.state()["deployments"]["primary"]
                entry["mode"] = {name: primary.get(name) for name in ("mode", "status", "model")}
            finally:
                s.mock.set_mode("primary", mode="ok")
        elif k == 2:
            stand.restore_workflows()  # a copy left by an interrupted run comes first
            before = stand.APP_WORKFLOWS_FILE.read_bytes()
            with stand.workflows_broken(BROKEN_YAML):
                stand.wait_app_sees(BROKEN_YAML)  # the app reads the broken file
                entry = _send(s, key)
            entry["restored"] = stand.APP_WORKFLOWS_FILE.read_bytes() == before
            # ...and then what is on disk again (the original, unless the restore
            # failed, which `restored` records and act 4 refuses), before act 4.
            stand.wait_app_sees(stand.APP_WORKFLOWS_FILE.read_bytes())
        elif k == 3:
            entry = _gateway_down(s, key)
        elif k == 4:
            entry = _gateway_gone(s, key)
        elif k == 5:
            try:
                s.mock.set_mode("primary", mode=MALFORMED, model=CLASSIFY_MODEL)
                primary = s.mock.state()["deployments"]["primary"]
                entry = {"mode": {name: primary.get(name) for name in ("mode", "model")}}
                entry.update(_send(s, key))
                entry["mock"] = s.mock.counters()
            finally:
                s.mock.reset()
        else:
            entry = _limited(s, key)
        if "mock" not in entry:
            entry["mock"] = s.mock.counters()
    if k == 3:
        entry["gateway_log"] = _gateway_log(entry["request_id"])
    entry.update(_read_trace(entry["request_id"], TRACE_SPANS[key]))
    state[key] = entry
    return common.act_result(ACTS, k, state)


def _ms(seconds: float) -> float:
    return round(seconds * 1000, 1)


def _wait_arrival(s: common.Stand, sending: Future) -> float | None:
    """The moment the mock counted the request (polled, not a fixed sleep), or None if
    the request ended or ARRIVAL_WAIT_S passed first."""
    deadline = time.monotonic() + ARRIVAL_WAIT_S
    while time.monotonic() < deadline and not sending.done():
        if s.mock.state()["deployments"]["primary"]["requests"] >= 1:
            return time.monotonic()
        time.sleep(0.02)
    return None


def _gateway_down(s: common.Stand, key: str) -> dict[str, Any]:
    """Act 4 (Sab-6): the mock delays the classify model; the request is sent; once the
    mock has counted it the gateway container is killed; the app's answer is collected.
    Whatever happens, the gateway is started again and waited for, then the mock reset.
    The mock's counters are read before that reset."""
    # Act 4 starts from a valid configuration the app reads as it is on disk: act 3's
    # broken file must not leak into it (Docker Desktop serves a write late, see
    # stand.wait_app_sees).
    on_disk = stand.APP_WORKFLOWS_FILE.read_bytes()
    try:
        stand.workflow_names(stand.APP_WORKFLOWS_FILE)
    except yaml.YAMLError as exc:
        raise stand.StandError(
            f"акт 4: {stand.APP_WORKFLOWS_FILE.name} — невалидный YAML ({type(exc).__name__}); "
            "make reset"
        ) from None
    stand.wait_app_sees(on_disk)
    entry: dict[str, Any] = {}
    timing: dict[str, Any] = {"arrived_ms": None, "kill_ms": None, "answered_ms": None}
    try:
        s.mock.set_mode("primary", mode="latency", latency_ms=LATENCY_MS, model=CLASSIFY_MODEL)
        primary = s.mock.state()["deployments"]["primary"]
        entry["mode"] = {name: primary.get(name) for name in ("mode", "latency_ms", "model")}
        answered: list[float] = []

        def send() -> dict[str, Any]:
            out = _send(s, key)
            answered.append(time.monotonic())
            return out

        with ThreadPoolExecutor(max_workers=1) as pool:
            started = time.monotonic()
            sending = pool.submit(send)
            arrived = _wait_arrival(s, sending)
            if arrived is not None:
                timing["arrived_ms"] = _ms(arrived - started)
            # Looked at again after the mock's poll: a request already answered is not
            # followed by a kill, and the miss is recorded (§8.1).
            missed = arrived is not None and sending.done()
            if arrived is not None and not missed:
                # When the kill command starts: the container dies inside it.
                timing["kill_ms"] = _ms(time.monotonic() - started)
                stand.kill_gateway()
            entry.update(sending.result())
        timing["answered_ms"] = _ms(answered[0] - started)
        entry["killed"] = timing["kill_ms"] is not None
        entry["kill_missed"] = missed
        entry["mock"] = s.mock.counters()
    finally:
        try:
            ready_s = stand.heal_gateway()
        finally:
            s.mock.reset()
    after = s.mock.state()["deployments"]["primary"]
    # The measured times differ run to run (common.VOLATILE_FIELDS); whether they
    # fell in the window is the comparable part (invariant 4).
    entry["timing"] = {**timing, "in_window": _in_window(timing)}
    entry["gateway"] = {
        "ready_s": ready_s,
        "restarted": ready_s is not None,
        "ready": stand.gateway_ready(),
    }
    entry["mock_after"] = {name: after.get(name) for name in ("mode", "latency_ms", "model")}
    return entry


def _gateway_gone(s: common.Stand, key: str) -> dict[str, Any]:
    """Act 5 (Smf-2): the gateway container killed before the request; whether it then
    answered readiness; the request and the app's answer; the mock's counters. Whatever
    happens, the gateway is started again and waited for, then the mock reset."""
    entry: dict[str, Any] = {"killed": False}
    try:
        stand.kill_gateway()
        entry["killed"] = True
        entry["down"] = not stand.gateway_ready()
        started = time.monotonic()
        entry.update(_send(s, key))
        entry["timing"] = {"answered_ms": _ms(time.monotonic() - started)}
        entry["mock"] = s.mock.counters()
    finally:
        try:
            ready_s = stand.heal_gateway()
        finally:
            s.mock.reset()
    entry["gateway"] = {
        "ready_s": ready_s,
        "restarted": ready_s is not None,
        "ready": stand.gateway_ready(),
    }
    return entry


def limit_not_restored_note(error: BaseException) -> str:
    """The fixed note act 7 attaches to its own error when the limit could not be put
    back either. Only the error's class: its message may quote a response body, and the
    `/key/update` body holds the raw key (invariant 1)."""
    return f"лимит ключа {LIMITED_KEY.alias} НЕ возвращён: {type(error).__name__}; make reset"


def _limited(s: common.Stand, key: str) -> dict[str, Any]:
    """Act 7 (Smf-4): the alpha key's rpm limit lowered in place (`/key/update`), the key
    as the gateway then holds it, the request, the mock's counters; whatever happens the
    limit is set back to the seed value, and the key read again. Only statuses, the
    limit and whether the token stayed are recorded: never the key or its hash."""
    token = stand.key_hash(s.keys[LIMITED_KEY.env_name])
    entry: dict[str, Any] = {"set": {"rpm_limit": LIMIT_RPM}}
    status: int | None = None
    body_error: BaseException | None = None
    try:
        entry["set"]["status"] = s.gateway.key_update(token, rpm_limit=LIMIT_RPM)
        entry["key_lowered"] = _key_state(s.gateway, token)
        entry.update(_send(s, key))
        entry["mock"] = s.mock.counters()
    except BaseException as exc:
        body_error = exc
        raise
    finally:
        try:
            status = s.gateway.key_update(token, rpm_limit=LIMITED_KEY.rpm_limit)
        except Exception as restore_error:
            if body_error is None:
                raise
            # The act's own error goes on, carrying this one as a note: setup and reset
            # put the limit back (restore_limit), and the act is reported as failed.
            body_error.add_note(limit_not_restored_note(restore_error))
    entry["key_after"] = {**_key_state(s.gateway, token), "status": status}
    return entry


# Where a spend log row keeps the app's request ID: the X-Request-ID header and the
# `metadata.request_id` the app sends. LiteLLM 1.108.5 puts them under
# `metadata.requester_metadata`, and with the request stored (store_prompts_in_spend_logs)
# also under `proxy_server_request.metadata` (both seen on the stand, 2026-11-23).
REQUEST_ID_KEYS = ("x-request-id", "request_id")


def _carries(value: Any, request_id: str) -> bool:
    """Some mapping inside `value` has a request-ID key holding `request_id`."""
    if isinstance(value, Mapping):
        return any(
            (k in REQUEST_ID_KEYS and v == request_id) or _carries(v, request_id)
            for k, v in value.items()
        )
    if isinstance(value, list):
        return any(_carries(v, request_id) for v in value)
    return False


def gateway_log_rows(rows: Sequence[Mapping[str, Any]], request_id: str) -> list[Mapping]:
    """The gateway's spend log rows of one app request: those whose request metadata
    carries the app's request ID (the row's own `request_id` is the provider's
    completion ID, never the app's)."""
    return [
        row
        for row in rows
        if _carries(row.get("metadata"), request_id)
        or _carries(row.get("proxy_server_request"), request_id)
    ]


def _gateway_log(request_id: str) -> dict[str, Any]:
    """What Admin UI → Logs shows of the request: the spend log rows of the alpha key with
    its request ID, polled for the gateway's batched write (S7); none is expected."""
    keys = stand.read_env_file(stand.ENV_KEYS_FILE)
    token = stand.key_hash(keys[stand.KEYS_BY_ALIAS[f"{CLIENT}-app"].env_name])
    gateway, mock = stand.connect()
    started = time.monotonic()
    try:
        rows = common.poll(
            lambda: gateway_log_rows(gateway.spend_logs(api_key=token), request_id), bool
        )
    finally:
        gateway.close()
        mock.close()
    return {
        "records": len(rows),
        "statuses": [row.get("status") for row in rows],
        "waited_s": round(time.monotonic() - started, 1),
    }


def run() -> Result:
    return common.run_acts(run_act, len(ACTS))


# --- reading a trace -------------------------------------------------------------------


def errors(spans: Sequence[Mapping[str, Any]]) -> list[Mapping[str, Any]]:
    return [s for s in spans if s.get("status") == "ERROR"]


def gateway_spans(spans: Sequence[Mapping[str, Any]]) -> list[Mapping[str, Any]]:
    return [s for s in spans if s.get("name") in GATEWAY_SPANS]


def shape(spans: Sequence[Mapping[str, Any]]) -> list[tuple[Any, Any]]:
    """A trace as (depth, name) in tree order: what nests under what."""
    return [(s.get("depth"), s.get("name")) for s in spans]


# The trace shapes Sab-2 teaches (observed on LiteLLM 1.108.5, 2026-11-23): each model
# step's llm.chat with the gateway's two spans under it, one litellm_request per call
# however many tries the gateway made; act 3's root alone is checked by its own count.
_MODEL_CALL = [(2, "llm.chat"), (3, GATEWAY_SPANS[0]), (4, GATEWAY_SPANS[1])]
OK_SHAPE = [
    (0, f"POST {PATH}"),
    (1, "classify"),
    *_MODEL_CALL,
    (1, "load_context"),
    (1, "respond"),
    *_MODEL_CALL,
]
DEPENDENCY_SHAPE = [(0, f"POST {PATH}"), (1, "classify"), *_MODEL_CALL]
DOWN_SHAPE = [(0, f"POST {PATH}"), (1, "classify"), (2, "llm.chat")]


def outcome(entry: Mapping[str, Any]) -> dict[str, Any]:
    """One row of the comparison: what the caller got and what the trace shows."""
    call = entry.get("call") or {}
    spans = entry.get("spans") or []
    return {
        "status": call.get("status"),
        "error_type": _error_type(fr.app_error(call)),
        "spans": len(spans),
        "errors": len(errors(spans)),
        "gateway": bool(gateway_spans(spans)),
        "provider_calls": _provider_calls(entry),
    }


def _error_type(error: Mapping[str, Any]) -> Any:
    """The error the caller got, as the comparison names it: the app's type; for an
    upstream error, with the upstream status the gateway answered (503 from the provider,
    200 with garbage, 429 from the gateway itself: Smf-1), or with no upstream status (no
    answer came back at all) the type of the connection's failure (Sab-6)."""
    if error.get("type") == "upstream_error":
        if error.get("upstream_status") is not None:
            return f"upstream_error {error['upstream_status']}"
        if error.get("upstream_type"):
            return error["upstream_type"]
    return error.get("type")


def _provider_calls(entry: Mapping[str, Any]) -> int | None:
    mock = entry.get("mock") or {}
    counts = [fr.counted(mock, name)[0] for name in ("primary", "backup")]
    if any(not isinstance(c, int) for c in counts):
        return None
    return sum(counts)


# --- check ------------------------------------------------------------------------------


def check(result: Result) -> list[Failure]:
    failures: list[Failure] = []
    entries = [result.get(key) or {} for key in ACT_KEYS]

    sent = [e.get("sent") for e in entries]
    ids = [e.get("request_id") for e in entries]
    answered = [(e.get("call") or {}).get("request_id_header") for e in entries]
    if (
        not sent[0]
        or any(s != sent[0] for s in sent)
        or (sent[0] or {}).get("path") != PATH
        or (sent[0] or {}).get("body") != _body()
        or None in ids
        or len(set(ids)) != len(ids)
        or answered != ids
    ):
        failures.append(
            Failure(
                "same_request",
                "запросы актов различаются или request ID не свои: "
                f"{[(s or {}).get('body', {}).get('mode') for s in sent]}, "
                f"{len(set(ids))} разных ID из {len(ids)}, ответы с ID {answered == ids}",
            )
        )

    failures += _check_ok(entries[0])
    failures += _check_dependency(entries[1])
    failures += _check_app_failure(entries[2])
    failures += _check_gateway_down(entries[3])
    failures += _check_gateway_gone(entries[4])
    failures += _check_garbage(entries[5])
    failures += _check_limit(entries[6])
    return failures


def _check_ok(entry: Mapping[str, Any]) -> list[Failure]:
    failures: list[Failure] = []
    call = entry.get("call") or {}
    body = fr.body_of(call)
    mock = entry.get("mock") or {}
    got = (call.get("status"), body.get("model"), fr.counted(mock, "primary"))
    if (
        got != (200, RESPOND_MODEL, (2, 0))
        or fr.counted(mock, "backup")[0] != 0
        or not body.get("suggested_reply")
    ):
        failures.append(Failure("ok", f"HTTP, модель, (вызовов, сбоев) primary: {got}"))

    spans = entry.get("spans") or []
    steps = [s.get("name") for s in spans if s.get("depth") == 1]
    models = {
        step: ((c.get("call") or {}).get("model")) for step, c in fr.workflow_calls(spans).items()
    }
    if (
        not entry.get("trace_id")
        or len(spans) != stand.WORKFLOW_TRACE_SPANS
        or shape(spans) != OK_SHAPE
        or models != {"classify": CLASSIFY_MODEL, "load_context": None, "respond": RESPOND_MODEL}
        or errors(spans)
    ):
        failures.append(
            Failure(
                "ok_trace",
                f"trace {entry.get('trace_id')}, span: {len(spans)}, шаги {steps}, "
                f"модели шагов {models}, вложенность span "
                f"{'как ожидалось' if shape(spans) == OK_SHAPE else shape(spans)}, "
                f"с ERROR: {[s.get('name') for s in errors(spans)]}",
            )
        )
    return failures


def _check_dependency(entry: Mapping[str, Any]) -> list[Failure]:
    failures: list[Failure] = []
    call = entry.get("call") or {}
    error = fr.app_error(call)
    mock = entry.get("mock") or {}
    mode = entry.get("mode") or {}
    got = (call.get("status"), error.get("type"), error.get("upstream_status"))
    primary = fr.counted(mock, "primary")
    if (
        got != (502, "upstream_error", FAILURE_STATUS)
        or primary != (TRIES, TRIES)
        or fr.counted(mock, "backup")[0] != 0
        or (mode.get("mode"), mode.get("status"), mode.get("model"))
        != ("error", FAILURE_STATUS, CLASSIFY_MODEL)
    ):
        failures.append(
            Failure(
                "dependency",
                f"получено {got}; primary (вызовов, сбоев) {primary}, "
                f"backup {fr.counted(mock, 'backup')[0]}; режим mock {mode}",
            )
        )

    spans = entry.get("spans") or []
    by_name: dict[str, list[Mapping[str, Any]]] = {}
    for span in spans:
        by_name.setdefault(span.get("name"), []).append(span)

    def red(name: str) -> bool:
        found = by_name.get(name) or []
        return bool(found) and all(s.get("status") == "ERROR" for s in found)

    llm = (by_name.get("llm.chat") or [{}])[0]
    steps = [s.get("name") for s in spans if s.get("depth") == 1]
    if (
        not entry.get("trace_id")
        or not spans
        or shape(spans) != DEPENDENCY_SHAPE
        or spans[0].get("status") != "ERROR"
        or steps != ["classify"]
        or not all(red(n) for n in ("classify", "llm.chat", *GATEWAY_SPANS))
        or len(by_name.get("llm.chat") or []) != 1
        or llm.get("model") != CLASSIFY_MODEL
        or llm.get("upstream_status") != FAILURE_STATUS
        or not llm.get("upstream_type")
    ):
        failures.append(
            Failure(
                "dependency_trace",
                f"trace {entry.get('trace_id')}, шаги {steps}, span: "
                f"{[(s.get('name'), s.get('status')) for s in spans]}, "
                f"upstream_status llm.chat {llm.get('upstream_status')}",
            )
        )
    return failures


def _check_app_failure(entry: Mapping[str, Any]) -> list[Failure]:
    failures: list[Failure] = []
    call = entry.get("call") or {}
    got = (call.get("status"), fr.app_error(call).get("type"))
    calls = _provider_calls(entry)
    if got != (500, "workflow_config_error") or calls != 0:
        failures.append(Failure("app_failure", f"получено {got}, вызовов провайдера {calls}"))

    spans = entry.get("spans") or []
    root = spans[0] if spans else {}
    if (
        not entry.get("trace_id")
        or len(spans) != 1
        or root.get("name") != f"POST {PATH}"
        or root.get("status") != "ERROR"
        or root.get("message") != "HTTP 500"
    ):
        failures.append(
            Failure(
                "app_trace",
                f"trace {entry.get('trace_id')}, span: "
                f"{[(s.get('name'), s.get('status'), s.get('message')) for s in spans]}",
            )
        )
    if entry.get("restored") is not True:
        failures.append(Failure("restored", f"файл восстановлен: {entry.get('restored')}"))
    return failures


def _in_window(timing: Mapping[str, Any]) -> bool:
    """Act 4's times, from the mock's arrival, not from the send: the kill started once
    the mock held the request and before its delay ran out, and the answer came after
    the kill started and before the delay ran out."""
    arrived, killed, answered = (
        timing.get(name) for name in ("arrived_ms", "kill_ms", "answered_ms")
    )
    return (
        all(isinstance(v, int | float) for v in (arrived, killed, answered))
        and arrived <= killed <= answered < arrived + LATENCY_MS
        and killed < arrived + LATENCY_MS
    )


def _check_gateway_down(entry: Mapping[str, Any]) -> list[Failure]:
    failures: list[Failure] = []
    call = entry.get("call") or {}
    error = fr.app_error(call)
    mock = entry.get("mock") or {}
    mode = entry.get("mode") or {}
    timing = entry.get("timing") or {}
    got = (call.get("status"), error.get("type"), error.get("upstream_type"))
    in_time = entry.get("killed") is True and _in_window(timing)
    if (
        got != (502, "upstream_error", DOWN_TYPE)
        or error.get("upstream_status") is not None
        or fr.counted(mock, "primary") != (1, 1)
        or fr.counted(mock, "backup")[0] != 0
        or (mode.get("mode"), mode.get("latency_ms"), mode.get("model"))
        != ("latency", LATENCY_MS, CLASSIFY_MODEL)
        or not in_time
    ):
        failures.append(
            Failure(
                "gateway_down",
                f"получено {got}, upstream_status {error.get('upstream_status')}; primary "
                f"(вызовов, сбоев) {fr.counted(mock, 'primary')}, backup "
                f"{fr.counted(mock, 'backup')[0]}; режим mock {mode}; шлюз убит "
                f"{entry.get('killed')}, мс: {timing}",
            )
        )

    spans = entry.get("spans") or []
    llm = next((s for s in spans if s.get("name") == "llm.chat"), {})
    if (
        not entry.get("trace_id")
        or shape(spans) != DOWN_SHAPE
        or len(errors(spans)) != len(DOWN_SHAPE)
        or gateway_spans(spans)
        or llm.get("model") != CLASSIFY_MODEL
        or llm.get("upstream_type") != DOWN_TYPE
        or llm.get("upstream_status")
    ):
        failures.append(
            Failure(
                "gateway_down_trace",
                f"trace {entry.get('trace_id')}, span: "
                f"{[(s.get('name'), s.get('status')) for s in spans]}, llm.chat "
                f"{llm.get('upstream_type')} / {llm.get('upstream_status')}",
            )
        )

    log = entry.get("gateway_log") or {}
    if log.get("records") != 0:
        failures.append(Failure("gateway_log", f"записей в логах шлюза: {log.get('records')}"))

    gateway = entry.get("gateway") or {}
    after = (entry.get("mock_after") or {}).get("mode")
    # A killed gateway must have been started again by the act itself.
    restarted = gateway.get("restarted") is True or entry.get("killed") is not True
    if gateway.get("ready") is not True or not restarted or after != "ok":
        failures.append(
            Failure(
                "gateway_back",
                f"шлюз готов: {gateway.get('ready')}; запущен снова: "
                f"{gateway.get('restarted')}; режим mock: {after}",
            )
        )
    return failures


def _check_gateway_gone(entry: Mapping[str, Any]) -> list[Failure]:
    failures: list[Failure] = []
    call = entry.get("call") or {}
    error = fr.app_error(call)
    mock = entry.get("mock") or {}
    gateway = entry.get("gateway") or {}
    got = (call.get("status"), error.get("type"), error.get("upstream_type"))
    if (
        got != (502, "upstream_error", DOWN_TYPE)
        or error.get("upstream_status") is not None
        or fr.counted(mock, "primary") != (0, 0)
        or fr.counted(mock, "backup")[0] != 0
        or entry.get("killed") is not True
        or entry.get("down") is not True
        or gateway.get("ready") is not True
        or gateway.get("restarted") is not True
    ):
        failures.append(
            Failure(
                "gateway_gone",
                f"получено {got}, upstream_status {error.get('upstream_status')}; primary "
                f"(вызовов, сбоев) {fr.counted(mock, 'primary')}, backup "
                f"{fr.counted(mock, 'backup')[0]}; шлюз убит {entry.get('killed')}, не "
                f"отвечал перед запросом {entry.get('down')}; после акта готов "
                f"{gateway.get('ready')}, запущен снова {gateway.get('restarted')}",
            )
        )

    spans = entry.get("spans") or []
    llm = next((s for s in spans if s.get("name") == "llm.chat"), {})
    if (
        not entry.get("trace_id")
        or shape(spans) != DOWN_SHAPE
        or len(errors(spans)) != len(DOWN_SHAPE)
        or gateway_spans(spans)
        or llm.get("model") != CLASSIFY_MODEL
        or llm.get("upstream_type") != DOWN_TYPE
        or llm.get("upstream_status")
    ):
        failures.append(
            Failure(
                "gateway_gone_trace",
                f"trace {entry.get('trace_id')}, span: "
                f"{[(s.get('name'), s.get('status')) for s in spans]}, llm.chat "
                f"{llm.get('upstream_type')} / {llm.get('upstream_status')}",
            )
        )
    return failures


def _check_garbage(entry: Mapping[str, Any]) -> list[Failure]:
    failures: list[Failure] = []
    call = entry.get("call") or {}
    error = fr.app_error(call)
    mock = entry.get("mock") or {}
    mode = entry.get("mode") or {}
    got = (call.get("status"), error.get("type"), error.get("upstream_status"))
    if (
        got != (502, "upstream_error", 200)
        or error.get("upstream_type") != GARBAGE_TYPE
        or fr.counted(mock, "primary") != (1, 1)
        or fr.counted(mock, "backup")[0] != 0
        or (mode.get("mode"), mode.get("model")) != (MALFORMED, CLASSIFY_MODEL)
    ):
        failures.append(
            Failure(
                "garbage",
                f"получено {got}, upstream_type {error.get('upstream_type')}; primary "
                f"(вызовов, сбоев) {fr.counted(mock, 'primary')}, backup "
                f"{fr.counted(mock, 'backup')[0]}; режим mock {mode}",
            )
        )

    spans = entry.get("spans") or []
    by_name = {s.get("name"): s for s in spans}
    root, classify = by_name.get(f"POST {PATH}") or {}, by_name.get("classify") or {}
    llm = by_name.get("llm.chat") or {}
    green = [llm, *gateway_spans(spans)]
    if (
        not entry.get("trace_id")
        or shape(spans) != DEPENDENCY_SHAPE
        or (root.get("status"), root.get("message")) != ("ERROR", "HTTP 502")
        or (classify.get("status"), classify.get("message"))
        != ("ERROR", f"upstream_error {GARBAGE_TYPE}")
        or any(s.get("status") == "ERROR" for s in green)
        or llm.get("model") != CLASSIFY_MODEL
    ):
        failures.append(
            Failure(
                "garbage_trace",
                f"trace {entry.get('trace_id')}, span: "
                f"{[(s.get('name'), s.get('status'), s.get('message')) for s in spans]}",
            )
        )
    return failures


def gateway_pairs(spans: Sequence[Mapping[str, Any]]) -> int | None:
    """Act 7's gateway spans under llm.chat as pairs litellm_proxy_request →
    litellm_request in tree order: how many, or None if they do not form pairs."""
    tail = shape(spans)[len(DOWN_SHAPE) :]
    pair = [(3, GATEWAY_SPANS[0]), (4, GATEWAY_SPANS[1])]
    if len(tail) % 2 or any(tail[i : i + 2] != pair for i in range(0, len(tail), 2)):
        return None
    return len(tail) // 2


def _check_limit(entry: Mapping[str, Any]) -> list[Failure]:
    failures: list[Failure] = []
    call = entry.get("call") or {}
    error = fr.app_error(call)
    lowered = entry.get("key_lowered") or {}
    got = (call.get("status"), error.get("type"), error.get("upstream_status"))
    if (
        got != (502, "upstream_error", LIMIT_STATUS)
        or error.get("upstream_type") != LIMIT_TYPE
        or _provider_calls(entry) != 0
        or (entry.get("set") or {}).get("status") != 200
        or (lowered.get("rows"), lowered.get("rpm_limit"), lowered.get("same_key"))
        != (1, LIMIT_RPM, True)
    ):
        failures.append(
            Failure(
                "limit",
                f"получено {got}, upstream_type {error.get('upstream_type')}; вызовов "
                f"провайдера {_provider_calls(entry)}; /key/update "
                f"{(entry.get('set') or {}).get('status')}; ключ после снижения: "
                f"rpm_limit {lowered.get('rpm_limit')}, тот же {lowered.get('same_key')}, "
                f"ключей с alias {lowered.get('rows')}",
            )
        )

    spans = entry.get("spans") or []
    llm = next((s for s in spans if s.get("name") == "llm.chat"), {})
    pairs = gateway_pairs(spans)
    if (
        not entry.get("trace_id")
        or shape(spans)[: len(DOWN_SHAPE)] != DOWN_SHAPE
        or not pairs
        or len(errors(spans)) != len(spans)
        or llm.get("model") != CLASSIFY_MODEL
        or llm.get("upstream_status") != LIMIT_STATUS
    ):
        failures.append(
            Failure(
                "limit_trace",
                f"trace {entry.get('trace_id')}, span: "
                f"{[(s.get('name'), s.get('status')) for s in spans]}, пар span шлюза "
                f"{pairs}, upstream_status llm.chat {llm.get('upstream_status')}",
            )
        )

    after = entry.get("key_after") or {}
    if not limit_restored(entry):
        failures.append(
            Failure(
                "limit_restored",
                f"/key/update {after.get('status')}; rpm_limit {after.get('rpm_limit')}, "
                f"ключ тот же {after.get('same_key')}, ключей с alias {after.get('rows')}",
            )
        )
    return failures


# --- output -----------------------------------------------------------------------------


ACT_TITLES = {
    "ok": "Акт 1 · Всё в порядке",
    "dependency": "Акт 2 · Сбой зависимости: провайдер отвечает 503 (имитация)",
    "app_failure": "Акт 3 · Сбой приложения: испорчен config/app-workflows.yaml",
    "gateway_down": "Акт 4 · Сбой шлюза после отправки: контейнер litellm убит",
    "gateway_gone": "Акт 5 · Шлюз упал до отправки: контейнер litellm убит заранее",
    "garbage": "Акт 6 · Провайдер ответил 200, но мусором (имитация)",
    "limit": "Акт 7 · Шлюз отказал по лимиту: rpm_limit ключа alpha-app",
}
# Labels of the comparison's «Сломалось» column, short: the CLI table stays within 76
# columns with its indent (Smf-1).
BROKE = {
    "ok": "ничего",
    "dependency": "провайдер",
    "app_failure": "приложение",
    "gateway_down": "шлюз упал",
    "gateway_gone": "шлюз лежал",
    "garbage": "ответ модели",
    "limit": "лимит ключа",
}


def _status(span: Mapping[str, Any]) -> str:
    return span.get("status") or "—"


def _detail(span: Mapping[str, Any]) -> str:
    """The error a span carries, short enough for the table: the upstream status the app
    recorded on its model call, else the span's status message (its first word for an
    upstream error, whose type is already on the model call; whole for act 6's
    bad_output, which no model call carries), else the gateway's exception class on its
    own span (act 7)."""
    if span.get("upstream_status"):
        return f"upstream_status {span['upstream_status']}"
    if span.get("upstream_type"):
        return str(span["upstream_type"])
    message = span.get("message") or ""
    if message.startswith("upstream_error") and message != f"upstream_error {GARBAGE_TYPE}":
        return "upstream_error"
    return message or span.get("error_type") or ""


def report(result: Result) -> list[str]:
    first = (result.get("ok") or {}).get("sent") or {}
    body = first.get("body") or {}
    lines = [
        f"Запрос всех семи актов: POST {first.get('path')}, клиент {body.get('client')},",
        f"обращение {body.get('ticket_id')}, режим {body.get('mode')}.",
        "Меняется только состояние одного компонента.",
    ]
    for key in ACT_KEYS:
        entry = result.get(key) or {}
        call = entry.get("call") or {}
        error = fr.app_error(call)
        answer = f"HTTP {call.get('status')}"
        if error:
            answer += f", {error.get('type')}"
            if error.get("upstream_status") is not None:
                answer += f", upstream_status {error.get('upstream_status')}"
            elif error.get("upstream_type"):
                answer += f", upstream_type {error.get('upstream_type')}"
        lines += ["", ACT_TITLES[key]]
        lines += {
            "gateway_down": _down_condition,
            "gateway_gone": _gone_condition,
            "garbage": _garbage_condition,
            "limit": _limit_condition,
        }.get(key, lambda _e: [])(entry)
        lines += [
            f"Request ID: {entry.get('request_id')}",
            f"Ответ приложения: {answer}",
            f"Вызовов провайдера (счётчик mock): {_provider_calls(entry)}",
        ]
        if (
            key in ("gateway_down", "gateway_gone")
            and error
            and error.get("upstream_status") is None
        ):
            lines.append("upstream_status нет: ответа не пришло вовсе.")
        if key == "gateway_down":
            lines += _down_after(entry)
        if key == "gateway_gone":
            lines += _back_line(entry)
        if key == "limit":
            lines += _limit_after(entry)
        lines += [
            "Trace в Phoenix:",
            f"  {entry.get('trace_url') or 'не найден'}",
            "",
        ]
        rows = [
            ["  " * s["depth"] + s["name"], _status(s), s.get("model") or "", _detail(s)]
            for s in entry.get("spans") or []
        ]
        lines += common.table(["Span", "Статус", "Модель", "Ошибка"], rows)
        if key == "dependency":
            lines.append("  load_context и respond не начинались: classify упал первым.")
        if key == "app_failure":
            restored = "да" if entry.get("restored") else "НЕТ"
            lines.append(f"  Файл восстановлен сразу после запроса: {restored}.")
        if key == "limit":
            spans = entry.get("spans") or []
            lines += textwrap.wrap(
                f"Пар span шлюза (litellm_proxy_request → litellm_request): "
                f"{fr.text(gateway_pairs(spans))}; span шлюза с ERROR "
                f"{len(errors(gateway_spans(spans)))} из {len(gateway_spans(spans))}.",
                74,
                initial_indent="  ",
                subsequent_indent="  ",
            )
    c = comparison(result)
    lines += ["", c.title, "", *c.table(), ""]
    for note in c.notes:
        lines += textwrap.wrap(note, 72, initial_indent="  ", subsequent_indent="  ")
    return lines


def _wrapped(*sentences: str) -> list[str]:
    """Prose of the result block: the CLI indents it by 2, so 74 keeps it within 76."""
    return [line for text in sentences for line in textwrap.wrap(text, 74)]


def _down_condition(entry: Mapping[str, Any]) -> list[str]:
    """Act 4's one extra condition and what was done to the gateway, as recorded."""
    mode = entry.get("mode") or {}
    timing = entry.get("timing") or {}
    sentences = [
        f"Единственное дополнительное условие: mock отвечает {fr.text(mode.get('model'))} "
        f"с задержкой {fr.text(mode.get('latency_ms'))} мс (режим "
        f"{fr.text(mode.get('mode'))}), чтобы шлюз упал, пока запрос у провайдера."
    ]
    if entry.get("killed"):
        sentences.append(
            f"Запрос дошёл до mock через {fr.text(timing.get('arrived_ms'))} мс; "
            f"docker compose kill запущен через {fr.text(timing.get('kill_ms'))} мс."
        )
    elif entry.get("kill_missed"):
        sentences.append(
            f"Запрос дошёл до mock через {fr.text(timing.get('arrived_ms'))} мс, но ответ "
            "пришёл раньше, чем шлюз успели убить: kill не запускали."
        )
    else:
        sentences.append("Запрос не дошёл до mock вовремя: шлюз не убивали.")
    sentences.append(f"Приложение ответило через {fr.text(timing.get('answered_ms'))} мс.")
    return _wrapped(*sentences)


def _down_after(entry: Mapping[str, Any]) -> list[str]:
    """Act 4 after the answer: the gateway back, the mock back, the gateway's logs."""
    gateway = entry.get("gateway") or {}
    log = entry.get("gateway_log") or {}
    ready_s = gateway.get("ready_s")
    back = (
        f"готов через {fr.text(ready_s)} с после docker compose start"
        if ready_s is not None
        else "уже работал"
    )
    sentences = [
        f"Шлюз запущен снова: {back}; готов сейчас: {'да' if gateway.get('ready') else 'НЕТ'}.",
        f"Mock после акта: режим {fr.text((entry.get('mock_after') or {}).get('mode'))}.",
        f"Admin UI → Logs (spend logs шлюза), записей с этим request ID: "
        f"{fr.text(log.get('records'))} (ждали до {fr.text(log.get('waited_s'))} с).",
    ]
    if log.get("records") == 0 and _provider_calls(entry) and _lost(entry):
        sentences += [
            f"Провайдер вызов получил; {UNRECORDED}.",
            f"{EARLIER_LOST}.",
        ]
    return _wrapped(*sentences)


def _gone_condition(entry: Mapping[str, Any]) -> list[str]:
    """Act 5 before its request: what was done to the gateway, as recorded."""
    if not entry.get("killed"):
        return _wrapped("Шлюз не убит: kill не выполнен.")
    down = (
        "не отвечал"
        if entry.get("down") is True
        else "ОТВЕЧАЛ — шлюз не упал"
        if entry.get("down") is False
        else "не проверяли"
    )
    answered = (entry.get("timing") or {}).get("answered_ms")
    return _wrapped(
        "Контейнер шлюза убит до запроса (docker compose kill); /health/readiness перед "
        f"запросом: {down}.",
        f"Приложение ответило через {fr.text(answered)} мс.",
    )


def _back_line(entry: Mapping[str, Any]) -> list[str]:
    """Act 5 after the answer: the gateway started again, as recorded."""
    gateway = entry.get("gateway") or {}
    ready_s = gateway.get("ready_s")
    back = (
        f"готов через {fr.text(ready_s)} с после docker compose start"
        if ready_s is not None
        else "уже работал"
    )
    return _wrapped(
        f"Шлюз запущен снова: {back}; готов сейчас: {'да' if gateway.get('ready') else 'НЕТ'}."
    )


def _garbage_condition(entry: Mapping[str, Any]) -> list[str]:
    """Act 6's one condition, as the mock reported its mode."""
    mode = entry.get("mode") or {}
    return _wrapped(
        f"Имитация: mock отвечает {fr.text(mode.get('model'))} на primary кодом 200, но "
        f"текстом вместо JSON (режим {fr.text(mode.get('mode'))})."
    )


def _limit_condition(entry: Mapping[str, Any]) -> list[str]:
    """Act 7's one condition: the key's limit as the gateway held it after /key/update."""
    lowered = entry.get("key_lowered") or {}
    status = (entry.get("set") or {}).get("status")
    same = {True: "да", False: "НЕТ"}.get(lowered.get("same_key"), "—")
    return _wrapped(
        f"Лимит ключа alpha-app через /key/update (HTTP {fr.text(status)}): rpm_limit "
        f"{fr.text(lowered.get('rpm_limit'))} в минуту; ключ тот же (токен не изменился): "
        f"{same}."
    )


def limit_restored(entry: Mapping[str, Any]) -> bool:
    """Act 7 put the limit back (Smf-4): /key/update answered 200 and the gateway then held
    one alpha key, the same one, at its seed rpm limit. The one condition of the check,
    the output and the frames."""
    after = entry.get("key_after") or {}
    seen = tuple(after.get(name) for name in ("status", "rows", "rpm_limit", "same_key"))
    return seen == (200, 1, LIMITED_KEY.rpm_limit, True)


def _limit_after(entry: Mapping[str, Any]) -> list[str]:
    """Act 7 after the answer: the key's limit set back, as the gateway then held it."""
    after = entry.get("key_after") or {}
    same = {True: "да", False: "НЕТ"}.get(after.get("same_key"), "—")
    head = "Лимит возвращён" if limit_restored(entry) else "Лимит НЕ возвращён (make reset)"
    return _wrapped(
        f"{head} (HTTP {fr.text(after.get('status'))}): rpm_limit "
        f"{fr.text(after.get('rpm_limit'))}; ключ тот же: {same}; ключей с alias "
        f"{fr.text(after.get('rows'))}."
    )


# Act 4's empty gateway log, said only as far as it was observed (§8.1).
UNRECORDED = (
    "шлюз не завершил запрос, поэтому записи нет (вероятно, запись пишется после ответа); "
    "вызов не учтён"
)
EARLIER_LOST = "Kill может унести и ещё не записанные записи предыдущих актов"


# The acts compared (Sab-5, Smf-1): all seven, one request with seven outcomes.
COMPARISON_ACTS = (0, 1, 2, 3, 4, 5, 6)
# Acts 5-7 are optional in class: the panel shows the table after act 4 (rows 5-7 not
# run) and again after each later act; the CLI prints it once, at the end (spec,
# "Comparison after act 4 too").
COMPARISON_SHOWN_AFTER = (3, 4, 5, 6)
COMPARISON_HEADERS = ("Акт", "Сломалось", "HTTP", "Тип ошибки", "Span", "ERROR", "Шлюз", "Вызовов")
COMPARISON_NOTE = (
    "Span — span в trace; ERROR — из них со статусом ERROR; Шлюз — есть ли span шлюза; "
    "Вызовов — вызовов провайдера по счётчику mock."
)


def comparison(result: Result) -> common.Comparison:
    """The seven acts side by side (Sab-5, Smf-1), the one source of the table for the
    report and the demo page; an act not yet run is a row of dashes."""
    rows = []
    for n, key in enumerate(ACT_KEYS, 1):
        if key not in result:
            rows.append(common.not_run_row(n, len(COMPARISON_HEADERS)))
            continue
        row = outcome(result[key] or {})
        rows.append(
            [
                n,
                BROKE[key],
                row["status"],
                row["error_type"] or "—",
                row["spans"],
                row["errors"],
                "да" if row["gateway"] else "нет",
                row["provider_calls"],
            ]
        )
    return common.Comparison(
        "Сравнение: один запрос, семь исходов",
        COMPARISON_HEADERS,
        rows,
        (
            COMPARISON_NOTE,
            *_down_note(result),
            *_gone_note(result),
            *_garbage_note(result),
            *_limit_note(result),
        ),
    )


def _down_note(result: Result) -> tuple[str, ...]:
    """Act 4's takeaway, only from what it observed (Sab-5): the provider got the call
    while neither the trace nor the gateway's logs have it; other numbers are given as
    they are, without the conclusion; nothing before act 4 has run."""
    if "gateway_down" not in result:
        return ()
    entry = result["gateway_down"] or {}
    row = outcome(entry)
    records = (entry.get("gateway_log") or {}).get("records")
    seen = (
        f"Акт 4: вызовов провайдера {fr.text(row['provider_calls'])}, span шлюза "
        f"{'есть' if row['gateway'] else 'нет'}, записей в логах шлюза {fr.text(records)}"
    )
    calls = row["provider_calls"]
    if isinstance(calls, int) and calls > 0 and not row["gateway"] and records == 0:
        return (seen + " — провайдер вызов получил, а ни trace, ни шлюз его не показывают.",)
    return (seen + ".",)


def _same_signature(a: Mapping[str, Any], b: Mapping[str, Any]) -> bool:
    """Two acts the caller cannot tell apart: the same HTTP status and error, and a
    trace of the same shape and status."""

    def seen(entry: Mapping[str, Any]) -> tuple[Any, ...]:
        row = outcome(entry)
        spans = [(s.get("depth"), s.get("name"), s.get("status")) for s in entry.get("spans") or []]
        return row["status"], row["error_type"], spans

    return seen(a) == seen(b)


def _gone_note(result: Result) -> tuple[str, ...]:
    """Act 5 against act 4, only from what both observed (Smf-2): the same answer and
    trace, different provider counts; without act 4 or with another signature, the
    numbers without the conclusion."""
    if "gateway_gone" not in result:
        return ()
    gone = result["gateway_gone"] or {}
    row = outcome(gone)
    seen = (
        f"Акт 5: HTTP {fr.text(row['status'])}, {fr.text(row['error_type'])}, span "
        f"{row['spans']} (с ERROR {row['errors']}), вызовов провайдера "
        f"{fr.text(row['provider_calls'])}"
    )
    down = result.get("gateway_down")
    if down is not None:
        calls = (outcome(down)["provider_calls"], row["provider_calls"])
        if (
            _same_signature(down, gone)
            and row["spans"]
            and all(isinstance(c, int) for c in calls)
            and calls[0] != calls[1]
        ):
            return (
                seen + f" — ответ и trace те же, что в акте 4, а вызовов провайдера "
                f"{calls[0]} и {calls[1]}: различает их только счётчик провайдера.",
            )
    return (seen + ".",)


def _garbage_note(result: Result) -> tuple[str, ...]:
    """Act 6's takeaway, only from what it observed (Smf-3): the provider answered 200,
    the gateway's spans are not red and only the app's spans are."""
    if "garbage" not in result:
        return ()
    entry = result["garbage"] or {}
    row = outcome(entry)
    spans = entry.get("spans") or []
    gateway = gateway_spans(spans)
    red = [s.get("name") for s in errors(spans)]
    error = fr.app_error(entry.get("call") or {})
    seen = (
        f"Акт 6: upstream_status {fr.text(error.get('upstream_status'))}, "
        f"вызовов провайдера {fr.text(row['provider_calls'])}, span шлюза "
        f"{len(gateway)} (с ERROR {len(errors(gateway))}), с ERROR: {', '.join(red) or 'нет'}"
    )
    if (
        error.get("upstream_status") == 200
        and isinstance(row["provider_calls"], int)
        and row["provider_calls"] > 0
        and gateway
        and not errors(gateway)
        and red
        and not set(red) & {"llm.chat", *GATEWAY_SPANS}
    ):
        return (
            seen + " — провайдер и шлюз ответили 200 и зелёные, красное только приложение: "
            "сломан ответ модели, а не доступность.",
        )
    return (seen + ".",)


def _limit_note(result: Result) -> tuple[str, ...]:
    """Act 7's takeaway, only from what it observed (Smf-4): the gateway answered 429
    with red spans of its own and no provider call."""
    if "limit" not in result:
        return ()
    entry = result["limit"] or {}
    row = outcome(entry)
    spans = entry.get("spans") or []
    gateway = gateway_spans(spans)
    error = fr.app_error(entry.get("call") or {})
    seen = (
        f"Акт 7: upstream_status {fr.text(error.get('upstream_status'))}, вызовов "
        f"провайдера {fr.text(row['provider_calls'])}, span шлюза {len(gateway)} (с ERROR "
        f"{len(errors(gateway))})"
    )
    if (
        error.get("upstream_status") == LIMIT_STATUS
        and row["provider_calls"] == 0
        and gateway
        and len(errors(gateway)) == len(gateway)
    ):
        return (seen + f" — {LIMIT_STATUS} вернул сам шлюз, до провайдера запрос не дошёл.",)
    return (seen + ".",)


def links(base: dict[str, str]) -> list[tuple[str, str]]:
    return [
        ("Phoenix, проект support-assistant: семь trace по ссылкам выше", base["phoenix"]),
        (
            "Логи приложения: строки request со status 200, 502 и 500, "
            "workflow_config_error в акте 3",
            "make logs-app",
        ),
        (
            "Admin UI → Logs: есть ли запись о вызове акта 4 (сравните со счётчиком mock)",
            f"{base['gateway']}/ui",
        ),
        (
            "Admin UI → Virtual Keys: у ключа alpha-app снова rpm_limit "
            f"{LIMITED_KEY.rpm_limit} после акта 7",
            f"{base['gateway']}/ui",
        ),
    ]


# --- frames -----------------------------------------------------------------------------


def frames(act: Result) -> list[fr.Frame]:
    k = act.get("act")
    if k == 1:
        return _frames_dependency(act["dependency"])
    if k == 2:
        return _frames_app_failure(act["app_failure"])
    if k == 3:
        return _frames_gateway_down(act["gateway_down"])
    if k == 4:
        return _frames_gateway_gone(act["gateway_gone"])
    if k == 5:
        return _frames_garbage(act["garbage"])
    if k == 6:
        return _frames_limit(act["limit"])
    return _frames_ok(act["ok"])


def _trace_frames(entry: Mapping[str, Any], wait: str, caption: str, kind: str) -> list[fr.Frame]:
    """The wait for the trace and what the trace shows: spans, red spans, gateway spans."""
    spans = entry.get("spans") or []
    row = outcome(entry)
    if not spans:
        return [
            fr.frame(
                "Trace в Phoenix не найден",
                nodes={"phoenix": "err"},
                badges={"phoenix": ("span: 0", "err")},
            )
        ]
    lit = ["app_phoenix", "gw_phoenix"] if row["gateway"] else ["app_phoenix"]
    return [
        fr.wait_step(
            wait,
            why="приложение и шлюз отправляют span в Phoenix пакетами, поиск trace повторяется",
            nodes={"phoenix": "active"},
        ),
        fr.frame(
            caption,
            packet="app_phoenix",
            lit=lit,
            nodes={"phoenix": "err" if row["errors"] else "ok"},
            badges={"phoenix": (f"ERROR {row['errors']}/{row['spans']}", kind)},
            cards=[
                ("span в trace", row["spans"], ""),
                ("span с ERROR", row["errors"], kind),
                ("span шлюза", "да" if row["gateway"] else "нет", ""),
            ],
        ),
    ]


def _under_steps(spans: Sequence[Mapping[str, Any]]) -> dict[str, list[Mapping[str, Any]]]:
    """Each workflow step of a trace (a span at depth 1, in tree order) with its own span
    first and the spans under it after."""
    steps: dict[str, list[Mapping[str, Any]]] = {}
    current: list[Mapping[str, Any]] | None = None
    for span in spans:
        if span.get("depth") == 1:
            current = steps.setdefault(str(span.get("name")), [])
            current.append(span)
        elif current is not None and (span.get("depth") or 0) > 1:
            current.append(span)
    return steps


def _observed_steps(entry: Mapping[str, Any]) -> list[tuple[str, bool, bool]]:
    """The workflow steps act 1 actually took, read from its trace (spec.md §8.1:
    frames from the real result): (step, reached the provider, failed) in order. A 200
    with no trace found is the whole workflow (the app answers 200 only after respond);
    a failure with no trace shows no step, since nothing says how far it got."""
    spans = entry.get("spans") or []
    if not spans:
        ok = (entry.get("call") or {}).get("status") == 200
        return [(name, name != "load_context", False) for name in STEP_NAMES] if ok else []
    out = []
    for name, under in _under_steps(spans).items():
        if name not in STEP_NAMES:
            continue
        names = {s.get("name") for s in under}
        failed = any(s.get("status") == "ERROR" for s in under)
        out.append((name, "litellm_request" in names, failed))
    return out


def _frames_ok(entry: Mapping[str, Any]) -> list[fr.Frame]:
    """Act 1 as it happened: the hops are the steps its trace shows, the provider hop
    only where a gateway call reached it, a red return where a step failed; the
    provider's badge is the mock's counter (none when it was not called)."""
    call = entry.get("call") or {}
    status = call.get("status")
    error = fr.app_error(call)
    mock = entry.get("mock") or {}
    deployment = (
        "backup"
        if not fr.counted(mock, "primary")[0] and fr.counted(mock, "backup")[0]
        else "primary"
    )
    requests, injected = fr.counted(mock, deployment)
    edge = fr.DEPLOYMENT_EDGE[deployment]
    calls = fr.workflow_calls(entry.get("spans") or [])

    def model(step: str) -> str:
        return fr.text(((calls.get(step) or {}).get("call") or {}).get("model"))

    path: list[fr.Hop] = [("send", "client_app", False)]
    captions = {"send": f"Сотрудник отправляет обращение {TICKET}: workflow {MODE}"}
    extra: dict[str, dict[str, Any]] = {}
    stopped: str | None = None
    observed = _observed_steps(entry)
    provider_steps = [name for name, provider, _ in observed if provider]
    for name, provider, failed in observed:
        if name == "load_context":
            path.append(("context", None, False))
            captions["context"] = "Приложение загружает контекст клиента, без шлюза"
            if failed:
                extra["context"] = {"nodes": {"app": "err"}}
                stopped = name
            continue
        path.append((f"{name}_gateway", "app_gw", False))
        captions[f"{name}_gateway"] = f"Шаг {name}: приложение идёт в шлюз, модель {model(name)}"
        if provider:
            path += [(f"{name}_call", edge, False), (f"{name}_answer", edge, True)]
            captions[f"{name}_call"] = f"Шлюз отправляет {name} на {deployment}"
            captions[f"{name}_answer"] = (
                f"{deployment.capitalize()} отвечает со сбоем"
                if failed
                else f"{deployment.capitalize()} отвечает"
            )
            answer: dict[str, Any] = {"err": [edge]} if failed else {}
            if name == provider_steps[-1]:
                badge = fr.counter_badge(mock, deployment)
                captions[f"{name}_answer"] += (
                    f": {fr.calls(requests)} за запрос, сбоев {fr.text(injected)}"
                )
                if badge:
                    answer["badges"] = {deployment: badge}
                answer["cards"] = [("вызовов провайдера", requests, "")]
            if answer:
                extra[f"{name}_answer"] = answer
        path.append((f"{name}_app", "app_gw", True))
        if failed:
            captions[f"{name}_app"] = f"Шлюз возвращает приложению ошибку {name}" + (
                "" if provider else " — до провайдера запрос не дошёл"
            )
            extra[f"{name}_app"] = {"err": ["app_gw"], "nodes": {"gw": "err"}}
            stopped = name
            break
        captions[f"{name}_app"] = (
            "Шлюз возвращает ответ приложению"
            if name == "respond"
            else f"Шлюз возвращает результат {name} приложению"
        )
    path.append(("employee", "client_app", True))
    captions["employee"] = f"Сотрудник получает ответ (HTTP {fr.text(status)})"
    if status != 200:
        captions["employee"] = (
            f"Сотрудник получает HTTP {fr.text(status)} {fr.text(error.get('type'))}"
            + (f": приложение остановилось на шаге {stopped}" if stopped else "")
        )
    extra["employee"] = {
        **({"err": ["client_app"]} if status != 200 else {}),
        "cards": [("HTTP сотруднику", status, fr.http_kind(status))],
    }
    out = fr.request(
        path,
        captions,
        view=fr.app_view(call, TICKET, trace_url=entry.get("trace_url")),
        status=status,
        extra=extra,
    )
    row = outcome(entry)
    healthy = status == 200 and not row["errors"]
    return out + _trace_frames(
        entry,
        ACTS[0].wait,
        f"Trace в Phoenix: {row['spans']} span — корень, три шага, llm.chat и span шлюза; "
        f"с ERROR: {row['errors']}. Так выглядит здоровый запрос"
        if healthy
        else f"Trace в Phoenix: {row['spans']} span, с ERROR {row['errors']} — "
        "запрос не прошёл как обычно, trace показывает, где он остановился",
        "ok" if healthy else "err",
    )


def _frames_dependency(entry: Mapping[str, Any]) -> list[fr.Frame]:
    call = entry.get("call") or {}
    status = call.get("status")
    error = fr.app_error(call)
    upstream = error.get("upstream_status")
    mode = entry.get("mode") or {}
    requests, injected = fr.counted(entry.get("mock") or {}, "primary")
    n = requests if isinstance(requests, int) and requests >= 0 else 0
    failing = f"{fr.text(mode.get('status'))} · {fr.text(mode.get('model'))}"
    out = [
        fr.frame(
            f"Имитация сбоя провайдера: mock-провайдер отвечает {fr.text(mode.get('status'))} "
            f"на primary только для {fr.text(mode.get('model'))} — модели шага classify",
            nodes={"primary": "err"},
            badges={"primary": (failing, "err")},
        )
    ]
    path: list[fr.Hop] = [("send", "client_app", False), ("classify_gateway", "app_gw", False)]
    captions = {
        "send": f"Сотрудник отправляет то же обращение {TICKET}: workflow {MODE}",
        "classify_gateway": f"Шаг classify: приложение идёт в шлюз, модель {CLASSIFY_MODEL}",
    }
    extra: dict[str, dict[str, Any]] = {
        "send": {"nodes": {"primary": "err"}, "badges": {"primary": (failing, "err")}},
    }
    # Each try is its own call out and its own failed return; tries beyond TRIES share
    # the last step, whose caption and badge give their count.
    shown = min(n, TRIES)
    for i in range(1, shown + 1):
        which = f"{i}–{n}" if i == shown and n > shown else str(i)
        path += [(f"try{i}", "gw_primary", False), (f"fail{i}", "gw_primary", True)]
        captions[f"try{i}"] = (
            f"Шлюз отправляет classify на primary: попытка {which} из {n}"
            if i == 1
            else f"Шлюз повторяет вызов: попытка {which} из {n}"
        )
        captions[f"fail{i}"] = (
            f"Primary отвечает {fr.text(mode.get('status'))} (попытка {which} из {n})"
        )
        extra[f"fail{i}"] = {
            "err": ["gw_primary"],
            "nodes": {"primary": "err"},
            "badges": {"primary": (f"сбой {which}/{n}", "err")},
            "cards": [("попыток к провайдеру", f"{which} из {n}", "err")],
        }
    path += [("refused", "app_gw", True), ("employee", "client_app", True)]
    captions["refused"] = (
        f"Шлюз исчерпал попытки ({fr.calls(n)}, сбоев {fr.text(injected)}) и возвращает "
        f"приложению {fr.text(upstream)}"
    )
    captions["employee"] = (
        f"Приложение не идёт дальше classify: load_context и respond не начинаются. "
        f"Сотрудник получает HTTP {fr.text(status)} {fr.text(error.get('type'))} "
        f"(upstream_status {fr.text(upstream)})"
    )
    extra["refused"] = {
        "err": ["app_gw"],
        "nodes": {"gw": "err"},
        "badges": {"gw": (f"{fr.text(upstream)} · {fr.calls(n)}", "err")},
    }
    extra["employee"] = {
        "err": ["client_app"],
        "cards": [("HTTP сотруднику", status, fr.http_kind(status))],
    }
    view = fr.app_view(call, TICKET, trace_url=entry.get("trace_url"))
    out += fr.request(path, captions, view=view, status=status, extra=extra)
    row = outcome(entry)
    spans = entry.get("spans") or []
    llm = next((s for s in spans if s.get("name") == "llm.chat"), {})
    upstream_span = llm.get("upstream_status")
    tries = sum(s.get("name") == GATEWAY_SPANS[1] for s in spans)
    # The diagnosis only when the trace has its shape (spec.md §8.1, invariant 3): red
    # gateway spans and the upstream status on llm.chat, the app's 502 upstream_error.
    if (
        (status, error.get("type")) == (502, "upstream_error")
        and upstream_span is not None
        and llm.get("status") == "ERROR"
        and gateway_spans(spans)
        and all(s.get("status") == "ERROR" for s in gateway_spans(spans))
    ):
        caption = (
            f"Trace в Phoenix: {row['spans']} span, с ERROR {row['errors']} — от корня через "
            f"classify и llm.chat (upstream_status {fr.text(upstream_span)}) до span шлюза"
        )
        if n == TRIES and tries == 1:
            caption += f". {TRIES} попытки — один span litellm_request"
        caption += ". Виновата зависимость"
    else:
        caption = _observed_trace(row, spans)
    return out + _trace_frames(entry, ACTS[1].wait, caption, "err" if row["errors"] else "ok")


def _observed_trace(row: Mapping[str, Any], spans: Sequence[Mapping[str, Any]]) -> str:
    """What a trace shows when it lacks the shape the act teaches: no diagnosis, the
    counts and the attributes that would decide it."""
    gateway = gateway_spans(spans)
    llm = next((s for s in spans if s.get("name") == "llm.chat"), None)
    return (
        f"Trace в Phoenix: {row['spans']} span, с ERROR {row['errors']}; span шлюза: "
        f"{len(gateway)} (с ERROR {len(errors(gateway))}); llm.chat: "
        + (
            "нет"
            if llm is None
            else f"{fr.text(llm.get('status'))}, upstream_status "
            f"{fr.text(llm.get('upstream_status'))}"
        )
        + ". Это не та картина, которую показывает акт: откройте trace по ссылке"
    )


def _frames_app_failure(entry: Mapping[str, Any]) -> list[fr.Frame]:
    call = entry.get("call") or {}
    status = call.get("status")
    error = fr.app_error(call)
    calls = _provider_calls(entry)
    broken = {"nodes": {"app": "err"}, "badges": {"app": ("конфиг сломан", "err")}}
    out = [
        fr.frame(
            "Провайдер в порядке. Файл config/app-workflows.yaml перезаписан невалидным YAML — "
            "настоящая ошибка конфигурации, не имитация",
            **broken,
        )
    ]
    out += fr.request(
        [("send", "client_app", False), ("config", None, False), ("employee", "client_app", True)],
        {
            "send": f"Сотрудник отправляет то же обращение {TICKET}: workflow {MODE}",
            "config": "Приложение читает файл конфигурации workflow — YAML не разбирается; "
            "до шлюза запрос не доходит",
            "employee": f"Сотрудник получает HTTP {fr.text(status)} "
            f"{fr.text(error.get('type'))}; вызовов провайдера: {fr.text(calls)}",
        },
        view=fr.app_view(call, TICKET, trace_url=entry.get("trace_url")),
        status=status,
        extra={
            "send": broken,
            "config": broken,
            "employee": {
                "err": ["client_app"],
                "cards": [
                    ("HTTP сотруднику", status, fr.http_kind(status)),
                    ("вызовов провайдера", calls, ""),
                ],
            },
        },
    )
    restored = entry.get("restored")
    out.append(
        fr.frame(
            "Файл config/app-workflows.yaml восстановлен сразу после запроса"
            if restored
            else "Файл config/app-workflows.yaml НЕ восстановлен: make reset",
            nodes={"app": "ok" if restored else "err"},
            badges={
                "app": (
                    "файл восстановлен" if restored else "файл сломан",
                    "ok" if restored else "err",
                )
            },
        )
    )
    row = outcome(entry)
    spans = entry.get("spans") or []
    # The diagnosis only when the trace has its shape (spec.md §8.1, invariant 3): the
    # app's 500 and a lone red root, no step and no gateway span.
    if status == 500 and shape(spans) == [(0, f"POST {PATH}")] and row["errors"] == 1:
        caption = (
            f"Trace в Phoenix: {row['spans']} span, с ERROR {row['errors']} — один красный "
            "корень, ни шагов, ни шлюза. Виновато приложение"
        )
    else:
        caption = _observed_trace(row, spans)
    return out + _trace_frames(entry, ACTS[2].wait, caption, "err" if row["errors"] else "ok")


def _lost(entry: Mapping[str, Any]) -> bool:
    """Act 4 shows a lost connection (§8.1): the gateway killed and the app's 502
    upstream_error with a connection error and no upstream status. Only then do the
    frames and the output say the connection broke and the request was never finished."""
    call = entry.get("call") or {}
    error = fr.app_error(call)
    return (
        entry.get("killed") is True
        and call.get("status") == 502
        and error.get("type") == "upstream_error"
        and error.get("upstream_type") == DOWN_TYPE
        and error.get("upstream_status") is None
    )


def _frames_gateway_down(entry: Mapping[str, Any]) -> list[fr.Frame]:
    """Act 4 as recorded (spec.md §8.1): the delay on the mock, the request out to the
    primary as far as the mock counted it, the gateway killed (its node off), the broken
    connections back to the app and the employee's 502; after the answer (rule 5) the
    gateway started again, its logs and the trace."""
    call = entry.get("call") or {}
    status = call.get("status")
    error = fr.app_error(call)
    mode = entry.get("mode") or {}
    timing = entry.get("timing") or {}
    mock = entry.get("mock") or {}
    requests, _injected = fr.counted(mock, "primary")
    reached = isinstance(requests, int) and requests > 0
    killed = entry.get("killed") is True
    delay = f"задержка {fr.seconds(mode.get('latency_ms'))}"
    slow = {"badges": {"primary": (delay, "warn")}}
    down = {"nodes": {"gw": "off"}, "badges": {"gw": ("убит", "err")}}
    out = [
        fr.frame(
            f"Единственное дополнительное условие: mock-провайдер отвечает "
            f"{fr.text(mode.get('model'))} с задержкой {fr.text(mode.get('latency_ms'))} мс — "
            "чтобы шлюз успел упасть, пока запрос у провайдера. Сам шлюз будет убит "
            "по-настоящему",
            **slow,
        )
    ]
    path: list[fr.Hop] = [("send", "client_app", False), ("classify_gateway", "app_gw", False)]
    captions = {
        "send": f"Сотрудник отправляет то же обращение {TICKET}: workflow {MODE}",
        "classify_gateway": f"Шаг classify: приложение идёт в шлюз, модель {CLASSIFY_MODEL}",
    }
    extra: dict[str, dict[str, Any]] = {"send": dict(slow), "classify_gateway": dict(slow)}
    if reached:
        path.append(("call", "gw_primary", False))
        captions["call"] = (
            f"Шлюз отправляет classify на primary; mock засчитал запрос через "
            f"{fr.text(timing.get('arrived_ms'))} мс ({fr.calls(requests)}) и держит ответ "
            f"{fr.text(mode.get('latency_ms'))} мс"
        )
        extra["call"] = {
            "badges": {"primary": (f"{delay} · {fr.calls(requests)}", "warn")},
            "cards": [("вызовов провайдера", requests, "")],
        }
        if killed:
            path.append(("killed", "gw_primary", True))
            captions["killed"] = (
                f"Контейнер шлюза убит (docker compose kill, запущен через "
                f"{fr.text(timing.get('kill_ms'))} мс после отправки): соединение с primary "
                "оборвано, ответ провайдера принять некому"
            )
            extra["killed"] = {"err": ["gw_primary"], **down}
        else:
            # Not killed: the gateway stayed up and took the provider's answer back.
            path.append(("answer", "gw_primary", True))
            captions["answer"] = "Шлюз не убит: ответ primary возвращается в шлюз" + (
                " (ответ пришёл раньше, чем шлюз успели убить)" if entry.get("kill_missed") else ""
            )
    path += [("app", "app_gw", True), ("employee", "client_app", True)]
    upstream_type = error.get("upstream_type")
    answered = fr.text(timing.get("answered_ms"))
    lost = _lost(entry)
    if lost:
        captions["app"] = (
            f"Приложение теряет соединение со шлюзом: ответа нет вообще "
            f"({fr.text(upstream_type)}, upstream_status {fr.text(error.get('upstream_status'))})"
        )
        extra["app"] = {"err": ["app_gw"], **down}
        captions["employee"] = (
            f"Сотрудник получает HTTP {fr.text(status)} {fr.text(error.get('type'))} через "
            f"{answered} мс: приложение остановилось на шаге classify"
        )
    else:
        got = (
            f"ошибку {fr.text(error.get('type'))} (upstream_type {fr.text(upstream_type)}, "
            f"upstream_status {fr.text(error.get('upstream_status'))})"
            if error
            else "ответ без ошибки"
        )
        captions["app"] = f"Приложение получает от шлюза {got}"
        extra["app"] = dict(down) if killed else {}
        if entry.get("kill_missed"):
            why = "ответ пришёл раньше, чем шлюз успели убить: kill не запускали"
        elif not killed:
            why = "запрос не дошёл до mock вовремя: шлюз не убивали"
        else:
            why = "шлюз убит, но ответ не похож на обрыв соединения"
        captions["employee"] = (
            f"Сотрудник получает HTTP {fr.text(status)} через {answered} мс; {why}"
        )
    extra["employee"] = {
        **({"err": ["client_app"]} if status != 200 else {}),
        **(down if killed else {}),
        "cards": [("HTTP сотруднику", status, fr.http_kind(status))],
    }
    view = fr.app_view(call, TICKET, trace_url=entry.get("trace_url"))
    out += fr.request(path, captions, view=view, status=status, extra=extra)

    gateway = entry.get("gateway") or {}
    ready_s = gateway.get("ready_s")
    out.append(
        fr.wait_step(
            ACTS[3].wait,
            why="docker compose start, затем опрос /health/readiness",
            nodes={"gw": "active"},
        )
    )
    if gateway.get("ready"):
        out.append(
            fr.frame(
                "Шлюз снова работает"
                + (f": готов через {fr.text(ready_s)} с после запуска" if ready_s else "")
                + "; mock снова в режиме "
                + fr.text((entry.get("mock_after") or {}).get("mode")),
                nodes={"gw": "ok"},
                badges={"gw": (f"готов · {fr.text(ready_s)} с", "ok")},
                cards=[("шлюз готов через, с", ready_s, "ok")],
            )
        )
    else:
        out.append(
            fr.frame(
                "Шлюз НЕ готов после запуска: make reset",
                nodes={"gw": "err"},
                badges={"gw": ("не готов", "err")},
            )
        )

    log = entry.get("gateway_log") or {}
    records = log.get("records")
    calls = _provider_calls(entry)
    caption = (
        f"Admin UI → Logs (spend logs шлюза в PostgreSQL): записей с request ID этого запроса "
        f"— {fr.text(records)} (ждали до {fr.text(log.get('waited_s'))} с)"
    )
    if records == 0 and isinstance(calls, int) and calls > 0 and lost:
        caption += f". Провайдер получил {fr.calls(calls)}; {UNRECORDED}. {EARLIER_LOST}"
    out.append(
        fr.frame(
            caption,
            nodes={"pg": "err" if records == 0 else "ok"},
            badges={"pg": (f"записей: {fr.text(records)}", "err" if records == 0 else "ok")},
            cards=[("записей в логах шлюза", records, "err" if records == 0 else "")],
        )
    )

    row = outcome(entry)
    spans = entry.get("spans") or []
    llm = next((s for s in spans if s.get("name") == "llm.chat"), {})
    # The diagnosis only when the trace has the shape of act 4 (spec.md §8.1, invariant
    # 3): the root, classify and llm.chat all red, llm.chat a connection error with no
    # upstream status, and no gateway span.
    if (
        killed
        and shape(spans) == DOWN_SHAPE
        and row["errors"] == len(DOWN_SHAPE)
        and llm.get("upstream_type") == DOWN_TYPE
        and not llm.get("upstream_status")
    ):
        caption = (
            f"Trace в Phoenix: {row['spans']} span, с ERROR {row['errors']} — корень, classify "
            f"и llm.chat ({DOWN_TYPE}); span шлюза нет: шлюз умер, не отправив свои span. "
            "Пропал сам шлюз"
        )
    else:
        caption = _observed_trace(row, spans)
    return out + _trace_frames(entry, _SETTINGS["wait"], caption, "err" if row["errors"] else "ok")


def _employee(call: Mapping[str, Any], calls: Any, why: str = "") -> tuple[str, dict[str, Any]]:
    """The employee's hop of acts 5–7: the status and error type as received, the provider
    calls as the mock counted them."""
    status = call.get("status")
    error = fr.app_error(call)
    caption = (
        f"Сотрудник получает HTTP {fr.text(status)} {fr.text(error.get('type'))}"
        if error
        else f"Сотрудник получает HTTP {fr.text(status)}"
    ) + f"; вызовов провайдера: {fr.text(calls)}{why}"
    return caption, {
        **({"err": ["client_app"]} if status != 200 else {}),
        "cards": [
            ("HTTP сотруднику", status, fr.http_kind(status)),
            ("вызовов провайдера", calls, ""),
        ],
    }


def _frames_gateway_gone(entry: Mapping[str, Any]) -> list[fr.Frame]:
    """Act 5 as recorded (Smf-2, §8.1): the gateway killed before the request (its node
    off), the app's call that finds nobody, the employee's answer and the provider's
    counter; after the answer the gateway started again, and the trace."""
    call = entry.get("call") or {}
    status = call.get("status")
    error = fr.app_error(call)
    killed = entry.get("killed") is True
    calls = _provider_calls(entry)
    # The gateway is drawn off only as far as both facts were observed: the kill ran and
    # readiness then did not answer (§8.1); the caption says the same.
    off = killed and entry.get("down") is True
    down = {"nodes": {"gw": "off"}, "badges": {"gw": ("убит", "err")}} if off else {}
    if off:
        first = (
            "Контейнер шлюза убит до запроса (docker compose kill) — по-настоящему; на "
            "/health/readiness не отвечает"
        )
        look: dict[str, Any] = down
    elif killed:
        first = (
            "Контейнер шлюза убит (docker compose kill), но /health/readiness ОТВЕЧАЕТ: "
            "шлюз не лежит"
        )
        look = {"nodes": {"gw": "err"}, "badges": {"gw": ("kill · отвечает", "warn")}}
    else:
        first = "Шлюз НЕ убит: kill не выполнен"
        look = {"nodes": {"gw": "err"}}
    out = [fr.frame(first, **look)]
    lost = _lost(entry)
    employee, employee_extra = _employee(
        call, calls, ": приложение остановилось на шаге classify" if lost else ""
    )
    out += fr.request(
        [
            ("send", "client_app", False),
            ("classify_gateway", "app_gw", False),
            ("app", "app_gw", True),
            ("employee", "client_app", True),
        ],
        {
            "send": f"Сотрудник отправляет то же обращение {TICKET}: workflow {MODE}",
            "classify_gateway": f"Шаг classify: приложение идёт в шлюз, модель {CLASSIFY_MODEL}",
            "app": (
                f"Шлюза нет: приложение не может соединиться "
                f"({fr.text(error.get('upstream_type'))}, upstream_status "
                f"{fr.text(error.get('upstream_status'))}); до провайдера запрос не дошёл"
                if lost and calls == 0
                else f"Приложение получает от шлюза ошибку {fr.text(error.get('type'))} "
                f"(upstream_type {fr.text(error.get('upstream_type'))}, upstream_status "
                f"{fr.text(error.get('upstream_status'))})"
                if error
                else "Приложение получает от шлюза ответ без ошибки"
            ),
            "employee": employee,
        },
        view=fr.app_view(call, TICKET, trace_url=entry.get("trace_url")),
        status=status,
        extra={
            "send": dict(down),
            "classify_gateway": dict(down),
            "app": {**({"err": ["app_gw"]} if error else {}), **down},
            "employee": {**employee_extra, **down},
        },
    )

    gateway = entry.get("gateway") or {}
    ready_s = gateway.get("ready_s")
    out.append(
        fr.wait_step(
            ACTS[4].wait,
            why="docker compose start, затем опрос /health/readiness",
            nodes={"gw": "active"},
        )
    )
    out.append(
        fr.frame(
            "Шлюз снова работает"
            + (f": готов через {fr.text(ready_s)} с после запуска" if ready_s else ""),
            nodes={"gw": "ok"},
            badges={"gw": (f"готов · {fr.text(ready_s)} с", "ok")},
            cards=[("шлюз готов через, с", ready_s, "ok")],
        )
        if gateway.get("ready")
        else fr.frame(
            "Шлюз НЕ готов после запуска: make reset",
            nodes={"gw": "err"},
            badges={"gw": ("не готов", "err")},
        )
    )

    row = outcome(entry)
    spans = entry.get("spans") or []
    llm = next((s for s in spans if s.get("name") == "llm.chat"), {})
    # The diagnosis only when the trace has act 4's shape (Smf-2, invariant 3).
    if (
        lost
        and shape(spans) == DOWN_SHAPE
        and row["errors"] == len(DOWN_SHAPE)
        and llm.get("upstream_type") == DOWN_TYPE
        and not llm.get("upstream_status")
    ):
        caption = (
            f"Trace в Phoenix: {row['spans']} span, с ERROR {row['errors']} — тот же вид, что "
            f"в акте 4: корень, classify и llm.chat ({DOWN_TYPE}), span шлюза нет. Вызовов "
            f"провайдера: {fr.text(calls)} — это видно только в счётчике mock"
        )
    else:
        caption = _observed_trace(row, spans)
    return out + _trace_frames(entry, _SETTINGS["wait"], caption, "err" if row["errors"] else "ok")


def _frames_garbage(entry: Mapping[str, Any]) -> list[fr.Frame]:
    """Act 6 as recorded (Smf-3, §8.1): the mock's 200 with text instead of JSON on the
    primary, the call out and back through a gateway that sees no failure, the app's
    parse of the answer, the employee's answer, and the trace."""
    call = entry.get("call") or {}
    status = call.get("status")
    error = fr.app_error(call)
    mode = entry.get("mode") or {}
    mock = entry.get("mock") or {}
    requests, _injected = fr.counted(mock, "primary")
    calls = _provider_calls(entry)
    junk = {"badges": {"primary": ("200 · не JSON", "warn")}}
    out = [
        fr.frame(
            f"Имитация: mock-провайдер отвечает {fr.text(mode.get('model'))} на primary кодом "
            f"200, но текстом вместо JSON (режим {fr.text(mode.get('mode'))})",
            **junk,
        )
    ]
    path: list[fr.Hop] = [("send", "client_app", False), ("classify_gateway", "app_gw", False)]
    captions = {
        "send": f"Сотрудник отправляет то же обращение {TICKET}: workflow {MODE}",
        "classify_gateway": f"Шаг classify: приложение идёт в шлюз, модель {CLASSIFY_MODEL}",
    }
    extra: dict[str, dict[str, Any]] = {"send": dict(junk), "classify_gateway": dict(junk)}
    # What came back from upstream as the app saw it (§8.1): its upstream_status, or 200
    # when the app itself answered 200; never the mode the mock was put in.
    upstream = error.get("upstream_status") if error else (200 if status == 200 else None)
    upstream_ok = upstream == 200
    if isinstance(requests, int) and requests > 0:
        path += [("call", "gw_primary", False), ("answer", "gw_primary", True)]
        captions["call"] = "Шлюз отправляет classify на primary"
        if upstream_ok:
            captions["answer"] = (
                f"Primary отвечает 200 — для шлюза это успех ({fr.calls(requests)})"
            )
            extra["answer"] = {"badges": {"primary": (f"200 · {fr.calls(requests)}", "warn")}}
        else:
            captions["answer"] = (
                f"Primary отвечает; upstream_status по ответу приложения "
                f"{fr.text(upstream)} ({fr.calls(requests)})"
            )
            extra["answer"] = {
                "err": ["gw_primary"],
                "badges": {"primary": (f"{fr.text(upstream)} · {fr.calls(requests)}", "err")},
            }
        extra["answer"]["cards"] = [("вызовов провайдера", requests, "")]
    path.append(("app", "app_gw", True))
    if upstream_ok:
        captions["app"] = "Шлюз возвращает ответ модели приложению как успешный"
        extra["app"] = {"nodes": {"gw": "ok"}}
    elif upstream is None:
        # No upstream status at all (e.g. connection_error): no answer came back, so
        # there is no status to name (§8.1).
        captions["app"] = (
            "Ответа от шлюза не пришло: upstream_status нет, upstream_type "
            f"{fr.text(error.get('upstream_type') if error else None)}"
        )
        extra["app"] = {"err": ["app_gw"], "nodes": {"gw": "err"}}
    else:
        captions["app"] = (
            f"Шлюз возвращает приложению ошибку: upstream_status {fr.text(upstream)}, "
            f"upstream_type {fr.text(error.get('upstream_type'))}"
        )
        extra["app"] = {"err": ["app_gw"], "nodes": {"gw": "err"}}
    parsed = (
        status == 502
        and error.get("upstream_status") == 200
        and error.get("upstream_type") == GARBAGE_TYPE
    )
    if parsed:
        path.append(("parse", None, False))
        captions["parse"] = (
            "Приложение разбирает ответ classify как JSON — не получается: ошибка "
            f"{GARBAGE_TYPE} при upstream_status 200"
        )
        extra["parse"] = {"nodes": {"app": "err"}, "badges": {"app": (GARBAGE_TYPE, "err")}}
    path.append(("employee", "client_app", True))
    employee, extra["employee"] = _employee(
        call, calls, ": приложение остановилось на шаге classify" if parsed else ""
    )
    captions["employee"] = employee
    out += fr.request(
        path,
        captions,
        view=fr.app_view(call, TICKET, trace_url=entry.get("trace_url")),
        status=status,
        extra=extra,
    )

    row = outcome(entry)
    spans = entry.get("spans") or []
    by_name = {s.get("name"): s for s in spans}
    green = [by_name.get("llm.chat") or {}, *gateway_spans(spans)]
    red = {s.get("name") for s in errors(spans)}
    # The diagnosis only when the trace has its shape (Smf-3, invariant 3): the root and
    # classify red, llm.chat and the gateway's spans not.
    if (
        parsed
        and isinstance(requests, int)
        and requests > 0
        and shape(spans) == DEPENDENCY_SHAPE
        and red == {f"POST {PATH}", "classify"}
        and all(s.get("status") not in (None, "ERROR") for s in green)
    ):
        caption = (
            f"Trace в Phoenix: {row['spans']} span, с ERROR {row['errors']} — корень и classify "
            f"({GARBAGE_TYPE}); llm.chat без ошибки, span шлюза OK. Шлюз и провайдер "
            "доступны, сломан формат ответа модели"
        )
    else:
        caption = _observed_trace(row, spans)
    return out + _trace_frames(entry, _SETTINGS["wait"], caption, "err" if row["errors"] else "ok")


def _frames_limit(entry: Mapping[str, Any]) -> list[fr.Frame]:
    """Act 7 as recorded (Smf-4, §8.1): the key's rpm limit lowered in the gateway, the
    gateway's own refusal with the provider not called, the employee's answer; then the
    limit put back on the same key, and the trace."""
    call = entry.get("call") or {}
    status = call.get("status")
    error = fr.app_error(call)
    lowered = entry.get("key_lowered") or {}
    after = entry.get("key_after") or {}
    calls = _provider_calls(entry)
    limited = {"badges": {"gw": (f"rpm_limit {fr.text(lowered.get('rpm_limit'))}", "warn")}}
    out = [
        fr.frame(
            f"Лимит ключа alpha-app снижен через /key/update (HTTP "
            f"{fr.text((entry.get('set') or {}).get('status'))}): rpm_limit "
            f"{fr.text(lowered.get('rpm_limit'))} в минуту — настоящая настройка шлюза, не "
            "имитация",
            **limited,
        )
    ]
    refused = (
        status == 502
        and error.get("upstream_status") == LIMIT_STATUS
        and error.get("upstream_type") == LIMIT_TYPE
        and calls == 0
    )
    path: list[fr.Hop] = [("send", "client_app", False), ("classify_gateway", "app_gw", False)]
    captions = {
        "send": f"Сотрудник отправляет то же обращение {TICKET}: workflow {MODE}",
        "classify_gateway": f"Шаг classify: приложение идёт в шлюз, модель {CLASSIFY_MODEL}",
    }
    extra: dict[str, dict[str, Any]] = {"send": dict(limited), "classify_gateway": dict(limited)}
    if refused:
        path.append(("refused", "app_gw", True))
        captions["refused"] = (
            f"Шлюз сам отвечает {LIMIT_STATUS}: лимит ключа исчерпан, к провайдеру не обращался"
        )
        extra["refused"] = {
            "err": ["app_gw"],
            "nodes": {"gw": "err"},
            "badges": {"gw": (f"{LIMIT_STATUS} · лимит", "err")},
        }
    else:
        # Not the refusal the act teaches: the hops as observed (§8.1), the provider's
        # only where the mock counted a call.
        mock = entry.get("mock") or {}
        deployment = (
            "backup"
            if not fr.counted(mock, "primary")[0] and fr.counted(mock, "backup")[0]
            else "primary"
        )
        requests, injected = fr.counted(mock, deployment)
        if isinstance(requests, int) and requests > 0:
            edge = fr.DEPLOYMENT_EDGE[deployment]
            path += [("call", edge, False), ("answer", edge, True)]
            captions["call"] = f"Шлюз пропускает запрос: classify уходит на {deployment}"
            captions["answer"] = (
                f"{deployment.capitalize()} отвечает: {fr.calls(requests)}, сбоев "
                f"{fr.text(injected)}"
            )
            extra["answer"] = {
                **({"err": [edge]} if injected else {}),
                "cards": [("вызовов провайдера", requests, "")],
            }
        path.append(("app", "app_gw", True))
        captions["app"] = (
            f"Шлюз возвращает приложению ошибку: upstream_status "
            f"{fr.text(error.get('upstream_status'))}, upstream_type "
            f"{fr.text(error.get('upstream_type'))}"
            if error
            else "Шлюз возвращает ответ приложению"
        )
        extra["app"] = (
            {"err": ["app_gw"], "nodes": {"gw": "err"}} if error else {"nodes": {"gw": "ok"}}
        )
    path.append(("employee", "client_app", True))
    captions["employee"], extra["employee"] = _employee(call, calls)
    out += fr.request(
        path,
        captions,
        view=fr.app_view(call, TICKET, trace_url=entry.get("trace_url")),
        status=status,
        extra=extra,
    )
    back = limit_restored(entry)
    out.append(
        fr.frame(
            f"Лимит возвращён: rpm_limit {fr.text(after.get('rpm_limit'))}, ключ тот же"
            if back
            else f"Лимит НЕ возвращён (rpm_limit {fr.text(after.get('rpm_limit'))}, ключ тот "
            f"же: {fr.text(after.get('same_key'))}): make reset",
            nodes={"gw": "ok" if back else "err"},
            badges={
                "gw": (f"rpm_limit {fr.text(after.get('rpm_limit'))}", "ok" if back else "err")
            },
        )
    )

    row = outcome(entry)
    spans = entry.get("spans") or []
    llm = next((s for s in spans if s.get("name") == "llm.chat"), {})
    pairs = gateway_pairs(spans)
    # The diagnosis only when the trace has its shape (Smf-4, invariant 3): every span
    # red, the gateway's spans in pairs, llm.chat with the 429.
    if (
        refused
        and shape(spans)[: len(DOWN_SHAPE)] == DOWN_SHAPE
        and pairs
        and row["errors"] == row["spans"]
        and llm.get("upstream_status") == LIMIT_STATUS
    ):
        caption = (
            f"Trace в Phoenix: {row['spans']} span, все с ERROR — корень, classify, llm.chat "
            f"(upstream_status {LIMIT_STATUS}) и span шлюза: пар litellm_proxy_request → "
            f"litellm_request {pairs}. Отказал сам шлюз, провайдер не вызывался"
        )
    else:
        caption = _observed_trace(row, spans)
    return out + _trace_frames(entry, _SETTINGS["wait"], caption, "err" if row["errors"] else "ok")
