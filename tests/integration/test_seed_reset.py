"""Seed and reset on the running stand (spec.md §5, §10, plan.md step 2).

Uses the same `seed()` and `reset()` as `make seed` and `make reset`.
"""

from __future__ import annotations

import stat
import time
from collections.abc import Iterator

import httpx
import pytest
from test_seeded_history import assert_history_matches, seed_day_report

from scenarios import stand


def chat(gateway: str, key: str, model: str = "support-fast") -> httpx.Response:
    return httpx.post(
        f"{gateway}/v1/chat/completions",
        json={
            "model": model,
            "messages": [{"role": "user", "content": "task: classify\nticket_id: T-03\n\nx"}],
        },
        headers={"Authorization": f"Bearer {key}"},
        timeout=20,
    )


@pytest.fixture(scope="module")
def clients() -> Iterator[tuple[stand.Gateway, stand.MockControl]]:
    gateway, mock = stand.connect()
    yield gateway, mock
    gateway.close()
    mock.close()


@pytest.fixture(scope="module")
def phoenix() -> Iterator[stand.Phoenix]:
    client = stand.connect_phoenix()
    yield client
    client.close()


def demo_rows(admin: stand.Gateway) -> list[dict]:
    """Every key row of the demo teams and aliases, from the database."""
    rows = {row["token"]: row for team in stand.TEAMS for row in admin.keys(team_id=team.team_id)}
    for spec in stand.KEYS:
        rows |= {row["token"]: row for row in admin.keys(alias=spec.alias)}
    return list(rows.values())


def seed_spend(admin: stand.Gateway, keys: dict[str, str]) -> dict:
    """Spend the seed state holds: per key alias, per team, and the spend log rows as
    (key token, model group, status)."""
    tokens = {stand.key_hash(v) for v in keys.values()}
    return {
        "keys": {row["key_alias"]: row["spend"] for row in demo_rows(admin)},
        "teams": {t.team_id: admin.team_info(t.team_id)["spend"] for t in stand.TEAMS},
        "logs": sorted(
            (row["api_key"] in tokens, row["model_group"], row["status"])
            for row in admin.spend_logs()
        ),
    }


def expected_seed_spend() -> dict:
    """§10 seed: each key holds exactly its baseline traffic (stand.BASELINE_SPEND), each
    team the sum of its keys, one success log per baseline call, nothing else."""
    teams = {t.team_id: 0.0 for t in stand.TEAMS}
    for spec in stand.KEYS:
        teams[spec.team_id] += stand.BASELINE_SPEND.get(spec.alias, 0.0)
    return {
        "keys": {spec.alias: stand.BASELINE_SPEND.get(spec.alias, 0.0) for spec in stand.KEYS},
        "teams": teams,
        "logs": sorted(
            (True, model, "success")
            for calls in stand.BASELINE_CALLS.values()
            for model, _ in calls
        ),
    }


def spend_matches(observed: dict, expected: dict) -> bool:
    return (
        observed["keys"].keys() == expected["keys"].keys()
        and all(stand.costs_equal(observed["keys"][k], v) for k, v in expected["keys"].items())
        and all(stand.costs_equal(observed["teams"][t], v) for t, v in expected["teams"].items())
        and observed["logs"] == expected["logs"]
    )


def wait_for_seed_spend(admin: stand.Gateway, keys: dict[str, str]) -> dict:
    """S7: team spend and spend logs are written in batches; poll until they match the
    seed state or the gateway's longest write interval has passed; return the last."""
    expected = expected_seed_spend()
    deadline = time.monotonic() + stand.SPEND_WAIT_S
    while True:
        observed = seed_spend(admin, keys)
        if spend_matches(observed, expected) or time.monotonic() > deadline:
            return observed
        time.sleep(0.25)


def test_s5_seed_is_idempotent(clients: tuple[stand.Gateway, stand.MockControl]) -> None:
    """§5, §10: seed twice leaves one set of teams and keys, the same key values, and
    .env.keys with mode 600."""
    admin, _ = clients
    first = stand.seed(admin)
    second = stand.seed(admin)
    assert first == second
    rows = demo_rows(admin)
    assert sorted(row["key_alias"] for row in rows) == sorted(s.alias for s in stand.KEYS)
    assert {row["token"] for row in rows} == {stand.key_hash(v) for v in second.values()}
    for team in stand.TEAMS:
        assert admin.team_info(team.team_id)["team_id"] == team.team_id
    assert stand.read_env_file(stand.ENV_KEYS_FILE) == second
    assert stat.S_IMODE(stand.ENV_KEYS_FILE.stat().st_mode) == 0o600


def test_s5_seed_replaces_a_key_whose_value_is_lost(
    clients: tuple[stand.Gateway, stand.MockControl], gateway: str
) -> None:
    """§5: a demo key missing from .env.keys is regenerated (the gateway never returns a
    key value again); the other keys are kept and the old value stops working."""
    admin, _ = clients
    before = stand.seed(admin)
    kept = {k: v for k, v in before.items() if k != "BETA_KEY"}
    stand.ENV_KEYS_FILE.write_text("".join(f"{k}={v}\n" for k, v in kept.items()), encoding="utf-8")
    after = stand.seed(admin)
    assert after["BETA_KEY"] != before["BETA_KEY"]
    assert {k: after[k] for k in kept} == kept
    assert chat(gateway, before["BETA_KEY"], "support-smart").status_code == 401
    assert chat(gateway, after["BETA_KEY"], "support-smart").status_code == 200
    assert len(admin.keys(alias="beta-app")) == 1


def trace_ids(phoenix: stand.Phoenix) -> set[str]:
    return {span["context"]["trace_id"] for span in phoenix.spans()}


def wait_for_trace_count(phoenix: stand.Phoenix, expected: int) -> int:
    """Traces arrive asynchronously; poll until there are `expected` or the trace
    deadline has passed; return the last count."""
    deadline = time.monotonic() + stand.TRACE_WAIT_S
    while True:
        count = phoenix.trace_count()
        if count == expected or time.monotonic() > deadline:
            return count
        time.sleep(0.25)


def test_s10_reset_returns_keys_spend_and_mock_to_seed_state(
    clients: tuple[stand.Gateway, stand.MockControl], phoenix: stand.Phoenix, gateway: str
) -> None:
    """§10 reset, T16 (gateway, mock and Phoenix part): after traffic, an extra key in a
    demo team and an injected mock failure, reset leaves exactly the seeded keys with
    zero spend, no spend logs, teams with zero spend, the mock in `ok` with zero
    counters, only the seed's own traces in Phoenix and no alerts at the receiver; the
    daily usage aggregates hold the seeded history and today's baseline only; old
    keys no longer work, new ones do."""
    admin, mock = clients
    old = stand.seed(admin)
    assert chat(gateway, old["ALPHA_KEY"]).status_code == 200
    assert chat(gateway, old["BETA_KEY"], "support-premium").status_code == 200
    extra = admin.key_generate(
        stand.KeySpec("test-leftover", "team-beta", ("support-smart",), None, 60, "X")
    )
    mock.set_mode("primary", mode="error", status=503)
    # S7: wait until the traffic above is written, so reset has spend to wipe.
    deadline = time.monotonic() + stand.SPEND_WRITE_MAX_S + 2.5
    while True:
        spend, logs = admin.key_info(old["ALPHA_KEY"])["spend"], admin.spend_logs()
        if (spend > 0 and len(logs) >= 2) or time.monotonic() > deadline:
            break
        time.sleep(0.25)
    assert spend > 0, spend
    assert len(logs) >= 2, len(logs)
    old_traces = trace_ids(phoenix)
    assert old_traces  # the two calls above, traced by the gateway
    receiver_url = stand.alerts_url(stand.read_env_file(stand.ENV_FILE))
    posted = httpx.post(f"{receiver_url}/alerts", json={"text": "Alert type: `test`"})
    assert posted.status_code == 200

    new = stand.reset(admin, mock)

    # §10 reset (alert receiver part, plan.md step 9): the alerts before reset are gone.
    assert httpx.get(f"{receiver_url}/alerts").json()["alerts"] == []

    # §10 reset, T16 (Phoenix part): the traces before reset are gone; what is left
    # is the seed's own baseline traffic, one gateway trace per call.
    baseline = sum(len(calls) for calls in stand.BASELINE_CALLS.values())
    assert wait_for_trace_count(phoenix, baseline) == baseline
    assert trace_ids(phoenix).isdisjoint(old_traces)

    rows = demo_rows(admin)
    assert sorted(row["key_alias"] for row in rows) == sorted(s.alias for s in stand.KEYS)
    assert {row["token"] for row in rows} == {stand.key_hash(v) for v in new.values()}
    observed = wait_for_seed_spend(admin, new)
    assert spend_matches(observed, expected_seed_spend()), observed
    assert stand.read_env_file(stand.ENV_KEYS_FILE) == new
    # §10 reset, step 11: the daily aggregates of the Admin UI usage pages hold the
    # seeded history of the weeks before today and, for today, only the baseline calls.
    assert_history_matches(admin, new)
    spend, requests = seed_day_report(admin)
    assert stand.costs_equal(spend, sum(stand.BASELINE_SPEND.values())), spend
    assert requests == baseline, requests
    deployments = mock.state()["deployments"]
    assert all(d["mode"] == "ok" and d["requests"] == 0 for d in deployments.values())
    for value in (*old.values(), extra):
        assert value not in new.values()
        assert chat(gateway, value).status_code == 401
    assert chat(gateway, new["ALPHA_KEY"]).status_code == 200


def test_s10_reset_twice_gives_the_same_state(
    clients: tuple[stand.Gateway, stand.MockControl],
) -> None:
    """§10, invariant 4, step 11: two resets in a row both end in the seed state, with
    the seeded history once."""
    admin, mock = clients
    for _ in range(2):
        keys = stand.reset(admin, mock)
        rows = demo_rows(admin)
        assert sorted(row["key_alias"] for row in rows) == sorted(s.alias for s in stand.KEYS)
        assert {row["token"] for row in rows} == {stand.key_hash(v) for v in keys.values()}
        observed = wait_for_seed_spend(admin, keys)
        assert spend_matches(observed, expected_seed_spend()), observed
        # Step 11: the seeded history is there once after every reset, never twice.
        assert_history_matches(admin, keys)
