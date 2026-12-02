"""D15 on the running stand: seven traces of one request, the workflow file restored, the
gateway back after its crashes and the alpha key's limit back after act 7 (intent
session2-ab-pairs, Sab-2, Sab-3, Sab-6; intent d15-more-failures, Smf-1..Smf-4;
spec.md §7.3, §10 V6).

The scenario runs as the CLI runs it; the seven trace shapes are read back from Phoenix
by trace ID. After act 4, completed or interrupted by an exception after the kill, and
after `setup()`/`reset()` on a stand left with the gateway stopped and the mock delayed,
the gateway is running and ready and the mock is in `ok`. After a completed run, after
an exception injected while act 3 holds the file broken, and after a run that died
before its `finally` (restored by `reset()`), config/app-workflows.yaml is
byte-identical to git and the app answers 200 again. After a completed run and after an
act 7 interrupted between lowering and restoring the limit (healed by `setup()` and
`reset()`), the alpha key has rpm_limit 60 and the token it had before: never reissued.
No assertion here prints a key or its hash (invariant 1): token checks are booleans.
"""

from __future__ import annotations

import subprocess
import uuid
from collections.abc import Iterator
from typing import Any

import httpx
import pytest
from _repo import ROOT
from _stand import app_url, read_env

from scenarios import common, stand
from scenarios import d15_where_it_broke as d15

WORKFLOWS = "config/app-workflows.yaml"


def committed() -> bytes:
    return subprocess.run(  # noqa: S603
        ["git", "show", f"HEAD:{WORKFLOWS}"],  # noqa: S607
        cwd=ROOT,
        capture_output=True,
        check=True,
    ).stdout


def assert_restored() -> None:
    """The file is git's, byte for byte, no kept copy is left, and the app answers 200."""
    assert stand.APP_WORKFLOWS_FILE.read_bytes() == committed()
    assert not stand.APP_WORKFLOWS_KEPT.exists()
    diff = subprocess.run(  # noqa: S603
        ["git", "diff", "--exit-code", "--", WORKFLOWS],  # noqa: S607
        cwd=ROOT,
        capture_output=True,
        check=False,
    )
    assert diff.returncode == 0, diff.stdout[:300]
    body = d15._body()
    with httpx.Client(base_url=app_url(read_env()), timeout=60) as app:
        response = app.post("/analyze/workflow", json=body)
    assert response.status_code == 200, response.text


@pytest.fixture
def clean_file() -> Iterator[None]:
    """The test starts and ends with the committed file and the mock in `ok`."""
    assert stand.APP_WORKFLOWS_FILE.read_bytes() == committed()
    yield
    stand.restore_workflows()
    admin, mock = stand.connect()
    mock.reset()
    admin.close()
    mock.close()


def alpha_token() -> str:
    """The alpha key's gateway token as `.env.keys` holds the key now."""
    return stand.key_hash(stand.read_env_file(stand.ENV_KEYS_FILE)[d15.LIMITED_KEY.env_name])


def alpha_rows() -> list[dict[str, Any]]:
    admin, mock = stand.connect()
    try:
        return admin.keys(alias=d15.LIMITED_KEY.alias)
    finally:
        admin.close()
        mock.close()


def expect_alpha_key(token: str, rpm_limit: int, what: str) -> None:
    """One alpha key in the gateway, with this token and this rpm limit. The comparison
    stays inside: a failure names only the rpm limits seen, never a token or a key
    (invariant 1), since pytest would print the arguments of a failing assert."""
    rows = alpha_rows()
    same = len(rows) == 1 and rows[0].get("token") == token
    limit_ok = len(rows) == 1 and rows[0].get("rpm_limit") == rpm_limit
    if not (same and limit_ok):
        limits = [r.get("rpm_limit") for r in rows]
        pytest.fail(
            f"{what}: alpha keys {len(rows)}, same token {same}, rpm_limit {limits} "
            f"(expected {rpm_limit})"
        )


def expect_env_keys_unchanged(token: str, what: str) -> None:
    """`.env.keys` still holds the key with this token: it was not reissued."""
    if alpha_token() != token:
        pytest.fail(f"{what}: .env.keys changed, the alpha key was reissued")


# The alpha key's token after setup, for the after-run check; kept out of the result so
# no hash travels with it (Smf-4, invariant 1).
_BEFORE: dict[str, str] = {}


@pytest.fixture(scope="module")
def result() -> dict[str, Any]:
    """One full D15 run, as `make scenario S=D15` does it."""
    assert stand.APP_WORKFLOWS_FILE.read_bytes() == committed()
    d15.setup()
    _BEFORE["alpha"] = alpha_token()
    return d15.run()


def raw_spans(trace_id: str | None) -> list[dict[str, Any]]:
    assert trace_id
    phoenix = stand.connect_phoenix()
    try:
        return phoenix.trace_spans(trace_id)
    finally:
        phoenix.close()


def by_name(spans: list[dict[str, Any]]) -> dict[str, list[dict[str, Any]]]:
    out: dict[str, list[dict[str, Any]]] = {}
    for span in spans:
        out.setdefault(span["name"], []).append(span)
    return out


def test_sab2_d15_run_passes_its_check_and_sends_one_request(result: dict[str, Any]) -> None:
    """Sab-2, Sab-6, Smf-1, apple to apple: the run passes its own check; the seven acts
    sent the same body to the same endpoint with seven different request IDs."""
    assert d15.check(result) == []
    entries = [result[k] for k in d15.ACT_KEYS]
    assert all(e["sent"] == entries[0]["sent"] for e in entries)
    assert len({e["request_id"] for e in entries}) == len(d15.ACT_KEYS) == 7


def test_sab2_v6_act1_trace_is_whole_and_has_no_error(result: dict[str, Any]) -> None:
    """Sab-2, V6: the OK request's trace in Phoenix: root, three steps, two llm.chat, the
    gateway's spans under each, and no span with status ERROR."""
    spans = raw_spans(result["ok"]["trace_id"])
    names = by_name(spans)
    assert len(spans) == stand.WORKFLOW_TRACE_SPANS
    assert {n: len(v) for n, v in names.items()} == {
        "POST /analyze/workflow": 1,
        "classify": 1,
        "load_context": 1,
        "respond": 1,
        "llm.chat": 2,
        "litellm_proxy_request": 2,
        "litellm_request": 2,
    }
    assert [s["name"] for s in spans if s["status_code"] == "ERROR"] == []
    assert result["ok"]["call"]["status"] == 200


def test_sab2_v6_act2_trace_is_red_down_to_the_gateway(result: dict[str, Any]) -> None:
    """Sab-2, V6, §6.4: the dependency failure's trace: root ERROR with HTTP 502, classify
    and llm.chat ERROR, llm.chat with app.upstream_status 503 and an upstream type, the
    gateway's two spans present and ERROR (three tries are one litellm_request span),
    no load_context or respond; 3 provider calls, 502 upstream_error to the caller."""
    entry = result["dependency"]
    spans = raw_spans(entry["trace_id"])
    names = by_name(spans)
    assert sorted(names) == sorted(
        ["POST /analyze/workflow", "classify", "llm.chat", *d15.GATEWAY_SPANS]
    )
    assert all(len(v) == 1 for v in names.values())
    assert all(s["status_code"] == "ERROR" for s in spans), [
        (s["name"], s["status_code"]) for s in spans
    ]
    [root] = names["POST /analyze/workflow"]
    assert root["attributes"]["http.response.status_code"] == 502
    [llm] = names["llm.chat"]
    assert llm["attributes"]["app.upstream_status"] == 503
    assert llm["attributes"]["app.upstream_type"]
    error = entry["call"]["body"]["error"]
    assert (entry["call"]["status"], error["type"], error["upstream_status"]) == (
        502,
        "upstream_error",
        503,
    )
    assert entry["mock"]["primary"] == {"requests": d15.TRIES, "injected": d15.TRIES}
    assert entry["mock"]["backup"]["requests"] == 0


def test_sab2_v6_act3_trace_is_the_root_alone(result: dict[str, Any]) -> None:
    """Sab-2, §7.3: the application failure's trace is one span, the root, ERROR "HTTP
    500"; the caller got 500 workflow_config_error and no provider call was made."""
    entry = result["app_failure"]
    spans = raw_spans(entry["trace_id"])
    assert [(s["name"], s["status_code"], s["status_message"]) for s in spans] == [
        ("POST /analyze/workflow", "ERROR", "HTTP 500")
    ]
    assert spans[0]["parent_id"] is None
    assert entry["call"]["status"] == 500
    assert entry["call"]["body"]["error"]["type"] == "workflow_config_error"
    assert d15._provider_calls(entry) == 0


def assert_gateway_up_and_mock_ok() -> None:
    """Sab-6: the gateway container is running and answers readiness, the mock is in
    `ok` with no delay, and a request through the app is served."""
    assert stand.compose_health().get(stand.GATEWAY_SERVICE, "").startswith("running")
    assert stand.gateway_ready()
    admin, mock = stand.connect()
    try:
        primary = mock.state()["deployments"]["primary"]
    finally:
        admin.close()
        mock.close()
    assert (primary["mode"], primary["latency_ms"]) == ("ok", None)
    with httpx.Client(base_url=app_url(read_env()), timeout=60) as app:
        response = app.post("/analyze/workflow", json=d15._body())
    assert response.status_code == 200, response.text


def test_sab6_v6_act4_trace_has_no_gateway_span_and_the_logs_no_record(
    result: dict[str, Any],
) -> None:
    """Sab-6, V6: the gateway killed after forwarding: the caller got 502 upstream_error
    with upstream_type connection_error and no upstream_status; the provider got one
    call; the trace in Phoenix is exactly the root, classify and llm.chat, all ERROR,
    llm.chat a connection_error, and no gateway span; the gateway's spend logs have no
    row with the request's ID, while a control request after the restart has its two."""
    entry = result["gateway_down"]
    error = entry["call"]["body"]["error"]
    assert (entry["call"]["status"], error["type"], error["upstream_type"]) == (
        502,
        "upstream_error",
        "connection_error",
    )
    assert error["upstream_status"] is None
    assert entry["killed"] is True
    assert entry["mock"]["primary"]["requests"] == 1 and entry["mock"]["backup"]["requests"] == 0
    spans = raw_spans(entry["trace_id"])
    assert sorted(s["name"] for s in spans) == sorted(
        ["POST /analyze/workflow", "classify", "llm.chat"]
    )
    assert all(s["status_code"] == "ERROR" for s in spans)
    [llm] = by_name(spans)["llm.chat"]
    assert llm["attributes"]["app.upstream_type"] == "connection_error"
    assert not set(by_name(spans)) & set(d15.GATEWAY_SPANS)
    admin, mock = stand.connect()
    try:
        assert d15.gateway_log_rows(admin.spend_logs(), entry["request_id"]) == []
        # The lookup is not blind: a request through the app after the restart, with its
        # own request ID, does get its rows in the gateway's logs.
        control = f"test-d15-log-{uuid.uuid4().hex[:8]}"
        with httpx.Client(base_url=app_url(read_env()), timeout=60) as app:
            response = app.post(
                "/analyze/workflow", json=d15._body(), headers={"X-Request-ID": control}
            )
        assert response.status_code == 200, response.text
        found = common.poll(
            lambda: d15.gateway_log_rows(admin.spend_logs(), control), lambda rows: len(rows) == 2
        )
    finally:
        admin.close()
        mock.close()
    assert [r["model_group"] for r in found] and len(found) == 2


def test_sab6_after_a_completed_run_the_gateway_is_up_and_the_mock_ok(
    result: dict[str, Any],
) -> None:
    """Sab-6: after a completed D15 run the gateway runs and is ready again, the mock has
    no delay; the act recorded the restart."""
    assert result["gateway_down"]["gateway"]["ready"] is True
    assert result["gateway_down"]["gateway"]["ready_s"] > 0
    assert_gateway_up_and_mock_ok()


def test_sab3_after_a_completed_run_the_file_is_gits(result: dict[str, Any]) -> None:
    """Sab-3: after a completed D15 run the workflow file is byte-identical to git."""
    assert result["app_failure"]["restored"] is True
    assert_restored()


# --- acts 5-7 (intent d15-more-failures) -------------------------------------------------


def test_smf2_v6_act5_trace_is_act4s_and_the_provider_got_nothing(result: dict[str, Any]) -> None:
    """Smf-2, V6: the gateway down before the request: 502 upstream_error with
    connection_error and no upstream status, as in act 4; the trace in Phoenix is the
    root, classify and llm.chat, all ERROR, no gateway span; the provider got no call;
    the gateway is back after the act."""
    entry = result["gateway_gone"]
    error = entry["call"]["body"]["error"]
    assert (entry["call"]["status"], error["type"], error["upstream_type"]) == (
        502,
        "upstream_error",
        "connection_error",
    )
    assert error["upstream_status"] is None
    assert (entry["killed"], entry["down"]) == (True, True)
    assert entry["mock"]["primary"]["requests"] == 0 and entry["mock"]["backup"]["requests"] == 0
    spans = raw_spans(entry["trace_id"])
    assert sorted(s["name"] for s in spans) == sorted(
        ["POST /analyze/workflow", "classify", "llm.chat"]
    )
    assert all(s["status_code"] == "ERROR" for s in spans)
    [llm] = by_name(spans)["llm.chat"]
    assert llm["attributes"]["app.upstream_type"] == "connection_error"
    assert entry["gateway"]["ready"] is True and entry["gateway"]["ready_s"] > 0


def test_smf3_v6_act6_trace_red_in_the_app_green_in_the_gateway(result: dict[str, Any]) -> None:
    """Smf-3, V6: the provider's 200 with text instead of JSON: one provider call, no
    retry and no backup; 502 upstream_error with upstream_status 200 and bad_output; in
    Phoenix the root and classify are ERROR, llm.chat is not, the gateway's two spans
    are there and OK."""
    entry = result["garbage"]
    error = entry["call"]["body"]["error"]
    assert (entry["call"]["status"], error["type"], error["upstream_status"]) == (
        502,
        "upstream_error",
        200,
    )
    assert error["upstream_type"] == d15.GARBAGE_TYPE
    assert entry["mock"]["primary"] == {"requests": 1, "injected": 1}
    assert entry["mock"]["backup"]["requests"] == 0
    spans = raw_spans(entry["trace_id"])
    names = by_name(spans)
    assert sorted(names) == sorted(
        ["POST /analyze/workflow", "classify", "llm.chat", *d15.GATEWAY_SPANS]
    )
    assert sorted(s["name"] for s in spans if s["status_code"] == "ERROR") == sorted(
        ["POST /analyze/workflow", "classify"]
    )
    assert all(s["status_code"] == "OK" for n in d15.GATEWAY_SPANS for s in names[n])


def test_smf4_v6_act7_the_gateway_refuses_with_its_own_red_spans(result: dict[str, Any]) -> None:
    """Smf-4, V6: the key's rpm limit at 0: the gateway itself answers 429, the provider
    gets no call; 502 upstream_error with upstream_status 429 and throttling_error; in
    Phoenix every span is ERROR, llm.chat carries 429, and the gateway's spans come in
    litellm_proxy_request → litellm_request pairs (at least one)."""
    entry = result["limit"]
    error = entry["call"]["body"]["error"]
    assert (entry["call"]["status"], error["type"], error["upstream_status"]) == (
        502,
        "upstream_error",
        d15.LIMIT_STATUS,
    )
    assert error["upstream_type"] == d15.LIMIT_TYPE
    assert d15._provider_calls(entry) == 0
    spans = raw_spans(entry["trace_id"])
    names = by_name(spans)
    assert all(s["status_code"] == "ERROR" for s in spans)
    [llm] = names["llm.chat"]
    assert llm["attributes"]["app.upstream_status"] == d15.LIMIT_STATUS
    pairs = len(names[d15.GATEWAY_SPANS[0]])
    assert pairs >= 1 and len(names[d15.GATEWAY_SPANS[1]]) == pairs
    assert d15.gateway_pairs(entry["spans"]) == pairs


def test_smf4_after_a_completed_run_the_limit_is_back_on_the_same_key(
    result: dict[str, Any],
) -> None:
    """Smf-4: after a completed run the alpha key has rpm_limit 60 again and the token it
    had before the run (`.env.keys` unchanged, the key not reissued); requests through
    it are served."""
    expect_env_keys_unchanged(_BEFORE["alpha"], "after the run")
    expect_alpha_key(_BEFORE["alpha"], d15.LIMITED_KEY.rpm_limit, "after the run")
    assert_gateway_up_and_mock_ok()


def test_sab3_an_exception_during_act3_still_restores_the_file(
    clean_file: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Sab-3: an exception raised while act 3 holds the file broken (after the app has
    answered 500 to the broken file) propagates, and the file is git's again."""
    seen: list[int] = []
    original = common.Stand.app_post

    def post(self: common.Stand, path: str, body: Any, headers: Any = None) -> dict:
        out = original(self, path, body, headers)
        seen.append(out["status"])
        raise RuntimeError("injected during act 3")

    monkeypatch.setattr(common.Stand, "app_post", post)
    with pytest.raises(RuntimeError, match="injected during act 3"):
        d15.run_act(2, {})
    assert seen == [500]
    monkeypatch.undo()
    assert_restored()


def test_sab3_reset_restores_a_run_that_died_with_the_file_broken(clean_file: None) -> None:
    """Sab-3: a run that died before its `finally` leaves the file broken and the
    original kept; the app answers 500 to it; D15's reset() puts git's bytes back."""
    stand.APP_WORKFLOWS_KEPT.write_bytes(stand.APP_WORKFLOWS_FILE.read_bytes())
    stand._write_in_place(stand.APP_WORKFLOWS_FILE, d15.BROKEN_YAML)
    with httpx.Client(base_url=app_url(read_env()), timeout=60) as app:
        response = app.post(
            "/analyze/workflow",
            json=d15._body(),
            headers={"X-Request-ID": f"test-d15-{uuid.uuid4().hex[:8]}"},
        )
    assert response.status_code == 500
    assert response.json()["error"]["type"] == "workflow_config_error"
    d15.reset()
    assert_restored()


def test_sab6_an_exception_after_the_kill_still_brings_the_gateway_back(
    clean_file: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Sab-6: an exception raised right after act 4 killed the gateway (the container is
    down, the mock delayed) propagates, and the gateway is running and ready again and
    the mock in `ok`."""
    original = stand.kill_gateway

    def kill() -> None:
        original()
        raise RuntimeError("injected after the kill")

    monkeypatch.setattr(stand, "kill_gateway", kill)
    with pytest.raises(RuntimeError, match="injected after the kill"):
        d15.run_act(3, {})
    monkeypatch.undo()
    assert_gateway_up_and_mock_ok()


@pytest.mark.parametrize("step", ["setup", "reset"])
def test_sab6_setup_and_reset_heal_a_stopped_gateway_and_a_delayed_mock(
    clean_file: None, step: str
) -> None:
    """Sab-6: a run that died with the gateway killed and the mock delayed (its `finally`
    never ran) is healed by D15's setup() and reset(): the gateway is started and ready,
    the mock's delay is gone."""
    admin, mock = stand.connect()
    try:
        mock.set_mode("primary", mode="latency", latency_ms=d15.LATENCY_MS, model="support-fast")
    finally:
        admin.close()
        mock.close()
    stand.kill_gateway()
    assert not stand.gateway_ready()
    getattr(d15, step)()
    assert_gateway_up_and_mock_ok()


@pytest.mark.parametrize("step", ["setup", "reset"])
def test_smf4_setup_and_reset_restore_an_act7_interrupted_before_its_restore(
    clean_file: None, monkeypatch: pytest.MonkeyPatch, step: str
) -> None:
    """Smf-4: an act 7 interrupted between lowering and restoring (the restore itself
    fails) leaves rpm_limit 0 on the alpha key; D15's setup() puts it back to 60 on the
    same key, with the same token; reset() puts it back too (and then, as every `make
    reset`, reissues the demo keys, each with its seed limit)."""
    token = alpha_token()
    original = stand.Gateway.key_update

    def update(self: stand.Gateway, token_: str, **fields: Any) -> int:
        if fields.get("rpm_limit") == d15.LIMITED_KEY.rpm_limit:
            raise RuntimeError("injected before the restore")
        return original(self, token_, **fields)

    monkeypatch.setattr(stand.Gateway, "key_update", update)
    with pytest.raises(RuntimeError, match="injected before the restore"):
        d15.run_act(6, {})
    monkeypatch.undo()
    expect_alpha_key(token, d15.LIMIT_RPM, "left by the interrupted act 7")
    getattr(d15, step)()
    if step == "setup" and alpha_token() != token:
        pytest.fail(".env.keys changed: setup reissued the alpha key")
    # reset() ends with the shared `make reset`, which reissues every demo key (spec.md
    # §10); the limit was restored in place before it, and the reissued key has 60 too.
    expect_alpha_key(alpha_token(), d15.LIMITED_KEY.rpm_limit, f"after {step}()")
    assert_gateway_up_and_mock_ok()


def test_smf4_an_exception_in_act7s_request_still_restores_the_limit(
    clean_file: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Smf-4: an exception raised in act 7's request (after the limit was lowered and the
    gateway refused) propagates, and the act's `finally` has set rpm_limit back to 60
    on the same key."""
    token = alpha_token()
    seen: list[int] = []
    original = common.Stand.app_post

    def post(self: common.Stand, path: str, body: Any, headers: Any = None) -> dict:
        out = original(self, path, body, headers)
        seen.append(out["status"])
        raise RuntimeError("injected during act 7")

    monkeypatch.setattr(common.Stand, "app_post", post)
    with pytest.raises(RuntimeError, match="injected during act 7"):
        d15.run_act(6, {})
    monkeypatch.undo()
    assert seen == [502]
    expect_alpha_key(token, d15.LIMITED_KEY.rpm_limit, "after the act's finally")


def test_smf2_an_exception_after_act5s_kill_still_brings_the_gateway_back(
    clean_file: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Smf-2: an exception raised right after act 5 killed the gateway propagates, and
    the gateway is running and ready again and the mock in `ok`."""
    original = stand.kill_gateway

    def kill() -> None:
        original()
        raise RuntimeError("injected after the kill")

    monkeypatch.setattr(stand, "kill_gateway", kill)
    with pytest.raises(RuntimeError, match="injected after the kill"):
        d15.run_act(4, {})
    monkeypatch.undo()
    assert_gateway_up_and_mock_ok()
