"""Mock provider in Compose, over its published port (spec.md §3, §2 host ports).

Every test leaves the mock reset: the stand is shared state.
"""

from __future__ import annotations

import json
from collections.abc import Iterator

import httpx
import pytest

PROMPT = [{"role": "user", "content": "task: classify\nticket_id: T-13\n\nТекст обращения"}]


@pytest.fixture(autouse=True)
def _reset_mock(mock: str) -> Iterator[None]:
    httpx.post(f"{mock}/control/reset", timeout=5).raise_for_status()
    yield
    httpx.post(f"{mock}/control/reset", timeout=5).raise_for_status()


def test_s3_mock_healthy_and_answers_classify_with_provider_key(mock: str, mock_key: str) -> None:
    """§3, §6.1: the running mock answers a classify prompt with the table answer
    (support-fast misclassifies T-13) and a usage block."""
    assert httpx.get(f"{mock}/health", timeout=5).json() == {"status": "ok"}
    response = httpx.post(
        f"{mock}/v1/chat/completions",
        json={"model": "support-fast", "messages": PROMPT},
        headers={"Authorization": f"Bearer {mock_key}"},
        timeout=10,
    )
    assert response.status_code == 200
    data = response.json()
    assert data["model"] == "support-fast"
    assert json.loads(data["choices"][0]["message"]["content"])["category"] == "technical"
    assert data["usage"]["prompt_tokens"] > 0


def test_s3_mock_rejects_wrong_key(mock: str) -> None:
    """§3, invariant 1: the running mock refuses a wrong provider key with 401."""
    response = httpx.post(
        f"{mock}/v1/chat/completions",
        json={"model": "support-fast", "messages": PROMPT},
        headers={"Authorization": "Bearer not-the-key"},
        timeout=10,
    )
    assert response.status_code == 401


def test_s4_mock_failure_injected_on_backup_only_then_reset(mock: str, mock_key: str) -> None:
    """S4, §3: 503 injected on the backup prefix fails it while primary answers; reset
    restores ok and zero counters."""
    auth = {"Authorization": f"Bearer {mock_key}"}
    body = {"model": "support-smart", "messages": PROMPT}
    httpx.put(f"{mock}/control/backup", json={"mode": "error", "status": 503}, timeout=5)
    backup = httpx.post(f"{mock}/backup/v1/chat/completions", json=body, headers=auth, timeout=10)
    primary = httpx.post(f"{mock}/v1/chat/completions", json=body, headers=auth, timeout=10)
    assert (backup.status_code, primary.status_code) == (503, 200)
    state = httpx.get(f"{mock}/control", timeout=5).json()["deployments"]
    assert (state["primary"]["requests"], state["backup"]["requests"]) == (1, 1)
    httpx.post(f"{mock}/control/reset", timeout=5).raise_for_status()
    state = httpx.get(f"{mock}/control", timeout=5).json()["deployments"]
    assert all(s["mode"] == "ok" and s["requests"] == 0 for s in state.values())


def test_smf3_mock_malformed_is_a_200_whose_content_is_not_json(mock: str, mock_key: str) -> None:
    """Smf-3, §3: the running mock in `malformed` for support-fast answers that model 200
    with the usual envelope and usage but plain text content, counted as injected; other
    models keep their JSON answer."""
    auth = {"Authorization": f"Bearer {mock_key}"}
    httpx.put(
        f"{mock}/control/primary", json={"mode": "malformed", "model": "support-fast"}, timeout=5
    ).raise_for_status()
    fast = httpx.post(
        f"{mock}/v1/chat/completions",
        json={"model": "support-fast", "messages": PROMPT},
        headers=auth,
        timeout=10,
    )
    smart = httpx.post(
        f"{mock}/v1/chat/completions",
        json={"model": "support-smart", "messages": PROMPT},
        headers=auth,
        timeout=10,
    )
    assert (fast.status_code, smart.status_code) == (200, 200)
    data = fast.json()
    assert data["object"] == "chat.completion" and data["usage"]["total_tokens"] > 0
    with pytest.raises(ValueError):
        json.loads(data["choices"][0]["message"]["content"])
    json.loads(smart.json()["choices"][0]["message"]["content"])
    primary = httpx.get(f"{mock}/control", timeout=5).json()["deployments"]["primary"]
    assert (primary["mode"], primary["requests"], primary["injected"]) == ("malformed", 2, 1)
