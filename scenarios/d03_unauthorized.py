"""D03 unauthorized request: the gateway refuses (PRD §5, FR-01, FR-05, spec.md §5, §7.1).

Three requests straight to the gateway (no key, unknown key, team-alpha's
key with a model outside its list) and one through the app (team-alpha asks
for `support-premium`). The result holds the statuses and error types the
gateway and the app returned and the mock's request counters, which show
that no refused request reached the provider.
"""

from __future__ import annotations

from scenarios import common, stand
from scenarios import frames as fr
from scenarios.common import Failure, Result

ID = "D03"
TITLE = "Неавторизованный запрос: gateway отказывает"
GOAL = (
    "Без ключа, с неизвестным ключом или с моделью вне списка ключа gateway отказывает "
    "сам, до провайдера; приложение показывает отказ своему вызывающему как 502."
)
STEPS = (
    "Сброс режима mock-провайдера в ok; ключи демо-команд на месте (seed).",
    "Напрямую в gateway POST /v1/chat/completions без ключа.",
    "То же с неизвестным ключом.",
    "То же с ключом alpha-app и моделью support-premium, которой нет в его списке.",
    "Через приложение POST /analyze от team-alpha с model=support-premium.",
    "Счётчики запросов mock-провайдера до и после.",
)
EXPECTATIONS = {
    "no_key": "без ключа: 401 auth_error",
    "unknown_key": "неизвестный ключ: 401 token_not_found_in_db",
    "foreign_model": "чужая модель: 403 key_model_access_denied",
    "app": "через приложение: 502 upstream_error с upstream_status 403 и "
    "upstream_type key_model_access_denied, есть request ID",
    "mock": "ни один отклонённый запрос не дошёл до mock-провайдера",
}
HOW_TO_READ = (
    "401 — gateway не знает, кто вызывает; 403 — знает, но этому ключу модель не разрешена.",
    "Приложение отвечает 502, а не 401/403: ошибка в учётных данных или правах самого "
    "приложения, а не того, кто его вызвал; тип отказа gateway виден в upstream_type.",
    "Счётчик mock-провайдера не изменился: отказ стоит ноль и провайдер его не видит.",
)
TICKET = "T-01"
FOREIGN_MODEL = "support-premium"
ALLOWED_MODEL = "support-fast"
# Not a key of the stand; short, so it never looks like a secret (invariant 2).
UNKNOWN_KEY = "sk-d03-unknown"
# Case -> (status, error.type) of spec.md §5 (step 2 refinement).
EXPECTED = {
    "no_key": (401, "auth_error"),
    "unknown_key": (401, "token_not_found_in_db"),
    "foreign_model": (403, "key_model_access_denied"),
}
LABELS = {
    "no_key": "без ключа",
    "unknown_key": "неизвестный ключ",
    "foreign_model": "alpha-app → support-premium",
}


def setup() -> None:
    common.ensure_seed()


IMITATION = None
# Request of each direct act: (case, key alias or None, model); one request per act
# (spec.md §8.1, order of frames, rule 4).
CASES = (
    ("no_key", None, ALLOWED_MODEL),
    ("unknown_key", "unknown", ALLOWED_MODEL),
    ("foreign_model", "alpha-app", FOREIGN_MODEL),
)
QUESTIONS = {
    "no_key": "Запрос в шлюз без ключа. Что ответит шлюз и дойдёт ли запрос до провайдера?",
    "unknown_key": "Теперь с выдуманным ключом. Тот же ответ или другой?",
    "foreign_model": f"Настоящий ключ alpha-app, но модель {FOREIGN_MODEL} не из его списка. "
    "Какой код теперь?",
}
TEAMS = {"no_key": "нет ключа", "unknown_key": "неизвестный ключ", "foreign_model": "alpha-app"}
ACTS = (
    *(
        common.Act(
            name=f"{n} · Напрямую: {LABELS[case]}",
            question=QUESTIONS[case],
            ticket=TICKET,
            keys=("gateway",),
            team=TEAMS[case],
            model=model,
            call="POST /v1/chat/completions шлюза",
            direct=True,
        )
        for n, (case, _key, model) in enumerate(CASES, 1)
    ),
    common.Act(
        name=f"{len(CASES) + 1} · Через приложение",
        question=f"Приложение команды alpha просит {FOREIGN_MODEL}. Какой код увидит "
        "сотрудник — 403 или другой?",
        ticket=TICKET,
        keys=("app", "mock_requests"),
        team="team-alpha (ключ alpha-app)",
        model=FOREIGN_MODEL,
        call="POST /analyze (client alpha)",
    ),
)


def run_act(k: int, state: Result) -> Result:
    """Acts 1-3: one request straight to the gateway each (the first also reads the mock's
    counters before anything is sent); act 4: the request through the app and the
    counters after it."""
    ticket = common.fixture(TICKET)
    with common.connect() as s:
        if k < len(CASES):
            if k == 0:
                state["mock_requests"] = [s.mock_requests()]
            case, alias, model = CASES[k]
            key = (
                None
                if alias is None
                else UNKNOWN_KEY
                if alias == "unknown"
                else s.keys[stand.KEYS_BY_ALIAS[alias].env_name]
            )
            content = stand.classify_prompt(TICKET, ticket["text"])
            response = s.gateway.chat(key, model, content)
            state.setdefault("gateway", {})[case] = {
                "status": response.status_code,
                "error_type": common.error_type(response.json()),
            }
        else:
            body = {"ticket_id": TICKET, "text": ticket["text"], "client": "alpha"}
            state["app"] = s.app_post("/analyze", {**body, "model": FOREIGN_MODEL})
            state["mock_requests"].append(s.mock_requests())
    return common.act_result(ACTS, k, state)


def run() -> Result:
    result = common.run_acts(run_act, len(ACTS))
    # The CLI's field order: gateway, app, mock counters.
    return {key: result[key] for key in ("gateway", "app", "mock_requests")}


def frames(act: Result) -> list[fr.Frame]:
    """Acts 1-3: one refusal at the gateway each; act 4: the refusal through the app and
    the mock's counters over the whole run."""
    k = act["act"]
    if k < len(CASES):
        case = CASES[k][0]
        got = (act.get("gateway") or {}).get(case) or {}
        status = got.get("status")
        refusal = f"{fr.text(status)} {fr.text(got.get('error_type'))}"
        kind = "err" if status != 200 else "ok"
        return [
            fr.frame(
                f"{fr.DIRECT.capitalize()}: сценарий сам вызывает шлюз, {LABELS[case]}. "
                f"Шлюз проверяет запрос и отвечает {refusal} — сам, до провайдера",
                nodes={"gw": kind},
                badges={"gw": (refusal, kind)},
                cards=[("HTTP от шлюза", status, kind)],
                view=fr.direct_view(got, TICKET, label=LABELS[case]),
            )
        ]
    app = act["app"]
    error = fr.app_error(app)
    status = app.get("status")
    refusal = f"{fr.text(error.get('upstream_status'))} {fr.text(error.get('upstream_type'))}"
    before, after = (act["mock_requests"] + [{}, {}])[:2]
    reached = sum(after.values()) - sum(before.values()) if before and after else None
    out = fr.request(
        fr.refused_path(),
        {
            "send": f"Сотрудник отправляет обращение {TICKET}; приложение команды alpha "
            f"просит {FOREIGN_MODEL}",
            "gateway": "Приложение идёт в шлюз с ключом alpha-app",
            "refused": f"Шлюз отказывает: {refusal}. Провайдер запрос не видит",
            "employee": f"Приложение отвечает {fr.text(status)} {fr.text(error.get('type'))}: "
            "ошибка в правах самого приложения, а не сотрудника",
        },
        view=fr.app_view(app, TICKET),
        status=status,
        extra={
            "gateway": {"badges": {"gw": ("alpha-app", "info")}},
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
    out.append(
        fr.frame(
            f"После ответа: счётчики mock-провайдера за все запросы сценария — "
            f"+{fr.calls(reached)}. Отказ стоит ноль",
            nodes={"primary": "idle", "backup": "idle", "gw": "err"},
            badges={"primary": (f"+{fr.text(reached)}", "ok" if reached == 0 else "err")},
            cards=[("дошло до провайдера", reached, "ok" if reached == 0 else "err")],
        )
    )
    return out


def check(result: Result) -> list[Failure]:
    failures: list[Failure] = []
    for case, want in EXPECTED.items():
        got = result["gateway"].get(case) or {}
        if (got.get("status"), got.get("error_type")) != want:
            failures.append(Failure(case, f"получено {got.get('status')} {got.get('error_type')}"))

    app = result["app"]
    error = (app.get("body") or {}).get("error") or {}
    got = (
        app.get("status"),
        error.get("type"),
        error.get("upstream_status"),
        error.get("upstream_type"),
    )
    if got != (502, "upstream_error", 403, "key_model_access_denied") or not error.get(
        "request_id"
    ):
        failures.append(Failure("app", f"получено {got}, request ID {error.get('request_id')!r}"))

    before, after = result["mock_requests"]
    if before != after:
        failures.append(Failure("mock", f"счётчики mock-провайдера {before} → {after}"))
    return failures


def reset() -> None:
    common.reset_stand()


def report(result: Result) -> list[str]:
    rows = [
        ["gateway", LABELS[case], got["status"], got["error_type"]]
        for case, got in result["gateway"].items()
    ]
    app = result["app"]
    error = (app.get("body") or {}).get("error") or {}
    rows.append(
        [
            "приложение",
            "alpha → support-premium",
            app.get("status"),
            f"{error.get('type')} ({error.get('upstream_status')} {error.get('upstream_type')})",
        ]
    )
    lines = common.table(["Куда", "Запрос", "HTTP", "Тип ошибки"], rows)
    lines.append("")
    lines.append(f"Request ID ответа приложения: {error.get('request_id')}")
    before, after = result["mock_requests"]
    lines.append(
        f"Запросов к mock-провайдеру: primary {before['primary']} → {after['primary']}, "
        f"backup {before['backup']} → {after['backup']}"
    )
    return lines


def links(base: dict[str, str]) -> list[tuple[str, str]]:
    return [
        ("Admin UI gateway, раздел Logs: отказ alpha-app по модели", f"{base['gateway']}/ui"),
        ("Счётчики mock-провайдера", f"{base['mock']}/control"),
        ("Логи приложения: upstream_type отказа", "make logs-app"),
    ]
