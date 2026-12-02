"""The demo application with the gateway replaced at the HTTP transport (spec.md §7.1,
§11 unit level, S5, S6, S8, S10).

The app runs in process; every gateway call goes to `FakeGateway`, an
httpx2 transport that answers like the gateway does (OpenAI-style body,
`x-litellm-response-cost` header, LiteLLM error bodies).
"""

from __future__ import annotations

import io
import json
import logging
import re
import uuid
from collections.abc import Callable, Iterator
from pathlib import Path

import httpx2
import pytest
import yaml
from _repo import ROOT
from fastapi.testclient import TestClient
from support_assistant import api, llm, workflow
from support_assistant.context import customer_history
from support_assistant.llm import Gateway
from support_assistant.logs import FIELDS, LOGGER_NAME, JsonFormatter

TICKET_TEXT = "Синтетический текст обращения: деньги списаны дважды по заказу BK-0000."
MODEL_OUTPUT_MARK = "СИНТЕТИЧЕСКИЙ-ОТВЕТ-МОДЕЛИ"
CLASSIFY_ANSWER = {"category": "payment", "priority": "high", "summary": MODEL_OUTPUT_MARK}
RESPOND_ANSWER = {"suggested_reply": f"{MODEL_OUTPUT_MARK}: вернём лишнее списание."}
COSTS = {"classify": "0.00125", "respond": "0.0025"}
KEYS = {"ALPHA_KEY": "vk-alpha-test", "BETA_KEY": "vk-beta-test"}
# The workflow configurations the container mounts (spec.md §7.3).
WORKFLOWS_FILE = ROOT / "config" / "app-workflows.yaml"

Handler = Callable[[httpx2.Request], httpx2.Response]


def completion_response(model: str, content: str, cost: str | None, usage=(11, 7)):
    headers = {"x-litellm-response-cost": cost} if cost is not None else {}
    body = {
        "id": "chatcmpl-test",
        "object": "chat.completion",
        "created": 0,
        "model": model,
        "choices": [
            {
                "index": 0,
                "message": {"role": "assistant", "content": content},
                "finish_reason": "stop",
            }
        ],
        "usage": {
            "prompt_tokens": usage[0],
            "completion_tokens": usage[1],
            "total_tokens": sum(usage),
        },
    }
    return httpx2.Response(200, headers=headers, json=body)


def gateway_error(status: int, type_: str, message: str | None = None) -> httpx2.Response:
    message = message or f"Gateway refused. Prompt was: {TICKET_TEXT}"
    body = {"error": {"message": message, "type": type_, "param": None, "code": str(status)}}
    return httpx2.Response(status, json=body)


class FakeGateway:
    """Stands in for the gateway at the transport; records every request it gets."""

    def __init__(self) -> None:
        self.requests: list[dict] = []
        self.handler: Handler | None = None

    def __call__(self, request: httpx2.Request) -> httpx2.Response:
        body = json.loads(request.content)
        prompt = "\n".join(m["content"] for m in body["messages"])
        task = re.search(r"^task: (\w+)$", prompt, re.M).group(1)
        self.requests.append(
            {
                "url": str(request.url),
                "authorization": request.headers.get("authorization"),
                "x-request-id": request.headers.get("x-request-id"),
                "model": body["model"],
                "metadata": body.get("metadata"),
                "max_tokens": body.get("max_tokens"),
                "task": task,
                "prompt": prompt,
            }
        )
        if self.handler is not None:
            return self.handler(request)
        answer = CLASSIFY_ANSWER if task == "classify" else RESPOND_ANSWER
        usage = (11, 7) if task == "classify" else (len(prompt) // 4, 9)
        return completion_response(body["model"], json.dumps(answer), COSTS[task], usage)


@pytest.fixture
def keys_file(tmp_path: Path) -> Path:
    path = tmp_path / "virtual-keys.env"
    path.write_text("".join(f"{k}={v}\n" for k, v in KEYS.items()), encoding="utf-8")
    return path


@pytest.fixture
def fake() -> FakeGateway:
    return FakeGateway()


@pytest.fixture
def client(fake: FakeGateway, keys_file: Path) -> Iterator[TestClient]:
    http = httpx2.Client(transport=httpx2.MockTransport(fake))
    gateway = Gateway("http://gateway.test", keys_file, timeout_s=2.0, http_client=http)
    with TestClient(
        api.create_app(gateway, WORKFLOWS_FILE), raise_server_exceptions=False
    ) as test_client:
        yield test_client


class LogCapture:
    """The app's log output as the container would print it: JSON lines."""

    def __init__(self) -> None:
        self.stream = io.StringIO()

    @property
    def text(self) -> str:
        return self.stream.getvalue()

    @property
    def lines(self) -> list[dict]:
        return [json.loads(line) for line in self.text.splitlines()]


@pytest.fixture
def logs() -> Iterator[LogCapture]:
    capture = LogCapture()
    handler = logging.StreamHandler(capture.stream)
    handler.setFormatter(JsonFormatter())
    logger = logging.getLogger(LOGGER_NAME)
    saved = (logger.handlers, logger.level, logger.propagate)
    logger.handlers, logger.propagate = [handler], False
    logger.setLevel(logging.INFO)
    yield capture
    logger.handlers, logger.level, logger.propagate = saved


def analyze(app: TestClient, **extra) -> object:
    return app.post("/analyze", json={"ticket_id": "T-02", "text": TICKET_TEXT, **extra})


def run_workflow(app: TestClient, mode: str, **extra) -> object:
    body = {"ticket_id": "T-02", "text": TICKET_TEXT, "mode": mode, **extra}
    return app.post("/analyze/workflow", json=body)


# --- response shape, models, keys ------------------------------------------


def test_s7_1_health_does_not_call_the_gateway(client: TestClient, fake: FakeGateway) -> None:
    """§7.1: GET /health is {"status": "ok"} without a gateway call."""
    response = client.get("/health")
    assert response.status_code == 200
    assert response.json() == {"status": "ok"}
    assert fake.requests == []


def test_s7_1_analyze_response_shape(client: TestClient, fake: FakeGateway) -> None:
    """§7.1: /analyze is one classify call; the body has exactly the listed fields,
    suggested_reply null, usage from the gateway and cost from its header (S6)."""
    response = analyze(client)
    assert response.status_code == 200
    body = response.json()
    assert set(body) == {
        "request_id",
        "category",
        "priority",
        "summary",
        "suggested_reply",
        "model",
        "usage",
        "cost_usd",
        "gateway",
    }
    assert (body["category"], body["priority"]) == ("payment", "high")
    assert body["summary"] == MODEL_OUTPUT_MARK
    assert body["suggested_reply"] is None
    assert body["model"] == workflow.DEFAULT_MODEL
    assert body["usage"] == {"prompt_tokens": 11, "completion_tokens": 7}
    assert body["cost_usd"] == pytest.approx(0.00125, abs=1e-12)
    assert [r["task"] for r in fake.requests] == ["classify"]
    assert fake.requests[0]["url"] == "http://gateway.test/v1/chat/completions"


def test_s7_1_prompt_carries_the_mock_header_lines(client: TestClient, fake: FakeGateway) -> None:
    """§6.2, §7.1: the prompt has `task: classify` and `ticket_id: T-NN` lines and the
    ticket text."""
    analyze(client)
    prompt = fake.requests[0]["prompt"]
    assert re.search(r"^task: classify$", prompt, re.M)
    assert re.search(r"^ticket_id: T-02$", prompt, re.M)
    assert TICKET_TEXT in prompt


def test_s7_1_client_selects_the_virtual_key_and_model_is_passed(
    client: TestClient, fake: FakeGateway
) -> None:
    """§7.1, §5: `client` picks the virtual key (alpha by default); `model` goes to the
    gateway as is."""
    analyze(client)
    analyze(client, client="beta", model="support-premium")
    assert [r["authorization"] for r in fake.requests] == [
        f"Bearer {KEYS['ALPHA_KEY']}",
        f"Bearer {KEYS['BETA_KEY']}",
    ]
    assert fake.requests[1]["model"] == "support-premium"


def test_s5_cost_clients_select_their_own_keys(
    client: TestClient, fake: FakeGateway, keys_file: Path
) -> None:
    """§5 (refinement of 2026-11-14), §7.1: each D09/D14 configuration's client picks its
    own cost-* key, never a client key; a client outside the access model is 422."""
    cost = {
        "cost-baseline": "COST_BASELINE_KEY",
        "cost-context": "COST_CONTEXT_KEY",
        "cost-optimized": "COST_OPTIMIZED_KEY",
        "cost-models": "COST_MODELS_KEY",
    }
    values = {name: f"vk-{name.lower()}" for name in cost.values()}
    text = "".join(f"{k}={v}\n" for k, v in {**KEYS, **values}.items())
    keys_file.write_text(text, encoding="utf-8")
    for name in cost:
        assert analyze(client, client=name).status_code == 200, name
    assert [r["authorization"] for r in fake.requests] == [
        f"Bearer {values[env]}" for env in cost.values()
    ]
    assert analyze(client, client="real-app").status_code == 422
    assert len(fake.requests) == len(cost)


def test_s7_1_every_call_bounds_its_output(client: TestClient, fake: FakeGateway) -> None:
    """§5, §7.1: every gateway call names max_tokens, so the gateway's budget reservation
    for one call is bounded and the second call of a workflow is not refused while the
    first call's reservation is still held."""
    run_workflow(client, "baseline")
    assert [r["max_tokens"] for r in fake.requests] == [llm.MAX_TOKENS] * 2
    assert 0 < llm.MAX_TOKENS <= 2048


def test_s7_1_keys_file_is_read_per_request(
    client: TestClient, fake: FakeGateway, keys_file: Path
) -> None:
    """§5, §10: new keys written in place by seed or reset are used by the next request,
    without restarting the app."""
    analyze(client)
    keys_file.write_text("ALPHA_KEY=vk-alpha-new\nBETA_KEY=vk-beta-new\n", encoding="utf-8")
    analyze(client)
    assert [r["authorization"] for r in fake.requests] == [
        f"Bearer {KEYS['ALPHA_KEY']}",
        "Bearer vk-alpha-new",
    ]


def test_s7_1_missing_virtual_key_is_an_app_error(
    client: TestClient, fake: FakeGateway, keys_file: Path
) -> None:
    """§7.1, FR-04: no seeded key for the client (empty keys file before seed) is the
    app's own error, 500, and nothing is sent to the gateway without a key."""
    keys_file.write_text("", encoding="utf-8")
    response = analyze(client)
    assert response.status_code == 500
    assert response.json() == {
        "error": {"type": "missing_virtual_key", "request_id": response.headers["x-request-id"]}
    }
    assert fake.requests == []


# --- workflow ---------------------------------------------------------------


@pytest.mark.parametrize(
    ("mode", "models"),
    [
        ("baseline", ["support-premium", "support-premium"]),
        ("optimized", ["support-fast", "support-smart"]),
    ],
)
def test_s7_1_workflow_step_order_models_and_sums(
    client: TestClient, fake: FakeGateway, mode: str, models: list[str]
) -> None:
    """§7.1: classify then respond, on the models of the mode; usage and cost are the
    sums over both calls; suggested_reply filled; model is the respond model."""
    response = run_workflow(client, mode, client="beta")
    assert response.status_code == 200
    body = response.json()
    assert [r["task"] for r in fake.requests] == ["classify", "respond"]
    assert [r["model"] for r in fake.requests] == models
    respond_prompt_tokens = len(fake.requests[1]["prompt"]) // 4
    assert body["usage"] == {
        "prompt_tokens": 11 + respond_prompt_tokens,
        "completion_tokens": 7 + 9,
    }
    assert body["cost_usd"] == pytest.approx(0.00125 + 0.0025, abs=1e-12)
    assert body["suggested_reply"] == RESPOND_ANSWER["suggested_reply"]
    assert body["category"] == "payment"
    assert body["model"] == models[1]


def test_s7_1_respond_prompt_carries_header_and_classification(
    client: TestClient, fake: FakeGateway
) -> None:
    """§6.2, §7.1: the respond prompt has `task: respond`, the ticket id, the category
    from the classify step and the ticket text."""
    run_workflow(client, "optimized")
    prompt = fake.requests[1]["prompt"]
    assert re.search(r"^task: respond$", prompt, re.M)
    assert re.search(r"^ticket_id: T-02$", prompt, re.M)
    assert re.search(r"^category: payment$", prompt, re.M)
    assert TICKET_TEXT in prompt


def test_s7_1_baseline_sends_full_history_optimized_only_the_category(
    client: TestClient, fake: FakeGateway
) -> None:
    """§7.1, FR-07: baseline sends every history record of the ticket's customer;
    optimized only the records of the classified category, so its prompt is smaller."""
    run_workflow(client, "baseline")
    run_workflow(client, "optimized")
    baseline_prompt, optimized_prompt = fake.requests[1]["prompt"], fake.requests[3]["prompt"]
    everything = customer_history("T-02")
    payment = customer_history("T-02", "payment")
    assert payment and len(payment) < len(everything)
    assert all(r["note"] in baseline_prompt for r in everything)
    assert all(r["note"] in optimized_prompt for r in payment)
    assert not any(r["note"] in optimized_prompt for r in everything if r not in payment)
    assert len(optimized_prompt) < len(baseline_prompt)


@pytest.mark.parametrize(
    ("mode", "models", "trimmed"),
    [
        ("baseline", ["support-premium", "support-premium"], False),
        ("optimized", ["support-fast", "support-smart"], True),
        ("context-only", ["support-premium", "support-premium"], True),
        ("models-only", ["support-fast", "support-smart"], False),
    ],
)
def test_s7_3_each_configuration_uses_its_models_and_context(
    client: TestClient, fake: FakeGateway, mode: str, models: list[str], trimmed: bool
) -> None:
    """§7.3, T25: each name of config/app-workflows.yaml calls classify and respond on its
    models and sends respond the whole history or only the classified category's records;
    context-only differs from baseline only by the context, models-only only by the
    models."""
    response = run_workflow(client, mode, client="beta")
    assert response.status_code == 200, response.text
    assert [r["model"] for r in fake.requests] == models
    prompt = fake.requests[1]["prompt"]
    everything = customer_history("T-02")
    sent = [r for r in everything if r["note"] in prompt]
    assert sent == (customer_history("T-02", "payment") if trimmed else everything)


def test_s7_3_configurations_are_read_from_the_file_on_every_request(
    fake: FakeGateway, keys_file: Path, tmp_path: Path
) -> None:
    """§7.3: the app reads the workflow file per request: an edited configuration takes
    effect on the next request without a restart; a name the file no longer has is 422."""
    path = tmp_path / "app-workflows.yaml"
    path.write_text(WORKFLOWS_FILE.read_text(encoding="utf-8"), encoding="utf-8")
    http = httpx2.Client(transport=httpx2.MockTransport(fake))
    gateway = Gateway("http://gateway.test", keys_file, timeout_s=2.0, http_client=http)
    with TestClient(api.create_app(gateway, path), raise_server_exceptions=False) as app:
        assert run_workflow(app, "baseline").status_code == 200
        path.write_text(
            "workflows:\n  baseline:\n    classify_model: support-fast\n"
            "    respond_model: support-smart\n    context: category\n",
            encoding="utf-8",
        )
        assert run_workflow(app, "baseline").status_code == 200
        assert run_workflow(app, "optimized").status_code == 422
    assert [r["model"] for r in fake.requests] == [
        "support-premium",
        "support-premium",
        "support-fast",
        "support-smart",
    ]


@pytest.mark.parametrize(
    "text",
    [
        None,
        "workflows: []\n",
        "workflows:\n  baseline:\n    classify_model: support-fast\n",
        "workflows:\n  baseline:\n    classify_model: a\n    respond_model: b\n    context: all\n",
        "workflows: [\n",
    ],
)
def test_s7_3_a_broken_workflow_file_is_an_app_error(
    fake: FakeGateway, keys_file: Path, tmp_path: Path, text: str | None
) -> None:
    """§7.3, §7.1: a missing or malformed workflow file is the app's own fault: 500
    `workflow_config_error`, and no call reaches the gateway."""
    path = tmp_path / "app-workflows.yaml"
    if text is not None:
        path.write_text(text, encoding="utf-8")
    http = httpx2.Client(transport=httpx2.MockTransport(fake))
    gateway = Gateway("http://gateway.test", keys_file, timeout_s=2.0, http_client=http)
    with TestClient(api.create_app(gateway, path), raise_server_exceptions=False) as app:
        response = run_workflow(app, "baseline")
    assert response.status_code == 500
    assert response.json()["error"]["type"] == "workflow_config_error"
    assert fake.requests == []


def test_s7_3_repository_file_names_the_four_configurations() -> None:
    """§7.3: config/app-workflows.yaml holds exactly the table of the spec, plus §8.3's
    `real` (R01: both steps on support-real)."""
    configs = workflow.load_workflows(WORKFLOWS_FILE)
    assert {
        name: (c.classify_model, c.respond_model, c.context) for name, c in configs.items()
    } == {
        "baseline": ("support-premium", "support-premium", "full"),
        "optimized": ("support-fast", "support-smart", "category"),
        "context-only": ("support-premium", "support-premium", "category"),
        "models-only": ("support-fast", "support-smart", "full"),
        "real": ("support-real", "support-real", "category"),
    }


# --- active release (§7.3, step 16) -----------------------------------------------


def release_client(fake: FakeGateway, keys_file: Path, release_file: Path | None) -> TestClient:
    http = httpx2.Client(transport=httpx2.MockTransport(fake))
    gateway = Gateway("http://gateway.test", keys_file, timeout_s=2.0, http_client=http)
    app = api.create_app(gateway, WORKFLOWS_FILE, release_file=release_file)
    return TestClient(app, raise_server_exceptions=False)


def no_mode(app: TestClient, **extra) -> object:
    body = {"ticket_id": "T-02", "text": TICKET_TEXT, "client": "beta", **extra}
    return app.post("/analyze/workflow", json=body)


def test_s7_3_without_mode_the_active_release_is_used_and_read_per_request(
    fake: FakeGateway, keys_file: Path, tmp_path: Path
) -> None:
    """§7.3, T27: a workflow request without `mode` runs on the name in `.app-release`,
    read on every request: rewriting the file switches the next request's models and
    context without a restart; the response names the configuration used."""
    release = tmp_path / "app-release"
    release.write_text("optimized\n", encoding="utf-8")
    with release_client(fake, keys_file, release) as app:
        first = no_mode(app)
        release.write_text("context-only\n", encoding="utf-8")
        second = no_mode(app)
        release.write_text("baseline", encoding="utf-8")
        third = no_mode(app)
    assert [r.status_code for r in (first, second, third)] == [200, 200, 200]
    assert [r.json()["release"] for r in (first, second, third)] == [
        "optimized",
        "context-only",
        "baseline",
    ]
    assert [r["model"] for r in fake.requests] == [
        "support-fast",
        "support-smart",
        "support-premium",
        "support-premium",
        "support-premium",
        "support-premium",
    ]
    category_only = customer_history("T-02", "payment")
    everything = customer_history("T-02")
    assert [r for r in everything if r["note"] in fake.requests[3]["prompt"]] == category_only
    assert [r for r in everything if r["note"] in fake.requests[5]["prompt"]] == everything


def test_s7_3_explicit_mode_wins_over_the_active_release(
    fake: FakeGateway, keys_file: Path, tmp_path: Path
) -> None:
    """§7.3: `mode` in the body names the configuration; the active release is only the
    default; the response's `release` is the configuration actually used."""
    release = tmp_path / "app-release"
    release.write_text("optimized\n", encoding="utf-8")
    with release_client(fake, keys_file, release) as app:
        response = no_mode(app, mode="baseline")
    assert response.status_code == 200
    assert response.json()["release"] == "baseline"
    assert [r["model"] for r in fake.requests] == ["support-premium", "support-premium"]


@pytest.mark.parametrize(
    ("content", "reason"), [(None, "absent"), ("", "absent"), ("nightly\n", "unknown")]
)
def test_s7_3_absent_or_unknown_release_falls_back_to_baseline_and_is_logged(
    fake: FakeGateway,
    keys_file: Path,
    tmp_path: Path,
    logs: LogCapture,
    content: str | None,
    reason: str,
) -> None:
    """§7.3: an absent, empty or unknown `.app-release` is not an error: the app runs
    `baseline` and logs the fallback with its reason (no file content in the log)."""
    release = tmp_path / "app-release"
    if content is not None:
        release.write_text(content, encoding="utf-8")
    with release_client(fake, keys_file, release) as app:
        response = no_mode(app)
    assert response.status_code == 200
    assert response.json()["release"] == "baseline"
    assert [r["model"] for r in fake.requests] == ["support-premium", "support-premium"]
    [line] = [x for x in logs.lines if x["event"] == "app_release_fallback"]
    assert line["release"] == "baseline" and line["reason"] == reason
    assert "nightly" not in logs.text


def test_s7_3_unknown_mode_is_still_422_whatever_the_release(
    fake: FakeGateway, keys_file: Path, tmp_path: Path
) -> None:
    """§7.3: an unknown `mode` is the caller's mistake (422), even with a valid active
    release; no call reaches the gateway."""
    release = tmp_path / "app-release"
    release.write_text("optimized\n", encoding="utf-8")
    with release_client(fake, keys_file, release) as app:
        response = no_mode(app, mode="nightly")
    assert response.status_code == 422
    assert fake.requests == []


def test_s7_3_missing_baseline_without_mode_is_an_app_error(
    fake: FakeGateway, keys_file: Path, tmp_path: Path
) -> None:
    """§7.3: when the fallback `baseline` itself is not in the configurations, a request
    without `mode` is the app's own fault (500 `workflow_config_error`), not a 422."""
    workflows = tmp_path / "app-workflows.yaml"
    workflows.write_text(
        "workflows:\n  optimized:\n    classify_model: support-fast\n"
        "    respond_model: support-smart\n    context: category\n",
        encoding="utf-8",
    )
    http = httpx2.Client(transport=httpx2.MockTransport(fake))
    gateway = Gateway("http://gateway.test", keys_file, timeout_s=2.0, http_client=http)
    app = api.create_app(gateway, workflows, release_file=tmp_path / "absent")
    with TestClient(app, raise_server_exceptions=False) as client:
        response = no_mode(client)
    assert response.status_code == 500
    assert response.json()["error"]["type"] == "workflow_config_error"
    assert fake.requests == []


def test_s7_3_analyze_response_has_no_release(client: TestClient) -> None:
    """§7.3: `release` belongs to the workflow; /analyze runs no configuration."""
    assert "release" not in analyze(client).json()


def test_s7_3_app_reads_the_release_file_named_by_its_environment() -> None:
    """§7.3: the container passes APP_RELEASE_FILE (compose.yaml) and mounts the
    git-ignored `.app-release` there read-only."""
    compose = yaml.safe_load((ROOT / "compose.yaml").read_text(encoding="utf-8"))
    app_service = compose["services"]["app"]
    target = app_service["environment"]["APP_RELEASE_FILE"]
    mounts = [v for v in app_service["volumes"] if isinstance(v, dict)]
    assert {
        (m["source"], m["target"], m.get("read_only")) for m in mounts if m["target"] == target
    } == {("./.app-release", target, True)}
    assert target == api.DEFAULT_RELEASE_FILE
    ignored = (ROOT / ".gitignore").read_text(encoding="utf-8").splitlines()
    assert ".app-release" in ignored


def test_s7_1_unknown_ticket_gets_an_empty_context(client: TestClient, fake: FakeGateway) -> None:
    """§7.1: a ticket the app has no customer for still runs, with no history records."""
    body = {"ticket_id": "T-99", "text": TICKET_TEXT, "mode": "baseline"}
    assert client.post("/analyze/workflow", json=body).status_code == 200
    assert "- нет записей" in fake.requests[1]["prompt"]


def test_s6_cost_is_unknown_when_the_gateway_sends_no_cost_header(
    client: TestClient, fake: FakeGateway
) -> None:
    """S6: the app has no price table; without the gateway's header the cost is null,
    never computed by the app."""

    def no_cost(request: httpx2.Request) -> httpx2.Response:
        return completion_response("support-smart", json.dumps(CLASSIFY_ANSWER), None)

    fake.handler = no_cost
    body = analyze(client).json()
    assert body["cost_usd"] is None
    assert body["usage"] == {"prompt_tokens": 11, "completion_tokens": 7}


# --- error mapping ----------------------------------------------------------


@pytest.mark.parametrize(
    ("status", "type_"),
    [
        (401, "token_not_found_in_db"),
        (403, "key_model_access_denied"),
        (429, "throttling_error"),
        (429, "budget_exceeded"),
        (500, "internal_server_error"),
        (503, "service_unavailable"),
    ],
)
def test_s7_1_gateway_failures_and_refusals_are_502(
    client: TestClient, fake: FakeGateway, status: int, type_: str
) -> None:
    """§7.1, FR-04: a gateway refusal or failure is 502 upstream_error with the gateway's
    status and type, and nothing else: the gateway message (which may quote the prompt)
    is not passed on."""
    fake.handler = lambda request: gateway_error(status, type_)
    response = analyze(client)
    assert response.status_code == 502
    request_id = response.headers["x-request-id"]
    assert response.json() == {
        "error": {
            "type": "upstream_error",
            "upstream_status": status,
            "upstream_type": type_,
            "request_id": request_id,
        }
    }
    assert TICKET_TEXT not in response.text
    assert "Prompt was" not in response.text


def test_s8_no_retry_in_the_app(client: TestClient, fake: FakeGateway) -> None:
    """S8, §6.4: the app's client never retries; one failed gateway call is one request."""
    fake.handler = lambda request: gateway_error(503, "service_unavailable")
    assert analyze(client).status_code == 502
    assert len(fake.requests) == 1
    fake.requests.clear()
    fake.handler = lambda request: gateway_error(429, "throttling_error")
    assert run_workflow(client, "optimized").status_code == 502
    assert len(fake.requests) == 1


@pytest.mark.parametrize(
    ("error", "upstream_type"),
    [(httpx2.ReadTimeout, "timeout"), (httpx2.ConnectError, "connection_error")],
)
def test_s7_1_gateway_unreachable_or_slow_is_502(
    client: TestClient, fake: FakeGateway, error: type[Exception], upstream_type: str
) -> None:
    """§7.1, §9 invariant 1: gateway down or past the client timeout → 502 upstream_error
    with no upstream status; one attempt only (S8)."""

    def fail(request: httpx2.Request) -> httpx2.Response:
        raise error("synthetic failure", request=request)

    fake.handler = fail
    response = analyze(client)
    assert response.status_code == 502
    assert response.json()["error"] == {
        "type": "upstream_error",
        "upstream_status": None,
        "upstream_type": upstream_type,
        "request_id": response.headers["x-request-id"],
    }
    assert len(fake.requests) == 1


@pytest.mark.parametrize(
    "content",
    [
        "это не JSON",
        json.dumps(["category", "payment"]),
        json.dumps({"category": "weather", "priority": "high", "summary": "x"}),
        json.dumps({"category": "payment", "priority": "urgent", "summary": "x"}),
        json.dumps({"category": "payment", "priority": "high"}),
    ],
)
def test_s7_1_unparseable_classification_is_bad_output(
    client: TestClient, fake: FakeGateway, content: str
) -> None:
    """§7.1: a classify answer that is not the expected JSON is 502 bad_output."""
    fake.handler = lambda request: completion_response("support-smart", content, "0.001")
    response = analyze(client)
    assert response.status_code == 502
    assert response.json()["error"]["upstream_type"] == "bad_output"
    assert response.json()["error"]["upstream_status"] == 200


def test_s7_1_unparseable_reply_is_bad_output(client: TestClient, fake: FakeGateway) -> None:
    """§7.1: a respond answer without a string suggested_reply is 502 bad_output."""

    def bad_reply(request: httpx2.Request) -> httpx2.Response:
        task = fake.requests[-1]["task"]
        answer = CLASSIFY_ANSWER if task == "classify" else {"reply": "x"}
        return completion_response("support-smart", json.dumps(answer), "0.001")

    fake.handler = bad_reply
    response = run_workflow(client, "optimized")
    assert response.status_code == 502
    assert response.json()["error"]["upstream_type"] == "bad_output"


def test_s7_1_malformed_gateway_body_is_bad_output(client: TestClient, fake: FakeGateway) -> None:
    """§7.1: a 200 from the gateway without choices is 502 bad_output, not a 500."""
    fake.handler = lambda request: httpx2.Response(200, json={"object": "chat.completion"})
    response = analyze(client)
    assert response.status_code == 502
    assert response.json()["error"]["upstream_type"] == "bad_output"


@pytest.mark.parametrize(
    ("path", "body"),
    [
        ("/analyze", {"ticket_id": "T-02"}),
        ("/analyze", {"ticket_id": "T-02", "text": "x", "client": "gamma"}),
        # Without `mode` the workflow is valid since step 16 (§7.3, active release); a
        # missing text still is not.
        ("/analyze/workflow", {"ticket_id": "T-02", "mode": "baseline"}),
        ("/analyze/workflow", {"ticket_id": "T-02", "text": "x", "mode": "cheap"}),
    ],
)
def test_s7_1_invalid_body_is_422(
    client: TestClient, fake: FakeGateway, path: str, body: dict
) -> None:
    """§7.1: an invalid body is 422 and never reaches the gateway."""
    response = client.post(path, json=body)
    assert response.status_code == 422
    assert response.headers["x-request-id"]
    assert fake.requests == []


def test_s7_1_app_bug_is_500_without_details(
    client: TestClient, monkeypatch: pytest.MonkeyPatch, logs: LogCapture
) -> None:
    """§7.1, FR-04: a bug in the app is 500 with type and request ID only; the log names
    the exception class, not its message (which may quote request data)."""

    def broken(*args: object, **kwargs: object) -> None:
        raise RuntimeError(f"bug while handling {TICKET_TEXT}")

    monkeypatch.setattr(api, "analyze", broken)
    response = analyze(client)
    assert response.status_code == 500
    request_id = response.headers["x-request-id"]
    assert response.json() == {"error": {"type": "internal_error", "request_id": request_id}}
    errors = [line for line in logs.lines if line["event"] == "app_error"]
    assert errors and errors[0]["error"] == "RuntimeError"
    assert TICKET_TEXT not in logs.text


# --- request ID -------------------------------------------------------------


def test_s7_1_request_id_from_header_in_header_body_logs_and_gateway_call(
    client: TestClient, fake: FakeGateway, logs: LogCapture
) -> None:
    """§7.1: a given X-Request-ID is returned in the header and the body, is on every
    log line of the request, and is sent to the gateway in request metadata."""
    response = client.post(
        "/analyze/workflow",
        json={"ticket_id": "T-02", "text": TICKET_TEXT, "mode": "optimized"},
        headers={"X-Request-ID": "req-test-42"},
    )
    assert response.headers["x-request-id"] == "req-test-42"
    assert response.json()["request_id"] == "req-test-42"
    assert [r["metadata"] for r in fake.requests] == [{"request_id": "req-test-42"}] * 2
    assert [r["x-request-id"] for r in fake.requests] == ["req-test-42"] * 2
    lines = logs.lines
    assert len(lines) >= 3
    assert {line["request_id"] for line in lines} == {"req-test-42"}


def test_s7_1_request_id_generated_when_absent_or_invalid(client: TestClient) -> None:
    """§7.1: without a usable X-Request-ID the app generates a UUID4 per request."""
    ids = [
        analyze(client).headers["x-request-id"],
        client.post(
            "/analyze",
            json={"ticket_id": "T-02", "text": "x"},
            headers={"X-Request-ID": "bad id\twith spaces"},
        ).headers["x-request-id"],
    ]
    assert all(uuid.UUID(i).version == 4 for i in ids)
    assert ids[0] != ids[1]


def test_s7_1_request_id_on_error_responses(client: TestClient, fake: FakeGateway) -> None:
    """§7.1: the request ID is in the header and the error body of a 502 as well."""
    fake.handler = lambda request: gateway_error(503, "service_unavailable")
    response = client.post(
        "/analyze",
        json={"ticket_id": "T-02", "text": TICKET_TEXT},
        headers={"X-Request-ID": "req-err-1"},
    )
    assert response.headers["x-request-id"] == "req-err-1"
    assert response.json()["error"]["request_id"] == "req-err-1"


# --- logs -------------------------------------------------------------------


def test_s7_1_log_lines_have_the_listed_fields(client: TestClient, logs: LogCapture) -> None:
    """§7.1: every log line is a JSON object with ts, level, event, request_id, trace_id,
    model, duration_ms, status; the request and each LLM call are logged."""
    run_workflow(client, "optimized")
    lines = logs.lines
    assert lines
    for line in lines:
        assert set(FIELDS) <= set(line)
    events = [line["event"] for line in lines]
    assert events.count("llm_call") == 2
    assert events[-1] == "request"
    calls = [line for line in lines if line["event"] == "llm_call"]
    assert [c["model"] for c in calls] == ["support-fast", "support-smart"]
    assert all(c["status"] == 200 and c["duration_ms"] >= 0 for c in calls)
    assert lines[-1]["status"] == 200


def test_s7_1_logs_never_hold_ticket_text_or_model_output(
    client: TestClient, fake: FakeGateway, logs: LogCapture
) -> None:
    """§7.1: neither the ticket text, nor the prompt, nor the model output, nor the
    gateway's error message reaches the logs, on success and on failure."""
    run_workflow(client, "baseline")
    fake.handler = lambda request: gateway_error(403, "key_model_access_denied")
    analyze(client)
    fake.handler = lambda request: completion_response(
        "support-smart", f"не JSON {MODEL_OUTPUT_MARK}", "0.001"
    )
    analyze(client)
    text = logs.text
    assert len(logs.lines) >= 6
    assert TICKET_TEXT not in text
    assert MODEL_OUTPUT_MARK not in text
    assert "Prompt was" not in text
    assert not any(r["note"] in text for r in customer_history("T-02"))


# --- added by the stage A tester ------------------------------------------------


PROVIDER_KEY = "mock-provider-key-0123456789abcdef"


def test_s5_every_call_of_a_workflow_uses_the_clients_own_key(
    client: TestClient, fake: FakeGateway
) -> None:
    """§5, §7.1, FR-05 (one client's key does not serve the other's calls): both calls of
    a workflow for beta carry beta's key, both calls for the default client carry alpha's;
    the keys of the two clients never appear on the other's calls."""
    run_workflow(client, "optimized", client="beta")
    run_workflow(client, "baseline")
    assert [r["authorization"] for r in fake.requests] == [
        f"Bearer {KEYS['BETA_KEY']}",
        f"Bearer {KEYS['BETA_KEY']}",
        f"Bearer {KEYS['ALPHA_KEY']}",
        f"Bearer {KEYS['ALPHA_KEY']}",
    ]


def test_s7_1_refusal_on_the_second_workflow_step_is_502_with_one_call_each(
    client: TestClient, fake: FakeGateway
) -> None:
    """§7.1, FR-04: classify succeeds, the gateway refuses respond (budget): the whole
    workflow is 502 with the gateway's status and type, no partial answer or cost is
    returned, and the failed step is not retried (S8)."""

    def refuse_respond(request: httpx2.Request) -> httpx2.Response:
        if fake.requests[-1]["task"] == "respond":
            return gateway_error(429, "budget_exceeded")
        return completion_response("support-fast", json.dumps(CLASSIFY_ANSWER), "0.001")

    fake.handler = refuse_respond
    response = run_workflow(client, "optimized")
    assert response.status_code == 502
    assert response.json()["error"] == {
        "type": "upstream_error",
        "upstream_status": 429,
        "upstream_type": "budget_exceeded",
        "request_id": response.headers["x-request-id"],
    }
    assert [r["task"] for r in fake.requests] == ["classify", "respond"]
    assert "cost_usd" not in response.text and "suggested_reply" not in response.text


def test_s7_1_non_json_gateway_failure_is_502_unknown_type(
    client: TestClient, fake: FakeGateway, logs: LogCapture
) -> None:
    """§7.1, FR-04: a failure that is not a LiteLLM error body (an HTML 502 from a proxy in
    front, an empty 500) is still 502 upstream_error with the gateway's status and type
    "unknown", not an app 500, and its body is not passed on or logged."""
    for status, content in ((502, f"<html>Bad gateway {TICKET_TEXT}</html>"), (500, "")):
        fake.handler = lambda request, s=status, c=content: httpx2.Response(s, text=c)
        response = analyze(client)
        assert response.status_code == 502, status
        error = response.json()["error"]
        assert (error["type"], error["upstream_status"], error["upstream_type"]) == (
            "upstream_error",
            status,
            "unknown",
        )
        assert TICKET_TEXT not in response.text
    assert TICKET_TEXT not in logs.text


def test_inv1_keys_do_not_leak_into_responses_or_logs(
    client: TestClient, fake: FakeGateway, logs: LogCapture
) -> None:
    """Invariant 1, T18 (unit level): a gateway that echoes the caller's virtual key and a
    provider key in its error message (LiteLLM does so for bad tokens) does not get them
    into the app's response, headers or logs; a success logs no key either."""
    message = f"Invalid token {KEYS['ALPHA_KEY']}; upstream said api_key={PROVIDER_KEY}"
    run_workflow(client, "optimized", client="beta")
    fake.handler = lambda request: gateway_error(401, "token_not_found_in_db", message)
    responses = [analyze(client), analyze(client, client="beta")]
    assert [r.status_code for r in responses] == [502, 502]
    secrets = [*KEYS.values(), PROVIDER_KEY]
    for secret in secrets:
        assert secret not in logs.text
        for response in responses:
            assert secret not in response.text
            assert secret not in str(response.headers)


# --- gateway routing headers (step 17) ----------------------------------------

ROUTING = {
    "x-litellm-model-group": "support-smart-backup",
    "x-litellm-attempted-retries": "2",
    "x-litellm-attempted-fallbacks": "1",
}


def _with_routing(fake: FakeGateway, per_task: dict[str, dict[str, str]]) -> None:
    """The fake answers as usual and adds the given routing headers per task."""

    def handler(request: httpx2.Request) -> httpx2.Response:
        task = fake.requests[-1]["task"]
        answer = CLASSIFY_ANSWER if task == "classify" else RESPOND_ANSWER
        model = json.loads(request.content)["model"]
        response = completion_response(model, json.dumps(answer), COSTS[task])
        response.headers.update(per_task.get(task, {}))
        return response

    fake.handler = handler


def test_s7_1_analyze_echoes_the_gateways_routing_headers(
    client: TestClient, fake: FakeGateway
) -> None:
    """§7.1 `gateway` (step 17, D20): /analyze copies x-litellm-model-group,
    -attempted-retries and -attempted-fallbacks as the gateway sent them (strings)."""
    _with_routing(fake, {"classify": ROUTING})
    body = analyze(client).json()
    assert body["gateway"] == {
        "model_group": "support-smart-backup",
        "attempted_retries": "2",
        "attempted_fallbacks": "1",
    }


def test_s7_1_gateway_object_is_null_when_headers_are_absent(
    client: TestClient, fake: FakeGateway
) -> None:
    """§7.1 `gateway`: a gateway answer without routing headers gives null fields, not a
    guess; the object is always present on a 200."""
    body = analyze(client).json()
    assert body["gateway"] == {
        "model_group": None,
        "attempted_retries": None,
        "attempted_fallbacks": None,
    }


def test_s7_1_workflow_gateway_object_is_the_last_calls(
    client: TestClient, fake: FakeGateway
) -> None:
    """§7.1 `gateway`: for a workflow the object holds the headers of the last call
    (respond), not of classify."""
    respond = {
        "x-litellm-model-group": "support-smart",
        "x-litellm-attempted-retries": "0",
        "x-litellm-attempted-fallbacks": "0",
    }
    _with_routing(fake, {"classify": ROUTING, "respond": respond})
    body = run_workflow(client, "optimized").json()
    assert [r["task"] for r in fake.requests] == ["classify", "respond"]
    assert body["gateway"] == {
        "model_group": "support-smart",
        "attempted_retries": "0",
        "attempted_fallbacks": "0",
    }


def test_s7_1_error_body_is_unchanged_by_the_gateway_object(
    client: TestClient, fake: FakeGateway
) -> None:
    """§7.1: a 502 keeps its error shape; the routing object belongs to answers only
    (the gateway's error responses carry no routing headers, V3)."""
    fake.handler = lambda request: gateway_error(503, "service_unavailable")
    response = analyze(client)
    assert response.status_code == 502
    assert set(response.json()) == {"error"}


# --- the real profile's client and fenced answers (§8.3) ----------------------------


def test_s8_3_client_real_uses_real_app_key_on_support_real(
    client: TestClient, fake: FakeGateway, keys_file: Path
) -> None:
    """§8.3, §5: client `real` sends REAL_APP_KEY; /analyze takes `model` and the workflow
    configuration `real` runs both steps on support-real with that key."""
    keys_file.write_text(
        "".join(f"{k}={v}\n" for k, v in {**KEYS, "REAL_APP_KEY": "vk-real-test"}.items()),
        encoding="utf-8",
    )
    assert analyze(client, client="real", model="support-real").status_code == 200
    response = run_workflow(client, "real", client="real")
    assert response.status_code == 200 and response.json()["release"] == "real"
    assert [(r["model"], r["authorization"]) for r in fake.requests] == [
        ("support-real", "Bearer vk-real-test")
    ] * 3


@pytest.mark.parametrize("path", ["/analyze", "/analyze/workflow"])
def test_s8_3_client_real_without_its_key_is_503_real_profile_off(
    client: TestClient, fake: FakeGateway, path: str
) -> None:
    """§8.3, invariant 4: in the offline profile (no REAL_APP_KEY) client `real` gets 503
    `real_profile_off` with a Russian message; nothing goes to the gateway, no other key
    and no mock stands in for the real model."""
    body = {"ticket_id": "T-02", "text": TICKET_TEXT, "client": "real", "mode": "real"}
    response = client.post(path, json=body)
    assert response.status_code == 503
    error = response.json()["error"]
    assert error["type"] == "real_profile_off"
    assert error["request_id"] == response.headers["x-request-id"]
    assert "Профиль real выключен" in error["message"]
    assert fake.requests == []


def test_s8_3_other_clients_without_a_key_stay_missing_virtual_key(
    client: TestClient, keys_file: Path
) -> None:
    """§7.1, §8.3: only client `real` is `real_profile_off`; an empty keys file before
    seed is still the app's 500 for every other client."""
    keys_file.write_text("", encoding="utf-8")
    assert analyze(client, client="beta").json()["error"]["type"] == "missing_virtual_key"


@pytest.mark.parametrize(
    "wrap",
    [
        "```json\n{}\n```",
        "```JSON\n{}\n```\n",
        "  ```\n{}\n```  ",
        "```json\n{}```",
    ],
)
def test_s8_3_answer_in_a_json_fence_is_accepted(
    client: TestClient, fake: FakeGateway, wrap: str
) -> None:
    """§8.3: a real model's answer wrapped in one ```json (or bare ```) fence is parsed
    like the bare JSON, in classify and in respond."""

    def fenced(request: httpx2.Request) -> httpx2.Response:
        task = fake.requests[-1]["task"]
        answer = CLASSIFY_ANSWER if task == "classify" else RESPOND_ANSWER
        content = wrap.replace("{}", json.dumps(answer))
        return completion_response("support-smart", content, "0.001")

    fake.handler = fenced
    response = run_workflow(client, "optimized")
    assert response.status_code == 200
    body = response.json()
    assert (body["category"], body["priority"]) == ("payment", "high")
    assert body["suggested_reply"] == RESPOND_ANSWER["suggested_reply"]


@pytest.mark.parametrize(
    "content",
    [
        "Вот ответ:\n```json\n" + json.dumps(CLASSIFY_ANSWER) + "\n```",
        "```json\n" + json.dumps(CLASSIFY_ANSWER) + "\n``` и пояснение",
        "```json\n" + json.dumps(CLASSIFY_ANSWER)[:-1] + "\n```",
        "```json\n" + json.dumps(["payment", "high"]) + "\n```",
        "```python\n" + json.dumps(CLASSIFY_ANSWER) + "\n```",
        "```json " + json.dumps(CLASSIFY_ANSWER) + "```",
        "```json\n```",
    ],
)
def test_s8_3_broken_or_surrounded_fence_stays_bad_output(
    client: TestClient, fake: FakeGateway, content: str
) -> None:
    """§8.3, §7.1: anything but one whole fence of valid JSON — text around the fence,
    broken JSON inside it, a non-object, another language tag — is still 502 bad_output."""
    fake.handler = lambda request: completion_response("support-smart", content, "0.001")
    response = analyze(client)
    assert response.status_code == 502
    assert response.json()["error"]["upstream_type"] == "bad_output"


def test_s8_3_real_in_the_release_file_is_unknown_but_mode_real_runs(
    fake: FakeGateway, keys_file: Path, tmp_path: Path, logs: LogCapture
) -> None:
    """§8.3, §7.3: `real` in `.app-release` is not a release: a request without `mode`
    runs baseline and the fallback is logged as unknown; a request naming `mode: real`
    still runs both steps on support-real."""
    keys_file.write_text(
        "".join(f"{k}={v}\n" for k, v in {**KEYS, "REAL_APP_KEY": "vk-real-test"}.items()),
        encoding="utf-8",
    )
    release = tmp_path / "app-release"
    release.write_text("real\n", encoding="utf-8")
    with release_client(fake, keys_file, release) as app:
        fallback = no_mode(app)
        named = no_mode(app, mode="real", client="real")
    assert (fallback.status_code, fallback.json()["release"]) == (200, "baseline")
    assert (named.status_code, named.json()["release"]) == (200, "real")
    assert [r["model"] for r in fake.requests] == [
        "support-premium",
        "support-premium",
        "support-real",
        "support-real",
    ]
    [line] = [x for x in logs.lines if x["event"] == "app_release_fallback"]
    assert line["release"] == "baseline" and line["reason"] == "unknown"
