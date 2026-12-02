"""One team's key, models and spend neither expose nor affect the other's
(spec.md §5, §11 closing paragraph: T2, T3 are the equivalent of the per-role
"cannot see others' data" matrix; FR-01, FR-02, FR-05; intent success criterion 1).

Everything is compared as sets of identifiers (spend log request IDs, model names,
key tokens), never as totals. The tests use their own keys in the demo teams, so
the seeded keys and their baseline spend are not touched.
"""

from __future__ import annotations

import time
from collections.abc import Iterator
from datetime import timedelta

import httpx
import pytest

from scenarios import history, stand

SPEND_WAIT_S = stand.SPEND_WRITE_MAX_S + 2.5
ALL_MODELS = {"support-fast", "support-smart", "support-premium"}


def chat(gateway: str, key: str, model: str, ticket: str = "T-02") -> httpx.Response:
    content = f"task: classify\nticket_id: {ticket}\n\nСинтетическое обращение клиента."
    return httpx.post(
        f"{gateway}/v1/chat/completions",
        json={"model": model, "messages": [{"role": "user", "content": content}]},
        headers={"Authorization": f"Bearer {key}"},
        timeout=20,
    )


def as_client(gateway: str, key: str, method: str, path: str, **kwargs: object) -> httpx.Response:
    return httpx.request(
        method, f"{gateway}{path}", headers={"Authorization": f"Bearer {key}"}, timeout=20, **kwargs
    )


@pytest.fixture(scope="module")
def admin() -> Iterator[stand.Gateway]:
    gateway, mock = stand.connect()
    mock.close()
    yield gateway
    gateway.close()


@pytest.fixture
def team_keys(admin: stand.Gateway) -> Iterator[dict[str, str]]:
    """team -> a new key of that team with the seeded model list and no budget, so its
    spend log holds only what the test sends."""
    specs = {s.alias: s for s in stand.KEYS if s.alias in ("alpha-app", "beta-app")}
    made: dict[str, str] = {}
    for alias, spec in specs.items():
        alias_name = f"iso-{alias}"
        admin.key_delete(row["token"] for row in admin.keys(alias=alias_name))
        made[spec.team_id] = admin.key_generate(
            stand.KeySpec(alias_name, spec.team_id, spec.models, None, 60, "ISO")
        )
    yield made
    admin.key_delete(stand.key_hash(k) for k in made.values())


def logs_of(admin: stand.Gateway, key: str) -> list[dict]:
    return admin.spend_logs(api_key=stand.key_hash(key))


def test_t2_spend_logs_and_spend_of_each_team_hold_only_its_own_calls(
    gateway: str, admin: stand.Gateway, team_keys: dict[str, str]
) -> None:
    """T2, T3, FR-02, §5 (sets of identifiers): alpha's key sends served calls on
    support-smart and one refused call on support-premium, beta's key served calls on
    support-premium. The spend log request IDs of each key equal exactly the IDs of the
    calls that key made and were served (disjoint from the other team's), the refused
    call is a zero-spend failure row, and each key's spend equals the price of its own
    calls only."""
    alpha, beta = team_keys["team-alpha"], team_keys["team-beta"]
    served: dict[str, set[str]] = {"alpha": set(), "beta": set()}
    cost = {"alpha": 0.0, "beta": 0.0}
    for who, key, model, tickets in (
        ("alpha", alpha, "support-smart", ("T-01", "T-02", "T-03")),
        ("beta", beta, "support-premium", ("T-04", "T-05")),
    ):
        for ticket in tickets:
            response = chat(gateway, key, model, ticket)
            assert response.status_code == 200, response.text
            body = response.json()
            served[who].add(body["id"])
            cost[who] += stand.expected_cost(model, body["usage"])
    refused = chat(gateway, alpha, "support-premium")
    assert refused.status_code == 403
    assert not served["alpha"] & served["beta"]

    deadline = time.monotonic() + SPEND_WAIT_S
    while True:
        rows = {"alpha": logs_of(admin, alpha), "beta": logs_of(admin, beta)}
        ok = {who: {r["request_id"] for r in rows[who] if r["status"] == "success"} for who in rows}
        spend = {"alpha": admin.key_info(alpha)["spend"], "beta": admin.key_info(beta)["spend"]}
        done = ok == served and all(stand.costs_equal(spend[w], cost[w]) for w in cost)
        if done and len(rows["alpha"]) == 4 or time.monotonic() > deadline:
            break
        time.sleep(0.25)

    assert ok == served
    assert {r["model_group"] for r in rows["alpha"] if r["status"] == "success"} == {
        "support-smart"
    }
    assert {r["model_group"] for r in rows["beta"]} == {"support-premium"}
    failures = [r for r in rows["alpha"] if r["status"] != "success"]
    assert [(r["model_group"], r["spend"]) for r in failures] == [("support-premium", 0.0)]
    assert len(rows["beta"]) == len(served["beta"])
    assert stand.costs_equal(spend["alpha"], cost["alpha"]), spend
    assert stand.costs_equal(spend["beta"], cost["beta"]), spend


def test_t2_served_model_sets_per_key_from_the_models_route(
    gateway: str, team_keys: dict[str, str]
) -> None:
    """T2, §5 (sets): GET /v1/models with each team's key lists exactly that key's models;
    alpha's list never names support-premium."""
    listed = {}
    for team, key in team_keys.items():
        response = as_client(gateway, key, "GET", "/v1/models")
        assert response.status_code == 200
        listed[team] = {m["id"] for m in response.json()["data"]}
    assert listed == {
        "team-alpha": {"support-fast", "support-smart"},
        "team-beta": ALL_MODELS,
    }


def test_t3_refused_requests_do_not_reach_the_provider(
    gateway: str, mock: str, team_keys: dict[str, str]
) -> None:
    """T3, FR-05, §5: no key, an unknown key and a foreign model are refused by the
    gateway before the provider: the mock counters of both deployments do not move."""
    control = stand.MockControl(mock)
    try:
        before = control.state()["deployments"]
        refused = [
            httpx.post(
                f"{gateway}/v1/chat/completions",
                json={"model": "support-fast", "messages": [{"role": "user", "content": "x"}]},
                timeout=20,
            ),
            chat(gateway, "sk-iso-unknown", "support-fast"),
            chat(gateway, team_keys["team-alpha"], "support-premium"),
        ]
        assert [r.status_code for r in refused] == [401, 401, 403]
        assert control.state()["deployments"] == before
    finally:
        control.close()


@pytest.mark.parametrize(
    ("method", "path", "kwargs"),
    [
        ("GET", "/spend/logs", {}),
        ("GET", "/key/list", {}),
        ("GET", "/team/list", {}),
        ("GET", "/global/spend/report", {}),
        ("POST", "/key/generate", {"json": {}}),
        ("POST", "/team/new", {"json": {"team_id": "iso-evil"}}),
    ],
)
def test_t3_a_team_key_cannot_use_admin_routes(
    gateway: str,
    team_keys: dict[str, str],
    method: str,
    path: str,
    kwargs: dict,
) -> None:
    """T3, FR-05, §5: a virtual key of either team is refused (401/403) on the admin routes
    that list or change other teams' keys, spend and teams."""
    for team, key in team_keys.items():
        response = as_client(gateway, key, method, path, **kwargs)
        assert response.status_code in {401, 403}, (team, path, response.status_code)


DAILY_ACTIVITY_ROUTES = [
    "/user/daily/activity",
    "/user/daily/activity/aggregated",
    "/user/daily/activity/aggregated/keys",
    "/team/daily/activity",
    "/team/daily/activity/aggregated",
    "/gateway/daily/activity",
]


@pytest.mark.parametrize("path", DAILY_ACTIVITY_ROUTES)
def test_t3_step11_team_keys_are_refused_on_the_daily_activity_routes(
    gateway: str, admin: stand.Gateway, team_keys: dict[str, str], path: str
) -> None:
    """T3, FR-05, §5, step 11 history: the daily usage routes of the Admin UI, which hold
    the seeded history of both teams, refuse a key of either team (401, 403 or 404, not a
    date-range 400) for the same history range the master key reads with 200, and the
    refusal names neither team's key token nor a seeded history id."""
    end = stand.utc_today()
    start = end - timedelta(days=history.HISTORY_DAYS)
    assert admin.daily_activity(path, start, end) is not None
    params = {
        "start_date": start.isoformat(),
        "end_date": end.isoformat(),
        "include_current_utc_day": "true",
        "team_ids": "team-alpha,team-beta",
    }
    tokens = {stand.key_hash(k) for k in team_keys.values()}
    for team, key in team_keys.items():
        response = as_client(gateway, key, "GET", path, params=params)
        assert response.status_code in {401, 403, 404}, (team, path, response.status_code)
        assert not [t for t in tokens if t in response.text]
        assert history.HISTORY_ID_PREFIX not in response.text


def test_t3_a_team_key_cannot_read_or_delete_the_other_teams_data(
    gateway: str, admin: stand.Gateway, team_keys: dict[str, str]
) -> None:
    """T3, FR-05, §5: alpha's key gets 401/403 for beta's team record, cannot delete
    beta's key (it still works, and its token is still in the gateway's key list), and the
    other way round."""
    alpha, beta = team_keys["team-alpha"], team_keys["team-beta"]
    for own, other, other_team in ((alpha, beta, "team-beta"), (beta, alpha, "team-alpha")):
        info = as_client(gateway, own, "GET", "/team/info", params={"team_id": other_team})
        assert info.status_code in {401, 403}, info.text
        deleted = as_client(
            gateway, own, "POST", "/key/delete", json={"keys": [stand.key_hash(other)]}
        )
        assert deleted.status_code in {401, 403}, deleted.text
    tokens = {row["token"] for row in admin.keys(alias="iso-alpha-app")} | {
        row["token"] for row in admin.keys(alias="iso-beta-app")
    }
    assert tokens == {stand.key_hash(alpha), stand.key_hash(beta)}
    assert chat(gateway, alpha, "support-fast").status_code == 200
    assert chat(gateway, beta, "support-fast").status_code == 200


@pytest.mark.xfail(
    strict=True,
    reason="LiteLLM 1.108.5 serves /key/info of any key to any valid virtual key: a team can "
    "read the other team's spend, budget and models if it learns the key or its token "
    "(tester finding, stage A; not a regression of the stage's code)",
)
def test_t3_a_team_key_cannot_read_the_other_teams_key_info(
    gateway: str, team_keys: dict[str, str]
) -> None:
    """T3, §5 (known gap): alpha's key asks /key/info for beta's key token and must not get
    beta's record."""
    beta_token = stand.key_hash(team_keys["team-beta"])
    response = as_client(
        gateway, team_keys["team-alpha"], "GET", "/key/info", params={"key": beta_token}
    )
    assert response.status_code in {401, 403}, response.status_code
