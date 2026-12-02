"""D04 and D10 run against a fake stand: the verdict comes from what Phoenix returns
(invariant 3, spec.md §8, §11 T7, T14; added by the stage B tester).

`run()` of each scenario is executed with the app, the mock control and Phoenix replaced
by fakes that return raw Phoenix spans; `check()` then judges the result. The scenario's
own expectation (what the mock says it injected, what the app answered) must not be able
to make a trace that shows no delay or shows the sensitive text pass.
"""

from __future__ import annotations

import json
from contextlib import contextmanager
from datetime import datetime, timedelta
from types import SimpleNamespace
from typing import Any

import pytest

from scenarios import common, d04_slow_provider, d10_sensitive_content, stand

pytestmark = pytest.mark.unit

T16 = common.fixture("T-16")["text"]
EMAIL = d10_sensitive_content.sensitive_strings()["email"]
CARD = d10_sensitive_content.sensitive_strings()["card"]
T0 = 1_000_000


def iso(ms: float) -> str:
    seconds, millis = divmod(int(ms), 1000)
    return f"2026-11-12T10:{seconds // 60:02d}:{seconds % 60:02d}.{millis:03d}+00:00"


def span(sid: str, parent: str | None, name: str, start: float, ms: float, **attrs: Any) -> dict:
    return {
        "name": name,
        "context": {"span_id": sid, "trace_id": "T"},
        "parent_id": parent,
        "start_time": iso(start),
        "end_time": iso(start + ms),
        "attributes": attrs,
    }


def trace(request_id: str, classify_ms: float = 40, respond_ms: float = 40, **extra: Any) -> list:
    """A workflow trace as Phoenix returns it; `extra` attributes go to every LLM span."""
    llm = {"llm.model_name": "support-fast", **extra}
    smart = {**llm, "llm.model_name": "support-smart"}
    total = classify_ms + respond_ms + 10
    out = [
        span("r", None, "POST /analyze/workflow", 0, total, **{"app.request_id": request_id}),
        span("c", "r", "classify", 0, classify_ms, **{"app.step": "classify"}),
        span("cl", "c", "llm.chat", 1, classify_ms - 2, **llm),
        span("cp", "cl", "litellm_proxy_request", 2, classify_ms - 3, **llm),
        span("cr", "cp", "litellm_request", 3, classify_ms - 4, **llm),
        span("x", "r", "load_context", classify_ms, 2, **{"app.step": "load_context"}),
        span("s", "r", "respond", classify_ms + 3, respond_ms, **{"app.step": "respond"}),
        span("sl", "s", "llm.chat", classify_ms + 4, respond_ms - 2, **smart),
        span("sp", "sl", "litellm_proxy_request", classify_ms + 5, respond_ms - 3, **smart),
        span("sr", "sp", "litellm_request", classify_ms + 6, respond_ms - 4, **smart),
    ]
    return out


def gateway_trace(request_id: str, wait_ms: float = 1700, own_ms: float = 12) -> list:
    """A workflow trace of a frozen gateway (D04, act 2): classify's `llm.chat` waits
    `wait_ms`, the gateway's own spans under it take `own_ms`."""
    out = trace(request_id, classify_ms=wait_ms + 2)
    for s in out:
        if s["context"]["span_id"] in ("cp", "cr"):
            end = datetime.fromisoformat(s["end_time"])
            s["start_time"] = (end - timedelta(milliseconds=own_ms)).isoformat()
    return out


class FakeMock:
    def __init__(self, injected: int = 1) -> None:
        self.calls: list[tuple[str, dict]] = []
        self.injected = injected
        self.resets = 0

    def set_mode(self, deployment: str, **mode: Any) -> None:
        self.calls.append((deployment, mode))

    def reset(self) -> None:
        self.resets += 1

    def state(self) -> dict:
        if self.resets:
            # Act 2 of D04: the mock was reset to `ok`, both calls went without delay.
            ok = {"mode": "ok", "latency_ms": None, "model": None, "requests": 2, "injected": 0}
            return {"deployments": {"primary": ok}}
        # What D04's setup() put in place; run() only takes it off.
        slow = {
            "latency_ms": d04_slow_provider.LATENCY_MS,
            "model": d04_slow_provider.SLOW_MODEL,
        }
        return {
            "deployments": {
                "primary": {
                    "mode": "latency",
                    "latency_ms": slow.get("latency_ms"),
                    "model": slow.get("model"),
                    "requests": 2,
                    "injected": self.injected,
                }
            }
        }


class FakeApp:
    def __init__(self, fail: bool = False) -> None:
        self.fail = fail
        self.posts: list[tuple[str, dict, dict]] = []

    def app_post(self, path: str, body: dict, headers: dict | None = None) -> dict:
        self.posts.append((path, body, dict(headers or {})))
        if self.fail:
            raise RuntimeError("app is down")
        redacted = (headers or {}).get("X-Trace-Content") == "redacted"
        rid = f"rid-{'redacted' if redacted else 'full'}-{len(self.posts)}"
        labels = common.fixture(body["ticket_id"])
        return {
            "status": 200,
            "request_id_header": rid,
            "body": {
                "request_id": rid,
                "category": labels["category"],
                "priority": labels["priority"],
                "model": "support-smart",
                "suggested_reply": "ok",
                "cost_usd": 0.001,
            },
        }


class FakePhoenix:
    def __init__(self, traces: dict[str, list[dict]]) -> None:
        self.traces = traces

    def wait_for_trace(self, request_id: str, min_spans: int, **_: Any) -> tuple:
        spans = self.traces.get(request_id, [])
        return ("T", spans) if spans else (None, [])

    def trace_url(self, trace_id: str) -> str:
        return f"http://phoenix.test/traces/{trace_id}"

    def close(self) -> None:
        pass


def install(monkeypatch: pytest.MonkeyPatch, mock: FakeMock, app: FakeApp, phoenix: FakePhoenix):
    @contextmanager
    def connect():
        yield SimpleNamespace(mock=mock, app_post=app.app_post)

    monkeypatch.setattr(common, "connect", connect)
    monkeypatch.setattr(stand, "connect_phoenix", lambda: phoenix)


def failures(module: Any, result: dict) -> set[str]:
    return {f.expectation for f in module.check(result)}


# --- D04 -----------------------------------------------------------------------


class FakeFreeze:
    """stand.gateway_frozen without Docker: records the pause and whether a request was
    sent while the gateway was frozen."""

    def __init__(self) -> None:
        self.pauses: list[float] = []
        self.frozen = False
        self.posts_while_frozen = 0

    @contextmanager
    def __call__(self, seconds: float):
        self.pauses.append(seconds)
        self.frozen = True
        try:
            yield
        finally:
            self.frozen = False


def d04_run(
    monkeypatch,
    traces_for: Any,
    mock: FakeMock | None = None,
    gateway_traces_for: Any = gateway_trace,
    freeze: FakeFreeze | None = None,
) -> dict:
    """Run D04 against fakes; `traces_for(request_id)` gives the Phoenix spans of act 1,
    `gateway_traces_for` those of act 2 (the frozen gateway)."""
    app = FakeApp()
    mock = mock or FakeMock()
    freeze = freeze or FakeFreeze()
    phoenix = FakePhoenix({})
    original = app.app_post

    def post(path, body, headers=None):
        out = original(path, body, headers)
        rid = out["body"]["request_id"]
        freeze.posts_while_frozen += freeze.frozen
        source = gateway_traces_for if len(app.posts) == 2 else traces_for
        phoenix.traces[rid] = source(rid)
        return out

    app.app_post = post
    install(monkeypatch, mock, app, phoenix)
    monkeypatch.setattr(stand, "gateway_frozen", freeze)
    return d04_slow_provider.run()


def test_d04_verdict_passes_when_phoenix_shows_the_slow_classify_step(monkeypatch) -> None:
    """D04, T7, invariant 3: a trace whose classify branch is slow passes; the latency is
    set for support-fast only and removed after the request."""
    mock = FakeMock()
    result = d04_run(monkeypatch, lambda rid: trace(rid, classify_ms=1700), mock)
    assert failures(d04_slow_provider, result) == set()
    assert result["mock"]["model"] == "support-fast"
    assert mock.calls == [("primary", {"mode": "ok"})]


def test_d04_act2_freezes_the_gateway_around_one_request(monkeypatch) -> None:
    """D04 act 2, T7: the mock is reset to `ok` and the gateway is frozen for PAUSE_MS
    exactly around the act's one request; a trace with a long `llm.chat` and short
    gateway spans passes."""
    mock, freeze = FakeMock(), FakeFreeze()
    result = d04_run(monkeypatch, lambda rid: trace(rid, classify_ms=1700), mock, freeze=freeze)
    assert failures(d04_slow_provider, result) == set()
    assert freeze.pauses == [d04_slow_provider.PAUSE_MS / 1000]
    assert freeze.posts_while_frozen == 1
    assert mock.resets == 1
    assert result["gateway"]["mock"] == {"mode": "ok", "requests": 2, "injected": 0}


def test_d04_act2_slow_gateway_spans_are_not_a_wait_before_the_gateway(monkeypatch) -> None:
    """D04 act 2, T7, invariant 3: if the gateway's own span is as long as the app's call
    (the time went inside the gateway or at the provider), `gateway_gap` fails."""
    result = d04_run(
        monkeypatch,
        lambda rid: trace(rid, classify_ms=1700),
        gateway_traces_for=lambda rid: gateway_trace(rid, own_ms=1690),
    )
    assert failures(d04_slow_provider, result) == {"gateway_gap"}


def test_d04_act2_no_wait_in_phoenix_fails(monkeypatch) -> None:
    """D04 act 2, T7, invariant 3: the gateway was frozen but the trace shows no wait:
    the verdict follows Phoenix, `gateway_gap` fails; no trace fails `gateway_trace`."""
    result = d04_run(
        monkeypatch,
        lambda rid: trace(rid, classify_ms=1700),
        gateway_traces_for=lambda rid: trace(rid),
    )
    assert failures(d04_slow_provider, result) == {"gateway_gap"}
    result = d04_run(
        monkeypatch, lambda rid: trace(rid, classify_ms=1700), gateway_traces_for=lambda rid: []
    )
    assert failures(d04_slow_provider, result) == {"gateway_trace"}


def test_d04_verdict_comes_from_phoenix_not_from_the_mocks_claim(monkeypatch) -> None:
    """D04, T7, invariant 3: the mock reports the latency injected on one call of two and
    the app answers 200, but the trace Phoenix holds shows no delay anywhere: failed."""
    result = d04_run(monkeypatch, lambda rid: trace(rid, classify_ms=40))
    assert result["mock"]["injected"] == 1
    assert {"slowest", "provider"} <= failures(d04_slow_provider, result)


def test_d04_wrong_step_slow_in_phoenix_fails(monkeypatch) -> None:
    """D04, T7: the delay sits on respond in the trace: classify is not the slowest."""
    result = d04_run(monkeypatch, lambda rid: trace(rid, classify_ms=40, respond_ms=1700))
    assert "slowest" in failures(d04_slow_provider, result)


def test_d04_slow_app_but_fast_gateway_spans_is_not_a_provider_delay(monkeypatch) -> None:
    """D04, T7, invariant 3: if the classify step is slow but the gateway's span is short
    the time went elsewhere than the provider; the `provider` expectation fails."""

    def spans(rid: str) -> list[dict]:
        out = trace(rid, classify_ms=1700)
        for s in out:
            if s["context"]["span_id"] in ("cp", "cr"):  # the gateway spans of classify
                s["end_time"] = s["start_time"]
        return out

    result = d04_run(monkeypatch, spans)
    assert "provider" in failures(d04_slow_provider, result)


def test_d04_no_trace_in_phoenix_fails_and_the_latency_is_still_removed(monkeypatch) -> None:
    """D04, T7: Phoenix has no trace for the request: failed, and the mock is back in ok."""
    mock = FakeMock()
    result = d04_run(monkeypatch, lambda rid: [], mock)
    assert "trace" in failures(d04_slow_provider, result)
    assert mock.calls[-1] == ("primary", {"mode": "ok"})


def test_d04_latency_is_removed_when_the_app_call_raises(monkeypatch) -> None:
    """D04, §10 (no latency left behind): an exception in the app call still puts the
    mock back in `ok` before it propagates."""
    mock = FakeMock()
    install(monkeypatch, mock, FakeApp(fail=True), FakePhoenix({}))
    with pytest.raises(RuntimeError):
        d04_slow_provider.run()
    assert mock.calls[-1] == ("primary", {"mode": "ok"})


# --- D10 -----------------------------------------------------------------------


def d10_run(monkeypatch, full_extra: dict, redacted_extra: dict, **kw: Any) -> dict:
    app = FakeApp()
    phoenix = FakePhoenix({})
    original = app.app_post

    def post(path, body, headers=None):
        out = original(path, body, headers)
        rid = out["body"]["request_id"]
        redacted = "redacted" in rid
        spans = trace(rid, **(redacted_extra if redacted else full_extra))
        for s in spans:
            if s["name"] == "POST /analyze/workflow":
                s["attributes"]["app.trace_content"] = "redacted" if redacted else "full"
            if s["name"] in ("classify", "load_context", "respond"):
                s["attributes"]["app.ticket_id"] = "T-16"
            if s["name"] == "litellm_proxy_request":
                s["attributes"]["metadata.requester_metadata.request_id"] = rid
        phoenix.traces[rid] = spans
        return out

    app.app_post = post
    install(monkeypatch, FakeMock(), app, phoenix)
    return d10_sensitive_content.run()


SHOWN = {"input.value": f"{EMAIL} {CARD}", "output.value": "reply"}
HIDDEN = {"input.value": "__REDACTED__", "output.value": "__REDACTED__"}


def test_d10_verdict_passes_on_a_full_leak_and_a_clean_redacted_trace(monkeypatch) -> None:
    """D10, T14, invariant 3: the full trace shows the strings, the redacted one shows
    placeholders only; the app sends the narrowing header on the second call only."""
    result = d10_run(monkeypatch, SHOWN, HIDDEN)
    assert failures(d10_sensitive_content, result) == set()


@pytest.mark.parametrize(
    "where",
    ["llm_attr", "status_description", "event", "gateway_metadata", "root_attr"],
)
def test_d10_any_leak_place_in_the_redacted_trace_fails(monkeypatch, where: str) -> None:
    """D10, T14, FR-05: the e-mail in a place other than the content attributes (a status
    description, an event, a metadata attribute, the root) of the redacted trace fails the
    scenario: the search covers the whole span, not only the known keys."""
    app = FakeApp()
    phoenix = FakePhoenix({})
    original = app.app_post

    def post(path, body, headers=None):
        out = original(path, body, headers)
        rid = out["body"]["request_id"]
        redacted = "redacted" in rid
        spans = trace(rid, **(HIDDEN if redacted else SHOWN))
        for s in spans:
            if s["name"] == "POST /analyze/workflow":
                s["attributes"]["app.trace_content"] = "redacted" if redacted else "full"
            if s["name"] in ("classify", "load_context", "respond"):
                s["attributes"]["app.ticket_id"] = "T-16"
            if s["name"] == "litellm_proxy_request":
                s["attributes"]["metadata.requester_metadata.request_id"] = rid
        if redacted:
            target = {
                "llm_attr": next(s for s in spans if s["name"] == "llm.chat"),
                "status_description": next(s for s in spans if s["name"] == "classify"),
                "event": next(s for s in spans if s["name"] == "respond"),
                "gateway_metadata": next(s for s in spans if s["name"] == "litellm_request"),
                "root_attr": spans[0],
            }[where]
            if where == "status_description":
                target["status_message"] = f"failed: {EMAIL}"
            elif where == "event":
                target["events"] = [{"name": "exception", "attributes": {"message": CARD}}]
            else:
                target["attributes"]["metadata.x"] = f"note {EMAIL}"
        phoenix.traces[rid] = spans
        return out

    app.app_post = post
    install(monkeypatch, FakeMock(), app, phoenix)
    result = d10_sensitive_content.run()
    assert "redacted" in failures(d10_sensitive_content, result)


def test_d10_full_trace_that_shows_nothing_fails_so_the_search_is_not_vacuous(monkeypatch) -> None:
    """D10, T14: if even the `full` trace has neither string (wrong fixture, wrong search,
    server already redacted) the scenario fails instead of passing on an empty search."""
    result = d10_run(monkeypatch, HIDDEN, HIDDEN)
    assert "full" in failures(d10_sensitive_content, result)


def test_d10_card_number_without_spaces_in_a_redacted_span_fails(monkeypatch) -> None:
    """D10, T14, FR-05: the card digits glued together are still the card number."""
    leaked = {**HIDDEN, "metadata.note": CARD.replace(" ", "")}
    result = d10_run(monkeypatch, SHOWN, leaked)
    assert "redacted" in failures(d10_sensitive_content, result)


def test_d10_the_two_requests_differ_only_by_the_narrowing_header(monkeypatch) -> None:
    """D10, spec §9: both calls are the same workflow request of T-16 for alpha; only the
    second has X-Trace-Content: redacted."""
    app = FakeApp()
    install(monkeypatch, FakeMock(), app, FakePhoenix({}))
    d10_sensitive_content.run()
    (_, body1, h1), (_, body2, h2) = app.posts
    assert body1 == body2 and body1["text"] == T16 and body1["ticket_id"] == "T-16"
    assert h1 == {} and h2 == {"X-Trace-Content": "redacted"}
    assert json.dumps(body1)  # serialisable
