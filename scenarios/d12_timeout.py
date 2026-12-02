"""D12 timeout: the gateway cuts a hanging provider call short (spec.md §8.2, §6.4, §11
T10, T23; program, session 2, "Таймауты и ограниченные повторные попытки").

Act 1: the mock's primary holds every call of `support-fast` for 30 s without answering
(`timeout` mode for that model only; `support-fast` has no fallback group). One
`/analyze` request on `support-fast` goes through the app. The gateway gives each call
5 s, retries twice and then answers 408; the app returns 502 `upstream_error`. The
result holds the app's answer, the measured time and the mock's counters, so `check`
can state the bound: at most 1 + 2 calls, well below the mock's hold and the app's own
50 s client timeout. The mock is reset after the act whatever happens.

Act 2: the same request with the mock answering normally returns 200 in well under a
second.
"""

from __future__ import annotations

import time
from collections.abc import Mapping
from typing import Any

from scenarios import common, stand
from scenarios import frames as fr
from scenarios.common import Failure, Result

ID = "D12"
TITLE = "Таймаут: шлюз обрывает зависший вызов"
MODEL = "support-fast"
TICKET = "T-05"
CLIENT = "alpha"
# How long the mock holds a call in timeout mode: far beyond the gateway's bound.
HOLD_MS = 30_000
# The app's client timeout (spec.md §7.1): the gateway must answer before it.
APP_TIMEOUT_S = 50
TRIES = 1 + stand.RETRIES
# The gateway's status for a call it cut short (LiteLLM's Timeout, observed on 1.108.5).
TIMEOUT_STATUS = 408
# A normal answer of the mock comes back in milliseconds.
NORMAL_MAX_MS = 1000
GOAL = (
    "Провайдер принял запрос и молчит. Шлюз ждёт ответа не дольше таймаута, повторяет "
    "вызов ограниченное число раз и возвращает ошибку — сотрудник ждёт десятки секунд, "
    "а не столько, сколько висит провайдер, и не бесконечно."
)
STEPS = (
    "Сброс режима mock-провайдера в ok; ключи демо-команд на месте (seed).",
    f"Акт 1 — control API mock-провайдера: primary в режиме timeout только для {MODEL} "
    f"(держит вызов {HOLD_MS // 1000} с без ответа). POST /analyze на {MODEL}, обращение "
    f"{TICKET} от team-alpha; замеряем время ответа, читаем счётчики mock. Mock — снова ok.",
    f"Акт 2 — тот же запрос, mock отвечает нормально: ответ 200 быстрее {NORMAL_MAX_MS // 1000} с.",
)
EXPECTATIONS = {
    "failed": f"акт 1: приложение отвечает 502 upstream_error, шлюз вернул "
    f"{TIMEOUT_STATUS} (таймаут вызова)",
    "calls": f"акт 1: вызовов провайдера не больше {TRIES} (1 + {stand.RETRIES} повтора), "
    "каждый mock держал без ответа; backup не вызывался",
    "bound": f"акт 1: время ответа не меньше {stand.UPSTREAM_TIMEOUT_S} с × число вызовов и "
    f"меньше {HOLD_MS // 1000} с, которые держит mock (и {APP_TIMEOUT_S} с клиента "
    "приложения)",
    "normal": f"акт 2: ответ 200 от {MODEL} быстрее {NORMAL_MAX_MS} мс, один вызов "
    "провайдера без сбоя",
}
HOW_TO_READ = (
    "Таймауты и ограниченные повторные попытки (занятие 2): шлюз даёт вызову "
    f"{stand.UPSTREAM_TIMEOUT_S} с, повторяет его не больше {stand.RETRIES} раз и "
    "сдаётся. Сотрудник ждёт около 3 × 5 с плюс паузы между попытками, а не "
    f"{HOLD_MS // 1000} с зависшего провайдера и не бесконечно (инвариант 5).",
    "Повторные попытки — как восстановление влияет на задержку и нагрузку: каждая "
    "попытка — ещё 5 с ожидания и ещё один вызов провайдера. Против зависшего провайдера "
    "повторы утраивают и задержку, и нагрузку, а ответа не приносят.",
    "Ошибка зависимости — как отличить сбой модели от сбоя приложения: приложение "
    f"вернуло 502 upstream_error с upstream_status {TIMEOUT_STATUS} — вызов модели не "
    "уложился в таймаут шлюза. Ошибка самого приложения была бы 500.",
    f"Признак таймаута — статус {TIMEOUT_STATUS}: LiteLLM 1.108.5 пишет в поле type "
    "invalid_request_error, текст ошибки — litellm.Timeout.",
    "Зависание провайдера имитирует mock-провайдер (режим timeout), а не настоящая "
    "модель; таймаут, повторы и их число — настоящие настройки шлюза "
    "(config/litellm.yaml).",
)


def setup() -> None:
    common.ensure_seed()


IMITATION = "Имитация зависшего провайдера: mock-провайдер"
_SETTINGS = {
    "ticket": TICKET,
    "team": "team-alpha (ключ alpha-app)",
    "model": MODEL,
    "call": "POST /analyze (client alpha)",
}
ACTS = (
    common.Act(
        name="1 · Провайдер завис",
        question=f"Провайдер принял запрос и молчит {HOLD_MS // 1000} с. Сколько будет ждать "
        "сотрудник — и что он получит?",
        keys=("timeout",),
        **_SETTINGS,
    ),
    common.Act(
        name="2 · Провайдер отвечает",
        question="Провайдер снова в порядке. Сколько теперь занимает тот же запрос?",
        keys=("normal",),
        **_SETTINGS,
    ),
)


def _call(s: common.Stand) -> dict[str, Any]:
    """One /analyze request through the app, with the measured time and the calls it made
    to each mock deployment."""
    ticket = common.fixture(TICKET)
    body = {"ticket_id": TICKET, "text": ticket["text"], "model": MODEL, "client": CLIENT}
    before = s.mock.counters()
    started = time.perf_counter()
    call = s.app_post("/analyze", body)
    duration_ms = round((time.perf_counter() - started) * 1000, 1)
    after = s.mock.counters()
    mock = {
        name: {k: after[name][k] - before.get(name, {}).get(k, 0) for k in after[name]}
        for name in after
    }
    return {"call": call, "duration_ms": duration_ms, "mock": mock}


def run_act(k: int, state: Result) -> Result:
    """Act 1 with the primary hanging on support-fast, act 2 with the mock in `ok`."""
    with common.connect() as s:
        if k == 0:
            try:
                s.mock.reset()
                s.mock.set_mode("primary", mode="timeout", latency_ms=HOLD_MS, model=MODEL)
                state["timeout"] = {
                    **_call(s),
                    "hold_ms": HOLD_MS,
                    "timeout_s": stand.UPSTREAM_TIMEOUT_S,
                    "retries": stand.RETRIES,
                }
            finally:
                s.mock.reset()
        else:
            s.mock.reset()
            state["normal"] = _call(s)
    return common.act_result(ACTS, k, state)


def run() -> Result:
    return common.run_acts(run_act, len(ACTS))


# --- frames -------------------------------------------------------------------------


def frames(act: Result) -> list[fr.Frame]:
    return _frames_timeout(act["timeout"]) if act["act"] == 0 else _frames_normal(act["normal"])


def _primary(entry: Mapping[str, Any]) -> tuple[Any, Any]:
    return fr.counted(entry.get("mock") or {}, "primary")


def _frames_timeout(entry: Mapping[str, Any]) -> list[fr.Frame]:
    call = entry.get("call") or {}
    status = call.get("status")
    error = fr.app_error(call)
    upstream = error.get("upstream_status")
    timeout_s, hold_ms = entry.get("timeout_s"), entry.get("hold_ms")
    requests, _injected = _primary(entry)
    n = requests if isinstance(requests, int) and requests >= 0 else 0
    took = fr.seconds(entry.get("duration_ms"))
    hold = fr.seconds(hold_ms)
    limit = f"{fr.text(timeout_s)} с"
    out = [
        fr.frame(
            f"Mock-провайдер настроен: primary принимает вызовы {MODEL} и молчит {hold}",
            nodes={"primary": "cool"},
            badges={"primary": (f"молчит {hold}", "warn")},
        )
    ]
    path: list[fr.Hop] = [("send", "client_app", False), ("gateway", "app_gw", False)]
    captions = {
        "send": f"Сотрудник отправляет обращение {TICKET}: модель {MODEL}",
        "gateway": f"Приложение передаёт запрос в шлюз (ключ alpha-app); шлюз ждёт ответа "
        f"провайдера не дольше {limit} на вызов",
    }
    extra: dict[str, dict[str, Any]] = {
        "send": {"nodes": {"primary": "cool"}, "badges": {"primary": (f"молчит {hold}", "warn")}}
    }
    # Each try is its own call out and its own return without an answer; tries beyond
    # the third share the third step, whose caption and badge give their count.
    shown = min(n, TRIES)
    for i in range(1, shown + 1):
        grouped = i == shown and n > shown
        which = f"{i}–{n}" if grouped else str(i)
        path += [(f"try{i}", "gw_primary", False), (f"cut{i}", "gw_primary", True)]
        captions[f"try{i}"] = (
            f"Шлюз отправляет вызов на primary и ждёт ответа: попытка {which} из {n}"
            if i == 1 or grouped
            else f"Шлюз повторяет вызов (повтор {i - 1} из {fr.text(entry.get('retries'))}): "
            f"попытка {i} из {n}"
        )
        captions[f"cut{i}"] = (
            f"Primary не ответил за {limit} — шлюз обрывает вызов (попытка {which} из {n})"
        )
        extra[f"try{i}"] = {
            "nodes": {"primary": "cool"},
            "badges": {"gw": (f"ждёт ≤ {limit}", "info")},
        }
        extra[f"cut{i}"] = {
            "err": ["gw_primary"],
            "nodes": {"primary": "err"},
            "badges": {"primary": (f"таймаут {which}/{n}", "err")},
            "cards": [("попыток к провайдеру", f"{which} из {n}", "err")],
        }
    path += [("refused", "app_gw", True), ("employee", "client_app", True)]
    captions["refused"] = (
        f"Шлюз исчерпал попытки: {fr.calls(n)} по {limit} — возвращает приложению "
        f"{fr.text(upstream)}"
    )
    captions["employee"] = (
        f"Сотрудник получает ошибку через {took} (HTTP {fr.text(status)}), а не через {hold} "
        "зависания провайдера"
    )
    extra["refused"] = {
        "err": ["app_gw"],
        "nodes": {"gw": "err"},
        "badges": {"gw": (f"{fr.text(upstream)} · {fr.calls(n)}", "err")},
    }
    extra["employee"] = {
        "err": ["client_app"],
        "cards": [
            ("таймаут вызова", limit, ""),
            ("время ответа сотруднику", took, "warn"),
            ("mock держит вызов", hold, ""),
            ("HTTP сотруднику", status, fr.http_kind(status)),
        ],
    }
    view = fr.app_view(call, TICKET, duration_ms=entry.get("duration_ms"))
    out += fr.request(path, captions, view=view, status=status, extra=extra)
    return out


def _frames_normal(entry: Mapping[str, Any]) -> list[fr.Frame]:
    call = entry.get("call") or {}
    status = call.get("status")
    requests, injected = _primary(entry)
    # With a decimal comma, as act 1's seconds ("19,8 с" next to "29,4 мс").
    ms = fr.text(entry.get("duration_ms")).replace(".", ",")
    return fr.request(
        fr.app_call_path(),
        {
            "send": f"Сотрудник отправляет то же обращение {TICKET}: модель {MODEL}",
            "gateway": "Приложение передаёт запрос в шлюз",
            "call": "Шлюз отправляет вызов на primary; mock снова отвечает сразу",
            "answer": f"Primary отвечает: {fr.calls(requests)}, сбоев {fr.text(injected)}",
            "app": "Шлюз возвращает ответ приложению",
            "employee": f"Сотрудник получает ответ через {ms} мс (HTTP {fr.text(status)})",
        },
        view=fr.app_view(call, TICKET, duration_ms=entry.get("duration_ms")),
        status=status,
        extra={
            "answer": {"badges": {"primary": (f"200 · {fr.calls(requests)}", "ok")}},
            "employee": {
                "cards": [
                    ("время ответа сотруднику", f"{ms} мс", "ok"),
                    ("вызовов провайдера", requests, ""),
                    ("HTTP сотруднику", status, fr.http_kind(status)),
                ]
            },
        },
    )


# --- check ---------------------------------------------------------------------------


def check(result: Result) -> list[Failure]:
    failures: list[Failure] = []
    entry = result.get("timeout") or {}
    call = entry.get("call") or {}
    error = fr.app_error(call)
    got = (call.get("status"), error.get("type"), error.get("upstream_status"))
    if got != (502, "upstream_error", TIMEOUT_STATUS):
        failures.append(Failure("failed", f"получено {got}"))

    requests, injected = _primary(entry)
    backup = fr.counted(entry.get("mock") or {}, "backup")
    if (
        not isinstance(requests, int)
        or not 1 <= requests <= TRIES
        or injected != requests
        or backup[0] not in (0, None)
    ):
        failures.append(
            Failure("calls", f"primary: {requests} вызовов, удержано {injected}; backup {backup}")
        )

    duration = entry.get("duration_ms")
    floor = (requests if isinstance(requests, int) else 1) * stand.UPSTREAM_TIMEOUT_S * 1000
    if not isinstance(duration, int | float) or not (
        floor <= duration < min(HOLD_MS, APP_TIMEOUT_S * 1000)
    ):
        failures.append(
            Failure("bound", f"время ответа {duration} мс, ожидалось от {floor} до {HOLD_MS}")
        )

    normal = result.get("normal") or {}
    body = fr.body_of(normal.get("call") or {})
    requests, injected = _primary(normal)
    took = normal.get("duration_ms")
    if (
        (normal.get("call") or {}).get("status") != 200
        or body.get("model") != MODEL
        or (requests, injected) != (1, 0)
        or not isinstance(took, int | float)
        or took >= NORMAL_MAX_MS
    ):
        failures.append(
            Failure(
                "normal",
                f"HTTP {(normal.get('call') or {}).get('status')}, модель {body.get('model')}, "
                f"вызовов {requests} (сбоев {injected}), {took} мс",
            )
        )
    return failures


def reset() -> None:
    common.reset_stand()


# --- output ----------------------------------------------------------------------------


def _row(name: str, entry: Mapping[str, Any]) -> list[Any]:
    call = entry.get("call") or {}
    error = fr.app_error(call)
    requests, injected = _primary(entry)
    duration = entry.get("duration_ms")
    return [
        name,
        call.get("status"),
        error.get("upstream_status") or "—",
        f"{requests} (удержано {injected})",
        f"{duration / 1000:.2f}" if isinstance(duration, int | float) else "—",
    ]


def report(result: Result) -> list[str]:
    entry = result.get("timeout") or {}
    lines = [
        f"Настройки шлюза: таймаут {entry.get('timeout_s')} с на вызов, повторов "
        f"{entry.get('retries')}",
        f"→ не больше {TRIES} вызовов на запрос.",
        f"Mock держит вызов без ответа {HOLD_MS // 1000} с; клиент приложения ждёт шлюз до "
        f"{APP_TIMEOUT_S} с.",
        "",
    ]
    lines += common.table(
        ["Акт", "HTTP", "Шлюз вернул", "Вызовов primary", "Время, с"],
        [
            _row("1 · провайдер завис", entry),
            _row("2 · провайдер отвечает", result.get("normal") or {}),
        ],
    )
    error = fr.app_error(entry.get("call") or {})
    lines += [
        "",
        f"Ответ приложения в акте 1: {error.get('type')},",
        f"upstream_status {error.get('upstream_status')}, "
        f"upstream_type {error.get('upstream_type')}.",
    ]
    return lines


def links(base: dict[str, str]) -> list[tuple[str, str]]:
    return [
        (
            "Admin UI gateway, Logs: неуспешный запрос support-fast с ошибкой "
            "litellm.Timeout и временем около 15–20 с",
            f"{base['gateway']}/ui",
        ),
        ("Phoenix, проект support-assistant: trace запроса со статусом ошибки", base["phoenix"]),
        ("Логи приложения: строка request со status 502 и duration_ms", "make logs-app"),
    ]
