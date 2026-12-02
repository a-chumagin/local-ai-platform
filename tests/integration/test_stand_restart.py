"""Restart of the stand keeps its state (spec.md §11 T17, PRD §9, PL3).

The one test that restarts containers itself: `docker compose restart` of every
service, then the same keys, spend, spend logs, traces and seeded usage history
must be there, and the keys must still work.
"""

from __future__ import annotations

import subprocess
import time
from collections.abc import Iterator

import httpx
import pytest
from _repo import ROOT
from test_seeded_history import history_report, today

from scenarios import common, stand

# Longest wait for every service to be healthy again; the gateway's healthcheck
# allows a start period of 120 s (compose.yaml).
RESTART_WAIT_S = 240


@pytest.fixture(scope="module")
def clients() -> Iterator[tuple[stand.Gateway, stand.MockControl, stand.Phoenix]]:
    gateway, mock = stand.connect()
    phoenix = stand.connect_phoenix()
    yield gateway, mock, phoenix
    gateway.close()
    mock.close()
    phoenix.close()


def snapshot(admin: stand.Gateway, phoenix: stand.Phoenix) -> dict:
    """What a restart must keep: demo keys with their spend, team spend, spend log
    request ids, trace ids, and the usage report of the seeded history."""
    keys = {
        row["token"]: (row["key_alias"], row["spend"])
        for team in stand.TEAMS
        for row in admin.keys(team_id=team.team_id)
    }
    return {
        "keys": keys,
        "teams": {t.team_id: admin.team_info(t.team_id)["spend"] for t in stand.TEAMS},
        "logs": sorted(row["request_id"] for row in admin.spend_logs()),
        "traces": sorted({span["context"]["trace_id"] for span in phoenix.spans()}),
        "history": history_report(admin, today()),
    }


def wait_until_healthy() -> dict[str, str]:
    """Poll `docker compose ps` until every service is running and healthy."""
    deadline = time.monotonic() + RESTART_WAIT_S
    while True:
        states = stand.compose_health(ROOT)
        if all(states.get(s) == "running/healthy" for s in stand.SERVICES):
            return states
        if time.monotonic() > deadline:
            return states
        time.sleep(1)


def test_t17_restart_keeps_keys_spend_traces_and_history(
    clients: tuple[stand.Gateway, stand.MockControl, stand.Phoenix],
) -> None:
    """T17, PRD §9: after `docker compose restart` of every container the demo keys, their
    spend, team spend, spend logs, Phoenix traces and the seeded usage history are the
    same as before, and the old keys still work through the app."""
    admin, _, phoenix = clients
    keys = stand.seed(admin)
    env = stand.read_env_file(stand.ENV_FILE)
    ticket = common.fixture("T-01")
    before_spend = admin.key_info(keys["ALPHA_KEY"])["spend"]
    response = httpx.post(
        f"{stand.app_url(env)}/analyze",
        json={"ticket_id": "T-01", "text": ticket["text"], "client": "alpha"},
        timeout=60,
    )
    assert response.status_code == 200, response.text
    request_id = response.headers["x-request-id"]
    # S7: the call's spend and log row are written in a batch, its trace exported
    # asynchronously; wait for both so the snapshot holds the call.
    common.poll(
        lambda: admin.key_info(keys["ALPHA_KEY"])["spend"], lambda spend: spend > before_spend
    )
    trace_id, _ = phoenix.wait_for_trace(request_id, stand.ANALYZE_TRACE_SPANS)
    assert trace_id is not None
    before = snapshot(admin, phoenix)
    assert trace_id in before["traces"]

    result = subprocess.run(
        ["docker", "compose", "restart"], cwd=ROOT, capture_output=True, text=True, check=False
    )
    assert result.returncode == 0, result.stderr
    states = wait_until_healthy()
    assert all(states.get(s) == "running/healthy" for s in stand.SERVICES), states

    after = snapshot(admin, phoenix)
    assert after["keys"].keys() == before["keys"].keys()
    for token, (alias, spend) in before["keys"].items():
        assert after["keys"][token][0] == alias
        assert stand.costs_equal(after["keys"][token][1], spend), alias
    for team, spend in before["teams"].items():
        assert stand.costs_equal(after["teams"][team], spend), team
    assert after["logs"] == before["logs"]
    assert after["traces"] == before["traces"]
    assert after["history"] == before["history"]

    again = httpx.post(
        f"{stand.app_url(env)}/analyze",
        json={"ticket_id": "T-01", "text": ticket["text"], "client": "alpha"},
        timeout=60,
    )
    assert again.status_code == 200, again.text
