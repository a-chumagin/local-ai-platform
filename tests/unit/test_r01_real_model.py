"""R01, the same request on a real model, without the stand and without the real profile
(spec.md §8.3, D17 (4), invariant 4).

Everything here runs on fakes: a fake gateway model list decides whether the real
profile is "up", a fake stand answers R01's acts, a hand-made result stands in for a
real run. Nothing starts the real profile or calls a real model.
"""

from __future__ import annotations

import copy
import json
import types
from contextlib import contextmanager
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from test_panel import order_problems

from scenarios import common, demo_outputs, panel, run, stand
from scenarios import d01_happy_path as d01
from scenarios import r01_real_model as r01

ROOT = Path(__file__).resolve().parents[2]
LABEL = common.fixture("T-01")


def call(status: int = 200, group: str | None = "support-real", **body: object) -> dict:
    """An app answer as `Stand.app_post` records it, plus R01's measured time."""
    answer = {
        "request_id": "11111111-1111-4111-8111-111111111111",
        "category": LABEL["category"],
        "priority": LABEL["priority"],
        "summary": "Синтетическое краткое содержание",
        "suggested_reply": None,
        "model": "support-real",
        "usage": {"prompt_tokens": 412, "completion_tokens": 57},
        "cost_usd": 0.001280,
        "gateway": {"model_group": group, "attempted_retries": "0", "attempted_fallbacks": None},
        **body,
    }
    return {
        "status": status,
        "request_id_header": answer["request_id"],
        "body": answer,
        "duration_ms": 2345.0,
    }


def spans(workflow: bool) -> list[dict]:
    """Spans of a trace in tree order, as D01's trace reading records them."""

    def llm(model: str, p: int, c: int) -> dict:
        return {"name": "llm.chat", "depth": 2, "model": model, "prompt_tokens": p,
                "completion_tokens": c, "step": None, "records": None}  # fmt: skip

    def step(name: str, records: int | None = None) -> dict:
        return {"name": name, "depth": 1, "step": name, "model": None, "prompt_tokens": None,
                "completion_tokens": None, "records": records}  # fmt: skip

    root = {"name": "POST", "depth": 0}
    if not workflow:
        return [root, step("classify"), llm("support-real", 412, 57)]
    return [
        root,
        step("classify"),
        llm("support-real", 400, 50),
        step("load_context", 3),
        step("respond"),
        llm("support-real", 600, 120),
    ]


def result() -> dict:
    """What a passing real-profile run of R01 records (both acts)."""
    workflow = call(suggested_reply="Синтетический черновик ответа", cost_usd=0.003)
    workflow["duration_ms"] = 5120.0
    return {
        "analyze": call(),
        "workflow": workflow,
        "spend": {
            "analyze": {"before": 0.0, "after": 0.00128},
            "workflow": {"before": 0.00128, "after": 0.00428},
        },
        "traces": {
            "analyze": {"trace_id": "a" * 32, "trace_url": "http://x/a", "spans": spans(False)},
            "workflow": {"trace_id": "b" * 32, "trace_url": "http://x/b", "spans": spans(True)},
        },
    }


def act(k: int, record: dict | None = None) -> dict:
    return common.act_result(r01.ACTS, k, record or result())


def text_of(frames: list[dict]) -> str:
    return json.dumps(frames, ensure_ascii=False)


# --- out of every required registry (invariant 4) ---------------------------------------


def test_s8_3_r01_is_optional_not_in_the_required_registry() -> None:
    """§8.3, invariant 4: R01 is only in run.OPTIONAL; the registry that e2e, `make
    demo-outputs`, the session-note checks and the CLI use does not hold it, and the
    panel's fixed session bar does not name it."""
    assert set(run.OPTIONAL) == {"R01"} and run.OPTIONAL["R01"] is r01
    assert "R01" not in run.REGISTRY
    assert not set(run.OPTIONAL) & set(run.REGISTRY)
    assert all(sid != "R01" for _n, items in panel.SESSIONS for sid, _l in items)
    assert not (demo_outputs.OUTPUT_DIR / "R01.txt").exists()
    e2e = (ROOT / "tests" / "e2e" / "test_scenarios_twice.py").read_text(encoding="utf-8")
    assert "list(run.REGISTRY)" in e2e and "OPTIONAL" not in e2e
    assert "OPTIONAL" not in Path(demo_outputs.__file__).read_text(encoding="utf-8")


def test_s8_3_cli_does_not_run_r01(capsys: pytest.CaptureFixture[str]) -> None:
    """§8.3: `make scenario S=R01` is refused like an unknown ID; the CLI never reaches
    R01's setup, so no CLI run can need the real profile."""
    assert run.main(["R01"]) == 2
    assert "R01" not in capsys.readouterr().err.split("Доступны:")[-1]


# --- setup and acts on a fake stand -----------------------------------------------------


class FakeGateway:
    def __init__(self, models: set[str], spend: list[float] | None = None) -> None:
        self.models = models
        self.spend = list(spend or [])
        self.key_infos: list[str] = []

    def model_names(self) -> set[str]:
        return self.models

    def key_info(self, key: str) -> dict:
        self.key_infos.append(key)
        return {"spend": self.spend.pop(0) if len(self.spend) > 1 else self.spend[0]}

    def close(self) -> None:
        pass


class FakeMock:
    def close(self) -> None:
        pass


def test_s8_3_setup_refuses_when_the_gateway_does_not_list_support_real(monkeypatch) -> None:
    """§8.3, D17 (4): offline (the gateway's /v1/models has no support-real) R01's setup
    refuses with "профиль real выключен" before seeding anything."""
    seeded = []
    monkeypatch.setattr(stand, "connect", lambda: (FakeGateway({"support-fast"}), FakeMock()))
    monkeypatch.setattr(common, "ensure_seed", lambda: seeded.append(1))
    with pytest.raises(stand.StandError, match="Профиль real выключен"):
        r01.setup()
    assert seeded == []


def test_s8_3_setup_seeds_when_the_gateway_lists_support_real(monkeypatch) -> None:
    """§8.3, §5: in the real profile setup only ensures the seed (which issues real-app)."""
    seeded = []
    models = {"support-fast", "support-real"}
    monkeypatch.setattr(stand, "connect", lambda: (FakeGateway(models), FakeMock()))
    monkeypatch.setattr(common, "ensure_seed", lambda: seeded.append(1))
    r01.setup()
    assert seeded == [1]


def test_s8_3_acts_call_the_app_as_client_real_and_record_spend_and_trace(monkeypatch) -> None:
    """§8.3: act 1 is /analyze on support-real, act 2 the workflow `real`, both as client
    `real`; each records the app's answer, its time, real-app's spend before and after
    (polled until it grew) and its trace; the keys file's REAL_APP_KEY is the key whose
    spend is read."""
    gateway = FakeGateway(set(), spend=[0.0, 0.0, 0.00128, 0.00128, 0.00428])
    posts: list[tuple[str, dict]] = []

    class FakeStand:
        keys = {"REAL_APP_KEY": "vk-real-fake"}

        def __init__(self) -> None:
            self.gateway = gateway

        def app_post(self, path: str, body: dict) -> dict:
            posts.append((path, body))
            answer = call()
            answer.pop("duration_ms")
            return answer

    @contextmanager
    def connect():
        yield FakeStand()

    monkeypatch.setattr(common, "connect", connect)
    monkeypatch.setattr(common.time, "sleep", lambda _s: None)
    traced = []
    monkeypatch.setattr(d01, "_trace", lambda c, n: traced.append(n) or {"trace_id": "t"})
    state: dict = {}
    r01.run_act(0, state)
    first = r01.run_act(1, state)
    assert [(p, b["client"], b.get("model"), b.get("mode")) for p, b in posts] == [
        ("/analyze", "real", "support-real", None),
        ("/analyze/workflow", "real", None, "real"),
    ]
    assert all(b["ticket_id"] == "T-01" for _p, b in posts)
    assert state["spend"] == {
        "analyze": {"before": 0.0, "after": 0.00128, "target": 0.00128, "complete": True},
        "workflow": {
            "before": 0.00128,
            "after": 0.00428,
            "target": pytest.approx(0.00256),
            "complete": True,
        },
    }
    assert set(gateway.key_infos) == {"vk-real-fake"}
    assert traced == [stand.ANALYZE_TRACE_SPANS, stand.WORKFLOW_TRACE_SPANS]
    assert isinstance(state["analyze"]["duration_ms"], float)
    assert first["act"] == 1 and set(first) == {"act", "workflow", "spend", "traces"}


def _workflow_spend(monkeypatch, spend: list[float], cost: float = 0.003) -> dict:
    """Act 2 on a fake stand whose real-app spend reads `spend` in turn (the last value
    repeats), with a workflow answer costing `cost`; returns the recorded spend."""
    gateway = FakeGateway(set(), spend=spend)

    class FakeStand:
        keys = {"REAL_APP_KEY": "vk-real-fake"}

        def __init__(self) -> None:
            self.gateway = gateway

        def app_post(self, path: str, body: dict) -> dict:
            answer = call(cost_usd=cost)
            answer.pop("duration_ms")
            return answer

    @contextmanager
    def connect():
        yield FakeStand()

    monkeypatch.setattr(common, "connect", connect)
    monkeypatch.setattr(common.time, "sleep", lambda _s: None)
    monkeypatch.setattr(d01, "_trace", lambda c, n: {"trace_id": "t"})
    state: dict = {}
    r01.run_act(1, state)
    return state["spend"]["workflow"]


def test_s8_3_s7_workflow_spend_waits_for_both_model_calls(monkeypatch) -> None:
    """§8.3, S7: the workflow is two model calls and the gateway may log them in two
    writes; the spend is read until it reaches before + the app's cost_usd, not until it
    first grows (the live run showed one call of two)."""
    spend = _workflow_spend(monkeypatch, [0.001, 0.001, 0.002, 0.002, 0.004], cost=0.003)
    assert spend["before"] == 0.001
    assert spend["after"] == 0.004
    assert spend["complete"] is True


def test_s8_3_s7_workflow_spend_not_all_logged_says_so(monkeypatch) -> None:
    """§8.3, invariant 3: when the spend wait passes with only one call logged, the act
    records the spend actually read (never the target), and the frame and report say the
    gateway has not logged the whole request yet."""
    monkeypatch.setattr(stand, "SPEND_WAIT_S", 0.0)
    spend = _workflow_spend(monkeypatch, [0.001, 0.002], cost=0.003)
    assert spend["after"] == 0.002 and spend["complete"] is False
    record = result()
    record["spend"]["workflow"] = spend
    last = r01.frames(act(1, record))[-1]
    assert "$0.002" in last["caption"] and "ещё не весь запрос" in last["caption"]
    assert "$0.004" in last["caption"]  # the target, named as what was awaited
    assert last["badges"]["pg"] == {"text": "+$0.001", "kind": "warn"}
    assert "ещё не весь запрос" in "\n".join(r01.report(record))


def test_s8_3_spend_badge_is_the_short_increase() -> None:
    """§8.3, §8.1: the PostgreSQL badge is the spend increase ("+$0.003"), short enough
    for the map at 1600x1000; the full before → after stays in the caption."""
    last = r01.frames(act(1))[-1]
    text = last["badges"]["pg"]["text"]
    assert text == "+$0.003" and len(text) <= 10
    assert "$0.00128 → $0.00428" in last["caption"]


# --- check: structural only --------------------------------------------------------------


def test_s8_3_check_passes_on_a_real_run_whatever_the_label() -> None:
    """§8.3: the check is structural; an answer whose category differs from the label
    (a real model may answer differently) still passes."""
    record = result()
    assert r01.check(record) == []
    record["analyze"]["body"]["category"] = "technical"
    record["workflow"]["body"]["priority"] = "low"
    assert r01.check(record) == []


@pytest.mark.parametrize(
    ("change", "expectation"),
    [
        (lambda r: r.__setitem__("analyze", call(502, None)), "analyze"),
        (
            lambda r: r["workflow"]["body"]["gateway"].update(model_group="support-smart"),
            "workflow",
        ),
        (lambda r: r["workflow"]["body"].update(suggested_reply=None), "workflow"),
        (lambda r: r["spend"]["analyze"].update(after=0.0), "spend"),
        (lambda r: r["spend"].pop("workflow"), "spend"),
        (lambda r: r["traces"]["analyze"].update(trace_id=None), "traces"),
        (lambda r: r["traces"]["workflow"].update(spans=[]), "traces"),
    ],
)
def test_s8_3_check_fails_on_each_structural_gap(change, expectation: str) -> None:
    """§8.3: no 200, a model group other than support-real, no draft reply, real-app's
    spend not grown, no trace or no model call in it — each is a failure of its own."""
    record = result()
    change(record)
    assert {f.expectation for f in r01.check(record)} == {expectation}


# --- frames (§8.1 rules, invariant 3) ------------------------------------------------------


@pytest.mark.parametrize("k", [0, 1])
def test_s8_3_frames_are_d01s_along_the_real_model_in_order(k: int) -> None:
    """§8.3, §8.1: R01's frames are well formed, tell the request in order (the same
    checker as every registered scenario), go to the "Реальная LLM" node over gw_real and
    never to the mock's primary or backup, and end with real-app's spend."""
    frames = r01.frames(act(k))
    assert json.loads(text_of(frames)) == frames == r01.frames(act(k))
    assert order_problems(frames, direct=False) == []
    edges = {f["packet"]["edge"] for f in frames if f["packet"]}
    assert "gw_real" in edges and not edges & {"gw_primary", "gw_backup"}
    for frame in frames:
        drawn = set(frame["lit"] + frame["ok"] + frame["err"])
        assert not drawn & {"gw_primary", "gw_backup"}
        assert not {"primary", "backup"} & (set(frame["nodes"]) | set(frame["badges"]))
    assert any(f["nodes"].get("real") == "active" for f in frames)
    assert frames[-1]["packet"]["edge"] == "gw_pg" and "real-app" in frames[-1]["caption"]
    shape = [f["packet"]["edge"] if f["packet"] else None for f in frames]
    d01_act = common.act_result(d01.ACTS, k, {**result(), "mock_requests": [{}, {}, {}]})
    d01_shape = [f["packet"]["edge"] if f["packet"] else None for f in d01.frames(d01_act)]
    assert shape[:-1] == [("gw_real" if e == "gw_primary" else e) for e in d01_shape]


def test_s8_3_captions_name_what_this_run_shows() -> None:
    """§8.3: the captions name the run's real differences: the measured time, the tokens
    the model counted, the cost in test prices with the real bill upstream, that the
    answer may vary and the label check (not HTTP 200) decides; the key is real-app."""
    one, two = text_of(r01.frames(act(0))), text_of(r01.frames(act(1)))
    for needle in ("2,3 с", "412/57", "$0.00128", "тестовых ценах", "внешнем шлюзе",
                   "может меняться", "не HTTP 200", "совпала", "real-app"):  # fmt: skip
        assert needle in one, needle
    for needle in ("5,1 с", "400/50", "600/120", "разный", "$0.00428"):
        assert needle in two, needle
    record = result()
    record["analyze"]["body"]["category"] = "technical"
    assert "не совпала" in text_of(r01.frames(act(0, record)))


def test_s8_3_bad_output_is_captioned_as_the_apps_check() -> None:
    """§8.3, D13: a real answer the app could not parse reaches the employee as 502
    bad_output, and the caption says the app's check decided."""
    record = result()
    record["analyze"] = {
        "status": 502,
        "request_id_header": "r",
        "body": {
            "error": {
                "type": "upstream_error",
                "upstream_status": 200,
                "upstream_type": "bad_output",
                "request_id": "r",
            }
        },  # fmt: skip
        "duration_ms": 1500.0,
    }
    frames = r01.frames(act(0, record))
    assert order_problems(frames, direct=False) == []
    employee = next(f for f in frames if "view" in f)
    assert "bad_output" in employee["caption"] and "D13" in employee["caption"]
    assert employee["view"]["kind"] == "error"


@pytest.mark.parametrize(
    ("path", "value", "shown"),
    [
        (("analyze", "duration_ms"), 9876.0, "9,9 с"),
        (("analyze", "body", "cost_usd"), 0.004321, "$0.004321"),
        (("spend", "analyze", "after"), 0.007777, "$0.007777"),
    ],
)
def test_s8_3_frames_show_values_of_the_result(path: tuple, value: object, shown: str) -> None:
    """Invariant 3: a value the frames show comes from the act's result."""
    record = copy.deepcopy(result())
    target = record
    for part in path[:-1]:
        target = target[part]
    assert shown not in text_of(r01.frames(act(0, record)))
    target[path[-1]] = value
    assert shown in text_of(r01.frames(act(0, record)))


def test_s8_3_report_names_test_prices_and_keeps_the_label_out_of_the_verdict() -> None:
    """§8.3: the CLI-style report shows group, tokens, cost, time and spend, and says the
    label comparison is not part of the verdict and the real bill is upstream."""
    text = "\n".join(r01.report(result()))
    assert "support-real" in text and "не входит в вердикт" in text
    assert "внешнем шлюзе" in text


# --- the panel: R01 only when the gateway serves support-real ------------------------------


def fake_r01() -> types.ModuleType:
    """R01's texts and acts with a setup that only counts (no stand)."""
    module = types.ModuleType("fake_r01")
    for name in ("ID", "TITLE", "GOAL", "IMITATION", "ACTS", "EXPECTATIONS", "frames", "check"):
        setattr(module, name, getattr(r01, name))
    module.setups = 0

    def setup() -> None:
        module.setups += 1

    module.setup = setup
    return module


def panel_client(module: types.ModuleType, monkeypatch, real: bool) -> TestClient:
    monkeypatch.setattr(panel, "real_profile", lambda: real)
    app = panel.create_app({}, panel_port=8200, optional={"R01": module})
    return TestClient(app, base_url="http://127.0.0.1:8200")


def test_s8_3_offline_the_catalogue_shows_nothing_of_r01(monkeypatch) -> None:
    """§8.3, invariant 4: offline the panel's catalogue is exactly the one without R01:
    no chip in any session, no scenario entry."""
    with_r01 = panel_client(fake_r01(), monkeypatch, real=False).get("/api/scenarios").json()
    monkeypatch.setattr(panel, "real_profile", lambda: False)
    without = TestClient(panel.create_app({}, panel_port=8200, optional={})).get("/api/scenarios")
    assert with_r01 == without.json()
    assert "R01" not in json.dumps(with_r01)


def test_s8_3_real_profile_puts_r01_into_session_1(monkeypatch) -> None:
    """§8.3: with support-real served, R01 joins session 1 as "Реальная модель", available,
    with its acts in the catalogue."""
    body = panel_client(fake_r01(), monkeypatch, real=True).get("/api/scenarios").json()
    first = body["sessions"][0]["items"]
    assert first[-1] == {"id": "R01", "label": "Реальная модель", "available": True}
    assert [len(s["items"]) for s in body["sessions"][1:]] == [7, 4]  # Sl-3: D08 removed
    assert [a["name"] for a in body["scenarios"]["R01"]["acts"]] == [a.name for a in r01.ACTS]
    assert body["real_profile"] is True


def test_s8_3_offline_the_panel_refuses_r01_setup_and_acts(monkeypatch) -> None:
    """§8.3, invariant 4: offline a direct POST to R01's setup or act is 409 "профиль real
    выключен" and R01's setup never runs."""
    module = fake_r01()
    c = panel_client(module, monkeypatch, real=False)
    for path in ("/api/scenarios/R01/setup", "/api/scenarios/R01/acts/0"):
        response = c.post(path)
        assert response.status_code == 409
        assert "Профиль real выключен" in response.json()["error"]
    assert module.setups == 0


def test_s8_3_real_profile_lets_the_panel_set_r01_up(monkeypatch) -> None:
    """§8.3: in the real profile R01's setup runs through the panel like any scenario."""
    module = fake_r01()
    assert panel_client(module, monkeypatch, real=True).post("/api/scenarios/R01/setup").json() == {
        "scenario": "R01",
        "next_act": 0,
    }
    assert module.setups == 1


@pytest.mark.parametrize(("models", "up"), [({"support-fast"}, False), ({"support-real"}, True)])
def test_s8_3_real_profile_is_read_from_the_gateways_model_list(monkeypatch, models, up) -> None:
    """§8.3: the panel decides from the gateway's /v1/models whether support-real is
    served; nothing else (no env file of the real profile is read)."""
    monkeypatch.setattr(stand, "connect", lambda: (FakeGateway(models), FakeMock()))
    assert panel.real_profile() is up
