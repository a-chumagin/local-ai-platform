"""Demo page: acts, frames and the panel process without the stand (spec.md §8.1, T19,
T21, PL4; intent D20).

Frames are checked on the results recorded in scenario_results/ (the same recordings
the checks are tested on): every act of every scenario gives well-formed frames, the
frames show values of the result and change when a value changes (invariant 3). The
panel is run in process with fake scenario modules and fake secrets, so no response of
it can carry a key whatever a scenario returns.
"""

from __future__ import annotations

import copy
import json
import re
import types
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from scenarios import common, panel, run, stand
from scenarios import frames as fr
from scenarios.common import Failure

RECORDED = Path(__file__).parent / "scenario_results"
SCENARIOS = list(run.REGISTRY)
PAGE = Path(panel.PAGE_DIR)


def recorded(sid: str) -> dict:
    return json.loads((RECORDED / f"{sid.lower()}.json").read_text(encoding="utf-8"))


def acts() -> list[tuple[str, int]]:
    return [(sid, k) for sid in SCENARIOS for k in range(len(run.REGISTRY[sid].ACTS))]


def act_frames(sid: str, k: int, result: dict | None = None) -> list[dict]:
    module = run.REGISTRY[sid]
    return module.frames(common.act_result(module.ACTS, k, result or recorded(sid)))


def text_of(frames: list[dict]) -> str:
    return json.dumps(frames, ensure_ascii=False)


def at(value: Any, path: tuple) -> Any:
    for part in path:
        value = value[part]
    return value


def put(value: Any, path: tuple, new: Any) -> None:
    at(value, path[:-1])[path[-1]] = new


def numbers(value: Any, path: tuple = ()) -> list[tuple]:
    """Paths of the numeric leaves of a result (bools are not numbers)."""
    if isinstance(value, dict):
        return [p for k, v in value.items() for p in numbers(v, (*path, k))]
    if isinstance(value, list):
        return [p for i, v in enumerate(value) for p in numbers(v, (*path, i))]
    if isinstance(value, int | float) and not isinstance(value, bool):
        return [path]
    return []


# --- acts (PL4) -------------------------------------------------------------------------


@pytest.mark.parametrize("sid", SCENARIOS)
def test_s8_1_every_scenario_exports_acts_run_act_and_frames(sid: str) -> None:
    """§8.1: each scenario exports ACTS (name, question to the room, fixture ticket, demo
    settings), run_act and frames; the acts' keys cover the recorded result exactly, so
    the acts together write what run() writes."""
    module = run.REGISTRY[sid]
    assert module.ACTS
    fixtures = {f["ticket_id"] for f in common.fixtures()}
    written: list[str] = []
    for a in module.ACTS:
        assert isinstance(a, common.Act)
        assert a.name and a.question and a.team and a.model and a.call and a.keys
        assert a.ticket in fixtures
        written += a.keys
    assert sorted(set(written)) == sorted(recorded(sid)), sid
    assert callable(module.run_act) and callable(module.frames)
    assert module.IMITATION is None or "mock" in module.IMITATION


@pytest.mark.parametrize("sid", SCENARIOS)
def test_pl4_cli_run_is_the_sequence_of_acts_on_one_state(
    sid: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """PL4, §8.1: run() of the CLI calls run_act for every act in order on one shared
    state and returns what the acts wrote, so the CLI result and verdict are those of the
    acts run one by one."""
    module = run.REGISTRY[sid]
    record = recorded(sid)
    calls: list[tuple[int, int]] = []

    def fake(k: int, state: dict) -> dict:
        calls.append((k, id(state)))
        for key in module.ACTS[k].keys:
            state[key] = record[key]
        return common.act_result(module.ACTS, k, state)

    monkeypatch.setattr(module, "run_act", fake)
    result = module.run()
    assert [k for k, _ in calls] == list(range(len(module.ACTS)))
    assert len({state for _, state in calls}) == 1
    assert result == record
    assert module.check(result) == []


def test_s8_1_act_result_is_the_act_number_and_its_fields() -> None:
    """§8.1: the result of one act holds its number and only the fields the act writes."""
    module = run.REGISTRY["D05"]
    record = recorded("D05")
    assert common.act_result(module.ACTS, 1, record) == {"act": 1, "fallback": record["fallback"]}


# --- frames (T21, invariant 3) ----------------------------------------------------------


@pytest.mark.parametrize(("sid", "k"), acts())
def test_t21_frames_of_every_act_are_well_formed(sid: str, k: int) -> None:
    """T21, §8.1: frames of every act of every recording use only the map's nodes, edges,
    states and kinds, carry a caption, survive JSON, and are the same on the same
    result (a pure function)."""
    frames = act_frames(sid, k)
    assert frames, (sid, k)
    assert json.loads(text_of(frames)) == frames
    assert act_frames(sid, k) == frames
    for frame in frames:
        assert frame["caption"].strip()
        edges = frame["lit"] + frame["ok"] + frame["err"]
        if frame["packet"]:
            edges.append(frame["packet"]["edge"])
        assert set(edges) <= set(fr.EDGES)
        assert set(frame["nodes"]) <= set(fr.NODES)
        assert set(frame["nodes"].values()) <= set(fr.NODE_STATES)
        assert all(b["kind"] in fr.KINDS for b in frame["badges"].values())
        assert all(c["kind"] in fr.KINDS and c["label"] for c in frame["cards"])
        if "view" in frame:
            assert frame["view"]["kind"] in {"answer", "error", "direct"}


# The one direct act that ends with a request through the app (intent
# session3-limits-one-scenario, Sl-2): D06 act 3, the budget case.
MIXED_ACTS = {("D06", 2)}


def direct_problems(frames: list[dict], mixed: bool) -> list[str]:
    """What breaks the direct rule of §8.1 in a direct act. With `mixed` (MIXED_ACTS) the
    act must end with a request through the app, its frames marked `path: app`; without
    it, any request through the app in the act is a problem."""
    problems: list[str] = []
    if fr.DIRECT not in text_of(frames).lower():
        problems.append("no direct marker")
    head = direct_part(frames)
    tail = frames[len(head) :]
    if mixed and not tail:
        problems.append("no request through the app")
    if not mixed and tail:
        problems.append(f"request through the app in a direct act: {tail[0]['caption'][:60]}")
    if mixed and any(f.get("path") != "app" for f in tail):
        problems.append("app frame not marked path: app")
    path_out = set(fr.PATH_OUT)
    for frame in head:
        drawn = set(frame["lit"] + frame["ok"] + frame["err"])
        if frame["packet"]:
            drawn.add(frame["packet"]["edge"])
        where = frame["caption"][:60]
        if drawn & path_out:
            problems.append(f"app path drawn: {where}")
        if {"client", "app"} & set(frame["nodes"]):
            problems.append(f"employee or app node: {where}")
        if frame.get("view", {}).get("kind", "direct") != "direct":
            problems.append(f"app view: {where}")
        if "path" in frame:
            problems.append(f"direct frame marked path: {where}")
    return problems


@pytest.mark.parametrize(("sid", "k"), acts())
def test_t21_a_direct_act_starts_at_the_gateway(sid: str, k: int) -> None:
    """§8.1: an act that calls the gateway itself never draws the employee or the app on
    its path and says "запрос напрямую в шлюз"; an act through the app starts with the
    employee or the app sending the request. Only D06 act 3 (Sl-2) ends with a request
    through the app after its direct ones, and it must: the frames before it are held to
    the direct rule, the frames from it on are marked `path: app` (the panel drops the
    "direct" tag there)."""
    frames = act_frames(sid, k)
    if run.REGISTRY[sid].ACTS[k].direct:
        assert direct_problems(frames, (sid, k) in MIXED_ACTS) == [], (sid, k)
    else:
        first = next(f for f in frames if f["packet"])
        assert first["packet"]["edge"] in fr.PATH_OUT, (sid, k)
        assert all("path" not in f for f in frames), (sid, k)


def test_t21_the_mixed_act_exception_is_d06_act_3_only() -> None:
    """§8.1, Sl-2: the exception is not general and not vacuous: D06 act 3's app frames
    appended to another direct act (D06 act 1) break the direct rule, and D06 act 3
    without its app request breaks it too."""
    assert {("D06", 2)} == MIXED_ACTS
    act3 = act_frames("D06", 2)
    head = direct_part(act3)
    assert len(head) < len(act3)
    assert direct_problems(act_frames("D06", 0) + act3[len(head) :], mixed=False)
    assert direct_problems(head, mixed=True) == ["no request through the app"]


def order_problems(frames: list[dict], direct: bool) -> list[str]:
    """What breaks the order of frames of spec.md §8.1 (rules 1-4) in one act, checked
    mechanically: a request goes out hop by hop from its origin (employee → app →
    gateway → deployment, or from the gateway for a direct act) and back only along
    edges it went out on; the app view changes only on the last return step of a
    request (back to the employee, or back to the gateway for a direct act); nothing of
    a request is on the map after the act's last answer. A series' counter step stands
    for the whole series and only has to end it with the view."""
    problems: list[str] = []
    views = [i for i, f in enumerate(frames) if "view" in f]
    last_view = views[-1] if views else -1
    out: set[str] = set()
    returned: set[str] = set()
    for i, f in enumerate(frames):
        packet = f["packet"] or {}
        edge, back = packet.get("edge"), packet.get("back", False)
        where = f"{i}: {f['caption'][:60]}"
        if "view" in f:
            if direct:
                if packet and not (back and edge in fr.REQUEST_EDGES[2:]):
                    problems.append(f"view off a return to the gateway at {where}")
            elif not (back and edge == "client_app"):
                problems.append(f"view off the return to the employee at {where}")
        if edge == "client_app" and back and "view" not in f:
            problems.append(f"back to the employee without the answer at {where}")
        if edge not in fr.REQUEST_EDGES:
            continue
        if i > last_view:
            problems.append(f"request step after the last answer at {where}")
        if "counter" in f:
            out.clear()
            returned.clear()
            continue
        if back:
            if edge not in out:
                problems.append(f"back along an edge it did not go out on at {where}")
            if any(DEPTH[e] > DEPTH[edge] and e not in returned for e in out):
                problems.append(f"skips a hop on the way back at {where}")
            returned.add(edge)
        else:
            returned.discard(edge)
            if edge == "client_app" and direct and not out:
                # A request through the app after the direct ones (D06 act 3, Sl-2): from
                # here on the act is held to the app's rules.
                direct = False
            needs = {"client_app": None, "app_gw": "client_app"}.get(edge, "app_gw")
            if edge == "client_app" and out:
                problems.append(f"a second request starts inside the first at {where}")
            if needs and not direct and needs not in out:
                problems.append(f"skips a hop on the way out at {where}")
            if direct and edge in PATH_OUT_EDGES:
                problems.append(f"direct act on the app's path at {where}")
            out.add(edge)
        if "view" in f:
            out.clear()
            returned.clear()
    return problems


def direct_part(frames: list[dict]) -> list[dict]:
    """The frames of a direct act before its first request through the app (Sl-2)."""
    start = next(
        (i for i, f in enumerate(frames) if (f["packet"] or {}).get("edge") == "client_app"),
        len(frames),
    )
    return frames[:start]


PATH_OUT_EDGES = set(fr.PATH_OUT)
# How far from the employee an edge of a request is.
DEPTH = {"client_app": 0, "app_gw": 1, "gw_primary": 2, "gw_backup": 2, "gw_real": 2}


@pytest.mark.parametrize(("sid", "k"), acts())
def test_s8_1_frames_tell_each_request_in_order(sid: str, k: int) -> None:
    """§8.1, order of frames, rules 1-4: in every act of every recording the packet goes
    out hop by hop and comes back the same way, the app view changes only on a
    request's last return step, and no request step follows the act's last answer."""
    frames = act_frames(sid, k)
    assert order_problems(frames, run.REGISTRY[sid].ACTS[k].direct) == [], (sid, k)


def test_s8_1_order_check_catches_the_old_d01_shape() -> None:
    """§8.1: the order check is not vacuous: the shape the owner could not follow (a
    second request drawn after the first one's answer, going backward from the
    deployment) and an answer shown before the packet is back are both caught."""
    answer = fr.frame("ответ", packet="client_app", back=True, view={"kind": "answer"})
    squeezed = [
        fr.frame("сотрудник", packet="client_app"),
        fr.frame("шлюз", packet="app_gw"),
        fr.frame("primary", packet="gw_primary"),
        answer,
        fr.frame("workflow", packet="gw_primary", back=True, view={"kind": "answer"}),
    ]
    assert order_problems(squeezed, direct=False)
    early = [
        fr.frame("сотрудник", packet="client_app"),
        fr.frame("шлюз", packet="app_gw", view={"kind": "answer"}),
        answer,
    ]
    assert order_problems(early, direct=False)
    skipped = [fr.frame("сотрудник", packet="client_app"), fr.frame("p", packet="gw_primary")]
    assert order_problems([*skipped, answer], direct=False)
    good = fr.request(
        fr.workflow_path(), {s: s for s, _e, _b in fr.workflow_path()}, view={"kind": "answer"}
    )
    assert order_problems(good, direct=False) == []


@pytest.mark.parametrize(("sid", "k"), acts())
def test_t21_some_value_of_every_act_reaches_its_frames(sid: str, k: int) -> None:
    """T21, invariant 3: in every act a numeric value of the result, set to a value that
    occurs nowhere else, appears in the frames: they are drawn from the result."""
    module = run.REGISTRY[sid]
    act = common.act_result(module.ACTS, k, recorded(sid))
    before = text_of(module.frames(act))
    shown = []
    for path in numbers(act):
        if path == ("act",):
            continue
        mutated = copy.deepcopy(act)
        new = 9137 if isinstance(at(act, path), int) else 0.917
        put(mutated, path, new)
        after = text_of(module.frames(mutated))
        if after != before and re.search(r"9137|0[.,]917", after):
            shown.append(path)
    assert "9137" not in before
    assert shown, (sid, k)


# Values the map must show, per act: (path in the recorded Result, new value, text that
# must then appear in the frames). The paths are the facts each act is about: mock
# counters, routing headers, statuses, costs, spend, latency.
SHOWN = [
    ("D01", 0, ("analyze", "body", "cost_usd"), 0.004321, "$0.004321"),
    ("D01", 0, ("analyze", "status"), 502, "HTTP 502"),
    ("D01", 1, ("traces", "workflow", "spans", 5, "records"), 9137, "9137"),
    ("D01", 1, ("traces", "workflow", "spans", 7, "prompt_tokens"), 9137, "9137"),
    ("D01", 1, ("workflow", "body", "cost_usd"), 0.004321, "$0.004321"),
    ("D02", 0, ("clients", 0, "calls", 0, "body", "cost_usd"), 0.004321, "$0.004321"),
    ("D02", 2, ("clients", 1, "calls", 0, "status"), 502, "502"),
    ("D03", 0, ("gateway", "no_key", "status"), 418, "418"),
    ("D03", 3, ("mock_requests", 1, "primary"), 9137, "9137"),
    ("D04", 0, ("mock", "latency_ms"), 9137, "9137"),
    ("D05", 0, ("transient", "mock", "primary", "requests"), 9, "9"),
    ("D05", 0, ("transient", "mock", "primary", "injected"), 7, "7"),
    ("D05", 1, ("fallback", "mock", "backup", "requests"), 9137, "9137"),
    ("D05", 2, ("no_fallback", "mock", "primary", "requests"), 9137, "9137"),
    ("D05", 2, ("no_fallback", "mock", "backup", "requests"), 9137, "9137"),
    ("D05", 2, ("no_fallback", "call", "status"), 418, "418"),
    ("D05", 2, ("no_fallback", "wait", "duration_ms"), 9137, "9,1 с"),
    ("D05", 3, ("bounded", "mock", "backup", "requests"), 9137, "9137"),
    ("D05", 4, ("recovery", "polls"), 9137, "9137"),
    ("D05", 4, ("recovery", "outage", "calls", 0, "primary_calls"), 9137, "9137"),
    ("D06", 0, ("unlimited", "provider_calls"), 9137, "9137"),
    ("D06", 0, ("unlimited", "spend"), 0.004321, "$0.004321"),
    ("D06", 1, ("rpm", "calls", 5, "error_type"), "budget_exceeded", "429 budget_exceeded"),
    ("D06", 1, ("rpm", "calls", 5, "headers", "retry-after"), "37", "retry-after 37 с"),
    ("D06", 2, ("budget", "max_budget"), 0.75, "бюджет 0.75"),
    ("D06", 2, ("budget", "provider_calls"), 9137, "9137"),
    ("D07", 0, ("premium", "calls", -1, "usage", "prompt_tokens"), 9137, "9137"),
    ("D07", 1, ("fast", "calls", -1, "usage", "prompt_tokens"), 9137, "9137"),
    ("D07", 1, ("fast", "spend_after"), 0.4321, "$0.4321"),
    ("D09", 1, ("modes", 0, "spend_after"), 0.4321, "0.4321"),
    ("D09", 1, ("modes", 1, "spend_after"), 0.4321, "0.4321"),
    ("D10", 0, ("full", "call", "body", "cost_usd"), 0.004321, "0.004321"),
    ("D11", 0, ("slow", "latency_ms"), 9137, "9137"),
    ("D11", 1, ("errors", "mock", "primary", "requests"), 9137, "9137"),
    ("D11", 2, ("budget", "max_budget"), 0.4321, "0.4321"),
    ("D09", 2, ("modes", 2, "calls", 0, "usage", "prompt_tokens"), 91370, "95367"),
    ("D09", 3, ("modes", 3, "spend_after"), 0.4321, "0.4321"),
    ("D12", 0, ("timeout", "mock", "primary", "requests"), 9137, "9137"),
    ("D12", 0, ("timeout", "call", "body", "error", "upstream_status"), 418, "418"),
    ("D12", 1, ("normal", "call", "body", "cost_usd"), 0.004321, "0.004321"),
    ("D13", 0, ("fast", "call", "body", "category"), "payment", "оплата"),
    ("D13", 1, ("smart", "call", "body", "cost_usd"), 0.004321, "0.004321"),
    ("D14", 0, ("runs", 0, "active"), "nightly", "выпуск nightly"),
    ("D14", 0, ("runs", 0, "calls", 15, "status"), 418, "HTTP 418"),
    ("D14", 1, ("release_b", "to"), "nightly", "выпуск nightly"),
    ("D14", 1, ("runs", 1, "calls", 0, "category"), "payment", "T-01, T-04, T-09, T-13"),
    ("D14", 2, ("rollback", "call", "body", "release"), "nightly", "release nightly"),
    ("D14", 2, ("rollback", "call", "body", "cost_usd"), 0.004321, "$0.004321"),
    ("D15", 0, ("ok", "call", "status"), 418, "HTTP 418"),
    ("D15", 0, ("ok", "mock", "primary", "requests"), 9137, "9137"),
    ("D15", 1, ("dependency", "mock", "primary", "requests"), 9137, "9137"),
    ("D15", 1, ("dependency", "call", "body", "error", "upstream_status"), 418, "418"),
    ("D15", 1, ("dependency", "spans", 2, "upstream_status"), 418, "upstream_status 418"),
    ("D15", 2, ("app_failure", "call", "status"), 418, "HTTP 418"),
    ("D15", 2, ("app_failure", "mock", "primary", "requests"), 9137, "9137"),
    ("D15", 3, ("gateway_down", "mock", "primary", "requests"), 9137, "9137"),
    ("D15", 3, ("gateway_down", "gateway", "ready_s"), 41.7, "готов · 41.7 с"),
    ("D15", 3, ("gateway_down", "gateway_log", "records"), 7, "записей: 7"),
    ("D15", 3, ("gateway_down", "timing", "kill_ms"), 913.7, "913.7 мс"),
    ("D15", 3, ("gateway_down", "mode", "latency_ms"), 2500, "задержкой 2500 мс"),
    ("D15", 4, ("gateway_gone", "gateway", "ready_s"), 41.7, "готов · 41.7 с"),
    ("D15", 4, ("gateway_gone", "mock", "primary", "requests"), 9137, "9137"),
    ("D15", 5, ("garbage", "mock", "primary", "requests"), 9137, "9137"),
    ("D15", 5, ("garbage", "call", "status"), 418, "HTTP 418"),
    ("D15", 6, ("limit", "key_lowered", "rpm_limit"), 9137, "rpm_limit 9137"),
    ("D15", 6, ("limit", "key_after", "rpm_limit"), 9137, "rpm_limit 9137"),
    ("D15", 6, ("limit", "call", "status"), 418, "HTTP 418"),
]


@pytest.mark.parametrize(("sid", "k", "path", "new", "text"), SHOWN)
def test_t21_frames_show_the_results_values(
    sid: str, k: int, path: tuple, new: Any, text: str
) -> None:
    """T21, invariant 3: changing a value of the recorded result changes the map: the new
    value appears in the frames of its act (nothing is pre-drawn)."""
    result = recorded(sid)
    before = text_of(act_frames(sid, k, result))
    put(result, path, new)
    after = text_of(act_frames(sid, k, result))
    assert after != before
    assert text in after, (sid, k, path)


def test_t21_d05_badges_follow_the_mock_counters() -> None:
    """T21, §8.1: the primary's badge in the retry act is the mock's injected/requests
    ("сбой 2/3" on the recording), and follows the counters when they change."""
    result = recorded("D05")
    badges = [f["badges"].get("primary") for f in act_frames("D05", 0, result)]
    assert {"text": "сбой 2/3", "kind": "err"} in badges
    result["transient"]["mock"]["primary"] = {"requests": 5, "injected": 4}
    badges = [f["badges"].get("primary") for f in act_frames("D05", 0, result)]
    assert {"text": "сбой 4/5", "kind": "err"} in badges
    assert {"text": "сбой 2/3", "kind": "err"} not in badges


def test_s8_1_d01_has_one_request_per_act() -> None:
    """§8.1, order of frames, rule 4: D01 tells /analyze and the workflow as two acts,
    each with its own "Обработать обращение" and question to the room."""
    module = run.REGISTRY["D01"]
    assert [a.call for a in module.ACTS] == ["POST /analyze", "POST /analyze/workflow (optimized)"]
    assert all(a.question and not a.direct for a in module.ACTS)
    assert "workflow" not in module.ACTS[0].keys and "analyze" not in module.ACTS[1].keys


def test_s8_1_d01_act_1_is_one_call_without_a_draft_reply() -> None:
    """§8.1: act 1 goes employee → app → gateway → primary and back hop by hop, shows the
    one provider call the mock counted, and the employee gets category, priority and
    summary, no draft reply; the trace step comes after the answer."""
    frames = act_frames("D01", 0)
    packets = [(f["packet"]["edge"], f["packet"]["back"]) for f in frames if f["packet"]]
    assert packets[:6] == [
        ("client_app", False),
        ("app_gw", False),
        ("gw_primary", False),
        ("gw_primary", True),
        ("app_gw", True),
        ("client_app", True),
    ]
    views = [i for i, f in enumerate(frames) if "view" in f]
    assert views == [5]
    view = frames[5]["view"]
    assert view["category"] and view["priority"] and view["summary"]
    assert view["suggested_reply"] is None
    assert {"text": "+1 вызов", "kind": "info"} in [f["badges"].get("primary") for f in frames]
    assert frames[-1]["packet"]["edge"] == "app_phoenix" and "5 span" in frames[-1]["caption"]


def test_s8_1_d01_act_2_tells_the_workflow_call_by_call() -> None:
    """§8.1, rule 2: act 2 is classify (out to primary, back to the app), the app's own
    context step with no gateway hop, respond (out and back), then the draft reply to the
    employee; models and tokens per call come from the trace, the call count from the
    mock; the Phoenix step after the answer compares the two traces."""
    result = recorded("D01")
    frames = act_frames("D01", 1, result)
    packets = [(f["packet"]["edge"], f["packet"]["back"]) if f["packet"] else None for f in frames]
    assert packets[:11] == [
        ("client_app", False),
        ("app_gw", False),
        ("gw_primary", False),
        ("gw_primary", True),
        ("app_gw", True),
        None,
        ("app_gw", False),
        ("gw_primary", False),
        ("gw_primary", True),
        ("app_gw", True),
        ("client_app", True),
    ]
    context = frames[5]
    assert context["nodes"] == {"app": "active"} and "app" in context["badges"]
    assert "2 записи" in context["caption"]
    assert "support-fast" in frames[2]["caption"] and "support-smart" in frames[7]["caption"]
    assert "125/23" in text_of(frames[3:4]) and "177/42" in text_of(frames[8:9])
    assert "2 вызова" in frames[9]["caption"]
    assert [i for i, f in enumerate(frames) if "view" in f] == [10]
    assert frames[10]["view"]["suggested_reply"]
    assert "10 span" in frames[-1]["caption"] and "5 span" in frames[-1]["caption"]

    # The models and the count follow the data: nothing is written into the captions.
    spans = result["traces"]["workflow"]["spans"]
    next(s for s in spans if s["model"] == "support-fast")["model"] = "model-x"
    result["mock_requests"][2]["primary"] = 9
    changed = act_frames("D01", 1, result)
    assert "model-x" in changed[2]["caption"] and "8 вызовов" in changed[9]["caption"]


def test_pl4_d01_cli_runs_act_1_then_act_2(monkeypatch: pytest.MonkeyPatch) -> None:
    """PL4: the CLI's run() of D01 is /analyze, then the workflow, with the mock counters
    read before, between and after, so check() sees the same three readings as before
    the split; each trace is looked up by its own request ID."""
    from contextlib import contextmanager

    module = run.REGISTRY["D01"]
    posts: list[str] = []
    counts = iter(
        [{"primary": 0, "backup": 0}, {"primary": 1, "backup": 0}, {"primary": 3, "backup": 0}]
    )

    class Fake:
        def mock_requests(self) -> dict:
            return next(counts)

        def app_post(self, path: str, body: dict) -> dict:
            posts.append(path)
            return {"status": 200, "body": {"request_id": f"rid-{len(posts)}"}}

    looked: list[tuple[str, int]] = []

    class Phoenix:
        def wait_for_trace(self, request_id: str, min_spans: int) -> tuple:
            looked.append((request_id, min_spans))
            return None, []

        def close(self) -> None:
            pass

    @contextmanager
    def connect():
        yield Fake()

    monkeypatch.setattr(common, "connect", connect)
    monkeypatch.setattr(stand, "connect_phoenix", Phoenix)
    result = module.run()
    assert posts == ["/analyze", "/analyze/workflow"]
    assert [c["primary"] for c in result["mock_requests"]] == [0, 1, 3]
    assert looked == [
        ("rid-1", stand.ANALYZE_TRACE_SPANS),
        ("rid-2", stand.WORKFLOW_TRACE_SPANS),
    ]
    assert set(result["traces"]) == {"analyze", "workflow"}


def test_t21_d05_failing_app_call_shows_the_error_view() -> None:
    """T21, §8.1: the bounded-failure act draws the app's 502 as an error view with the
    gateway's refusal, from the recorded app response."""
    result = recorded("D05")
    views = [f["view"] for f in act_frames("D05", 3, result) if "view" in f]
    assert views and views[-1]["kind"] == "error"
    assert views[-1]["status"] == result["bounded"]["call"]["status"] == 502
    assert views[-1]["error_type"] == "upstream_error"


# --- the page (T19) ---------------------------------------------------------------------


def page_files() -> dict[str, str]:
    return {p.name: p.read_text(encoding="utf-8") for p in sorted(PAGE.iterdir())}


def test_t19_page_has_no_external_url_and_calls_only_its_own_api() -> None:
    """T19, §8.1: the page is plain HTML, CSS and JS with no URL of any host (no CDN, no
    web fonts), loads only its own files and fetches only the panel's /api/."""
    files = page_files()
    assert set(files) == {"index.html", "panel.css", "panel.js"}
    for name, text in files.items():
        assert not re.search(
            r"https?:|//[a-z0-9.-]+\.[a-z]{2,}|@import|url\(\s*['\"]?http", text, re.I
        ), name
    html = files["index.html"]
    assert re.findall(r'(?:href|src)="([^"]+)"', html) == ["panel.css", "panel.js"]
    js = files["panel.js"]
    targets = re.findall(r"api\(\"(?:GET|POST)\",\s*([`\"][^`\"]+)", js)
    assert targets and all(t[1:].startswith("/api/") for t in targets)
    assert js.count("fetch(") == 1


def test_t19_page_holds_no_key_or_secret() -> None:
    """T19, invariant 1, 2: no key-shaped value and no secret name in the page files."""
    for name, text in page_files().items():
        assert not re.search(r"sk-[A-Za-z0-9]{8,}|mock-[0-9a-f]{16,}|Bearer ", text), name
        for secret in panel.ENV_SECRETS:
            assert secret not in text, (name, secret)


def test_t19_panel_listens_on_loopback_and_port_from_env(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """T19, §8.1, §10: 127.0.0.1, PANEL_PORT or 8200."""
    assert panel.HOST == "127.0.0.1"
    monkeypatch.delenv("PANEL_PORT", raising=False)
    monkeypatch.setattr(stand, "ENV_FILE", Path("/nonexistent/.env"))
    assert panel.port() == 8200
    monkeypatch.setenv("PANEL_PORT", "8299")
    assert panel.port() == 8299


# --- the panel process with fake scenarios (T19, PL4) ------------------------------------

MASTER = "fake-master-0123456789abcdef"
VIRTUAL = "fake-virtual-abcdef0123456789"


@pytest.fixture
def secret_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    env = tmp_path / ".env"
    env.write_text(
        f"LITELLM_MASTER_KEY={MASTER}\nLITELLM_SALT_KEY=salt-0123456789abcdef\n"
        "MOCK_PROVIDER_KEY=mock-0123456789abcdef01\nPOSTGRES_PASSWORD=pg-0123456789abcdef\n",
        encoding="utf-8",
    )
    keys = tmp_path / ".env.keys"
    keys.write_text(f"ALPHA_KEY={VIRTUAL}\n", encoding="utf-8")
    monkeypatch.setattr(stand, "ENV_FILE", env)
    monkeypatch.setattr(stand, "ENV_KEYS_FILE", keys)
    for name in panel.ENV_SECRETS:
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr(panel, "real_profile", lambda: False)


def test_t19_secrets_cover_the_cost_and_real_keys(secret_env: None) -> None:
    """T19, §5, invariant 1: the panel's scrub list holds every value of .env.keys, the
    cost-* keys and the real profile's REAL_APP_KEY among them, and their gateway hashes."""
    names = ("COST_BASELINE_KEY", "COST_CONTEXT_KEY", "COST_OPTIMIZED_KEY", "COST_MODELS_KEY")
    values = {name: f"sk-{name.lower()}-0123456789" for name in (*names, "REAL_APP_KEY")}
    stand.ENV_KEYS_FILE.write_text(
        "".join(f"{k}={v}\n" for k, v in values.items()), encoding="utf-8"
    )
    hidden = panel.secrets()
    for value in values.values():
        assert {value, stand.key_hash(value)} <= hidden
    body = {"note": " ".join(values.values()), "token": stand.key_hash(values["REAL_APP_KEY"])}
    scrubbed = json.dumps(panel.scrub(body, hidden))
    assert not any(v in scrubbed for v in values.values())


def fake_module(sid: str = "D01", fail: str | None = None) -> types.ModuleType:
    """A scenario whose acts return the stand's secrets in every shape a result could hold
    them: a key value, a gateway hash, a `token` field, an error text."""
    module = types.ModuleType(f"fake_{sid}")
    module.ID, module.TITLE, module.GOAL, module.IMITATION = sid, "Тест", "Цель", None
    module.EXPECTATIONS = {"first": "первый акт", "second": "второй акт"}
    module.ACTS = tuple(
        common.Act(f"акт {k}", "вопрос", "T-01", (f"a{k}",), "team", "model", "call")
        for k in range(2)
    )
    module.setups = 0

    def setup() -> None:
        module.setups += 1
        if fail == "setup":
            raise stand.StandError(f"gateway said {MASTER}")

    def run_act(k: int, state: dict) -> dict:
        if fail == "act":
            raise RuntimeError(VIRTUAL)
        state[f"a{k}"] = {
            "status": 200,
            "token": stand.key_hash(VIRTUAL),
            "key_name": "sk-...abcd",
            "echo": f"Bearer {VIRTUAL}",
            "hash": stand.key_hash(VIRTUAL),
        }
        return common.act_result(module.ACTS, k, state)

    def frames(act: dict) -> list[dict]:
        value = act[f"a{act['act']}"]
        return [fr.frame(f"ответ {value['status']} {value['echo']}", packet="client_app")]

    def check(result: dict) -> list[Failure]:
        return [] if {"a0", "a1"} <= set(result) else [Failure("second", "нет второго акта")]

    module.setup, module.run_act, module.frames, module.check = setup, run_act, frames, check
    return module


PANEL_PORT = 8200
OWN = f"http://127.0.0.1:{PANEL_PORT}"


def client(*modules: types.ModuleType, base_url: str = OWN) -> TestClient:
    """The panel as its own page calls it: Host 127.0.0.1 on the panel's port."""
    app = panel.create_app({m.ID: m for m in modules}, panel_port=PANEL_PORT)
    return TestClient(app, base_url=base_url)


def assert_clean(text: str) -> None:
    for secret in (MASTER, VIRTUAL, stand.key_hash(VIRTUAL), "salt-0123", "mock-0123", "pg-0123"):
        assert secret not in text


def test_t19_no_secret_reaches_any_panel_response(secret_env: None) -> None:
    """T19, invariant 1, 2: whatever an act returns, the panel's responses (catalogue,
    setup, acts with result, frames and verdict, errors) carry no .env secret, no
    virtual key and no gateway hash of one; key fields are masked."""
    c = client(fake_module())
    texts = [c.get("/").text, c.get("/panel.js").text, c.get("/api/scenarios").text]
    texts.append(c.post("/api/scenarios/D01/setup").text)
    first = c.post("/api/scenarios/D01/acts/0")
    second = c.post("/api/scenarios/D01/acts/1")
    assert first.status_code == second.status_code == 200
    texts += [first.text, second.text]
    assert first.json()["result"]["a0"]["token"] == panel.MASK
    assert first.json()["result"]["a0"]["key_name"] == panel.MASK
    assert "Bearer ***" in first.json()["frames"][0]["caption"]
    texts.append(client(fake_module(fail="setup")).post("/api/scenarios/D01/setup").text)
    broken = client(fake_module(fail="act"))
    broken.post("/api/scenarios/D01/setup")
    error = broken.post("/api/scenarios/D01/acts/0")
    assert error.status_code == 500
    texts.append(error.text)
    for text in texts:
        assert_clean(text)


def test_s8_1_acts_run_in_order_after_setup_and_the_last_gives_the_verdict(
    secret_env: None,
) -> None:
    """§8.1, PL4: an act runs only after the scenario's setup and only in order; the last
    act returns the verdict of the scenario's own check, marks per expectation as the
    CLI prints them."""
    module = fake_module()
    c = client(module)
    assert c.post("/api/scenarios/D01/acts/0").status_code == 409
    assert c.post("/api/scenarios/D01/setup").status_code == 200
    assert module.setups == 1
    assert c.post("/api/scenarios/D01/acts/1").status_code == 409
    first = c.post("/api/scenarios/D01/acts/0").json()
    assert first["act"] == 0 and first["last"] is False and "verdict" not in first
    assert c.post("/api/scenarios/D01/acts/0").status_code == 409
    last = c.post("/api/scenarios/D01/acts/1").json()
    assert last["last"] is True
    assert last["verdict"]["passed"] is True
    assert last["verdict"]["outcome"] == "ПРОЙДЕН"
    assert [e["ok"] for e in last["verdict"]["expectations"]] == [True, True]
    assert c.post("/api/scenarios/D01/acts/2").status_code == 404
    # A new setup starts the scenario over.
    assert c.post("/api/scenarios/D01/setup").status_code == 200
    assert c.post("/api/scenarios/D01/acts/0").status_code == 200


def test_s8_1_verdict_marks_the_failed_expectation() -> None:
    """§8.1, PL4: the verdict is the check's: a failed expectation is marked with its
    detail, the outcome counts the failures."""
    module = fake_module()
    verdict = panel.verdict(module, {"a0": {}})
    assert verdict["passed"] is False
    assert verdict["outcome"] == "НЕ ПРОЙДЕН (замечаний: 1)"
    assert verdict["expectations"][1] == {
        "text": "второй акт",
        "ok": False,
        "details": ["нет второго акта"],
    }


def test_s8_1_one_action_at_a_time(secret_env: None) -> None:
    """§8.1: the stand is shared: while one action runs another is refused with 409."""
    module = fake_module()
    c = client(module)
    app_panel = panel.Panel({"D01": module})
    with app_panel._exclusive(), pytest.raises(panel.Busy):
        app_panel.setup("D01")
    assert c.post("/api/scenarios/D01/setup").status_code == 200


def test_s8_1_stand_errors_become_plain_messages(secret_env: None) -> None:
    """§8.1: a stand error is a 502 with a Russian message (scrubbed), an unknown or not
    yet built scenario is 404."""
    response = client(fake_module(fail="setup")).post("/api/scenarios/D01/setup")
    assert response.status_code == 502
    assert response.json()["error"].startswith("Стенд ответил ошибкой")
    assert "***" in response.json()["error"]
    missing = client(fake_module()).post("/api/scenarios/D12/setup")
    assert missing.status_code == 404


@pytest.mark.parametrize(
    ("error", "status", "start"),
    [
        (stand.StandError("gateway: connection refused"), 502, "Стенд ответил ошибкой"),
        (RuntimeError("bug"), 500, "Непредвиденная ошибка панели: RuntimeError"),
    ],
)
def test_smf4_panel_shows_the_note_an_act_attached_to_its_error(
    secret_env: None, error: Exception, status: int, start: str
) -> None:
    """Intent d15-more-failures, Smf-4: a note an act attached to its error (D15 act 7:
    the limit not put back) is shown in the page's message after the error itself."""
    note = "лимит ключа alpha-app НЕ возвращён: RuntimeError; make reset"
    error.add_note(note)
    module = fake_module()

    def run_act(k: int, state: dict) -> dict:
        raise error

    module.run_act = run_act
    c = client(module)
    assert c.post("/api/scenarios/D01/setup").status_code == 200
    response = c.post("/api/scenarios/D01/acts/0")
    assert response.status_code == status
    message = response.json()["error"]
    assert message.startswith(start) and message.endswith(note)


@pytest.mark.parametrize(
    "origin",
    [
        "https://evil.example",
        "http://127.0.0.1:9999",
        "http://localhost.evil.example:8200",
        "null",
        f"https://127.0.0.1:{PANEL_PORT}",
    ],
)
def test_t19_state_change_from_another_origin_is_refused(secret_env: None, origin: str) -> None:
    """T19, §8.1: a page of another origin in the same browser cannot reset the stand or
    run an act: setup and acts with a foreign Origin are 403 and nothing runs."""
    module = fake_module()
    c = client(module)
    for path in ("/api/scenarios/D01/setup", "/api/scenarios/D01/acts/0"):
        response = c.post(path, headers={"Origin": origin})
        assert response.status_code == 403, path
    assert module.setups == 0


@pytest.mark.parametrize(
    "host", ["evil.example:8200", "127.0.0.1:9999", "localhost", "192.0.2.10:8200", ""]
)
def test_t19_state_change_with_a_foreign_host_is_refused(secret_env: None, host: str) -> None:
    """T19, §8.1: DNS rebinding: a request whose Host is not 127.0.0.1/localhost on the
    panel's port is refused with 403 even without an Origin, and nothing runs."""
    module = fake_module()
    c = client(module)
    response = c.post("/api/scenarios/D01/setup", headers={"Host": host})
    assert response.status_code == 403
    assert module.setups == 0


@pytest.mark.parametrize("name", ["127.0.0.1", "localhost"])
def test_t19_panel_page_keeps_working_from_its_own_origin(secret_env: None, name: str) -> None:
    """T19, §8.1: the panel's own page (Origin = its own address, or none sent) runs setup
    and acts; reading the page and the catalogue is unaffected."""
    module = fake_module()
    own = f"http://{name}:{PANEL_PORT}"
    c = client(module, base_url=own)
    assert c.get("/").status_code == 200
    assert c.get("/api/scenarios").status_code == 200
    assert c.post("/api/scenarios/D01/setup", headers={"Origin": own}).status_code == 200
    assert c.post("/api/scenarios/D01/acts/0", headers={"Origin": own}).status_code == 200
    assert c.post("/api/scenarios/D01/acts/1").status_code == 200
    assert module.setups == 1


def test_s8_1_catalogue_groups_scenarios_by_session(secret_env: None) -> None:
    """§8.1, D19: the scenario bar follows the sessions of the program; an ID that is not
    in the registry is listed as unavailable; the catalogue gives the acts, the 16
    fixtures and the real UIs on 127.0.0.1."""
    body = TestClient(panel.create_app()).get("/api/scenarios").json()
    sessions = [[i["id"] for i in s["items"]] for s in body["sessions"]]
    assert sessions == [
        ["D01", "D02", "D03"],
        ["D15", "D04", "D05", "D12", "D13", "D10", "D11"],
        ["D06", "D07", "D09", "D14"],
    ]
    available = {i["id"] for s in body["sessions"] for i in s["items"] if i["available"]}
    assert available == set(run.REGISTRY)
    assert len(body["fixtures"]) == 16
    assert body["scenarios"]["D05"]["imitation"] == run.REGISTRY["D05"].IMITATION
    assert [a["name"] for a in body["scenarios"]["D05"]["acts"]] == [
        a.name for a in run.REGISTRY["D05"].ACTS
    ]
    assert all(url.startswith("http://127.0.0.1:") for url in body["ui"].values())
    assert body["real_profile"] is False


def test_t19_scrub_masks_nested_secrets_and_key_fields() -> None:
    """T19: scrub replaces a secret anywhere in a string, in lists and dicts, and masks
    the key fields whatever their value; other values are kept."""
    hidden = {"sk-abcdefgh12345678"}
    value = {
        "a": ["x sk-abcdefgh12345678 y", {"token": "anything", "key_name": None}],
        "n": 3,
    }
    assert panel.scrub(value, hidden) == {
        "a": ["x *** y", {"token": "***", "key_name": None}],
        "n": 3,
    }


# --- page review on the stand (§8.1, 2026-11-13) ----------------------------------------


class FakeClock:
    """A monotonic clock the fake stand moves: calls and sleeps take the time given."""

    def __init__(self) -> None:
        self.now = 1000.0

    def monotonic(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.now += seconds


def run_d05_recovery(monkeypatch: pytest.MonkeyPatch, cut_at: int = 3) -> tuple[dict, list]:
    """Act 5 of D05 on a fake stand that behaves as the real one did on the panel: with
    the primary failing, requests 1..cut_at-1 try it three times and fall back, request
    `cut_at` tries it once (the gateway put it into cooldown); after the fix two polls
    are served by the backup and the third by the primary. Each failing request takes 5 s."""
    from contextlib import contextmanager

    module = run.REGISTRY["D05"]
    clock = FakeClock()
    events: list = []
    counters = {"primary": {"requests": 0, "injected": 0}, "backup": {"requests": 0, "injected": 0}}
    state = {"failing": False, "requests": 0, "polls": 0}

    class Mock:
        def reset(self) -> None:
            events.append("reset")
            state["failing"] = False
            for c in counters.values():
                c.update(requests=0, injected=0)

        def set_mode(self, deployment: str, **mode: Any) -> dict:
            events.append(("set_mode", deployment, mode.get("mode")))
            state["failing"] = True
            return {}

        def counters(self) -> dict:
            return copy.deepcopy(counters)

    class Fake:
        keys = {"ALPHA_KEY": "fake-key"}
        mock = Mock()

    def gateway_call(s: Any, key: str) -> dict:
        if state["failing"]:
            state["requests"] += 1
            tries = 1 if state["requests"] >= cut_at else 3
            counters["primary"]["requests"] += tries
            counters["primary"]["injected"] += tries
            counters["backup"]["requests"] += 1
            clock.now += 5
            served = "backup"
        else:
            state["polls"] += 1
            served = "primary" if state["polls"] >= 3 else "backup"
            counters[served]["requests"] += 1
        events.append(("call", served))
        fallbacks = "1" if served == "backup" else "0"
        return {
            "status": 200,
            "headers": {"x-litellm-attempted-fallbacks": fallbacks},
            "served_by": served,
            "model": "support-smart",
            "error_type": None,
            "duration_ms": 30,
        }

    @contextmanager
    def connect():
        yield Fake()

    monkeypatch.setattr(common, "connect", connect)
    monkeypatch.setattr(module, "gateway_call", gateway_call)
    monkeypatch.setattr(module, "time", clock)
    st: dict = {}
    module.run_act(4, st)
    return st, events


def test_s8_1_d05_recovery_act_makes_its_own_cooldown_then_fixes_and_polls(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """§8.1 page review, D05 act 5 is self-contained: it breaks the primary, sends
    requests until the gateway cuts one short (cooldown), fixes the mock, then polls; the
    measured time runs from the fix, not from the start of the act."""
    st, events = run_d05_recovery(monkeypatch)
    rec = st["recovery"]
    assert events == [
        "reset",
        ("set_mode", "primary", "error"),
        ("call", "backup"),
        ("call", "backup"),
        ("call", "backup"),
        "reset",  # the fix: polling starts only after it
        ("call", "backup"),
        ("call", "backup"),
        ("call", "primary"),
    ]
    calls = rec["outage"]["calls"]
    assert [c["primary_calls"] for c in calls] == [3, 3, 1]
    assert [c["primary_failed"] for c in calls] == [3, 3, 1]
    assert rec["polls"] == 3 and rec["meanwhile_served"] == ["backup"]
    assert rec["meanwhile"]["served_by"] == "backup"
    # Two 1 s sleeps after the fix; the 15 s of failing requests are not counted.
    assert rec["duration_ms"] == 2000
    record = recorded("D05")
    record["recovery"] = rec
    assert run.REGISTRY["D05"].check(record) == []


def test_s8_1_d05_recovery_outage_stops_at_the_bound(monkeypatch: pytest.MonkeyPatch) -> None:
    """Invariant 5, §8.1: if the gateway never cuts a request short, act 5 stops after
    MAX_OUTAGE_CALLS failing requests and check names the recovery expectation."""
    module = run.REGISTRY["D05"]
    st, events = run_d05_recovery(monkeypatch, cut_at=99)
    calls = st["recovery"]["outage"]["calls"]
    assert len(calls) == module.MAX_OUTAGE_CALLS
    assert events[1 + module.MAX_OUTAGE_CALLS + 1] == "reset"
    record = recorded("D05")
    record["recovery"] = st["recovery"]
    assert {f.expectation for f in module.check(record)} == {"recovery"}


def test_s8_1_d05_recovery_frames_draw_cooldown_backup_then_primary(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """§8.1 page review: act 5's map shows the primary failing and going into cooldown,
    the backup answering while it cools, and the primary's answer with the time measured
    from the fix; every request goes out and back in order."""
    st, _ = run_d05_recovery(monkeypatch)
    frames = run.REGISTRY["D05"].frames(common.act_result(run.REGISTRY["D05"].ACTS, 4, st))
    text = text_of(frames)
    # Requests 1-2 tried the primary in full: one step with a count (rule 2).
    assert {"text": "сбой 3/3 ×2", "kind": "err"} in [f["badges"].get("primary") for f in frames]
    group = next(f for f in frames if f.get("counter") == "запросы 1–2")
    assert group["badges"]["backup"]["text"] == "200 · 2 вызова"
    assert "Запрос 3: primary — 1 вызов со сбоем вместо 3" in text
    assert {"text": "cooldown", "kind": "warn"} in [f["badges"].get("primary") for f in frames]
    counter = [f for f in frames if "counter" in f][-1]
    assert counter["badges"]["backup"]["text"] == "200 · 2 вызова"
    assert "через 2,0 с после починки" in frames[-1]["caption"]
    assert frames[-1]["view"]["served_by"] == "primary"
    waits = [f for f in frames if "wait" in f]
    # First the wait that clears act 4's fail count (before any request), then the
    # cooldown wait.
    assert len(waits) == 2 and not any(w["packet"] for w in waits)
    assert "забудет сбои акта 4" in waits[0]["caption"] and frames.index(waits[0]) == 0
    assert frames.index(waits[1]) < frames.index(counter)
    assert order_problems(frames, direct=True) == []
    # The primary already cooling when the act starts (the CLI's shape before act 3 was
    # added; still possible if the panel's acts run quickly): one request, no primary call.
    cooling = recorded("D05")
    last = cooling["recovery"]["outage"]["calls"][-1]
    cooling["recovery"]["outage"]["calls"] = [{**last, "primary_calls": 0, "primary_failed": 0}]
    cooled = act_frames("D05", 4, cooling)
    assert "primary уже в cooldown после прошлых сбоев" in text_of(cooled)
    assert order_problems(cooled, direct=True) == []
    # The CLI's shape now (intent session2-ab-pairs): requests 1-2 in full, 3 cut short.
    cli = act_frames("D05", 4)
    assert "Запрос 3: primary — 1 вызов со сбоем вместо 3" in text_of(cli)
    assert order_problems(cli, direct=True) == []
    assert "0,0 с" not in text


def test_sab1_d05_act3_frames_wait_then_the_same_request_without_fallback() -> None:
    """Intent session2-ab-pairs, Sab-1, §8.1: act 3 shows its wait first as its own step
    with the measured time, then the direct request from the gateway to the primary and
    back with the primary's 503; the backup is drawn as not called, the caption names the
    one new body field; frames keep the order rules."""
    module = run.REGISTRY["D05"]
    result = recorded("D05")
    frames = act_frames("D05", 2, result)
    assert frames[0].get("wait") == module.ACTS[2].wait and not frames[0]["packet"]
    assert fr.seconds(result["no_fallback"]["wait"]["duration_ms"]) in frames[0]["caption"]
    assert [f["wait"] for f in frames if "wait" in f] == [module.ACTS[2].wait]
    assert {f["packet"]["edge"] for f in frames if f["packet"]} == {"gw_primary"}
    assert "disable_fallbacks: true" in text_of(frames)
    last = frames[-1]
    assert last["view"]["status"] == result["no_fallback"]["call"]["status"] == 503
    assert last["badges"]["primary"] == {"text": "сбой 3/3", "kind": "err"}
    assert last["badges"]["backup"]["text"] == "не вызывался · 0 вызовов"
    assert order_problems(frames, direct=True) == []


def test_sab2_d15_frames_mark_only_the_mock_failure_as_imitation() -> None:
    """Intent session2-ab-pairs, Sab-2, §8.1: act 2's first frame names the mock failure
    as imitation, act 3's names the broken file as a real error, not imitation; the
    panel's imitation badge says the same."""
    act2 = text_of(act_frames("D15", 1)[:1]).lower()
    act3 = act_frames("D15", 2)[0]["caption"].lower()
    assert "имитация" in act2 and "mock-провайдер" in act2
    assert "не имитация" in act3 and "настоящая ошибка" in act3
    assert "имитация" not in text_of(act_frames("D15", 0)).lower()
    imitation = run.REGISTRY["D15"].IMITATION.lower()
    assert "акт 2 — имитация" in imitation and "акт 3 — настоящая" in imitation


def test_sab2_s8_1_d15_act1_frames_follow_the_observed_result() -> None:
    """Intent session2-ab-pairs, Sab-2, §8.1 (frames from the real result): on the
    recording act 1 draws both model steps out to the primary and back and the primary's
    counter badge "200 · 2 вызова". When act 1 fails instead, with the gateway refusing
    classify before any provider call (a 429 recorded on llm.chat, no litellm_request,
    the mock at 0), the map shows only what happened: classify to the gateway and back
    red, no provider hop, no load_context or respond, no green provider badge, then the
    502 to the employee."""
    result = recorded("D15")
    frames = act_frames("D15", 0, result)
    edges = [f["packet"]["edge"] for f in frames if f["packet"]]
    assert edges.count("gw_primary") == 4
    assert {"text": "200 · 2 вызова", "kind": "ok"} in [f["badges"].get("primary") for f in frames]
    assert "Так выглядит здоровый запрос" in text_of(frames)

    root = "POST /analyze/workflow"
    failed = {
        "status": 502,
        "request_id_header": result["ok"]["request_id"],
        "body": {"error": {"type": "upstream_error", "upstream_status": 429}},
    }
    result["ok"].update(
        call=failed,
        mock={"primary": {"requests": 0, "injected": 0}, "backup": {"requests": 0, "injected": 0}},
        spans=[
            {"name": root, "depth": 0, "status": "ERROR", "message": "HTTP 502"},
            {"name": "classify", "depth": 1, "status": "ERROR", "message": "upstream_error"},
            {
                "name": "llm.chat",
                "depth": 2,
                "status": "ERROR",
                "model": "support-fast",
                "upstream_status": 429,
            },
            {
                "name": "litellm_proxy_request",
                "depth": 3,
                "status": "ERROR",
                "model": "support-fast",
            },
        ],
    )
    frames = act_frames("D15", 0, result)
    edges = [f["packet"]["edge"] for f in frames if f["packet"]]
    assert "gw_primary" not in edges and "gw_backup" not in edges
    assert not {"gw_primary", "gw_backup"} & {e for f in frames for e in f["lit"] + f["ok"]}
    assert all(f["badges"].get("primary", {}).get("kind") != "ok" for f in frames)
    text = text_of(frames)
    for absent in ("load_context", "контекст", "respond", "здоровый"):
        assert absent not in text, absent
    assert [f["caption"].split(":")[0] for f in frames if f["packet"]][:2] == [
        "Сотрудник отправляет обращение T-01",
        "Шаг classify",
    ]
    back = next(f for f in frames if (f["packet"] or {}) == {"edge": "app_gw", "back": True})
    assert "app_gw" in back["err"] and "до провайдера запрос не дошёл" in back["caption"]
    view = next(f["view"] for f in frames if "view" in f)
    assert (view["status"], view["error_type"]) == (502, "upstream_error")
    assert order_problems(frames, direct=False) == []


def test_sab2_d15_act2_draws_each_try_and_stops_after_classify() -> None:
    """Intent session2-ab-pairs, Sab-2, §8.1 rule 2: act 2 draws each of the primary's
    three failed tries out and back, then the 502 back to the employee; no respond step
    is drawn; the trace frame names its red spans and the one litellm_request span."""
    frames = act_frames("D15", 1)
    tries = [f for f in frames if (f["packet"] or {}).get("edge") == "gw_primary"]
    assert [f["packet"]["back"] for f in tries] == [False, True] * 3
    assert {"text": "сбой 3/3", "kind": "err"} in [f["badges"].get("primary") for f in frames]
    view = next(f["view"] for f in frames if "view" in f)
    assert (view["status"], view["error_type"], view["upstream_status"]) == (
        502,
        "upstream_error",
        503,
    )
    text = text_of(frames)
    assert "respond на primary" not in text and "load_context и respond не начинаются" in text
    assert "с ERROR 5" in text and "один span litellm_request" in text
    assert order_problems(frames, direct=False) == []


def test_sab2_d15_act3_never_reaches_the_gateway_and_shows_the_restore() -> None:
    """Intent session2-ab-pairs, Sab-2, Sab-3, §8.1: act 3's request goes employee → app
    and back with the 500; no gateway or provider edge is drawn; a frame after the
    answer says the file was restored (or not, from the result); the trace frame names
    the lone red root."""
    result = recorded("D15")
    frames = act_frames("D15", 2, result)
    drawn = {e for f in frames for e in f["lit"] + f["ok"] + f["err"]}
    drawn |= {f["packet"]["edge"] for f in frames if f["packet"]}
    assert drawn <= {"client_app", "app_phoenix"}
    view = next(f["view"] for f in frames if "view" in f)
    assert (view["status"], view["error_type"]) == (500, "workflow_config_error")
    text = text_of(frames)
    assert "восстановлен сразу после запроса" in text and "один красный корень" in text
    result["app_failure"]["restored"] = False
    assert "НЕ восстановлен" in text_of(act_frames("D15", 2, result))
    assert order_problems(frames, direct=False) == []


def test_sab6_s8_1_d15_act4_shows_the_gateway_down_then_back() -> None:
    """Intent session2-ab-pairs, Sab-6, §8.1: act 4 first names the mock's delay as the
    one extra condition; the request goes employee → app → gateway → primary; the kill
    is the broken return on gw_primary with the gateway node off; the app's red return
    and the employee's 502 follow with the gateway still off; only after the answer
    (rule 5) the restart wait, the gateway back (ok, with its time to readiness), the
    gateway's log records and the trace; nothing is called imitation; frame order holds."""
    result = recorded("D15")
    entry = result["gateway_down"]
    frames = act_frames("D15", 3, result)
    assert order_problems(frames, direct=False) == []
    assert "Единственное дополнительное условие" in frames[0]["caption"]
    assert frames[0]["badges"]["primary"]["kind"] == "warn"
    packets = [(f["packet"]["edge"], f["packet"]["back"]) for f in frames if f["packet"]]
    assert packets[:6] == [
        ("client_app", False),
        ("app_gw", False),
        ("gw_primary", False),
        ("gw_primary", True),
        ("app_gw", True),
        ("client_app", True),
    ]
    kill = next(i for i, f in enumerate(frames) if f["caption"].startswith("Контейнер шлюза убит"))
    answer = next(i for i, f in enumerate(frames) if "view" in f)
    back = next(i for i, f in enumerate(frames) if f["caption"].startswith("Шлюз снова работает"))
    assert kill < answer < back
    assert all(frames[i]["nodes"].get("gw") == "off" for i in range(kill, answer + 1))
    assert "gw_primary" in frames[kill]["err"] and "app_gw" in frames[answer]["err"]
    assert frames[back]["nodes"]["gw"] == "ok"
    assert f"готов через {entry['gateway']['ready_s']} с" in frames[back]["caption"]
    assert any(f.get("wait") for f in frames[answer:back])
    view = frames[answer]["view"]
    assert (view["status"], view["error_type"]) == (502, "upstream_error")
    logs = next(f for f in frames if "Admin UI → Logs" in f["caption"])
    assert logs["badges"]["pg"]["text"] == "записей: 0" and "вызов не учтён" in logs["caption"]
    assert "имитация" not in text_of(frames).lower()
    assert "Пропал сам шлюз" in _d15_trace_caption(3, result)


def test_sab6_d15_act4_frames_from_what_happened() -> None:
    """Intent session2-ab-pairs, Sab-6, §8.1, invariant 3: a run where the request never
    reached the mock draws no provider hop and no kill; a gateway that did not come
    back is drawn as not ready; a log record removes «вызов не учтён»; a trace of another
    shape gets the observed counts and no diagnosis."""
    result = recorded("D15")
    entry = result["gateway_down"]
    entry.update(killed=False, mock={"primary": {"requests": 0, "injected": 0}})
    entry["gateway"]["ready"] = False
    entry["gateway_log"]["records"] = 1
    entry["spans"].append({"name": "litellm_request", "depth": 3, "status": "ERROR"})
    frames = act_frames("D15", 3, result)
    assert order_problems(frames, direct=False) == []
    edges = {f["packet"]["edge"] for f in frames if f["packet"]}
    assert "gw_primary" not in edges
    assert not any("убит (docker" in f["caption"] for f in frames)
    assert any("НЕ готов" in f["caption"] for f in frames)
    assert "вызов не учтён" not in text_of(frames)
    caption = _d15_trace_caption(3, result)
    assert "Пропал сам шлюз" not in caption and "span шлюза: 1" in caption


@pytest.mark.parametrize("killed", [False, True])
def test_sab6_s8_1_d15_act4_frames_from_a_200(killed: bool) -> None:
    """Intent session2-ab-pairs, Sab-6, §8.1, invariant 3: act 4 answered 200 (the kill
    missed it, or it came through a killed gateway) draws no broken app–gateway link,
    no «теряет соединение», no «остановилось на шаге classify» and no «вызов не учтён»;
    the employee's caption says what was observed."""
    result = recorded("D15")
    entry = result["gateway_down"]
    entry.update(killed=killed, kill_missed=not killed)
    if not killed:
        entry["timing"]["kill_ms"] = None
    entry["call"] = {"status": 200, "body": {"model": "support-smart"}}
    frames = act_frames("D15", 3, result)
    assert order_problems(frames, direct=False) == []
    assert not any("app_gw" in f["err"] for f in frames)
    text = text_of(frames)
    for claim in ("теряет соединение", "остановилось на шаге classify", "вызов не учтён"):
        assert claim not in text
    employee = next(f["caption"] for f in frames if f["caption"].startswith("Сотрудник получает"))
    assert "HTTP 200" in employee
    assert ("kill не запускали" in employee) is (not killed)
    assert ("убит (docker" in text) is killed
    assert ("Пропал сам шлюз" in _d15_trace_caption(3, result)) is killed
    # The recorded run still gets the full story.
    recorded_text = text_of(act_frames("D15", 3, recorded("D15")))
    assert "остановилось на шаге classify" in recorded_text


def _d15_trace_caption(k: int, result: dict) -> str:
    """The caption of the act's trace frame (the one with the span cards)."""
    frames = act_frames("D15", k, result)
    return next(f["caption"] for f in frames if any(c["label"] == "span шлюза" for c in f["cards"]))


def _with_gateway_span(r: dict) -> None:
    r["app_failure"]["spans"].append(
        {"depth": 1, "name": "litellm_proxy_request", "status": "ERROR"}
    )


def _root_not_red(r: dict) -> None:
    r["app_failure"]["spans"][0]["status"] = "UNSET"


def _not_500(r: dict) -> None:
    r["app_failure"]["call"]["status"] = 200


@pytest.mark.parametrize("mutate", [_with_gateway_span, _root_not_red, _not_500])
def test_sab2_d15_act3_diagnosis_only_on_a_lone_red_root(mutate: Any) -> None:
    """Intent session2-ab-pairs, Sab-2, §8.1, invariant 3: act 3's trace caption blames
    the application only for the app's 500 with a lone red root; a gateway span, a root
    not in ERROR or another status gives a caption with the observed counts and no
    diagnosis, while the cards still show what arrived."""
    result = recorded("D15")
    assert "Виновато приложение" in _d15_trace_caption(2, result)
    mutate(result)
    caption = _d15_trace_caption(2, result)
    assert "Виноват" not in caption and "один красный корень" not in caption
    gateway = sum(
        s["name"] in ("litellm_proxy_request", "litellm_request")
        for s in result["app_failure"]["spans"]
    )
    assert f"span шлюза: {gateway}" in caption
    assert f"{len(result['app_failure']['spans'])} span" in caption


def _gateway_spans_ok(r: dict) -> None:
    for s in r["dependency"]["spans"]:
        if s["name"] in ("litellm_proxy_request", "litellm_request"):
            s["status"] = "OK"


def _no_gateway_spans(r: dict) -> None:
    r["dependency"]["spans"] = [
        s
        for s in r["dependency"]["spans"]
        if s["name"] not in ("litellm_proxy_request", "litellm_request")
    ]


def _no_upstream_status(r: dict) -> None:
    for s in r["dependency"]["spans"]:
        s.pop("upstream_status", None)


def _app_answered_500(r: dict) -> None:
    r["dependency"]["call"]["status"] = 500


@pytest.mark.parametrize(
    "mutate", [_gateway_spans_ok, _no_gateway_spans, _no_upstream_status, _app_answered_500]
)
def test_sab2_d15_act2_diagnosis_only_on_red_gateway_spans_and_upstream(
    mutate: Any,
) -> None:
    """Intent session2-ab-pairs, Sab-2, §8.1, invariant 3: act 2's trace caption blames
    the dependency only for the app's 502 upstream_error with llm.chat in ERROR carrying
    upstream_status and every gateway span red; otherwise the observed counts, no
    diagnosis. «3 попытки — один span» only when the mock counted 3 calls and the trace
    has one litellm_request."""
    result = recorded("D15")
    caption = _d15_trace_caption(1, result)
    assert "Виновата зависимость" in caption and "3 попытки — один span" in caption
    other = copy.deepcopy(result)
    other["dependency"]["mock"]["primary"]["requests"] = 2
    caption = _d15_trace_caption(1, other)
    assert "Виновата зависимость" in caption and "попытки — один span" not in caption
    mutate(result)
    caption = _d15_trace_caption(1, result)
    assert "Виноват" not in caption and "попытки" not in caption
    assert "span шлюза:" in caption


def test_sab1_d05_act3_sends_act2_request_with_the_flag_after_the_rest_of_the_wait(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Intent session2-ab-pairs, Sab-1, Sab-4, §6.4: act 3 waits only what is left of the
    fail count after the last failing request (none if it has passed, the whole wait if
    this process saw none), sets the mock exactly as act 2 does, and sends act 2's call
    with `disable_fallbacks: true`; the mock is back to ok afterwards."""
    from contextlib import contextmanager

    module = run.REGISTRY["D05"]
    clock = FakeClock()
    events: list = []

    class Mock:
        def reset(self) -> None:
            events.append("reset")

        def set_mode(self, deployment: str, **mode: Any) -> dict:
            events.append(("set_mode", deployment, mode))
            return {}

        def counters(self) -> dict:
            return {"primary": {"requests": 3, "injected": 3}, "backup": {"requests": 0}}

    class Fake:
        keys = {"ALPHA_KEY": "fake-key"}
        mock = Mock()

    def gateway_call(s: Any, key: str, extra: Any = None) -> dict:
        events.append(("call", extra))
        return {"status": 503, "headers": {}, "served_by": None}

    @contextmanager
    def connect():
        yield Fake()

    monkeypatch.setattr(common, "connect", connect)
    monkeypatch.setattr(module, "gateway_call", gateway_call)
    monkeypatch.setattr(module, "time", clock)
    for last, waited in (
        (clock.now - 4, (module.FAIL_COUNT_WAIT_S - 4) * 1000),
        (clock.now - 60, 0),
        (None, module.FAIL_COUNT_WAIT_S * 1000),
    ):
        monkeypatch.setitem(module._last_failure, "at", last)
        events.clear()
        st: dict = {}
        module.run_act(2, st)
        assert st["no_fallback"]["wait"] == {"duration_ms": waited}
        assert events == [
            "reset",
            ("set_mode", "primary", {"mode": "error", "status": module.FAILURE_STATUS}),
            ("call", {"disable_fallbacks": True}),
            "reset",
        ]
    # The act's request counts as a failure: the next act 3 would wait again.
    assert module._last_failure["at"] == clock.now


@pytest.mark.parametrize("ago", [4.0, 60.0, None], ids=["4s", "60s", "unknown"])
def test_inv4_d05_act5_waits_out_act4s_fail_count_before_its_outage(
    monkeypatch: pytest.MonkeyPatch, ago: float | None
) -> None:
    """Invariant 4, §6.4, intent session2-ab-pairs: act 5 starts from a gateway with no
    fail count left by act 4, so its outage takes the same number of requests every run
    (observed 2026-11-24: 4 requests when act 5 began 0-5 s after act 4's 10-11 s, 3
    when 7-9 s): it waits what is left of FAIL_COUNT_WAIT_S after the last failing
    request (all of it if this process saw none) before the mock is broken; the wait is
    recorded and drawn first."""
    module = run.REGISTRY["D05"]
    full = module.FAIL_COUNT_WAIT_S
    expected = {4.0: full - 4, 60.0: 0.0, None: full}[ago]
    start = FakeClock().now
    monkeypatch.setitem(module._last_failure, "at", None if ago is None else start - ago)
    st, events = run_d05_recovery(monkeypatch)
    assert st["recovery"]["wait"] == {"duration_ms": round(expected * 1000)}
    # Nothing touched the mock before the wait was over: the first mock call is the
    # reset that starts the outage.
    assert events[0] == "reset" and events[1][0] == "set_mode"
    frames = act_frames("D05", 4, st)
    assert "забудет сбои акта 4" in frames[0]["caption"]


def run_d05_pair(monkeypatch: pytest.MonkeyPatch, last_failure: float | None) -> tuple:
    """setup, act 1, act 2 and act 3 of D05 on a fake gateway that keeps a fail count on
    the primary for the cooldown after its last failing request (§6.4): while it lasts, a
    failing request tries the primary once (cooldown) instead of 1 + retries. A failing
    request `last_failure` seconds of the fake clock ago (None: none) is the residue of an
    earlier pick of D05 in this process. The state and the time slept."""
    from contextlib import contextmanager

    module = run.REGISTRY["D05"]
    clock = FakeClock()
    gw: dict[str, Any] = {"failed_at": None, "mode": {}, "counts": {}}
    if last_failure is not None:
        gw["failed_at"] = clock.now - last_failure
    monkeypatch.setitem(module._last_failure, "at", gw["failed_at"])
    slept = {"s": 0.0}

    class Clock(FakeClock):
        def sleep(self, seconds: float) -> None:
            slept["s"] += seconds
            clock.sleep(seconds)

        def monotonic(self) -> float:
            return clock.now

    class Mock:
        def reset(self) -> None:
            gw["mode"], gw["counts"] = {}, {}

        def set_mode(self, deployment: str, **mode: Any) -> dict:
            gw["mode"][deployment] = mode
            return {}

        def counters(self) -> dict:
            return {d: {"requests": n, "injected": n} for d, n in gw["counts"].items()} | {
                d: {"requests": 0, "injected": 0}
                for d in ("primary", "backup")
                if d not in gw["counts"]
            }

    class Fake:
        keys = {"ALPHA_KEY": "fake-key"}
        mock = Mock()

    def gateway_call(s: Any, key: str, extra: Any = None) -> dict:
        clock.now += 1
        mode = gw["mode"].get("primary") or {}
        if mode.get("mode") != "error" or mode.get("fail_first_n"):
            return {"status": 200, "headers": {}, "served_by": "primary"}
        cooling = gw["failed_at"] is not None and clock.now - gw["failed_at"] < stand.COOLDOWN_S
        gw["counts"]["primary"] = 1 if cooling else module.TRIES
        gw["failed_at"] = clock.now
        if extra:
            return {"status": 429 if cooling else 503, "headers": {}, "served_by": None}
        gw["counts"]["backup"] = 1
        return {"status": 200, "headers": {}, "served_by": "backup"}

    @contextmanager
    def connect():
        yield Fake()

    monkeypatch.setattr(common, "connect", connect)
    monkeypatch.setattr(common, "ensure_seed", lambda: None)
    monkeypatch.setattr(module, "gateway_call", gateway_call)
    monkeypatch.setattr(module, "time", Clock())
    module.setup()
    state: dict = {}
    for k in range(3):
        module.run_act(k, state)
    return state, slept["s"]


@pytest.mark.parametrize("last_failure", [2.0, 10.0])
def test_sab1_d05_residual_fail_count_does_not_split_the_pair(
    monkeypatch: pytest.MonkeyPatch, last_failure: float
) -> None:
    """Intent session2-ab-pairs, apple to apple, Sab-1, §6.4: D05 picked again while the
    gateway still keeps a fail count from an earlier pick (stopped after act 2): setup
    waits the count out, so act 2 and act 3 meet the same gateway — the primary's full
    tries in both, 200 from the backup against 503."""
    state, _ = run_d05_pair(monkeypatch, last_failure)
    two, three = state["fallback"], state["no_fallback"]
    assert two["mock"]["primary"]["requests"] == three["mock"]["primary"]["requests"] == 3
    assert (two["call"]["status"], three["call"]["status"]) == (200, 503)


def test_sab1_d05_pair_adds_no_wait_before_act2_in_a_fresh_run(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Intent session2-ab-pairs, Sab-1: with no failing request seen in this process,
    setup, act 1 (healed by retries) and act 2 do not wait; only act 3 waits act 2's
    fail count out."""
    module = run.REGISTRY["D05"]
    state, slept = run_d05_pair(monkeypatch, None)
    waited = state["no_fallback"]["wait"]["duration_ms"]
    assert 0 < waited <= module.FAIL_COUNT_WAIT_S * 1000
    assert slept * 1000 == pytest.approx(waited, abs=1)
    assert state["no_fallback"]["mock"]["primary"]["requests"] == 3


def test_s8_1_d11_errors_act_records_the_gateways_tries(monkeypatch: pytest.MonkeyPatch) -> None:
    """§8.1 page review: the D11 errors act reads the mock's counters before and after the
    request, so the map shows the gateway's tries ("сбой 3/3") and the caption counts them."""
    from contextlib import contextmanager

    module = run.REGISTRY["D11"]
    readings = iter(
        [{"primary": {"requests": 5, "injected": 1}}, {"primary": {"requests": 8, "injected": 4}}]
    )

    class Mock:
        def set_mode(self, *a: Any, **k: Any) -> dict:
            return {}

        def reset(self) -> None:
            pass

        def counters(self) -> dict:
            return next(readings)

    class Fake:
        mock = Mock()

        def app_post(self, path: str, body: dict) -> dict:
            error = {"type": "upstream_error", "upstream_status": 500}
            return {"status": 502, "body": {"error": error}}

    class Receiver:
        def alerts(self, alert_type: str | None = None) -> list:
            return []

        def close(self) -> None:
            pass

    @contextmanager
    def connect():
        yield Fake()

    monkeypatch.setattr(common, "connect", connect)
    monkeypatch.setattr(stand, "connect_alerts", Receiver)
    monkeypatch.setattr(module, "ALERT_WAIT_S", 0)
    st: dict = {}
    module.run_act(1, st)
    assert st["errors"]["mock"] == {"primary": {"requests": 3, "injected": 3}}
    frames = module.frames(common.act_result(module.ACTS, 1, st))
    assert {"text": "сбой 3/3", "kind": "err"} in [f["badges"].get("primary") for f in frames]
    assert any("3 вызова — первый и 2 повтора" in f["caption"] for f in frames)


@pytest.mark.parametrize(("sid", "k"), acts())
def test_s8_1_a_wait_is_its_own_step_never_appended(sid: str, k: int) -> None:
    """§8.1 page review: an act with a wait shows it as its own captioned step; no other
    step's caption carries the wait text, and the page appends nothing to a caption."""
    wait = run.REGISTRY[sid].ACTS[k].wait
    frames = act_frames(sid, k)
    if wait:
        assert any(f.get("wait") == wait for f in frames), (sid, k)
    for f in frames:
        if "wait" not in f and wait:
            assert wait not in f["caption"] and wait[:1].upper() + wait[1:] not in f["caption"]
        assert "ожидание: ожидание" not in f["caption"].lower()
    js = page_files()["panel.js"]
    assert "· ожидание:" not in js


def test_s8_1_page_names_scenarios_and_acts_as_the_bar_does() -> None:
    """§8.1 page review: the map header takes the scenario's name from the scenario bar
    (Russian, as in SESSIONS) and the next-act button reads "К акту N · <name>"."""
    js = page_files()["panel.js"]
    assert "barLabel(sc.id)" in js
    assert "`К акту ${next + 1} · ${actTitle(sc.acts[next])}`" in js
    labels = {sid: label for _n, items in panel.SESSIONS for sid, label in items}
    assert set(run.REGISTRY) <= set(labels)
    assert all(re.search("[а-яА-Я]", labels[sid]) for sid in run.REGISTRY)


def test_s8_1_page_serves_a_favicon(secret_env: None) -> None:
    """§8.1 page review: /favicon.ico is a small PNG drawn by the panel, not a 404."""
    response = client(fake_module()).get("/favicon.ico")
    assert response.status_code == 200
    assert response.headers["content-type"] == "image/png"
    assert response.content.startswith(b"\x89PNG\r\n\x1a\n") and len(response.content) < 4096


def test_s8_1_brief_answer_shows_its_classification() -> None:
    """§8.1 page review: D09 act 1 ends on a 200 of a series through the app (a brief
    view); the app view shows the category and priority the app returned, not empty
    chips. A brief answer without them shows the status and model instead (panel.js).
    (Was D08 act 1 until D08 was removed, intent session3-limits-one-scenario, Sl-3.)"""
    frames = act_frames("D09", 0)
    view = [f["view"] for f in frames if f.get("view")][-1]
    assert view["status"] == 200 and view["brief"] is True
    assert (view["category"], view["priority"]) == ("account", "medium")
    js = page_files()["panel.js"]
    assert "let html = v.category" in js
    assert "Обращение обработано: HTTP" in js


def test_s8_1_form_shows_the_ticket_of_the_steps_request() -> None:
    """§8.1 page review: an act may send other tickets than the one it prepares (D07,
    D09, D14). The form shows the ticket of the request a step is about: every answered
    request names a fixture ticket the form can show, and panel.js syncs the form on
    every step (D07 act 1 ends on the batch's last ticket T-16, not the act's T-01)."""
    known = {f["ticket_id"] for f in common.fixtures()}
    for sid, module in run.REGISTRY.items():
        for k, _act in enumerate(module.ACTS):
            for f in act_frames(sid, k):
                if f.get("view") and f["view"].get("ticket_id"):
                    assert f["view"]["ticket_id"] in known, (sid, k)
    views = [f["view"] for f in act_frames("D07", 0) if f.get("view")]
    assert run.REGISTRY["D07"].ACTS[0].ticket == "T-01" and views[-1]["ticket_id"] == "T-16"
    js = page_files()["panel.js"]
    assert "renderTicket(stepTicket(all, i));" in js


def test_s8_2_d14_rollback_act_compares_the_answer_with_versions_a_and_b() -> None:
    """§8.2: the rollback act's result carries both runs, so its last step checks the
    answer after the rollback against version A's and names B's; a changed answer is
    shown as not matching."""
    module = run.REGISTRY["D14"]
    result = recorded("D14")
    act = common.act_result(module.ACTS, 2, result)
    assert {"runs", "rollback"} <= set(act)
    last = module.frames(act)[-1]
    assert "совпало с ответом версии A (technical/medium)" in last["caption"]
    assert "на B было account/low" in last["caption"]
    result["rollback"]["call"]["body"]["suggested_reply"] = "другой черновик"
    last = module.frames(common.act_result(module.ACTS, 2, result))[-1]
    assert "НЕ совпало" in last["caption"] and last["nodes"]["client"] == "err"


# --- session 1 dims what belongs to session 2 (§8.1, owner 2026-11-14) -------------------


def test_s8_1_session_attribute_comes_from_the_bar_group() -> None:
    """§8.1: the map root carries the number of the bar group the scenario was picked
    from (1 for D01, D02, D03 and R01, which joins session 1), and a re-pick keeps it."""
    js = page_files()["panel.js"]
    assert "CAT_DATA.sessions.map((s, k) => ({ ...s, session: k + 1 }))" in js
    assert 'data-session="${esc(s.session)}"' in js
    assert "pick(b.dataset.id, Number(b.dataset.session))" in js
    assert "async function pick(id, session = S.session)" in js
    assert '$("map").setAttribute("data-session", String(session));' in js
    assert [sid for sid, _label in panel.SESSIONS[0][1]] == ["D01", "D02", "D03"]
    assert "D10" in {sid for sid, _label in panel.SESSIONS[1][1]}
    assert all(sid not in dict(panel.SESSIONS[0][1]) for sid, _l in panel.SESSIONS[1][1])
    assert panel.OPTIONAL_ITEMS["R01"][0] == 0


def test_s8_1_session_1_dims_exactly_phoenix_alerts_and_their_edges() -> None:
    """§8.1: in session 1 Phoenix and Alerts, the edges into them, their edge labels,
    their badges and a packet on such an edge are dimmed; PostgreSQL and its edge are
    not. Dimming is CSS keyed on data-session="1"; frames are untouched."""
    js = page_files()["panel.js"]
    nodes = re.search(r"const S2_NODES = (\[[^\]]*\]);", js)
    edges = re.search(r"const S2_EDGES = (\[[^\]]*\]);", js)
    assert nodes and edges
    assert json.loads(nodes.group(1)) == ["phoenix", "alerts"]
    s2_edges = json.loads(edges.group(1))
    targets = {"phoenix", "alerts"}
    all_edges = re.findall(r"^\s{4}(\w+): \{ d:", js, re.M)
    assert set(s2_edges) == {e for e in all_edges if e.split("_")[1] in targets}
    assert (
        "gw_pg" in all_edges and "gw_pg" not in s2_edges and "pg" not in json.loads(nodes.group(1))
    )
    for marked in (
        'class="edge${e.off ? " off" : ""}"${s2(S2_EDGES.includes(id))}',
        '<g class="elabel"${s2(S2_EDGES.includes(id))}>',
        'data-node="${id}"${s2(S2_NODES.includes(id))}>',
        '<g class="nbadge nb-${esc(b.kind)}"${s2(S2_NODES.includes(id))}>',
        'c.toggleAttribute("data-s2", S2_EDGES.includes(id));',
    ):
        assert marked in js, marked
    assert ">занятие 2</text>" in js
    css = page_files()["panel.css"]
    dim = [line for line in css.splitlines() if "[data-s2]" in line or ".s2tag" in line]
    assert dim and all(
        line.startswith(('#map[data-session="1"]', ".s2tag{display:none")) for line in dim
    )
    assert '#map[data-session="1"] [data-s2]{filter:grayscale(1);opacity:.4}' in css
    assert '#map[data-session="1"] .s2tag{display:inline}' in css
    assert "pg" not in "".join(dim)
    assert '<g id="s2tags"></g>' in page_files()["index.html"]


# --- comparison of a pair (intent session2-ab-pairs, Sab-5) ------------------------------

PAIRED = ("D04", "D05", "D15", "D06", "D07", "D09", "D14")


# Scenarios whose acts each append one entry to a list field (intent session3-ab-pairs:
# D09's modes, D14's runs).
APPENDED = {"D09": "modes", "D14": "runs"}


def so_far(sid: str, record: dict, k: int) -> dict:
    """The recorded result's fields as they stand after act `k`: the fields the acts so
    far write, a list field of APPENDED cut to the entries of those acts."""
    module = run.REGISTRY[sid]
    keys = {key for act in module.ACTS[: k + 1] for key in act.keys}
    out = {key: v for key, v in record.items() if key in keys}
    field = APPENDED.get(sid)
    if field in out:
        out[field] = out[field][: k + 1]
    return out


def replayed(monkeypatch: pytest.MonkeyPatch, sid: str) -> types.ModuleType:
    """The registered scenario whose acts write the recorded result's fields, act by
    act, instead of touching the stand."""
    module = run.REGISTRY[sid]
    record = recorded(sid)

    def run_act(k: int, state: dict) -> dict:
        state.update(so_far(sid, record, k))
        return common.act_result(module.ACTS, k, state)

    monkeypatch.setattr(module, "setup", lambda: None)
    monkeypatch.setattr(module, "run_act", run_act)
    return module


def table_after(module: types.ModuleType, result: dict, k: int) -> common.Comparison:
    """The «Сравнение» table the scenario shows after act `k`: the case of act `k` for a
    scenario with COMPARISON_CASES (D06, intent session3-limits-one-scenario, Sl-1), its
    one table otherwise."""
    if hasattr(module, "COMPARISON_CASES"):
        return module.comparison(result, k)
    return module.comparison(result)


def row_acts(module: types.ModuleType, k: int) -> tuple[int, ...]:
    """The acts of the rows of the table shown after act `k`."""
    cases = getattr(module, "COMPARISON_CASES", None)
    return cases[k][1] if cases else module.COMPARISON_ACTS


def cli_table(sid: str, result: dict, k: int | None = None) -> list[list[str]]:
    """The data rows of the «Сравнение» table in the CLI report (the one shown after act
    `k`, by default after the last act), split into words."""
    module = run.REGISTRY[sid]
    table = table_after(module, result, len(module.ACTS) - 1 if k is None else k)
    title = table.title
    count = len(table.rows)
    lines = [line.strip() for line in module.report(result)]
    start = lines.index(title)
    rule = next(i for i in range(start, len(lines)) if lines[i].startswith("---"))
    return [line.split() for line in lines[rule + 1 : rule + 1 + count]]


def split_rows(view: dict) -> list[list[str]]:
    return [line.split() for line in common.table(view["headers"], view["rows"])[2:]]


@pytest.mark.parametrize("sid", PAIRED)
def test_sab5_panel_shows_the_comparison_only_after_the_pairs_last_act(
    monkeypatch: pytest.MonkeyPatch, sid: str
) -> None:
    """intent session2-ab-pairs, Sab-5; intent d15-more-failures, "Comparison after act 4
    too"; intent session3-ab-pairs, Sc3-1, Sc3-3, Sc3-4: the act response carries the
    «Сравнение» table exactly after the acts it is shown after (D05: act 3; D04: act 2;
    D15: acts 4, 5, 6 and 7; D07, D14: act 2; D06, D09: acts 2 and the last), with the rows of the
    acts run so far and dashes for the rest; after the last act its cells are the CLI
    table's for the same results."""
    module = replayed(monkeypatch, sid)
    expected = {
        "D05": (2,),
        "D04": (1,),
        "D15": (3, 4, 5, 6),
        "D06": (1, 2),
        "D07": (1,),
        "D09": (1, 3),
        "D14": (1,),
    }[sid]
    assert panel.comparison_shown_after(module) == expected
    p = panel.Panel({sid: module})
    p.setup(sid)
    shown = []
    full = recorded(sid)
    for k in range(len(module.ACTS)):
        out = p.act(sid, k)
        if "comparison" not in out:
            continue
        shown.append(k)
        view = out["comparison"]
        assert view == json.loads(json.dumps(view))  # what the page receives
        partial = so_far(sid, full, k)
        # The sentences and title are the scenario's for the results so far (one source).
        assert view == table_after(module, partial, k).view()
        for i, row in enumerate(view["rows"]):
            assert (set(row[1:]) == {common.NOT_RUN}) is (row_acts(module, k)[i] > k), (k, i)
        # Each table shown is the CLI's for the full run (D06: one per case).
        assert split_rows(table_after(module, full, k).view()) == cli_table(sid, full, k)
    assert shown == list(expected)
    # After the last act, the panel's table is the CLI's.
    assert split_rows(view) == cli_table(sid, full)
    assert view["notes"] == list(table_after(module, full, len(module.ACTS) - 1).notes)


def test_smf1_d04_d05_show_the_comparison_once_and_d15_after_act4_on() -> None:
    """intent d15-more-failures, "Comparison after act 4 too": only D15 names extra acts;
    D04 and D05 keep the one table after the pair's last act."""
    assert run.REGISTRY["D15"].COMPARISON_SHOWN_AFTER == (3, 4, 5, 6)
    assert not hasattr(run.REGISTRY["D04"], "COMPARISON_SHOWN_AFTER")
    assert not hasattr(run.REGISTRY["D05"], "COMPARISON_SHOWN_AFTER")
    # intent session3-ab-pairs: D09 after act 2 and act 4, D07 and D14 once.
    assert run.REGISTRY["D09"].COMPARISON_SHOWN_AFTER == (1, 3)
    assert run.REGISTRY["D06"].COMPARISON_SHOWN_AFTER == (1, 2)
    # Intent session3-limits-one-scenario, Sl-1: after act 2 the case «по запросам» (acts 1,
    # 2), after act 3 the case «по бюджету» (acts 1, 3).
    d06 = panel.comparison(run.REGISTRY["D06"], 1, so_far("D06", recorded("D06"), 1))
    assert d06 is not None and "«по запросам»" in d06["title"]
    assert [r[0] for r in d06["rows"]] == ["1", "2"]
    assert [set(r[1:]) == {common.NOT_RUN} for r in d06["rows"]] == [False, False]
    d06 = panel.comparison(run.REGISTRY["D06"], 2, recorded("D06"))
    assert d06 is not None and "«по бюджету»" in d06["title"]
    assert [r[0] for r in d06["rows"]] == ["1", "3"]
    assert [set(r[1:]) == {common.NOT_RUN} for r in d06["rows"]] == [False, False]
    assert panel.comparison(run.REGISTRY["D06"], 0, recorded("D06")) is None
    assert not [
        sid for sid, m in run.REGISTRY.items() if sid != "D06" and hasattr(m, "COMPARISON_CASES")
    ]
    assert not hasattr(run.REGISTRY["D07"], "COMPARISON_SHOWN_AFTER")
    assert not hasattr(run.REGISTRY["D14"], "COMPARISON_SHOWN_AFTER")
    after2 = panel.comparison(run.REGISTRY["D09"], 1, so_far("D09", recorded("D09"), 1))
    assert after2 is not None
    assert [set(r[1:]) == {common.NOT_RUN} for r in after2["rows"]] == [False] * 2 + [True] * 2
    assert panel.comparison(run.REGISTRY["D09"], 2, recorded("D09")) is None
    assert panel.comparison(run.REGISTRY["D15"], 2, recorded("D15")) is None
    after4 = panel.comparison(
        run.REGISTRY["D15"],
        3,
        {
            k: v
            for k, v in recorded("D15").items()
            if k in ("ok", "dependency", "app_failure", "gateway_down")
        },
    )
    assert after4 is not None
    assert [set(r[1:]) == {common.NOT_RUN} for r in after4["rows"]] == [False] * 4 + [True] * 3


def test_sab5_pairs_of_d04_d05_d15() -> None:
    """intent session2-ab-pairs, Sab-5: the acts each scenario compares."""
    assert run.REGISTRY["D05"].COMPARISON_ACTS == (1, 2)
    assert run.REGISTRY["D15"].COMPARISON_ACTS == (0, 1, 2, 3, 4, 5, 6)  # Smf-1: seven acts
    assert run.REGISTRY["D04"].COMPARISON_ACTS == (0, 1)
    # intent session3-ab-pairs, Sc3-1, Sc3-3, Sc3-4.
    assert run.REGISTRY["D06"].COMPARISON_ACTS == (0, 1, 2)
    assert run.REGISTRY["D07"].COMPARISON_ACTS == (0, 1)
    assert run.REGISTRY["D09"].COMPARISON_ACTS == (0, 1, 2, 3)
    assert run.REGISTRY["D14"].COMPARISON_ACTS == (0, 1)
    assert not [
        sid
        for sid, m in run.REGISTRY.items()
        if sid not in PAIRED and hasattr(m, "COMPARISON_ACTS")
    ]


def test_sab5_scenario_without_a_pair_gets_no_comparison(secret_env: None) -> None:
    """intent session2-ab-pairs, Sab-5: no `COMPARISON_ACTS`, no table on any act."""
    c = client(fake_module())
    c.post("/api/scenarios/D01/setup")
    assert all("comparison" not in c.post(f"/api/scenarios/D01/acts/{k}").json() for k in (0, 1))


# Per scenario: the Result keys of each act of the pair, in row order.
PAIR_KEYS = {
    "D05": (("fallback",), ("no_fallback",)),
    "D15": (
        ("ok",),
        ("dependency",),
        ("app_failure",),
        ("gateway_down",),
        ("gateway_gone",),
        ("garbage",),
        ("limit",),
    ),
    "D04": (("spans",), ("gateway",)),
    # D06: the table after the last act, case «по бюджету» (Sl-1); the case «по запросам»
    # is checked in test_scenarios.py, test_sl1_d06_two_case_tables_come_from_the_observed_acts.
    "D06": (("unlimited",), ("budget",)),
    "D07": (("premium",), ("fast",)),
}


@pytest.mark.parametrize("sid", tuple(PAIR_KEYS))
def test_sab5_act_not_run_is_dashes_never_the_expected_value(sid: str) -> None:
    """intent session2-ab-pairs, Sab-5: a row of an act whose result is missing is «—»
    in every cell but the act's label; the rows of the acts that ran keep their measured
    values; with nothing run every row is dashes."""
    module = run.REGISTRY[sid]
    full = module.comparison(recorded(sid)).view()["rows"]
    for missing, keys in enumerate(PAIR_KEYS[sid]):
        result = {k: v for k, v in recorded(sid).items() if k not in keys}
        rows = module.comparison(result).view()["rows"]
        for i, row in enumerate(rows):
            if i == missing:
                assert row[0] == full[i][0] and set(row[1:]) == {common.NOT_RUN}, row
            else:
                assert row == full[i]
    empty = module.comparison({}).view()["rows"]
    assert all(set(row[1:]) == {common.NOT_RUN} for row in empty)


@pytest.mark.parametrize("sid", tuple(APPENDED))
def test_sc3_act_not_run_is_dashes_in_appended_results(sid: str) -> None:
    """intent session3-ab-pairs, Sc3-3, Sc3-4, Sab-5: in D09 and D14 (one list entry per
    act) a missing act's row is «—» in every cell but its label, the other rows keep their
    measured values, and a note that needs the missing act is not written."""
    module = run.REGISTRY[sid]
    field = APPENDED[sid]
    full = module.comparison(recorded(sid))
    for missing in range(len(module.COMPARISON_ACTS)):
        result = recorded(sid)
        del result[field][missing]
        c = module.comparison(result)
        rows = c.view()["rows"]
        for i, row in enumerate(rows):
            if i == missing:
                assert row[0] == full.view()["rows"][i][0] and set(row[1:]) == {common.NOT_RUN}
            else:
                assert row == full.view()["rows"][i]
        assert len(c.notes) < len(full.notes)
    empty = module.comparison({})
    assert all(set(row[1:]) == {common.NOT_RUN} for row in empty.view()["rows"])
    assert empty.notes == ()


def test_sc3_comparison_notes_say_what_the_rows_show() -> None:
    """intent session3-ab-pairs, Sc3-1, Sc3-3, Sc3-4, invariant 3: the takeaways follow
    the observed values: D07 equal input and the premium/fast ratio; D09 the regressions
    of optimized and the decomposition; D14 the regressions of B."""
    # D06, intent session3-limits-one-scenario, Sl-1, Sl-2: a set of notes per case.
    d06 = run.REGISTRY["D06"].comparison(recorded("D06"), 1).notes
    assert "только лимитом частоты" in d06[0] and "обслужено 20 и 5 из 20" in d06[0]
    assert d06[1].startswith("Отказанные запросы до провайдера не дошли")
    assert "429 throttling_error" in d06[2] and "60 с" in d06[2] and len(d06) == 3
    d06 = run.REGISTRY["D06"].comparison(recorded("D06"), 2).notes
    assert "бюджетом ключа: обслужено 20 и 4 из 20" in d06[0]
    assert d06[1].startswith("Отказанные запросы до провайдера не дошли")
    assert "throttling_error" in d06[2] and "budget_exceeded" in d06[2] and "60 с" in d06[2]
    assert d06[3] == "Запрос, пересёкший бюджет, обслужен: расход 1.7580 при бюджете 1.50."
    assert "502 upstream_error (шлюз: 429 budget_exceeded)" in d06[4]
    assert d06[5].startswith("Кроме лимита, акт 3 отличается порядком отправки: запросы по")
    without_budget = {k: v for k, v in recorded("D06").items() if k != "budget"}
    assert not any(
        "Кроме лимита" in n for n in run.REGISTRY["D06"].comparison(without_budget, 2).notes
    )
    leaked = recorded("D06")
    leaked["rpm"]["provider_calls"] = 20
    assert "не столько" in run.REGISTRY["D06"].comparison(leaked, 1).notes[1]
    assert run.REGISTRY["D06"].comparison({}, 1).notes == ()
    assert run.REGISTRY["D06"].comparison({}, 2).notes == ()
    d07 = run.REGISTRY["D07"].comparison(recorded("D07")).notes
    assert d07[0].startswith("Входных токенов поровну (1755)") and "61.6×" in d07[1]
    unequal = recorded("D07")
    unequal["fast"]["calls"][0]["usage"]["prompt_tokens"] += 1
    assert "не поровну" in run.REGISTRY["D07"].comparison(unequal).notes[0]
    d09 = run.REGISTRY["D09"].comparison(recorded("D09")).notes
    assert "14.4×" in d09[0] and "T-04, T-09, T-13" in d09[0]
    assert "контекст меняет только стоимость" in d09[1]
    assert "точность меняют модели" in d09[2]
    broken = recorded("D09")
    broken["modes"][2]["calls"][0]["priority"] = "low"  # context-only now loses one
    assert "вывода нет" in run.REGISTRY["D09"].comparison(broken).notes[1]
    d14 = run.REGISTRY["D14"].comparison(recorded("D14")).notes
    assert d14[0] == "B дешевле A в 14.4×, точность 13/16 против 16/16."
    assert "T-04, T-09, T-13" in d14[1] and "проверки человеком" in d14[1]
    assert "A — cost-baseline (team-beta), B — cost-optimized (team-alpha)" in d14[2]
    assert "baseline — cost-baseline (team-beta)" in d09[-1]


def test_d09_matrix_note_only_when_all_four_modes_ran() -> None:
    """owner remark 2026-12-02, session 3 deck D09 matrix: with all four configurations
    recorded, the notes point to the deck slide with the 2x2 matrix, just before the keys
    note; with a configuration missing, the pointer is not written."""
    module = run.REGISTRY["D09"]
    matrix = (
        "Матрица 2×2 (модели × контекст) и выбор с учётом цены ошибки — в презентации "
        "занятия 3, слайд «Две замены: куда ушли деньги и куда ушла точность»."
    )
    notes = module.comparison(recorded("D09")).notes
    assert notes[-2] == matrix and notes[-1].startswith("Кроме конфигурации")
    missing = recorded("D09")
    missing["modes"] = [m for m in missing["modes"] if m["mode"] != "models-only"]
    partial = module.comparison(missing).notes
    assert matrix not in partial and partial[-1].startswith("Кроме конфигурации")


def test_sab5_d05_notes_only_from_acts_that_ran() -> None:
    """intent session2-ab-pairs, Sab-5: the takeaway needs both acts, the wait line act
    3; neither is written for an act that has not run."""
    module = run.REGISTRY["D05"]
    full = module.comparison(recorded("D05"))
    assert len(full.notes) == 2 and full.notes[0].startswith("Fallback купил 200 вместо 503")
    only_two = {k: v for k, v in recorded("D05").items() if k != "no_fallback"}
    assert module.comparison(only_two).notes == ()
    only_three = {k: v for k, v in recorded("D05").items() if k != "fallback"}
    assert [n[:20] for n in module.comparison(only_three).notes] == ["Перед актом 3 ждали,"]


def test_sab5_d04_notes_follow_the_rows() -> None:
    """intent session2-ab-pairs, Sab-5, §8.1, invariant 3: each D04 note gives its
    diagnosis only when the act's row supports it; a trace that did not reach the spans
    (a row of dashes) or numbers of another shape give what was observed and no
    diagnosis; an act not yet run adds no note."""
    module = run.REGISTRY["D04"]
    provider, gateway = "время ушло у провайдера", "время потеряно до того"
    notes = module.comparison(recorded("D04")).notes
    assert provider in notes[0] and gateway in notes[1]

    no_trace = copy.deepcopy(recorded("D04"))
    no_trace["gateway"]["spans"] = []
    rows = module.comparison(no_trace).view()["rows"]
    notes = module.comparison(no_trace).notes
    assert set(rows[1][1:]) == {common.NOT_RUN}
    assert provider in notes[0] and gateway not in notes[1] and "вывода нет" in notes[1]

    swapped = copy.deepcopy(recorded("D04"))
    swapped["spans"], swapped["gateway"]["spans"] = swapped["gateway"]["spans"], swapped["spans"]
    notes = module.comparison(swapped).notes
    assert provider not in notes[0] and gateway not in notes[1]
    assert all("вывода нет" in n for n in notes)
    assert "llm.chat 1700.4 мс" in notes[0]

    only_one = {k: v for k, v in recorded("D04").items() if k != "gateway"}
    assert [provider in n for n in module.comparison(only_one).notes] == [True]
    assert module.comparison({}).notes == ()


@pytest.mark.parametrize("sid", PAIRED)
def test_sab5_comparison_follows_the_recorded_values(sid: str) -> None:
    """intent session2-ab-pairs, Sab-5, invariant 3: a changed observation changes the
    page's table and the CLI table alike."""
    result = copy.deepcopy(recorded(sid))
    before = run.REGISTRY[sid].comparison(result).view()
    if sid == "D04":
        for span in result["gateway"]["spans"]:
            if span["name"] == "litellm_proxy_request":
                span["duration_ms"] = 418
    elif sid == "D07":
        result["fast"]["calls"][0]["cost_usd"] += 1
    elif sid == "D06":
        result["budget"]["provider_calls"] += 1
    elif sid in APPENDED:
        result[APPENDED[sid]][1]["calls"][0]["cost_usd"] += 1
    else:
        put(
            result, {"D05": ("no_fallback",), "D15": ("dependency",)}[sid] + ("call", "status"), 418
        )
    after = run.REGISTRY[sid].comparison(result).view()
    assert after != before
    assert split_rows(after) == cli_table(sid, result)


def test_sab5_page_renders_the_comparison_on_the_acts_last_step() -> None:
    """intent session2-ab-pairs, Sab-5: the page keeps the act's comparison and draws it
    with the verdict on the act's last step, as a table with the CLI's alignment."""
    js, html = page_files()["panel.js"], page_files()["index.html"]
    assert '<div class="compare" id="compare" hidden></div>' in html
    assert "comparison: out.comparison || null" in js
    assert "if (r.comparison && i === all.length - 1) renderComparison(r.comparison);" in js
    assert "c.numeric[i]" in js


# --- D15 acts 5-7 (intent d15-more-failures) ---------------------------------------------


def test_smf2_s8_1_d15_act5_gateway_off_before_the_request_then_back() -> None:
    """Smf-2, §8.1: act 5 first shows the gateway killed (node off); the request goes
    employee → app → gateway and back red with no provider hop and the gateway still
    off; only after the answer the restart wait and the gateway back; the trace caption
    names act 4's look and the provider count; nothing is called imitation."""
    result = recorded("D15")
    frames = act_frames("D15", 4, result)
    assert order_problems(frames, direct=False) == []
    assert frames[0]["caption"].startswith("Контейнер шлюза убит до запроса")
    assert frames[0]["nodes"]["gw"] == "off"
    packets = [(f["packet"]["edge"], f["packet"]["back"]) for f in frames if f["packet"]]
    assert packets[:4] == [
        ("client_app", False),
        ("app_gw", False),
        ("app_gw", True),
        ("client_app", True),
    ]
    assert "gw_primary" not in {f["packet"]["edge"] for f in frames if f["packet"]}
    answer = next(i for i, f in enumerate(frames) if "view" in f)
    back = next(i for i, f in enumerate(frames) if f["caption"].startswith("Шлюз снова работает"))
    assert all(frames[i]["nodes"].get("gw") == "off" for i in range(answer + 1))
    assert answer < back and any(f.get("wait") for f in frames[answer:back])
    assert "вызовов провайдера: 0" in frames[answer]["caption"]
    assert "имитация" not in text_of(frames).lower()
    caption = _d15_trace_caption(4, result)
    assert "тот же вид, что в акте 4" in caption and "Вызовов провайдера: 0" in caption


def test_smf2_d15_act5_frames_from_what_happened() -> None:
    """Smf-2, §8.1, invariant 3: a gateway not killed is drawn so, not as off; one that
    did not come back is not ready; a trace with a gateway span gets the observed counts
    and no diagnosis."""
    result = recorded("D15")
    entry = result["gateway_gone"]
    entry["killed"] = False
    entry["gateway"]["ready"] = False
    entry["spans"].append({"name": "litellm_request", "depth": 3, "status": "ERROR"})
    frames = act_frames("D15", 4, result)
    assert order_problems(frames, direct=False) == []
    assert "НЕ убит" in frames[0]["caption"]
    assert not any(f["nodes"].get("gw") == "off" for f in frames)
    assert any("НЕ готов" in f["caption"] for f in frames)
    caption = _d15_trace_caption(4, result)
    assert "тот же вид" not in caption and "span шлюза: 1" in caption


def test_smf3_s8_1_d15_act6_provider_200_then_the_app_fails_to_parse() -> None:
    """Smf-3, §8.1: act 6 first names the imitation (200, not JSON) on the primary; the
    request goes out to the primary and back, the gateway passing the answer as a
    success; the app's parse step is red; the employee's 502; the trace caption says only
    the root and classify are red. Act 6 is an imitation and says so."""
    result = recorded("D15")
    frames = act_frames("D15", 5, result)
    assert order_problems(frames, direct=False) == []
    assert frames[0]["caption"].startswith("Имитация")
    assert frames[0]["badges"]["primary"]["text"] == "200 · не JSON"
    packets = [(f["packet"]["edge"], f["packet"]["back"]) for f in frames if f["packet"]]
    assert packets[:5] == [
        ("client_app", False),
        ("app_gw", False),
        ("gw_primary", False),
        ("gw_primary", True),
        ("app_gw", True),
    ]
    assert not any("gw_primary" in f["err"] or "app_gw" in f["err"] for f in frames)
    parse = next(f for f in frames if "разбирает ответ classify" in f["caption"])
    assert parse["nodes"]["app"] == "err"
    view = next(f["view"] for f in frames if "view" in f)
    assert (view["status"], view["error_type"]) == (502, "upstream_error")
    caption = _d15_trace_caption(5, result)
    assert "span шлюза OK" in caption and "сломан формат ответа модели" in caption


@pytest.mark.parametrize(
    "mutate",
    [
        lambda r: _d15_span_of(r, "garbage", "litellm_request").update(status="ERROR"),
        lambda r: r["garbage"]["call"]["body"]["error"].update(upstream_status=503),
        lambda r: r["garbage"]["mock"].update(primary={"requests": 0, "injected": 0}),
    ],
)
def test_smf3_d15_act6_frames_from_what_happened(mutate: Any) -> None:
    """Smf-3, §8.1, invariant 3: a red gateway span, another upstream status, or no call
    counted removes the diagnosis (and the parse step or the provider hop where the data
    no longer shows them); frame order still holds."""
    result = recorded("D15")
    mutate(result)
    frames = act_frames("D15", 5, result)
    assert order_problems(frames, direct=False) == []
    assert "сломан формат ответа модели" not in _d15_trace_caption(5, result)
    error = result["garbage"]["call"]["body"]["error"]
    has_parse = any("разбирает ответ classify" in f["caption"] for f in frames)
    assert has_parse is (error["upstream_status"] == 200)
    calls = result["garbage"]["mock"]["primary"]["requests"]
    edges = {f["packet"]["edge"] for f in frames if f["packet"]}
    assert ("gw_primary" in edges) is (calls > 0)


def _d15_span_of(r: dict, act: str, name: str) -> dict:
    return next(s for s in r[act]["spans"] if s["name"] == name)


def test_smf4_s8_1_d15_act7_the_gateway_refuses_and_the_limit_comes_back() -> None:
    """Smf-4, §8.1: act 7 first shows the lowered limit on the gateway (a real setting,
    not an imitation); the request goes employee → app → gateway, which refuses it
    itself (red return, no provider hop); after the answer the limit back on the same
    key; the trace caption gives the observed pair count and names the gateway."""
    result = recorded("D15")
    frames = act_frames("D15", 6, result)
    assert order_problems(frames, direct=False) == []
    assert "rpm_limit 0" in frames[0]["caption"] and "не имитация" in frames[0]["caption"]
    packets = [(f["packet"]["edge"], f["packet"]["back"]) for f in frames if f["packet"]]
    assert packets[:4] == [
        ("client_app", False),
        ("app_gw", False),
        ("app_gw", True),
        ("client_app", True),
    ]
    assert "gw_primary" not in {f["packet"]["edge"] for f in frames if f["packet"]}
    refused = next(f for f in frames if f["caption"].startswith("Шлюз сам отвечает 429"))
    assert "app_gw" in refused["err"] and refused["nodes"]["gw"] == "err"
    answer = next(i for i, f in enumerate(frames) if "view" in f)
    back = next(i for i, f in enumerate(frames) if f["caption"].startswith("Лимит возвращён"))
    assert answer < back and frames[back]["nodes"]["gw"] == "ok"
    caption = _d15_trace_caption(6, result)
    pairs = d15_pairs(result)
    assert f"litellm_request {pairs}" in caption and "Отказал сам шлюз" in caption


def d15_pairs(result: dict) -> int | None:
    return run.REGISTRY["D15"].gateway_pairs(result["limit"]["spans"])


@pytest.mark.parametrize(
    "mutate",
    [
        lambda r: r["limit"]["mock"].update(primary={"requests": 1, "injected": 0}),
        lambda r: _d15_span_of(r, "limit", "litellm_request").update(status="OK"),
        lambda r: r["limit"].update(spans=r["limit"]["spans"][:3]),
        lambda r: r["limit"]["key_after"].update(rpm_limit=0),
    ],
)
def test_smf4_d15_act7_frames_from_what_happened(mutate: Any) -> None:
    """Smf-4, §8.1, invariant 3: a provider call counted, a gateway span not red or no
    gateway pair removes the diagnosis; a limit not restored is drawn as not restored."""
    result = recorded("D15")
    mutate(result)
    frames = act_frames("D15", 6, result)
    assert order_problems(frames, direct=False) == []
    after = result["limit"]["key_after"]["rpm_limit"]
    assert any(f["caption"].startswith("Лимит НЕ возвращён") for f in frames) is (after != 60)
    if after == 60:
        assert "Отказал сам шлюз" not in _d15_trace_caption(6, result)


def test_smf4_d15_no_key_or_hash_in_any_output() -> None:
    """Invariant 1, Smf-4: the D15 report, comparison and every act's frames hold nothing
    shaped like a key or a key's hash."""
    import re

    shaped = re.compile(r"sk-[A-Za-z0-9_-]{8,}|[0-9a-f]{64}")
    module = run.REGISTRY["D15"]
    result = recorded("D15")
    texts = ["\n".join(module.report(result)), json.dumps(module.comparison(result).view())]
    texts += [text_of(act_frames("D15", k, result)) for k in range(len(module.ACTS))]
    texts.append(json.dumps(result))
    assert not [t for t in texts if shaped.search(t)]


# --- review fixes: frames from observed data (§8.1) --------------------------------------


@pytest.mark.parametrize(("killed", "down"), [(True, True), (True, False), (False, False)])
def test_smf2_d15_act5_gateway_node_and_caption_follow_the_same_fact(
    killed: bool, down: bool
) -> None:
    """Smf-2, §8.1: the gateway is drawn off (and badged «убит») exactly when the kill ran
    and readiness then did not answer, the same fact the first caption states; a kill
    whose gateway still answered is drawn not off and said so."""
    result = recorded("D15")
    result["gateway_gone"].update(killed=killed, down=down)
    frames = act_frames("D15", 4, result)
    assert order_problems(frames, direct=False) == []
    off = any(f["nodes"].get("gw") == "off" for f in frames)
    assert off is (killed and down)
    first = frames[0]["caption"]
    assert ("не отвечает" in first) is (killed and down)
    assert ("ОТВЕЧАЕТ" in first) is (killed and not down)
    assert any(f["badges"].get("gw", {}).get("text") == "убит" for f in frames) is off


def test_smf3_d15_act6_an_observed_503_is_not_drawn_as_a_success() -> None:
    """Smf-3, §8.1: with the mock in `malformed` but the app reporting upstream_status
    503, the provider's answer and the gateway's return are drawn as the 503 the app saw,
    red, and nothing calls it a success or a 200."""
    result = recorded("D15")
    result["garbage"]["call"]["body"]["error"].update(
        upstream_status=503, upstream_type="internal_server_error"
    )
    frames = act_frames("D15", 5, result)
    assert order_problems(frames, direct=False) == []
    text = text_of(frames)
    assert "успех" not in text and "как успешный" not in text
    answer = next(f for f in frames if f["caption"].startswith("Primary отвечает"))
    assert "upstream_status по ответу приложения 503" in answer["caption"]
    assert "gw_primary" in answer["err"]
    back = next(f for f in frames if f["caption"].startswith("Шлюз возвращает приложению"))
    assert "app_gw" in back["err"] and back["nodes"]["gw"] == "err"


def test_smf3_d15_act6_no_upstream_status_says_no_answer_came() -> None:
    """Smf-3, §8.1: when the app's error carries no upstream_status (connection_error,
    nothing came back), act 6's return hop says no answer came and names the observed
    type; it is not drawn as the gateway returning «upstream_status —»."""
    result = recorded("D15")
    error = result["garbage"]["call"]["body"]["error"]
    error.pop("upstream_status", None)
    error["upstream_type"] = "connection_error"
    frames = act_frames("D15", 5, result)
    assert order_problems(frames, direct=False) == []
    assert "как успешный" not in text_of(frames)
    assert not any(f["caption"].startswith("Шлюз возвращает приложению") for f in frames)
    back = next(f for f in frames if f["caption"].startswith("Ответа от шлюза не пришло"))
    assert "connection_error" in back["caption"]
    assert "app_gw" in back["err"] and back["nodes"]["gw"] == "err"


def test_smf4_d15_act7_not_refused_draws_the_observed_provider_hops() -> None:
    """Smf-4, §8.1: when the gateway did not refuse (here the request reached the primary
    and the app saw a 503), no refusal is animated: the hops to the primary and back are
    drawn as counted, then the gateway's return with the observed error."""
    result = recorded("D15")
    entry = result["limit"]
    entry["mock"]["primary"] = {"requests": 1, "injected": 1}
    entry["call"]["body"]["error"].update(upstream_status=503, upstream_type="server_error")
    frames = act_frames("D15", 6, result)
    assert order_problems(frames, direct=False) == []
    assert not any(f["caption"].startswith("Шлюз сам отвечает") for f in frames)
    packets = [(f["packet"]["edge"], f["packet"]["back"]) for f in frames if f["packet"]]
    assert packets[:5] == [
        ("client_app", False),
        ("app_gw", False),
        ("gw_primary", False),
        ("gw_primary", True),
        ("app_gw", True),
    ]
    back = next(f for f in frames if f["caption"].startswith("Шлюз возвращает приложению"))
    assert "upstream_status 503" in back["caption"]


@pytest.mark.parametrize(
    "mutate",
    [
        lambda a: a.update(rows=2),
        lambda a: a.update(status=None),
        lambda a: a.update(same_key=False),
        lambda a: None,
    ],
)
def test_smf4_d15_act7_limit_back_caption_is_the_checks_condition(mutate: Any) -> None:
    """Smf-4: the frame and the CLI say «Лимит возвращён» exactly when check() finds no
    `limit_restored` failure."""
    module = run.REGISTRY["D15"]
    result = recorded("D15")
    mutate(result["limit"]["key_after"])
    ok = "limit_restored" not in {f.expectation for f in module.check(result)}
    frames = act_frames("D15", 6, result)
    assert any(f["caption"].startswith("Лимит возвращён") for f in frames) is ok
    report = " ".join(module.report(result))
    assert ("Лимит возвращён" in report) is ok
    assert ("Лимит НЕ возвращён" in report) is (not ok)
