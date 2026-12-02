"""Mock provider HTTP API with an in-process client (spec.md §3, §11 unit level).

Holds in latency and timeout modes are short (≤ 0.3 s) so the suite never
waits for the default timeout hold.
"""

from __future__ import annotations

import json
import time

import pytest
from fastapi.testclient import TestClient
from mock_provider.answers import load_table
from mock_provider.api import create_app
from mock_provider.control import DEFAULT_TIMEOUT_HOLD_MS, ModeConfig

KEY = "mock-unit-test-key"
AUTH = {"Authorization": f"Bearer {KEY}"}
PRIMARY = "/v1/chat/completions"
BACKUP = "/backup/v1/chat/completions"
GATEWAY_UPSTREAM_TIMEOUT_MS = 5_000  # spec.md §6.4


@pytest.fixture
def client() -> TestClient:
    return TestClient(create_app(KEY))


def body(model: str = "support-smart", task: str = "classify", ticket: str = "T-02") -> dict:
    return {
        "model": model,
        "messages": [
            {"role": "system", "content": "Ты помощник службы поддержки."},
            {"role": "user", "content": f"task: {task}\nticket_id: {ticket}\n\nТекст"},
        ],
    }


def chat(client: TestClient, path: str = PRIMARY, **kwargs: str):
    return client.post(path, json=body(**kwargs), headers=AUTH)


def control(client: TestClient, deployment: str = "primary", **config: object):
    response = client.put(f"/control/{deployment}", json=config)
    assert response.status_code == 200, response.text
    return response.json()


def counters(client: TestClient, deployment: str) -> dict:
    return client.get("/control").json()["deployments"][deployment]


# --- completions and auth (§3)


@pytest.mark.parametrize("path", [PRIMARY, BACKUP])
def test_s3_completion_returns_table_answer_requested_model_and_usage(
    client: TestClient, path: str
) -> None:
    """§3, S4: both prefixes answer an OpenAI chat completion with the table answer, the
    requested model and a usage block."""
    response = chat(client, path, model="support-fast", task="respond", ticket="T-14")
    assert response.status_code == 200
    data = response.json()
    assert data["object"] == "chat.completion"
    assert data["model"] == "support-fast"
    message = data["choices"][0]["message"]
    assert message["role"] == "assistant"
    expected = load_table()["answers"]["support-fast"]["T-14"]["respond"]
    assert json.loads(message["content"]) == expected
    usage = data["usage"]
    assert usage["total_tokens"] == usage["prompt_tokens"] + usage["completion_tokens"] > 0


def test_s6_2_same_request_same_content_and_usage(client: TestClient) -> None:
    """§6.2, invariant 4: repeated requests give equal content and usage (ids may differ)."""
    first, second = chat(client).json(), chat(client).json()
    assert first["choices"] == second["choices"]
    assert first["usage"] == second["usage"]
    assert first["id"] != second["id"]


@pytest.mark.parametrize(
    "headers",
    [{}, {"Authorization": "Bearer wrong"}, {"Authorization": KEY}, {"Authorization": "Bearer "}],
)
@pytest.mark.parametrize("path", [PRIMARY, BACKUP])
def test_s3_wrong_or_missing_provider_key_is_401(
    client: TestClient, path: str, headers: dict
) -> None:
    """§3, invariant 1: without the provider key as a Bearer token the mock answers 401."""
    response = client.post(path, json=body(), headers=headers)
    assert response.status_code == 401
    assert response.json()["error"]["code"] == "invalid_api_key"
    assert client.get("/v1/models", headers=headers).status_code == 401


def test_s3_models_and_health(client: TestClient) -> None:
    """§3: /v1/models lists the three logical models with the key; /health needs no key."""
    models = client.get("/v1/models", headers=AUTH).json()["data"]
    assert [m["id"] for m in models] == ["support-fast", "support-smart", "support-premium"]
    assert client.get("/health").json() == {"status": "ok"}


def test_s3_unknown_model_is_404_and_bad_body_is_400(client: TestClient) -> None:
    """§3 (assumption): a model outside the table is 404 model_not_found; a body without
    model or messages is 400."""
    response = chat(client, model="gpt-4o")
    assert response.status_code == 404
    assert response.json()["error"]["code"] == "model_not_found"
    assert client.post(PRIMARY, json={"model": "support-fast"}, headers=AUTH).status_code == 400
    assert client.post(PRIMARY, content=b"not json", headers=AUTH).status_code == 400


def test_s3_refuses_to_start_without_provider_key() -> None:
    """§3, invariant 1: the mock does not run open when MOCK_PROVIDER_KEY is empty."""
    with pytest.raises(ValueError):
        create_app("")


# --- control modes (§3)


def test_s3_latency_mode_delays_a_normal_answer(client: TestClient) -> None:
    """§3: latency adds latency_ms and still returns the normal answer."""
    control(client, mode="latency", latency_ms=300)
    start = time.monotonic()
    response = chat(client)
    assert time.monotonic() - start >= 0.3
    assert response.status_code == 200
    assert json.loads(response.json()["choices"][0]["message"]["content"])["category"]


@pytest.mark.parametrize("status", [500, 503])
def test_s3_error_mode_returns_configured_status(client: TestClient, status: int) -> None:
    """§3: error mode returns the configured 500 or 503."""
    control(client, mode="error", status=status)
    response = chat(client)
    assert response.status_code == status
    assert response.json()["error"]["type"] == "server_error"


def test_s3_rate_limit_mode_is_429_with_retry_after(client: TestClient) -> None:
    """§3: rate_limit returns 429 with Retry-After: 1."""
    control(client, mode="rate_limit")
    response = chat(client)
    assert response.status_code == 429
    assert response.headers["retry-after"] == "1"
    assert response.json()["error"]["type"] == "rate_limit_error"


def test_s3_timeout_mode_holds_the_connection_then_fails(client: TestClient) -> None:
    """§3: timeout holds the connection for latency_ms and never returns an answer."""
    control(client, mode="timeout", latency_ms=200)
    start = time.monotonic()
    response = chat(client)
    assert time.monotonic() - start >= 0.2
    assert response.status_code == 504


def test_s3_timeout_default_hold_is_longer_than_gateway_timeout() -> None:
    """§3, §6.4: without latency_ms the timeout hold outlasts the gateway's 5 s timeout."""
    assert ModeConfig(mode="timeout").hold_ms == DEFAULT_TIMEOUT_HOLD_MS
    assert DEFAULT_TIMEOUT_HOLD_MS > GATEWAY_UPSTREAM_TIMEOUT_MS


def test_s3_fail_first_n_fails_n_requests_then_returns_to_ok(client: TestClient) -> None:
    """§3: fail_first_n applies the mode to the next N requests, then the deployment is ok."""
    control(client, mode="error", status=503, fail_first_n=2)
    assert [chat(client).status_code for _ in range(4)] == [503, 503, 200, 200]
    state = counters(client, "primary")
    assert state["mode"] == "ok"
    assert state["remaining"] is None
    assert (state["requests"], state["injected"]) == (4, 2)


def test_s3_mode_limited_to_one_model(client: TestClient) -> None:
    """§3: with model set, only that model's requests get the mode."""
    control(client, mode="error", status=500, model="support-premium")
    assert chat(client, model="support-premium").status_code == 500
    assert chat(client, model="support-smart").status_code == 200


def test_s3_fail_first_n_counts_only_matching_model(client: TestClient) -> None:
    """§3: with model and fail_first_n, other models do not use up the N failures."""
    control(client, mode="error", status=500, model="support-fast", fail_first_n=1)
    assert chat(client, model="support-smart").status_code == 200
    assert chat(client, model="support-fast").status_code == 500
    assert chat(client, model="support-fast").status_code == 200


def _is_json(text: str) -> bool:
    try:
        json.loads(text)
    except ValueError:
        return False
    return True


def test_smf3_malformed_mode_is_a_valid_200_whose_content_is_not_json(
    client: TestClient,
) -> None:
    """§3, intent d15-more-failures Smf-3: `malformed` answers 200 with the usual
    chat-completion envelope (object, requested model, one assistant choice) and the same
    usage as a normal answer, but message content that is a fixed text, not JSON; the
    request counts as injected."""
    normal = chat(client, model="support-fast", task="classify", ticket="T-01").json()
    control(client, mode="malformed")
    response = chat(client, model="support-fast", task="classify", ticket="T-01")
    assert response.status_code == 200
    data = response.json()
    assert data["object"] == "chat.completion" and data["model"] == "support-fast"
    assert data["id"].startswith("chatcmpl-mock-")
    [choice] = data["choices"]
    assert choice["message"]["role"] == "assistant" and choice["finish_reason"] == "stop"
    content = choice["message"]["content"]
    assert isinstance(content, str) and content.strip()
    assert not _is_json(content) and _is_json(normal["choices"][0]["message"]["content"])
    assert data["usage"] == normal["usage"]
    assert (counters(client, "primary")["requests"], counters(client, "primary")["injected"]) == (
        2,
        1,
    )
    # Fixed: the same text for another model and ticket.
    other = chat(client, model="support-smart", task="respond", ticket="T-14").json()
    assert other["choices"][0]["message"]["content"] == content


def test_smf3_malformed_mode_respects_model_and_fail_first_n_and_reset(
    client: TestClient,
) -> None:
    """§3, Smf-3: `model` limits `malformed` to one model, `fail_first_n` to the next N
    matching requests, and reset puts the deployment back to normal answers."""

    def content(model: str) -> str:
        return chat(client, model=model).json()["choices"][0]["message"]["content"]

    control(client, mode="malformed", model="support-fast", fail_first_n=1)
    assert _is_json(content("support-smart"))
    assert not _is_json(content("support-fast"))
    assert _is_json(content("support-fast"))
    assert counters(client, "primary")["mode"] == "ok"

    control(client, mode="malformed")
    assert not _is_json(content("support-smart"))
    client.post("/control/reset")
    assert _is_json(content("support-smart"))
    assert _is_json(chat(client, BACKUP).json()["choices"][0]["message"]["content"])


def test_s4_modes_are_per_deployment(client: TestClient) -> None:
    """S4, §3: a failure injected on primary leaves backup answering, and back."""
    control(client, "primary", mode="error", status=503)
    assert chat(client, PRIMARY).status_code == 503
    assert chat(client, BACKUP).status_code == 200
    control(client, "primary", mode="ok")
    control(client, "backup", mode="rate_limit")
    assert chat(client, PRIMARY).status_code == 200
    assert chat(client, BACKUP).status_code == 429


def test_s3_counters_per_deployment_include_failed_and_refused_calls(client: TestClient) -> None:
    """§3, invariant 5: every call that reached a deployment is counted, failed ones too,
    so scenarios can bound upstream calls."""
    control(client, "backup", mode="error", status=500)
    chat(client, PRIMARY)
    chat(client, BACKUP)
    chat(client, BACKUP)
    client.post(BACKUP, json=body(), headers={"Authorization": "Bearer wrong"})
    assert counters(client, "primary")["requests"] == 1
    backup = counters(client, "backup")
    assert (backup["requests"], backup["injected"]) == (3, 2)


def test_s3_reset_returns_every_deployment_to_ok_and_zero_counters(client: TestClient) -> None:
    """§3: POST /control/reset sets all deployments to ok and counters to zero."""
    control(client, "primary", mode="error", status=503, fail_first_n=5)
    control(client, "backup", mode="latency", latency_ms=10, model="support-fast")
    chat(client, PRIMARY)
    chat(client, BACKUP)
    response = client.post("/control/reset")
    assert response.status_code == 200
    for deployment in ("primary", "backup"):
        state = counters(client, deployment)
        assert state["mode"] == "ok"
        assert (state["requests"], state["injected"], state["remaining"]) == (0, 0, None)
        assert state["model"] is None
    assert chat(client, PRIMARY).status_code == 200


def test_s3_put_replaces_mode_and_keeps_counters(client: TestClient) -> None:
    """§3: a new PUT replaces the previous mode; counters keep counting until reset."""
    control(client, mode="error", status=500)
    chat(client)
    control(client, mode="ok")
    assert chat(client).status_code == 200
    assert counters(client, "primary")["requests"] == 2


@pytest.mark.parametrize(
    "config",
    [
        {"mode": "latency"},
        {"mode": "error", "status": 502},
        {"mode": "error", "model": "gpt-4o"},
        {"mode": "error", "fail_first_n": 0},
        {"mode": "explode"},
        {"mode": "ok", "unknown": 1},
        {"mode": "timeout", "latency_ms": -1},
    ],
)
def test_s3_invalid_control_body_is_422(client: TestClient, config: dict) -> None:
    """§3: invalid control settings are refused and the mode stays unchanged."""
    assert client.put("/control/primary", json=config).status_code == 422
    assert counters(client, "primary")["mode"] == "ok"


def test_s3_unknown_deployment_is_404(client: TestClient) -> None:
    """§3: only primary and backup exist."""
    assert client.put("/control/tertiary", json={"mode": "ok"}).status_code == 404


def test_s6_3_http_usage_golden_numbers(client: TestClient) -> None:
    """§6.3 over HTTP with literal numbers: a 65-character prompt is 17 prompt tokens and the
    T-02 classify answers of the three models are 22, 35 and 52 completion tokens."""
    got = {
        model: (u["prompt_tokens"], u["completion_tokens"], u["total_tokens"])
        for model in ("support-fast", "support-smart", "support-premium")
        for u in [chat(client, model=model).json()["usage"]]
    }
    assert got == {
        "support-fast": (17, 22, 39),
        "support-smart": (17, 35, 52),
        "support-premium": (17, 52, 69),
    }
