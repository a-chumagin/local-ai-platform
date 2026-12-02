"""D14 release and rollback of the app's workflow configuration (spec.md §7.3, §8.2,
§11 T27; program, session 3, "Решение о выпуске и возврат к предыдущей конфигурации").

The app's active release is the name in the git-ignored `.app-release` (spec.md §7.3),
read on every request; a workflow request without `mode` runs on it, and the response
names it (`release`). Act 1: the release is `baseline` (version A) and the 16 fixtures
go through `/analyze/workflow` without `mode`. Act 2: the release is switched to
`optimized` (version B) the way `make release V=optimized` does it, and the same 16 go
again; the output compares cost, latency, accuracy and cost per correct answer and names
the tickets that regressed. Act 3: the presenter's decision is a rollback: the release
goes back to `baseline` and one regressed ticket shows baseline's answer again.

Keys: 16 workflows are 32 gateway calls, and the two runs on one key (64) would exceed
its 60 rpm (spec.md §5), so each version runs on the key of its D09 configuration
(§5, refinement of 2026-11-14): version A and the rollback on `cost-baseline`, version B
on `cost-optimized`. The rollback request adds 2 calls to `cost-baseline`'s minute (34
of 60), spend ≈ 29 of its 100.00 budget. The scenario starts from a reset stand and ends
on `baseline`.
"""

from __future__ import annotations

import textwrap
import time
from collections.abc import Mapping
from typing import Any

from scenarios import common, stand
from scenarios import d09_cost_optimization as d09
from scenarios import frames as fr
from scenarios.common import Failure, Result

ID = "D14"
TITLE = "Выпуск и откат: смена конфигурации приложения"
VERSION_A, VERSION_B = "baseline", "optimized"
# release -> (app client, key alias, team, classify model, respond model) (spec.md §7.3).
RUNS = {
    VERSION_A: d09.MODES["baseline"],
    VERSION_B: d09.MODES["optimized"],
}
# The ticket the rollback act sends: one of B's regressions (support-fast's declared
# misclassifications, spec.md §6.1), so the rollback visibly changes the answer back.
ROLLBACK_TICKET = "T-04"
ROLLBACK_CLIENT = RUNS[VERSION_A][0]
CALLS_PER_RUN = 16
# Fields of an answer that must be A's again after the rollback.
ANSWER_FIELDS = ("category", "priority", "model", "usage", "cost_usd", "reply")
GOAL = (
    "Выпуск новой конфигурации приложения и возврат к прежней: тот же набор из 16 "
    "обращений на версии A (baseline) и на версии B (optimized), сравнение стоимости, "
    "времени, точности и стоимости верного ответа, затем откат на A — и ответы снова "
    "как у A. Перезапуск приложения не нужен."
)
STEPS = (
    "Сброс стенда (make reset): ключи и расход seed, активный выпуск приложения — "
    "baseline (файл .app-release).",
    "Версия A: 16 обращений из фикстур через POST /analyze/workflow без mode — приложение "
    "берёт активный выпуск; ключ cost-baseline (team-beta) — ключ конфигурации baseline из D09.",
    "Выпуск версии B: make release V=optimized (то же делает сценарий) — приложение читает "
    ".app-release на каждый запрос, контейнер не перезапускается.",
    "Версия B: те же 16 обращений без mode; ключ cost-optimized (team-alpha): два прогона по "
    "32 вызова в минутное окно одного ключа с лимитом 60 rpm не помещаются.",
    "Сравнение A и B: стоимость, время, точность по разметке, стоимость верного ответа, "
    "какие обращения ухудшились.",
    f"Откат: make release V=baseline; обращение {ROLLBACK_TICKET} (ухудшилось на B) "
    "ещё раз — ответ снова как у A. Стенд остаётся на baseline.",
)
EXPECTATIONS = {
    "version_a": "версия A: активный выпуск baseline, все 16 ответов — 200 с release "
    "baseline, ответ на support-premium, стоимость от шлюза",
    "release_b": "выпуск B: baseline → optimized без перезапуска; все 16 ответов — 200 с "
    "release optimized, ответ на support-smart",
    "table": "токены, стоимость, точность и стоимость верного ответа A и B равны ожидаемой "
    "таблице D09 (S9)",
    "compare": "B дешевле A, точность ниже: ухудшились ровно T-04, T-09, T-13",
    "rollback": f"откат optimized → baseline: ответ на {ROLLBACK_TICKET} снова как у A "
    "(категория, приоритет, модель, токены, стоимость, черновик), release baseline",
    "ends_baseline": "после сценария активный выпуск — baseline",
}
HOW_TO_READ = (
    "Сравнение версий — как обнаружить ухудшение качества (занятие 3): тот же набор "
    "примеров прогоняется на обеих версиях, а оценочный скрипт сверяет ответы с "
    "разметкой. Ухудшение B видно только по разметке: HTTP 200 и стоимость у всех ответов "
    "в порядке.",
    "Возврат к исходной версии — как отменить неудачное изменение: конфигурация "
    "приложения (модели шагов и политика контекста) — именованная версия в "
    "config/app-workflows.yaml, активная записана в .app-release. Откат — та же команда "
    "make release с прежним именем, без пересборки и перезапуска; ответ называет "
    "версию (поле release), трасса — атрибут app.workflow_config.",
    "Стоимость успешной задачи — стоимость прогона, делённая на число верных ответов. "
    "Время — сумма времени ответа приложения по 16 вызовам; mock отвечает без задержки, "
    "поэтому разница во времени здесь не свойство моделей.",
    "Ошибки B заданы в таблице ответов mock-провайдера (spec.md §6.1), а не измерены на "
    "настоящей модели: это иллюстрация решения о выпуске, а не оценка качества.",
    "Вопрос для обсуждения: новая конфигурация дешевле, но ошибается в 3 из 16 и чаще "
    "требует проверки человеком. Стала ли система выгоднее и можно ли выпускать изменение?",
    "Версии A и B идут разными ключами (cost-baseline и cost-optimized): у каждого ключа лимит "
    "60 rpm, а два прогона — 64 вызова. Выпуск общий для приложения, ключ выбирает только "
    "команду.",
)


def setup() -> None:
    common.reset_stand()


IMITATION = "Ошибки версии B заданы в mock-провайдере"
ACTS = (
    common.Act(
        name="1 · Версия A",
        question="16 обращений на текущей версии приложения (baseline). Сколько это стоит и "
        "сколько ответов верны?",
        ticket="T-01",
        keys=("runs",),
        team="team-beta (ключ cost-baseline)",
        model="выпуск baseline: support-premium + support-premium",
        call="POST /analyze/workflow без mode, 16 раз",
    ),
    common.Act(
        name="2 · Выпуск B",
        question="Выпускаем версию B (optimized) без перезапуска. Что станет со стоимостью и "
        "качеством на том же наборе — выпускать?",
        ticket="T-01",
        keys=("runs", "release_b"),
        team="team-alpha (ключ cost-optimized)",
        model="выпуск optimized: support-fast + support-smart",
        call="make release V=optimized; POST /analyze/workflow без mode, 16 раз",
    ),
    common.Act(
        name="3 · Откат",
        question=f"Решение — откатить. Каким будет ответ на {ROLLBACK_TICKET}, который на B "
        "ухудшился?",
        ticket=ROLLBACK_TICKET,
        # The runs too: the map compares the rollback answer with A's and B's.
        keys=("runs", "rollback"),
        team="team-beta (ключ cost-baseline)",
        model="выпуск baseline: support-premium + support-premium",
        call="make release V=baseline; POST /analyze/workflow без mode",
    ),
)


def _call(s: common.Stand, ticket: Mapping[str, str], client: str) -> dict[str, Any]:
    """One workflow request without `mode`: the app runs it on the active release."""
    body = {"ticket_id": ticket["ticket_id"], "text": ticket["text"], "client": client}
    started = time.perf_counter()
    call = s.app_post("/analyze/workflow", body)
    duration_ms = round((time.perf_counter() - started) * 1000, 1)
    answer = call["body"]
    error = answer.get("error") if common.error_type(answer) else None
    return {
        "ticket_id": ticket["ticket_id"],
        "status": call["status"],
        "release": answer.get("release"),
        "model": answer.get("model"),
        "category": answer.get("category"),
        "priority": answer.get("priority"),
        "usage": answer.get("usage"),
        "cost_usd": answer.get("cost_usd"),
        "reply": answer.get("suggested_reply"),
        "error": error.get("upstream_type") if error else None,
        "duration_ms": duration_ms,
    }


def _run(s: common.Stand, version: str) -> dict[str, Any]:
    """The 16 fixtures without `mode`, on the key of the version's run."""
    client, alias, team, _classify, _respond = RUNS[version]
    return {
        "version": version,
        "active": stand.read_release(),
        "client": client,
        "alias": alias,
        "team_id": team,
        "calls": [_call(s, ticket, client) for ticket in common.fixtures()],
    }


def run_act(k: int, state: Result) -> Result:
    """Act 1: version A as the stand's release is; act 2: release B, then the same run;
    act 3: release A again, then the rollback ticket."""
    with common.connect() as s:
        if k == 0:
            state["runs"] = [_run(s, VERSION_A)]
        elif k == 1:
            before = stand.write_release(VERSION_B)
            state["release_b"] = {"from": before, "to": VERSION_B}
            state.setdefault("runs", []).append(_run(s, VERSION_B))
        else:
            before = stand.write_release(VERSION_A)
            ticket = common.fixture(ROLLBACK_TICKET)
            body = {"ticket_id": ROLLBACK_TICKET, "text": ticket["text"], "client": ROLLBACK_CLIENT}
            started = time.perf_counter()
            call = s.app_post("/analyze/workflow", body)
            call["duration_ms"] = round((time.perf_counter() - started) * 1000, 1)
            state["rollback"] = {
                "from": before,
                "to": VERSION_A,
                "ticket_id": ROLLBACK_TICKET,
                "call": call,
                "active_after": stand.read_release(),
            }
    return common.act_result(ACTS, k, state)


def run() -> Result:
    return common.run_acts(run_act, len(ACTS))


# --- figures of a result --------------------------------------------------------------


def run_entry(result: Result, version: str) -> dict:
    for entry in result.get("runs") or []:
        if entry.get("version") == version:
            return entry
    return {}


def totals(result: Result, version: str) -> dict[str, Any]:
    """Tokens, gateway cost, time, accuracy and cost per correct answer of one run, by the
    same arithmetic as D09."""
    calls = run_entry(result, version).get("calls") or []
    return d09.summary({"modes": [{"mode": version, "calls": calls}]}, version)


def answer_of(entry: Mapping[str, Any]) -> dict[str, Any]:
    """The fields of one answer the rollback compares."""
    return {name: entry.get(name) for name in ANSWER_FIELDS}


def rollback_answer(result: Result) -> dict[str, Any]:
    """The rollback call in the short form of a run's calls."""
    call = (result.get("rollback") or {}).get("call") or {}
    body = fr.body_of(call)
    return {
        "status": call.get("status"),
        "release": body.get("release"),
        **{name: body.get(name) for name in ANSWER_FIELDS if name != "reply"},
        "reply": body.get("suggested_reply"),
    }


def ticket_call(result: Result, version: str, ticket_id: str) -> dict[str, Any]:
    calls = run_entry(result, version).get("calls") or []
    return next((c for c in calls if c.get("ticket_id") == ticket_id), {})


# --- check ----------------------------------------------------------------------------


def check(result: Result) -> list[Failure]:
    failures: list[Failure] = []
    labels = {f["ticket_id"] for f in common.fixtures()}
    names = {VERSION_A: "version_a", VERSION_B: "release_b"}
    for version, (*_who, respond_model) in RUNS.items():
        entry = run_entry(result, version)
        calls = entry.get("calls") or []
        bad = [
            f"{c.get('ticket_id')}: {c.get('status')} {c.get('error') or c.get('release')}"
            for c in calls
            if c.get("status") != 200
            or c.get("release") != version
            or c.get("model") != respond_model
            or c.get("cost_usd") is None
        ]
        if len(calls) != CALLS_PER_RUN or bad or {c.get("ticket_id") for c in calls} != labels:
            failures.append(Failure(names[version], f"{version}: {len(calls)} вызовов; {bad[:3]}"))
    if run_entry(result, VERSION_A).get("active") != VERSION_A:
        failures.append(
            Failure("version_a", f"активный выпуск {run_entry(result, VERSION_A).get('active')}")
        )
    switch = result.get("release_b") or {}
    active_b = run_entry(result, VERSION_B).get("active")
    if (switch.get("from"), switch.get("to"), active_b) != (VERSION_A, VERSION_B, VERSION_B):
        failures.append(
            Failure("release_b", f"выпуск {switch.get('from')} → {switch.get('to')}, {active_b}")
        )

    have = {version: totals(result, version) for version in RUNS}
    for version in RUNS:
        want, got = d09.EXPECTED[version], have[version]
        mismatched = [
            f"{name} {got[name]} ≠ {want[name]}"
            for name in ("prompt_tokens", "completion_tokens", "correct")
            if got[name] != want[name]
        ]
        if not stand.costs_equal(got["cost_usd"], want["cost_usd"]):
            mismatched.append(f"cost_usd {got['cost_usd']:.9f} ≠ {want['cost_usd']:.9f}")
        per_correct = got["per_correct"]
        expected_per_correct = d09.EXPECTED_PER_CORRECT[version]
        if per_correct is None or not stand.costs_equal(per_correct, expected_per_correct):
            mismatched.append(f"per_correct {per_correct} ≠ {expected_per_correct}")
        if mismatched:
            failures.append(Failure("table", f"{version}: {'; '.join(mismatched)}"))

    a, b = have[VERSION_A], have[VERSION_B]
    if not (
        0 < b["cost_usd"] < a["cost_usd"]
        and b["correct"] < a["correct"]
        and regressed(result) == sorted(d09.FAST_MISSES)
    ):
        failures.append(
            Failure(
                "compare",
                f"B {b['cost_usd']:.6f}, верно {b['correct']}; A {a['cost_usd']:.6f}, "
                f"верно {a['correct']}; ухудшились {regressed(result) or 'нет'}",
            )
        )

    rollback = result.get("rollback") or {}
    again = rollback_answer(result)
    before = answer_of(ticket_call(result, VERSION_A, ROLLBACK_TICKET))
    on_b = ticket_call(result, VERSION_B, ROLLBACK_TICKET)
    if (
        (rollback.get("from"), rollback.get("to")) != (VERSION_B, VERSION_A)
        or rollback.get("ticket_id") != ROLLBACK_TICKET
        or again["status"] != 200
        or again["release"] != VERSION_A
        or answer_of(again) != before
        or (on_b.get("category"), on_b.get("priority")) == (again["category"], again["priority"])
    ):
        failures.append(
            Failure(
                "rollback",
                f"{rollback.get('from')} → {rollback.get('to')}: HTTP {again['status']}, "
                f"release {again['release']}, {again['category']}/{again['priority']}; "
                f"у A {before.get('category')}/{before.get('priority')}, у B "
                f"{on_b.get('category')}/{on_b.get('priority')}",
            )
        )
    if rollback.get("active_after") != VERSION_A:
        failures.append(Failure("ends_baseline", f"активный выпуск {rollback.get('active_after')}"))
    return failures


def regressed(result: Result) -> list[str]:
    """Tickets A answered right and B wrong, against the fixture labels."""
    a = set(totals(result, VERSION_A)["misses"])
    return sorted(set(totals(result, VERSION_B)["misses"]) - a)


def reset() -> None:
    common.reset_stand()


# --- frames ---------------------------------------------------------------------------


def frames(act: Result) -> list[fr.Frame]:
    k = act["act"]
    if k == 2:
        return _frames_rollback(act)
    out: list[fr.Frame] = []
    version = VERSION_A if k == 0 else VERSION_B
    if k == 1:
        switch = act.get("release_b") or {}
        out.append(
            fr.frame(
                f"Выпуск версии B: make release V={fr.text(switch.get('to'))} — активный выпуск "
                f"{fr.text(switch.get('from'))} → {fr.text(switch.get('to'))}. Приложение "
                "читает .app-release на каждый запрос: контейнер не перезапускается",
                nodes={"app": "active"},
                badges={"app": (f"выпуск {fr.text(switch.get('to'))}", "info")},
                cards=[("активный выпуск", switch.get("to"), "")],
            )
        )
    out += _frames_run(act, version)
    if k == 1:
        out.append(_frame_compare(act))
    return out


def _frames_run(act: Result, version: str) -> list[fr.Frame]:
    entry = run_entry(act, version)
    calls = entry.get("calls") or []
    t = totals(act, version)
    _client, alias, team, classify_model, respond_model = RUNS[version]
    last = calls[-1] if calls else {}
    served = sum(1 for c in calls if c.get("status") == 200)
    releases = sorted({str(c.get("release")) for c in calls})
    misses = ", ".join(t["misses"]) or "нет"
    out = fr.series(
        [
            ("send", "client_app", False),
            ("gateway", "app_gw", False),
            ("call", "gw_primary", False),
        ],
        {
            "send": f"{team}: сотрудник отправляет {len(calls)} обращений без указания режима",
            "gateway": f"Приложение берёт активный выпуск {fr.text(entry.get('active'))}: "
            f"classify на {classify_model}, respond на {respond_model}; ключ {alias}",
            "call": "Шлюз отправляет вызовы classify и respond каждого обращения на primary",
            "counter": f"{served} из {len(calls)} обслужено, в ответах release "
            f"{', '.join(releases) or '—'}: стоимость {fr.usd(t['cost_usd'])}, время "
            f"{fr.seconds(t['duration_ms'])}; последнее ({fr.text(last.get('ticket_id'))}) — "
            f"HTTP {fr.text(last.get('status'))}",
        },
        counter=f"{served} из {len(calls)}",
        view=fr.brief_view(last, None, counter=f"{served} из {len(calls)}"),
        status=last.get("status"),
        extra={
            "gateway": {"badges": {"app": (f"выпуск {fr.text(entry.get('active'))}", "info")}},
            "counter": {
                "nodes": {"gw": "ok"},
                "badges": {"gw": (f"200 × {served}", "ok")},
                "cards": [
                    ("обращений", f"{served}/{len(calls)}", "ok"),
                    (f"стоимость {version}", fr.usd(t["cost_usd"]), ""),
                    (
                        "токенов вход/выход",
                        f"{t['prompt_tokens']}/{t['completion_tokens']}",
                        "",
                    ),
                ],
            },
        },
    )
    kind = "ok" if not t["misses"] else "warn"
    out.append(
        fr.frame(
            f"После ответов — оценка по разметке фикстур: верно {t['correct']} из {len(calls)}; "
            f"ошибки: {misses}. Стоимость верного ответа {fr.usd(t['per_correct'])}",
            nodes={"app": "ok"},
            badges={"app": (f"верно {t['correct']}/{len(calls)}", kind)},
            cards=[
                (f"верных ({version})", f"{t['correct']}/{len(calls)}", kind),
                (f"за верный ответ ({version})", fr.usd(t["per_correct"]), ""),
            ],
        )
    )
    return out


def _frame_compare(act: Result) -> fr.Frame:
    a, b = totals(act, VERSION_A), totals(act, VERSION_B)
    worse = regressed(act)
    share = f"{b['cost_usd'] / a['cost_usd']:.0%}" if a["cost_usd"] else "—"
    return fr.frame(
        f"Сравнение A и B: стоимость {fr.usd(b['cost_usd'])} против {fr.usd(a['cost_usd'])} "
        f"({share} от A), верно {b['correct']} против {a['correct']}, верный ответ "
        f"{fr.usd(b['per_correct'])} против {fr.usd(a['per_correct'])}; ухудшились: "
        f"{', '.join(worse) or 'нет'}. Выпускать, доработать или откатить?",
        nodes={"app": "ok"},
        badges={"app": (f"ухудшились {len(worse)}", "ok" if not worse else "warn")},
        cards=[
            ("стоимость A → B", f"{fr.usd(a['cost_usd'])} → {fr.usd(b['cost_usd'])}", ""),
            ("верно A → B", f"{a['correct']} → {b['correct']}", "warn" if worse else "ok"),
            (
                "время A → B",
                f"{fr.seconds(a['duration_ms'])} → {fr.seconds(b['duration_ms'])}",
                "",
            ),
        ],
    )


def _frames_rollback(act: Result) -> list[fr.Frame]:
    rollback = act.get("rollback") or {}
    call = rollback.get("call") or {}
    body = fr.body_of(call)
    status = call.get("status")
    out = [
        fr.frame(
            f"Откат: make release V={fr.text(rollback.get('to'))} — активный выпуск "
            f"{fr.text(rollback.get('from'))} → {fr.text(rollback.get('to'))}, без перезапуска",
            nodes={"app": "active"},
            badges={"app": (f"выпуск {fr.text(rollback.get('to'))}", "info")},
            cards=[("активный выпуск", rollback.get("to"), "")],
        )
    ]
    classify_model, respond_model = RUNS[VERSION_A][3], RUNS[VERSION_A][4]
    out += fr.request(
        fr.workflow_path(),
        {
            "send": f"Сотрудник отправляет {ROLLBACK_TICKET} ещё раз, без указания режима",
            "classify_gateway": f"Приложение берёт выпуск {fr.text(body.get('release'))}: "
            f"classify на {classify_model} (ключ cost-baseline)",
            "classify_call": f"Шлюз отправляет classify ({classify_model}) на primary",
            "classify_answer": f"Primary отвечает: категория {fr.text(body.get('category'))}",
            "classify_app": "Шлюз возвращает классификацию приложению",
            "context": "Приложение берёт контекст клиента — вся история (политика baseline)",
            "respond_gateway": f"Приложение отправляет respond ({respond_model}) в шлюз",
            "respond_call": f"Шлюз отправляет respond ({respond_model}) на primary",
            "respond_answer": "Primary возвращает черновик ответа",
            "respond_app": "Шлюз возвращает черновик приложению",
            "employee": f"Сотрудник получает ответ: HTTP {fr.text(status)}, release "
            f"{fr.text(body.get('release'))}, стоимость {fr.usd(body.get('cost_usd'))}",
        },
        view=fr.app_view(call, ROLLBACK_TICKET),
        status=status,
        extra={
            "classify_gateway": {
                "badges": {"app": (f"выпуск {fr.text(body.get('release'))}", "info")}
            },
            "employee": {
                "cards": [
                    ("HTTP сотруднику", status, fr.http_kind(status)),
                    ("release в ответе", body.get("release"), ""),
                ]
            },
        },
    )
    again = rollback_answer(act)
    before = answer_of(ticket_call(act, VERSION_A, ROLLBACK_TICKET))
    on_b = ticket_call(act, VERSION_B, ROLLBACK_TICKET)
    same = answer_of(again) == before and bool(before.get("category"))
    if before.get("category") is None:
        caption = (
            f"Ответ после отката: {fr.text(again['category'])}/{fr.text(again['priority'])}, "
            f"release {fr.text(again['release'])}"
        )
    else:
        caption = (
            f"Проверка отката: {fr.text(again['category'])}/{fr.text(again['priority'])} — "
            + ("совпало" if same else "НЕ совпало")
            + f" с ответом версии A ({fr.text(before.get('category'))}/"
            f"{fr.text(before.get('priority'))}); на B было {fr.text(on_b.get('category'))}/"
            f"{fr.text(on_b.get('priority'))}"
        )
    out.append(
        fr.frame(
            caption,
            nodes={"client": "ok" if same else "err"},
            badges={"client": ("как у A" if same else "не как у A", "ok" if same else "err")},
            cards=[
                (
                    "ответ после отката",
                    f"{fr.text(again['category'])}/{fr.text(again['priority'])}",
                    "ok" if same else "err",
                ),
                (
                    "на версии B",
                    f"{fr.text(on_b.get('category'))}/{fr.text(on_b.get('priority'))}",
                    "warn",
                ),
            ],
        )
    )
    return out


# --- output ---------------------------------------------------------------------------


def report(result: Result) -> list[str]:
    switch = result.get("release_b") or {}
    lines = [
        f"Активный выпуск при версии A: {run_entry(result, VERSION_A).get('active')}; выпуск B: "
        f"{switch.get('from')} → {switch.get('to')}.",
        "Модели: A — "
        + ", B — ".join(
            f"{d09.short(cl)} → {d09.short(rs)}" for _c, _a, _t, cl, rs in RUNS.values()
        )
        + ".",
        "",
    ]
    c = comparison(result)
    lines += [c.title, "", *c.table(), ""]
    for note in c.notes:
        lines += textwrap.wrap(note, 72, initial_indent="  ", subsequent_indent="  ")
    lines += [
        "",
        "Модели classify → respond, support-*. Суммы в тестовых USD; «За верный» —",
        "стоимость прогона, делённая на число верных ответов (стоимость успешной",
        "задачи).",
        f"Ключи: версия A и откат — {RUNS[VERSION_A][1]}, версия B — {RUNS[VERSION_B][1]};",
        "в Admin UI gateway (Virtual Keys) их расход стоит рядом.",
    ]
    labels = {f["ticket_id"]: f for f in common.fixtures()}
    worse = regressed(result)
    if worse:
        lines += ["", "Ухудшились на B (разметка → ответ B):"]
        for tid in worse:
            got = ticket_call(result, VERSION_B, tid)
            lines.append(
                f"  {tid}: {labels[tid]['category']}/{labels[tid]['priority']} → "
                f"{got.get('category')}/{got.get('priority')}"
            )
    rollback = result.get("rollback") or {}
    again = rollback_answer(result)
    before = answer_of(ticket_call(result, VERSION_A, ROLLBACK_TICKET))
    on_b = ticket_call(result, VERSION_B, ROLLBACK_TICKET)
    same = answer_of(again) == before
    lines += [
        "",
        f"Откат: {rollback.get('from')} → {rollback.get('to')}. {ROLLBACK_TICKET} после отката: "
        f"{again['category']}/{again['priority']},",
        f"release {again['release']} (на A — {before.get('category')}/{before.get('priority')}, "
        f"на B — {on_b.get('category')}/{on_b.get('priority')});",
        "ответ " + ("совпал с ответом A целиком." if same else "НЕ совпал с ответом A."),
        f"Активный выпуск после сценария: {rollback.get('active_after')}.",
    ]
    return lines


# The pair compared (Sc3-4, Sab-5): version A (act 1) and version B (act 2).
COMPARISON_ACTS = (0, 1)
COMPARISON_HEADERS = (
    "Версия",
    "Выпуск",
    "Стоимость",
    "Время, с",
    "Верно",
    "За верный",
    "Ошибки",
)


def comparison(result: Result) -> common.Comparison:
    """Versions A and B side by side (Sc3-4, Sab-5), from the observed runs: the release
    the answers named, gateway cost, time, correct of 16, cost per correct answer and the
    tickets answered against the labels. An act not yet run is a row of dashes; the note
    needs both runs and names the tickets that got worse."""
    rows = []
    for label, version in (("A", VERSION_A), ("B", VERSION_B)):
        calls = run_entry(result, version).get("calls")
        if not calls:
            rows.append(common.not_run_row(label, len(COMPARISON_HEADERS)))
            continue
        t = totals(result, version)
        releases = sorted({str(c.get("release")) for c in calls})
        rows.append(
            [
                label,
                ",".join(releases),
                f"{t['cost_usd']:.6f}",
                f"{t['duration_ms'] / 1000:.2f}",
                f"{t['correct']}/{t['calls']}",
                f"{t['per_correct']:.6f}" if t["per_correct"] is not None else common.NOT_RUN,
                ",".join(t["misses"]) or "нет",
            ]
        )
    notes = []
    if run_entry(result, VERSION_A).get("calls") and run_entry(result, VERSION_B).get("calls"):
        a, b = totals(result, VERSION_A), totals(result, VERSION_B)
        worse = regressed(result)
        if 0 < b["cost_usd"] < a["cost_usd"]:
            price = f"B дешевле A в {a['cost_usd'] / b['cost_usd']:.1f}×"
        else:
            price = f"B не дешевле A: {b['cost_usd']:.6f} против {a['cost_usd']:.6f}"
        notes.append(
            f"{price}, точность {b['correct']}/{b['calls']} против {a['correct']}/{a['calls']}."
        )
        notes.append(
            f"Ухудшились на B: {', '.join(worse)} — B ошибается в {len(worse)} из "
            f"{b['calls']} и чаще требует проверки человеком."
            if worse
            else "Ухудшившихся на B обращений нет."
        )
        notes.append(
            f"Кроме выпуска, отличается ключ: каждая версия идёт своим ключом cost-*: "
            f"A — {RUNS[VERSION_A][1]} ({RUNS[VERSION_A][2]}), B — {RUNS[VERSION_B][1]} "
            f"({RUNS[VERSION_B][2]})."
        )
    return common.Comparison(
        "Сравнение: версия A и версия B — тот же набор, другой выпуск",
        COMPARISON_HEADERS,
        rows,
        tuple(notes),
    )


def links(base: dict[str, str]) -> list[tuple[str, str]]:
    return [
        (
            "Phoenix, проект support-assistant: у корневого span каждого workflow — атрибут "
            "app.workflow_config (baseline или optimized)",
            base["phoenix"],
        ),
        (
            "Admin UI gateway, Virtual Keys и Logs: расход и вызовы cost-baseline (версия A, "
            "откат) и cost-optimized (версия B) рядом",
            f"{base['gateway']}/ui",
        ),
    ]
