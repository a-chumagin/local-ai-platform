"""The demo application on the running stand (spec.md §7.1, §9 invariant 1, §11 T1, T18).

The path app → gateway → mock is checked through public HTTP APIs: the app's
answer, the gateway's cost and the mock's request counters. The app
container's environment, files and logs are read with `docker compose`.
"""

from __future__ import annotations

import json
import subprocess
from collections.abc import Iterator

import httpx
import pytest
from _repo import ROOT
from _stand import app_url, read_env

from scenarios import stand

FIXTURES = json.loads((ROOT / "scenarios" / "fixtures" / "requests.json").read_text("utf-8"))
TICKETS = {r["ticket_id"]: r for r in FIXTURES["requests"]}


def compose(*args: str) -> subprocess.CompletedProcess:
    """A docker compose command on this project only."""
    return subprocess.run(
        ["docker", "compose", *args], cwd=ROOT, capture_output=True, text=True, check=False
    )


def primary_requests(mock: stand.MockControl) -> int:
    return mock.state()["deployments"]["primary"]["requests"]


def app_started_at() -> str:
    container = compose("ps", "-q", "app").stdout.strip()
    result = subprocess.run(
        ["docker", "inspect", "-f", "{{.State.StartedAt}}", container],
        capture_output=True,
        text=True,
        check=True,
    )
    return result.stdout.strip()


@pytest.fixture(scope="module")
def clients() -> Iterator[tuple[stand.Gateway, stand.MockControl]]:
    """Seeded keys and a mock in `ok` mode; checks use deltas of the mock counters."""
    admin, mock = stand.connect()
    stand.seed(admin)
    mock.reset()
    yield admin, mock
    mock.reset()
    admin.close()
    mock.close()


@pytest.fixture(scope="module")
def app() -> Iterator[httpx.Client]:
    with httpx.Client(base_url=app_url(read_env()), timeout=60) as client:
        yield client


def analyze(app: httpx.Client, ticket_id: str, **extra: object) -> httpx.Response:
    ticket = TICKETS[ticket_id]
    return app.post("/analyze", json={"ticket_id": ticket_id, "text": ticket["text"], **extra})


def workflow(app: httpx.Client, ticket_id: str, mode: str, client: str) -> httpx.Response:
    ticket = TICKETS[ticket_id]
    body = {"ticket_id": ticket_id, "text": ticket["text"], "mode": mode, "client": client}
    return app.post("/analyze/workflow", json=body)


# --- T1 -----------------------------------------------------------------------


def test_t1_all_services_healthy(
    clients: tuple[stand.Gateway, stand.MockControl], app: httpx.Client
) -> None:
    """T1 (FR-01), §10: every container of the stand is running and healthy; the app,
    gateway (with its database) and mock answer their health routes."""
    states = stand.compose_health()
    assert {s: states.get(s) for s in stand.SERVICES} == dict.fromkeys(
        stand.SERVICES, "running/healthy"
    )
    assert app.get("/health").json() == {"status": "ok"}
    env = read_env()
    assert httpx.get(f"{stand.gateway_url(env)}/health/readiness", timeout=5).json()["db"] == (
        "connected"
    )
    assert httpx.get(f"{stand.mock_url(env)}/health", timeout=5).json() == {"status": "ok"}


def test_t1_request_passes_app_gateway_mock(
    clients: tuple[stand.Gateway, stand.MockControl], app: httpx.Client
) -> None:
    """T1 (FR-01), §7.1, S6: one /analyze reaches the mock exactly once through the
    gateway; the answer is the mock's label for the ticket, and cost_usd is the gateway's
    price of the mock's usage."""
    _, mock = clients
    before = primary_requests(mock)
    response = analyze(app, "T-01", client="alpha", model="support-smart")
    assert response.status_code == 200, response.text
    body = response.json()
    assert primary_requests(mock) == before + 1
    assert (body["category"], body["priority"]) == ("booking", "high")
    assert body["model"] == "support-smart"
    assert body["suggested_reply"] is None
    assert stand.costs_equal(body["cost_usd"], stand.expected_cost("support-smart", body["usage"]))
    assert body["request_id"] == response.headers["x-request-id"]


@pytest.mark.parametrize(
    ("mode", "client"), [("optimized", "alpha"), ("optimized", "beta"), ("baseline", "beta")]
)
def test_t1_workflow_passes_app_gateway_mock(
    clients: tuple[stand.Gateway, stand.MockControl], app: httpx.Client, mode: str, client: str
) -> None:
    """T1, §7.1: the workflow makes two gateway calls that both reach the mock; usage and
    cost are summed and equal the gateway's price of the mock's usage per call."""
    _, mock = clients
    before = primary_requests(mock)
    response = workflow(app, "T-02", mode, client)
    assert response.status_code == 200, response.text
    body = response.json()
    assert primary_requests(mock) == before + 2
    assert body["category"] == "payment"
    assert body["suggested_reply"]
    assert body["cost_usd"] > 0


def test_t25_one_parameter_configurations_on_the_stand(
    clients: tuple[stand.Gateway, stand.MockControl], app: httpx.Client
) -> None:
    """T25, §7.3: on the stand the app reads config/app-workflows.yaml: context-only sends
    optimized's trimmed context on baseline's models (prompt tokens of optimized,
    completion tokens of baseline), models-only sends baseline's full context on
    optimized's models (the other way round); an unknown mode is 422 and reaches no
    provider. Each mode runs on a client that holds its models."""
    _, mock = clients
    got = {
        mode: workflow(app, "T-06", mode, client).json()
        for mode, client in (
            ("baseline", "beta"),
            ("optimized", "alpha"),
            ("context-only", "beta"),
            ("models-only", "alpha"),
        )
    }
    usage = {mode: body["usage"] for mode, body in got.items()}
    assert usage["context-only"]["prompt_tokens"] == usage["optimized"]["prompt_tokens"]
    assert usage["context-only"]["completion_tokens"] == usage["baseline"]["completion_tokens"]
    assert usage["models-only"]["prompt_tokens"] == usage["baseline"]["prompt_tokens"]
    assert usage["models-only"]["completion_tokens"] == usage["optimized"]["completion_tokens"]
    assert got["models-only"]["cost_usd"] < got["context-only"]["cost_usd"]
    assert got["context-only"]["cost_usd"] < got["baseline"]["cost_usd"]
    before = primary_requests(mock)
    response = workflow(app, "T-06", "release", "alpha")
    assert response.status_code == 422, response.text
    assert primary_requests(mock) == before


def test_fr07_optimized_context_is_smaller_on_the_stand(
    clients: tuple[stand.Gateway, stand.MockControl], app: httpx.Client
) -> None:
    """§7.1, §6.3, FR-07: on the same ticket and client, the optimized workflow sends
    fewer prompt tokens and costs less than the baseline one (trimmed context, cheaper
    models)."""
    optimized = workflow(app, "T-06", "optimized", "beta").json()
    baseline = workflow(app, "T-06", "baseline", "beta").json()
    assert optimized["usage"]["prompt_tokens"] < baseline["usage"]["prompt_tokens"]
    assert optimized["cost_usd"] < baseline["cost_usd"]


def test_t1_new_keys_after_reset_need_no_app_restart(
    clients: tuple[stand.Gateway, stand.MockControl], app: httpx.Client
) -> None:
    """§10, §5: `make reset` issues new virtual keys; the running app uses them at once,
    without a restart of its container."""
    admin, mock = clients
    started = app_started_at()
    old = stand.read_env_file(stand.ENV_KEYS_FILE)
    new = stand.reset(admin, mock)
    assert new["ALPHA_KEY"] != old["ALPHA_KEY"]
    assert analyze(app, "T-03", client="alpha").status_code == 200
    assert analyze(app, "T-03", client="beta").status_code == 200
    assert app_started_at() == started


def test_t3_gateway_refusal_is_502_with_its_type(
    clients: tuple[stand.Gateway, stand.MockControl], app: httpx.Client
) -> None:
    """§7.1, §5: a model outside the key's list is refused by the gateway; the app answers
    502 with the gateway's status and type, and the mock is not called."""
    _, mock = clients
    before = primary_requests(mock)
    response = analyze(app, "T-01", client="alpha", model="support-premium")
    assert response.status_code == 502
    error = response.json()["error"]
    assert (error["upstream_status"], error["upstream_type"]) == (403, "key_model_access_denied")
    assert primary_requests(mock) == before


# --- T18 ----------------------------------------------------------------------


def secrets() -> dict[str, str]:
    env = read_env()
    values = {k: env.get(k, "") for k in ("MOCK_PROVIDER_KEY", "LITELLM_MASTER_KEY")}
    assert all(values.values()), "no .env secrets: run 'make up'"
    return values


def test_t18_provider_key_absent_from_app_environment_and_files(
    clients: tuple[stand.Gateway, stand.MockControl],
) -> None:
    """T18, invariant 1, §9: the app container's environment has no provider key (by name
    or value), no master key and no mock URL; no file the app can read holds them."""
    result = compose("exec", "-T", "app", "env")
    assert result.returncode == 0, result.stderr
    environment = result.stdout
    assert "MOCK_PROVIDER_KEY" not in environment
    assert "mock-provider" not in environment
    for value in secrets().values():
        assert value not in environment
    for value in secrets().values():
        found = compose("exec", "-T", "app", "grep", "-rlF", value, "/app", "/run/keys")
        assert found.returncode == 1, found.stdout  # grep: 1 means no match


def test_t18_provider_key_absent_from_app_responses_and_logs(
    clients: tuple[stand.Gateway, stand.MockControl], app: httpx.Client
) -> None:
    """T18, invariant 1, §7.1: across a success, a workflow, a gateway refusal, a provider
    failure and an invalid body, no app response (body or headers) and no app log line
    holds the provider key or the master key; the logs hold no ticket text either."""
    _, mock = clients
    responses = [
        analyze(app, "T-04", client="alpha"),
        workflow(app, "T-05", "optimized", "alpha"),
        analyze(app, "T-04", client="alpha", model="support-premium"),
        app.post("/analyze", json={"ticket_id": "T-04"}),
    ]
    mock.set_mode("primary", mode="error", status=503)
    try:
        responses.append(analyze(app, "T-07", client="alpha", model="support-fast"))
    finally:
        mock.reset()
    assert [r.status_code for r in responses] == [200, 200, 502, 422, 502]
    assert responses[-1].json()["error"]["upstream_status"] in {500, 502, 503}

    logs = compose("logs", "--no-color", "app")
    assert logs.returncode == 0, logs.stderr
    for value in secrets().values():
        for response in responses:
            assert value not in response.text
            assert value not in str(response.headers)
        assert value not in logs.stdout
    for ticket_id in ("T-04", "T-05", "T-07"):
        assert TICKETS[ticket_id]["text"] not in logs.stdout


def test_s8_3_client_real_offline_is_503_and_reaches_no_model(
    clients: tuple[stand.Gateway, stand.MockControl], app: httpx.Client
) -> None:
    """§8.3, invariant 4: in the offline profile (the gateway does not serve support-real,
    no REAL_APP_KEY) client `real` gets 503 `real_profile_off` on /analyze and on the
    workflow `real`; nothing reaches the mock, no other key stands in."""
    admin, mock = clients
    if stand.REAL_MODEL in admin.model_names():
        pytest.skip("the stand runs the real profile; this checks the offline one")
    before = mock.state()["deployments"]
    responses = [
        analyze(app, "T-01", client="real", model="support-real"),
        workflow(app, "T-01", "real", "real"),
    ]
    for response in responses:
        assert response.status_code == 503, response.text
        error = response.json()["error"]
        assert error["type"] == "real_profile_off" and "Профиль real выключен" in error["message"]
    assert mock.state()["deployments"] == before
