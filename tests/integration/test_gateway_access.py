"""Virtual keys, model access, refusals and spend directly against the gateway
(spec.md §5, §6.1, §11 T2–T4, S6, S7).

Keys come from `seed()`, the same code as `make seed`; the stand is shared
state, so each test works with deltas or with the seed state it asserts.
"""

from __future__ import annotations

import time
from collections.abc import Iterator

import httpx
import pytest

from scenarios import stand

ALL_MODELS = ("support-fast", "support-smart", "support-premium")
# Polling deadline for spend: the gateway writer's longest interval plus a margin (S7).
SPEND_WAIT_S = stand.SPEND_WRITE_MAX_S + 2.5


def chat(gateway: str, key: str | None, model: str, ticket: str = "T-01") -> httpx.Response:
    headers = {"Authorization": f"Bearer {key}"} if key is not None else {}
    content = f"task: classify\nticket_id: {ticket}\n\nСинтетическое обращение клиента."
    return httpx.post(
        f"{gateway}/v1/chat/completions",
        json={"model": model, "messages": [{"role": "user", "content": content}]},
        headers=headers,
        timeout=20,
    )


def error_type(response: httpx.Response) -> str | None:
    return response.json().get("error", {}).get("type")


@pytest.fixture(scope="module")
def admin() -> Iterator[stand.Gateway]:
    gateway, mock = stand.connect()
    mock.close()
    yield gateway
    gateway.close()


@pytest.fixture(scope="module")
def keys(admin: stand.Gateway) -> dict[str, str]:
    """alias -> virtual key, as `make seed` leaves them."""
    values = stand.seed(admin)
    return {spec.alias: values[spec.env_name] for spec in stand.KEYS}


def wait_for_spend(admin: stand.Gateway, key: str, expected: float) -> float:
    """Spend is written in batches (S7): poll /key/info until it equals `expected` to
    1e-9 or the gateway's longest write interval has passed; return the last value."""
    deadline = time.monotonic() + SPEND_WAIT_S
    while True:
        spend = admin.key_info(key)["spend"]
        if stand.costs_equal(spend, expected) or time.monotonic() > deadline:
            return spend
        time.sleep(0.25)


@pytest.fixture
def fresh_keys(admin: stand.Gateway) -> Iterator[dict[str, str]]:
    """alias -> a new key with the team and models of the seeded key and zero spend.

    Spend of a key used earlier may still be in the gateway's write batch (S7), so
    a delta over a seeded key has no reliable starting value; a new key starts at 0.
    """
    specs = [s for s in stand.KEYS if s.alias in ("alpha-app", "beta-app")]
    leftovers = [row["token"] for s in specs for row in admin.keys(alias=f"t4-{s.alias}")]
    admin.key_delete(leftovers)
    created = {
        spec.alias: admin.key_generate(
            stand.KeySpec(f"t4-{spec.alias}", spec.team_id, spec.models, None, 60, "T4")
        )
        for spec in specs
    }
    yield created
    admin.key_delete(stand.key_hash(k) for k in created.values())


def test_t2_two_distinct_keys_each_works_only_for_its_models(
    gateway: str, keys: dict[str, str]
) -> None:
    """T2 (FR-01, FR-05), §5: alpha-app, beta-app and the four cost-* keys are distinct keys;
    the set of models each one is served equals its model list, every other model is
    refused 403."""
    assert len(set(keys.values())) == len(keys)
    expected = {
        "alpha-app": {"support-fast", "support-smart"},
        "beta-app": {"support-fast", "support-smart", "support-premium"},
        "cost-baseline": {"support-premium"},
        "cost-context": {"support-premium"},
        "cost-optimized": {"support-fast", "support-smart"},
        "cost-models": {"support-fast", "support-smart"},
    }
    for alias, allowed in expected.items():
        served = set()
        for model in ALL_MODELS:
            response = chat(gateway, keys[alias], model)
            if response.status_code == 200:
                assert response.json()["model"] == model
                served.add(model)
            else:
                assert response.status_code == 403, (alias, model, response.text)
                assert error_type(response) == "key_model_access_denied"
        assert served == allowed, alias


def test_t2_ratelimit_demo_key_serves_only_support_fast(
    gateway: str, keys: dict[str, str], admin: stand.Gateway
) -> None:
    """T2, §5: the D06 key belongs to team-alpha, is limited to 5 rpm and serves only
    support-fast (three requests, below its limit)."""
    info = admin.key_info(keys["ratelimit-demo"])
    assert (info["team_id"], info["rpm_limit"], info["max_budget"]) == ("team-alpha", 5, None)
    assert chat(gateway, keys["ratelimit-demo"], "support-fast").status_code == 200
    for model in ("support-smart", "support-premium"):
        response = chat(gateway, keys["ratelimit-demo"], model)
        assert (response.status_code, error_type(response)) == (403, "key_model_access_denied")


def test_t2_seeded_keys_carry_budgets_and_rpm_limits(
    admin: stand.Gateway, keys: dict[str, str]
) -> None:
    """T2, §5: the gateway holds the team, models, budget and rpm limit of each key; the
    seeded aliases are exactly those of the offline profile (no real-app without
    support-real)."""
    assert "support-real" not in admin.model_names()
    seeded = {row.get("key_alias") for spec in stand.KEYS for row in admin.keys(alias=spec.alias)}
    assert seeded == {spec.alias for spec in stand.KEYS}
    assert admin.keys(alias="real-app") == []
    assert admin.team_info("team-real") is None
    for spec in stand.KEYS:
        info = admin.key_info(keys[spec.alias])
        assert info["key_alias"] == spec.alias
        assert stand.key_matches(spec, info), spec.alias


def test_t3_no_key_and_unknown_key_are_401(gateway: str) -> None:
    """T3 (FR-05), §5: a request without a key or with an unknown key is 401."""
    assert chat(gateway, None, "support-fast").status_code == 401
    assert chat(gateway, "unknown-virtual-key", "support-fast").status_code == 401


def test_t3_foreign_model_is_403_key_model_access_denied(
    gateway: str, keys: dict[str, str]
) -> None:
    """T3 (FR-05), §5: a model outside the key's list is 403 key_model_access_denied."""
    for alias, model in (("alpha-app", "support-premium"), ("ratelimit-demo", "support-smart")):
        response = chat(gateway, keys[alias], model)
        assert (response.status_code, error_type(response)) == (403, "key_model_access_denied")


def test_t4_spend_equals_mock_usage_times_test_prices(
    gateway: str, fresh_keys: dict[str, str], admin: stand.Gateway
) -> None:
    """T4 (FR-02, D4), V1, S6: the spend the gateway records for a key equals
    Σ(prompt_tokens × input price + completion_tokens × output price) from the mock's
    usage, to 1e-9, over two models per key; the response cost header agrees per call."""
    for alias, models in (
        ("alpha-app", ("support-fast", "support-smart")),
        ("beta-app", ("support-smart", "support-premium")),
    ):
        key = fresh_keys[alias]
        assert admin.key_info(key)["spend"] == 0
        expected = 0.0
        for model in models:
            for ticket in ("T-02", "T-07"):
                response = chat(gateway, key, model, ticket)
                assert response.status_code == 200, response.text
                cost = stand.expected_cost(model, response.json()["usage"])
                assert stand.costs_equal(float(response.headers["x-litellm-response-cost"]), cost)
                expected += cost
        spend = wait_for_spend(admin, key, expected)
        assert stand.costs_equal(spend, expected), (alias, spend, expected)
