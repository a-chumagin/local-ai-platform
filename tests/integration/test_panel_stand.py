"""The demo page on the running stand (spec.md §8.1, T19, T20; intent D20).

`python -m scenarios.panel` is started as `make panel` starts it, on a free port. T19
reads the page and the catalogue and runs one act; T20 runs every registered scenario
through the panel, act by act, and expects the verdict of its own `check` to pass, as
the CLI's. Every response is searched for the stand's secrets as they are at that
moment: the .env secrets, every virtual key in .env.keys and the gateway's hash of it.
The stand is reset afterwards, as `make e2e` leaves it.
"""

from __future__ import annotations

import hashlib
import os
import socket
import subprocess
import sys
import time
from collections.abc import Iterator

import httpx
import pytest
from _stand import ROOT, read_env

from scenarios import common, panel, run

ENV_SECRETS = ("LITELLM_MASTER_KEY", "LITELLM_SALT_KEY", "MOCK_PROVIDER_KEY", "POSTGRES_PASSWORD")
KEYS_FILE = ROOT / ".env.keys"
# The longest act waits out a cooldown (D05).
ACT_TIMEOUT_S = 180


def secrets() -> set[str]:
    env = read_env()
    values = {env[name] for name in ENV_SECRETS if env.get(name)}
    for value in read_env(KEYS_FILE).values():
        if value:
            values |= {value, hashlib.sha256(value.encode()).hexdigest()}
    return values


def assert_no_secret(text: str, where: str) -> None:
    leaked = [name for name in sorted(secrets()) if name in text]
    assert not leaked, f"{where}: a secret of the stand is in the response"


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def outward_address() -> str | None:
    """This machine's non-loopback address, if it has one (a UDP connect sends nothing)."""
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
            s.connect(("192.0.2.1", 9))
            address = s.getsockname()[0]
    except OSError:
        return None
    return None if address.startswith("127.") else address


@pytest.fixture(scope="module")
def panel_url() -> Iterator[str]:
    port = free_port()
    env = {**os.environ, "PANEL_PORT": str(port)}
    process = subprocess.Popen(
        [sys.executable, "-m", "scenarios.panel"],
        cwd=ROOT,
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
    )
    url = f"http://127.0.0.1:{port}"
    try:
        deadline = time.monotonic() + 20
        while True:
            try:
                if httpx.get(f"{url}/api/scenarios", timeout=5).status_code == 200:
                    break
            except httpx.HTTPError:
                pass
            assert process.poll() is None, process.stdout.read().decode() if process.stdout else ""
            assert time.monotonic() < deadline, "the panel did not start in 20 s"
            time.sleep(0.25)
        yield url
    finally:
        process.terminate()
        process.wait(timeout=10)
        common.reset_stand()


def test_t19_page_and_act_on_loopback_without_external_urls_or_secrets(panel_url: str) -> None:
    """T19, §8.1, invariant 1, 2: the panel serves the page on 127.0.0.1 only; the page
    and its files reference no other host; the catalogue, a setup and an act of D02
    (whose result holds key tokens) carry no secret of the stand."""
    texts: dict[str, str] = {}
    for path in ("/", "/panel.css", "/panel.js"):
        response = httpx.get(panel_url + path, timeout=10)
        assert response.status_code == 200, path
        assert "http:" not in response.text and "https:" not in response.text, path
        texts[path] = response.text
    catalogue = httpx.get(f"{panel_url}/api/scenarios", timeout=10)
    texts["catalogue"] = catalogue.text
    assert all(u.startswith("http://127.0.0.1:") for u in catalogue.json()["ui"].values())
    setup = httpx.post(f"{panel_url}/api/scenarios/D02/setup", timeout=ACT_TIMEOUT_S)
    assert setup.status_code == 200, setup.text
    texts["setup"] = setup.text
    act = httpx.post(f"{panel_url}/api/scenarios/D02/acts/0", timeout=ACT_TIMEOUT_S)
    assert act.status_code == 200, act.text
    texts["act"] = act.text
    assert act.json()["frames"]
    tokens = [c.get("token") for c in act.json()["result"]["clients"]]
    assert tokens and all(t == "***" for t in tokens)
    for where, text in texts.items():
        assert_no_secret(text, where)
    if address := outward_address():
        port = panel_url.rsplit(":", 1)[1]
        with pytest.raises(httpx.HTTPError):
            httpx.get(f"http://{address}:{port}/", timeout=3)


@pytest.mark.parametrize("sid", list(run.REGISTRY))
def test_t20_acts_through_the_panel_pass_the_scenarios_check(panel_url: str, sid: str) -> None:
    """T20, §8.1, PL4: the scenario's setup, then its acts one by one through the panel;
    each act gives frames, the last gives the verdict of the scenario's own check, and it
    passes as the CLI run does. No response carries a secret. A scenario with a pair of
    acts (intent session2-ab-pairs, Sab-5) gets its «Сравнение» table after the pair's
    last act only (D15: after act 4 and each later act, intent d15-more-failures), with
    the rows run so far and, after the last, the cells of its CLI table for the results
    of this run. D06 shows one table per case (intent session3-limits-one-scenario,
    Sl-1): after act 2 «по запросам», after act 3 «по бюджету»."""
    module = run.REGISTRY[sid]

    def table_after(result: dict, k: int) -> common.Comparison:
        if hasattr(module, "COMPARISON_CASES"):
            return module.comparison(result, k)
        return module.comparison(result)

    shown_after = panel.comparison_shown_after(module)
    pair_end = max(shown_after, default=None)
    setup = httpx.post(f"{panel_url}/api/scenarios/{sid}/setup", timeout=ACT_TIMEOUT_S)
    assert setup.status_code == 200, setup.text
    body: dict = {}
    state: dict = {}
    table: list[str] = []
    for k in range(len(module.ACTS)):
        response = httpx.post(f"{panel_url}/api/scenarios/{sid}/acts/{k}", timeout=ACT_TIMEOUT_S)
        assert response.status_code == 200, response.text
        assert_no_secret(response.text, f"{sid} act {k}")
        body = response.json()
        assert body["act"] == k and body["frames"], (sid, k)
        assert body["last"] is (k == len(module.ACTS) - 1)
        state.update({key: v for key, v in body["result"].items() if key != "act"})
        assert ("comparison" in body) is (k in shown_after), (sid, k)
        if k in shown_after:
            shown = body["comparison"]
            assert shown == table_after(state, k).view()
        if k == pair_end:
            assert all(set(row[1:]) != {common.NOT_RUN} for row in shown["rows"])
            table = [line.strip() for line in table_after(state, k).table()]
    if pair_end is not None:
        # The same rows in the CLI report of this run (its header line, then the rows).
        report = [line.strip() for line in module.report(state)]
        start = report.index(table[0])
        assert report[start + 2 : start + len(table)] == table[2:]
    verdict = body["verdict"]
    failed = [e for e in verdict["expectations"] if not e["ok"]] + verdict["other"]
    assert verdict["passed"], failed
    assert verdict["outcome"] == "ПРОЙДЕН"
    assert [e["text"] for e in verdict["expectations"]] == list(module.EXPECTATIONS.values())
