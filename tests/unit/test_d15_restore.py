"""D15 breaks and restores the app's workflow file (intent session2-ab-pairs, Sab-3,
spec.md §7.3), and puts the mock back after act 2 (Sab-2), on temporary files and a fake
stand: no Docker, no app.

The file is a single-file bind mount, so it is rewritten in place (same inode); its
original is kept in a git-ignored copy until restored, and `reset()` and `setup()` of
D15 restore from that copy after an interrupted run.
"""

from __future__ import annotations

import threading
import time
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
import yaml

from scenarios import common, stand
from scenarios import d15_where_it_broke as d15

pytestmark = pytest.mark.unit

ORIGINAL = stand.APP_WORKFLOWS_FILE.read_bytes()


def interrupted(path: Path, kept: Path) -> None:
    """What a run that died while act 3 held the file broken leaves behind: the broken
    file and the kept original (its `finally` never ran)."""
    kept.write_bytes(ORIGINAL)
    path.write_bytes(d15.BROKEN_YAML)


@pytest.fixture
def files(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> tuple[Path, Path]:
    """A copy of the real workflow file and the path of its kept original, both in
    tmp_path, put in place of the stand's paths."""
    path = tmp_path / "app-workflows.yaml"
    path.write_bytes(ORIGINAL)
    kept = tmp_path / ".app-workflows.kept.yaml"
    monkeypatch.setattr(stand, "APP_WORKFLOWS_FILE", path)
    monkeypatch.setattr(stand, "APP_WORKFLOWS_KEPT", kept)
    return path, kept


def test_sab3_broken_in_place_then_restored_byte_for_byte(files: tuple[Path, Path]) -> None:
    """Sab-3: while the body runs the file holds the broken bytes, on the same inode (the
    bind mount follows it), and the original is kept; afterwards the file is the
    original byte for byte, on the same inode, and the kept copy is gone."""
    path, kept = files
    inode = path.stat().st_ino
    with stand.workflows_broken(d15.BROKEN_YAML):
        assert path.read_bytes() == d15.BROKEN_YAML
        assert path.stat().st_ino == inode
        assert kept.read_bytes() == ORIGINAL
        with pytest.raises(yaml.YAMLError):
            yaml.safe_load(path.read_text(encoding="utf-8"))
    assert path.read_bytes() == ORIGINAL
    assert path.stat().st_ino == inode
    assert not kept.exists()


def test_sab3_an_exception_in_the_body_still_restores(files: tuple[Path, Path]) -> None:
    """Sab-3: an exception while the file is broken propagates, and the file is restored."""
    path, kept = files
    with pytest.raises(RuntimeError), stand.workflows_broken(d15.BROKEN_YAML):
        raise RuntimeError("interrupted")
    assert path.read_bytes() == ORIGINAL
    assert not kept.exists()


def test_sab3_an_interrupted_run_is_restored_from_the_kept_copy(files: tuple[Path, Path]) -> None:
    """Sab-3: a run that died while the file was broken (the `finally` never ran) left the
    original in the kept copy; restore_workflows puts it back and deletes the copy, and
    with no copy it changes nothing."""
    path, kept = files
    interrupted(path, kept)
    assert stand.restore_workflows() is True
    assert path.read_bytes() == ORIGINAL
    assert not kept.exists()
    assert stand.restore_workflows() is False
    assert path.read_bytes() == ORIGINAL


def test_sab3_a_leftover_copy_is_restored_before_breaking_again(files: tuple[Path, Path]) -> None:
    """Sab-3: breaking the file while a previous run's copy is still there first restores
    the original, so the copy never ends up holding the broken bytes."""
    path, kept = files
    interrupted(path, kept)
    with stand.workflows_broken(d15.BROKEN_YAML):
        assert kept.read_bytes() == ORIGINAL
    assert path.read_bytes() == ORIGINAL
    assert not kept.exists()


def test_sab3_an_invalid_file_is_never_taken_as_the_original(files: tuple[Path, Path]) -> None:
    """Sab-3: if the file is already broken and there is no copy, the scenario refuses to
    run act 3 rather than keep the broken bytes as the 'original'."""
    path, kept = files
    path.write_bytes(b"workflows: {}\n")
    with pytest.raises(stand.StandError), stand.workflows_broken(d15.BROKEN_YAML):
        pass
    assert path.read_bytes() == b"workflows: {}\n"
    assert not kept.exists()


@pytest.mark.parametrize("step", ["reset", "setup"])
def test_sab3_d15_reset_and_setup_restore_an_interrupted_run(
    files: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch, step: str
) -> None:
    """Sab-3: D15's reset() (and setup(), which the panel runs on picking the scenario)
    restore the file from the kept copy before anything else."""
    path, kept = files
    seen: list[bytes] = []
    monkeypatch.setattr(common, "reset_stand", lambda: seen.append(path.read_bytes()))
    monkeypatch.setattr(common, "ensure_seed", lambda: seen.append(path.read_bytes()))
    monkeypatch.setattr(stand, "heal_gateway", lambda: seen.append(b"heal"))
    monkeypatch.setattr(stand, "wait_app_sees", lambda data: None)
    monkeypatch.setattr(d15, "restore_limit", lambda: seen.append(b"limit"))
    interrupted(path, kept)
    getattr(d15, step)()
    assert seen == [b"heal", b"limit", ORIGINAL]
    assert not kept.exists()


class _ResetStopped(Exception):
    """Raised by the fake mock: the reset got past the release step."""


class _StoppingMock:
    def reset(self) -> None:
        raise _ResetStopped


def test_sab3_s10_shared_reset_restores_the_file_before_parsing_it(
    files: tuple[Path, Path], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Sab-3, spec.md §10 reset contract: the shared `make reset` (stand.reset, also the
    e2e reset) heals a D15 run that died while act 3 held the file broken: the original
    comes back from the kept copy before write_release parses the file, so the reset
    writes the baseline release instead of failing on the broken YAML."""
    path, kept = files
    interrupted(path, kept)
    monkeypatch.setattr(stand, "heal_gateway", lambda root=None: None)
    with pytest.raises(_ResetStopped):
        stand.reset(None, _StoppingMock(), root=tmp_path, phoenix=object())  # type: ignore[arg-type]
    assert path.read_bytes() == ORIGINAL
    assert not kept.exists()
    assert stand.read_release(tmp_path / stand.APP_RELEASE_FILE.name) == stand.DEFAULT_RELEASE


# --- acts against a fake stand ---------------------------------------------------------


class FakeMock:
    """The mock's control API as the acts use it; `calls` also records the fake gateway
    control installed by `install` (kill, heal), so the order of the two is visible."""

    def __init__(self) -> None:
        self.calls: list[tuple[str, dict]] = []
        self.requests = 0

    def reset(self) -> None:
        self.calls.append(("reset", {}))

    def set_mode(self, deployment: str, **mode: Any) -> None:
        self.calls.append((deployment, mode))

    def state(self) -> dict:
        primary = {"mode": "error", "status": 503, "model": "x", "requests": self.requests}
        return {"deployments": {"primary": primary}}

    def counters(self) -> dict:
        self.calls.append(("counters", {"requests": self.requests}))
        return {
            "primary": {"requests": self.requests, "injected": self.requests},
            "backup": {"requests": 0, "injected": 0},
        }


# A stand-in for the alpha key's value in a fake `.env.keys`; not shaped like a key.
ALPHA_VALUE = "alpha-value-for-unit-tests"


class FakeGateway:
    """The gateway's key API as act 7 and restore_limit use it (Smf-4): one alpha key row
    whose rpm limit /key/update changes in place; `calls` is shared with the mock's, so
    the order against the request and the mock is visible."""

    def __init__(self, calls: list[tuple[str, dict]], rpm_limit: int = 60) -> None:
        self.calls = calls
        self.row = {
            "token": stand.key_hash(ALPHA_VALUE),
            "key_alias": "alpha-app",
            "rpm_limit": rpm_limit,
        }
        self.fail_update: int | None = None

    def keys(self, *, alias: str | None = None) -> list[dict]:
        return [dict(self.row)] if alias == self.row["key_alias"] else []

    def key_update(self, token: str, **fields: Any) -> int:
        self.calls.append(("key_update", dict(fields)))
        if self.fail_update is not None and fields.get("rpm_limit") == self.fail_update:
            raise RuntimeError("injected in key_update")
        if token == self.row["token"]:
            self.row.update(fields)
        return 200


def install(monkeypatch: pytest.MonkeyPatch, post: Any) -> FakeMock:
    """A fake stand: the mock above, `post` as the app, the fake gateway key API (on
    `mock.gateway`), and no Docker: the gateway's kill and heal (Sab-6) are recorded on
    the mock's calls, its log lookup finds nothing."""
    mock = FakeMock()
    gateway = FakeGateway(mock.calls)
    mock.gateway = gateway  # type: ignore[attr-defined]

    @contextmanager
    def connect():
        yield SimpleNamespace(
            mock=mock, app_post=post, gateway=gateway, keys={"ALPHA_KEY": ALPHA_VALUE}
        )

    monkeypatch.setattr(common, "connect", connect)
    monkeypatch.setattr(d15, "_read_trace", lambda rid, n: {"trace_id": None, "spans": []})
    monkeypatch.setattr(stand, "kill_gateway", lambda: mock.calls.append(("kill", {})))
    monkeypatch.setattr(stand, "heal_gateway", lambda: mock.calls.append(("heal", {})) or 8.5)
    monkeypatch.setattr(stand, "gateway_ready", lambda: True)
    monkeypatch.setattr(
        stand,
        "wait_app_sees",
        lambda data: mock.calls.append(("sees", {"broken": data == d15.BROKEN_YAML})),
    )
    monkeypatch.setattr(
        d15, "_gateway_log", lambda rid: {"records": 0, "statuses": [], "waited_s": 0.0}
    )
    return mock


def test_sab3_d15_act3_restores_the_file_when_the_request_raises(
    files: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Sab-3: an exception in act 3's request (the app unreachable, an interrupt) leaves
    the file restored and no copy behind."""
    path, kept = files
    seen: list[bytes] = []

    def post(*_: Any, **__: Any) -> dict:
        seen.append(path.read_bytes())
        raise RuntimeError("app is down")

    install(monkeypatch, post)
    with pytest.raises(RuntimeError):
        d15.run_act(2, {})
    assert seen == [d15.BROKEN_YAML]
    assert path.read_bytes() == ORIGINAL
    assert not kept.exists()


def test_sab3_d15_act3_records_the_restore(
    files: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Sab-3: act 3 sends its request while the file is broken and records that the file
    is the original again afterwards."""
    path, _kept = files
    seen: list[bytes] = []

    def post(path_: str, body: dict, headers: dict) -> dict:
        seen.append(path.read_bytes())
        rid = headers["X-Request-ID"]
        error = {"type": "workflow_config_error", "request_id": rid}
        return {"status": 500, "request_id_header": rid, "body": {"error": error}}

    install(monkeypatch, post)
    state: dict = {}
    d15.run_act(2, state)
    assert seen == [d15.BROKEN_YAML]
    assert state["app_failure"]["restored"] is True
    assert state["app_failure"]["mock"]["primary"]["requests"] == 0


def test_sab2_d15_act2_puts_the_mock_back_when_the_request_raises(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Sab-2: act 2 sets the primary to 503 for support-fast only, and puts it back in
    `ok` even when its request raises."""

    def post(*_: Any, **__: Any) -> dict:
        raise RuntimeError("app is down")

    mock = install(monkeypatch, post)
    with pytest.raises(RuntimeError):
        d15.run_act(1, {})
    assert ("primary", {"mode": "error", "status": 503, "model": "support-fast"}) in mock.calls
    assert mock.calls[-1] == ("primary", {"mode": "ok"})


def test_sab2_d15_every_act_sends_the_same_body_with_its_own_request_id(
    files: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Intent session2-ab-pairs, apple to apple: the four acts post one body to one path;
    only the X-Request-ID differs."""
    posts: list[tuple[str, dict, dict]] = []

    def post(path_: str, body: dict, headers: dict) -> dict:
        posts.append((path_, body, headers))
        rid = headers["X-Request-ID"]
        return {"status": 200, "request_id_header": rid, "body": {"request_id": rid}}

    install(monkeypatch, post)
    d15.run()
    assert len(posts) == len(d15.ACTS) == 7
    assert {p[0] for p in posts} == {"/analyze/workflow"}
    assert all(p[1] == posts[0][1] for p in posts)
    assert posts[0][1]["client"] == "alpha" and posts[0][1]["mode"] == "optimized"
    assert len({p[2]["X-Request-ID"] for p in posts}) == 7


def test_sab3_d15_act3_records_a_file_left_broken_as_not_restored(
    files: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Sab-3, invariant 3: `restored` is read from the file after the request, not
    assumed. If the restore did not happen, act 3 records False and `check` flags it."""
    path, _kept = files

    @contextmanager
    def broken_for_good(broken: bytes, *_: Any, **__: Any):
        path.write_bytes(broken)
        yield  # no restore

    def post(path_: str, body: dict, headers: dict) -> dict:
        rid = headers["X-Request-ID"]
        error = {"type": "workflow_config_error", "request_id": rid}
        return {"status": 500, "request_id_header": rid, "body": {"error": error}}

    install(monkeypatch, post)
    monkeypatch.setattr(stand, "workflows_broken", broken_for_good)
    state: dict = {}
    d15.run_act(2, state)
    assert state["app_failure"]["restored"] is False
    assert "restored" in {f.expectation for f in d15._check_app_failure(state["app_failure"])}


def test_sab2_d15_acts_differ_only_in_request_id_even_for_one_act(
    files: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Apple to apple, intent session2-ab-pairs: the recorded `sent` of every act is the
    body the app really received, so a body that changed in one act shows in the check."""
    seen: list[dict] = []

    def post(path_: str, body: dict, headers: dict) -> dict:
        seen.append(dict(body))
        rid = headers["X-Request-ID"]
        return {"status": 200, "request_id_header": rid, "body": {"request_id": rid}}

    install(monkeypatch, post)
    result = d15.run()
    assert [e["sent"]["body"] for e in (result[k] for k in d15.ACT_KEYS)] == seen
    assert all(b == seen[0] for b in seen)


# --- act 4: the gateway killed after forwarding (Sab-6) ---------------------------------


def _down_answer(rid: str) -> dict:
    error = {"type": "upstream_error", "upstream_status": None, "upstream_type": "connection_error"}
    return {
        "status": 502,
        "request_id_header": rid,
        "body": {"error": {**error, "request_id": rid}},
    }


def test_sab6_d15_act4_kills_the_gateway_only_after_the_mock_counted_the_request(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Sab-6: act 4 delays support-fast on the mock, sends the request, polls the mock's
    counter and kills the gateway only once it shows the request (not on a timer); the
    app's answer comes after the kill; then the counters are read, the gateway healed
    and the mock reset, in that order; the result records the delay, the kill, the
    timings and the gateway back."""
    killed = threading.Event()
    mock: FakeMock

    def post(path_: str, body: dict, headers: dict) -> dict:
        time.sleep(0.1)
        mock.calls.append(("arrived", {}))
        mock.requests = 1  # the mock counts the request, then holds it
        assert killed.wait(5), "the gateway was never killed"
        return _down_answer(headers["X-Request-ID"])

    mock = install(monkeypatch, post)
    monkeypatch.setattr(
        stand, "kill_gateway", lambda: (mock.calls.append(("kill", {})), killed.set())
    )
    state: dict = {}
    d15.run_act(3, state)
    names = [name for name, _ in mock.calls]
    assert ("primary", {"mode": "latency", "latency_ms": 4000, "model": "support-fast"}) in (
        mock.calls
    )
    assert names.index("arrived") < names.index("kill") < names.index("counters")
    assert names[-3:] == ["counters", "heal", "reset"]
    entry = state["gateway_down"]
    assert (entry["killed"], entry["kill_missed"]) == (True, False)
    timing = entry["timing"]
    assert timing["arrived_ms"] >= 100 and timing["kill_ms"] >= timing["arrived_ms"]
    assert timing["answered_ms"] >= timing["kill_ms"]
    assert entry["mock"]["primary"] == {"requests": 1, "injected": 1}
    assert entry["gateway"] == {"ready_s": 8.5, "restarted": True, "ready": True}
    assert entry["timing"]["in_window"] is True
    assert entry["gateway_log"]["records"] == 0


def test_sab6_d15_act4_no_kill_when_the_request_never_reached_the_mock(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Sab-6, invariant 3: a request that ends before the mock counted it is not followed
    by a kill; the act records killed False, still heals and resets, and the check flags
    it."""

    def post(path_: str, body: dict, headers: dict) -> dict:
        rid = headers["X-Request-ID"]
        return {"status": 200, "request_id_header": rid, "body": {"request_id": rid}}

    mock = install(monkeypatch, post)
    state: dict = {}
    d15.run_act(3, state)
    names = [name for name, _ in mock.calls]
    assert "kill" not in names and names[-2:] == ["heal", "reset"]
    entry = state["gateway_down"]
    assert entry["killed"] is False and entry["timing"]["kill_ms"] is None
    assert "gateway_down" in {f.expectation for f in d15._check_gateway_down(entry)}


def test_sab3_d15_act3_sends_only_once_the_app_reads_the_broken_file_and_waits_back(
    files: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Sab-3: Docker Desktop serves an in-place write to the container late (stand.
    wait_app_sees), so act 3 sends its request only once the app reads the broken
    bytes, and after the restore waits until the app reads the file on disk again."""
    mock: FakeMock

    def post(path_: str, body: dict, headers: dict) -> dict:
        mock.calls.append(("post", {}))
        rid = headers["X-Request-ID"]
        error = {"type": "workflow_config_error", "request_id": rid}
        return {"status": 500, "request_id_header": rid, "body": {"error": error}}

    mock = install(monkeypatch, post)
    d15.run_act(2, {})
    seen = [(n, a) for n, a in mock.calls if n in ("sees", "post")]
    assert seen == [("sees", {"broken": True}), ("post", {}), ("sees", {"broken": False})]


def test_sab6_d15_act4_starts_only_from_a_valid_file_the_app_reads(
    files: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Sab-6: act 4 first checks the workflow file on disk is a valid configuration and
    that the app reads exactly it; a file left broken, or an app still reading other
    bytes, stops the act before the mock is touched, the request sent or the gateway
    killed, so act 3's failure cannot leak into act 4's answer."""
    path, _kept = files
    posts: list[str] = []

    def post(path_: str, body: dict, headers: dict) -> dict:
        posts.append(path_)
        return _down_answer(headers["X-Request-ID"])

    mock = install(monkeypatch, post)
    path.write_bytes(d15.BROKEN_YAML)
    with pytest.raises(stand.StandError, match="невалидный YAML"):
        d15.run_act(3, {})
    path.write_bytes(ORIGINAL)

    def stale(data: bytes) -> None:
        mock.calls.append(("sees", {"broken": data == d15.BROKEN_YAML}))
        raise stand.StandError("the app still reads other bytes")

    monkeypatch.setattr(stand, "wait_app_sees", stale)
    with pytest.raises(stand.StandError, match="other bytes"):
        d15.run_act(3, {})
    assert posts == []
    names = [n for n, _ in mock.calls]
    assert "sees" in names and not {"primary", "kill"} & set(names)


class _Digests:
    """A fake `docker compose exec app sha256sum`: the digests it reads in turn."""

    def __init__(self, *digests: str | None) -> None:
        self.digests, self.commands, self.timeouts = list(digests), [], []

    def compose(self, *args: str, root: Any = None, timeout: float | None = None) -> Any:
        self.commands.append(args)
        self.timeouts.append(timeout)
        digest = self.digests.pop(0) if len(self.digests) > 1 else self.digests[0]
        out = f"{digest}  {stand.APP_WORKFLOWS_MOUNT}\n" if digest else ""
        return SimpleNamespace(returncode=0 if digest else 1, stdout=out, stderr="")


def test_sab3_wait_app_sees_polls_past_a_stale_view_and_gives_up(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Sab-3, Sab-6: what Docker Desktop served the app right after a restore (observed:
    the new bytes cut to the old length, an empty file) is polled past until the app
    reads exactly the written bytes; bytes that never arrive are a StandError."""
    import hashlib

    want = hashlib.sha256(ORIGINAL).hexdigest()
    cut = hashlib.sha256(ORIGINAL[: len(d15.BROKEN_YAML)]).hexdigest()
    empty = hashlib.sha256(b"").hexdigest()
    fake = _Digests(cut, empty, None, want)
    monkeypatch.setattr(stand, "_compose", fake.compose)
    monkeypatch.setattr(stand.time, "sleep", lambda _s: None)
    stand.wait_app_sees(ORIGINAL)
    assert len(fake.commands) == 4
    assert fake.commands[0] == ("exec", "-T", "app", "sha256sum", stand.APP_WORKFLOWS_MOUNT)

    # Each exec gets at most the time left (Sab-7): a hung one cannot block the run.
    assert all(t is not None and 0 < t <= stand.APP_SEES_S for t in fake.timeouts)

    never = _Digests(cut)
    monkeypatch.setattr(stand, "_compose", never.compose)
    with pytest.raises(stand.StandError, match="всё ещё читает"):
        stand.wait_app_sees(ORIGINAL, timeout=0.01)


def test_sab7_a_hung_docker_compose_exec_is_a_stand_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Sab-7: `docker compose` run with a timeout that runs past it is killed by
    subprocess and reported as a StandError in Russian (D13), not a hang; the app's view
    of the workflow file is read with such a timeout."""
    import subprocess

    seen: list[float | None] = []

    def hung(command: list[str], **kwargs: Any) -> Any:
        seen.append(kwargs.get("timeout"))
        raise subprocess.TimeoutExpired(command, kwargs.get("timeout") or 0)

    monkeypatch.setattr(stand.subprocess, "run", hung)
    with pytest.raises(stand.StandError, match="не завершилась за 0.5 с"):
        stand.app_workflows_digest(timeout=0.5)
    with pytest.raises(stand.StandError, match="не завершилась"):
        stand.wait_app_sees(ORIGINAL, timeout=2.0)
    assert seen[0] == 0.5 and seen[1] is not None and 0 < seen[1] <= 2.0


@pytest.mark.parametrize("fails", ["wait", "heal"])
def test_sab7_d15_setup_heals_the_gateway_and_resets_the_mock_when_healing_fails(
    files: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch, fails: str
) -> None:
    """Sab-7, Sab-6: when D15's setup (and reset) restores a file an interrupted run left
    broken and the app's view of it never arrives, the gateway is still healed and the
    mock reset before the error goes on; a failing gateway start also resets the mock."""
    path, kept = files
    interrupted(path, kept)
    mock = install(monkeypatch, lambda *_a, **_k: {})

    def wait(data: bytes) -> None:
        mock.calls.append(("sees", {}))
        if fails == "wait":
            raise stand.StandError("приложение всё ещё читает другой файл")

    def heal() -> None:
        mock.calls.append(("heal", {}))
        if fails == "heal":
            raise stand.StandError("шлюз не готов")

    monkeypatch.setattr(stand, "wait_app_sees", wait)
    monkeypatch.setattr(stand, "heal_gateway", heal)
    for step in (d15.setup, d15.reset):
        interrupted(path, kept)
        mock.calls.clear()
        with pytest.raises(stand.StandError):
            step()
        assert [n for n, _ in mock.calls] == ["sees", "heal", "reset"]
        assert path.read_bytes() == ORIGINAL


class _SlowStateMock(FakeMock):
    """A mock whose counter read is slow once it shows the request: by the time the
    poll returns, the app has already answered."""

    def __init__(self) -> None:
        super().__init__()
        self.polled = threading.Event()

    def state(self) -> dict:
        if self.requests >= 1:
            self.polled.set()
            time.sleep(0.3)
        return super().state()


def test_sab6_d15_act4_no_kill_when_the_answer_came_during_the_poll(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Sab-6, §8.1: the request is looked at again after the mock's poll; one already
    answered (here a 200 that came while the counter read was slow) is not followed by
    a kill: the act records the miss from what it saw, still heals and resets, and the
    check flags it."""
    slow = _SlowStateMock()

    def post(path_: str, body: dict, headers: dict) -> dict:
        slow.requests = 1
        assert slow.polled.wait(5), "the mock was never polled"
        rid = headers["X-Request-ID"]
        return {"status": 200, "request_id_header": rid, "body": {"request_id": rid}}

    fake = install(monkeypatch, post)
    slow.calls = fake.calls
    monkeypatch.setattr(stand, "kill_gateway", lambda: slow.calls.append(("kill", {})))
    monkeypatch.setattr(stand, "heal_gateway", lambda: slow.calls.append(("heal", {})) or None)

    @contextmanager
    def connect():
        yield SimpleNamespace(mock=slow, app_post=post)

    monkeypatch.setattr(common, "connect", connect)
    state: dict = {}
    d15.run_act(3, state)
    names = [name for name, _ in slow.calls]
    assert "kill" not in names and names[-2:] == ["heal", "reset"]
    entry = state["gateway_down"]
    assert (entry["killed"], entry["kill_missed"]) == (False, True)
    assert entry["timing"]["arrived_ms"] is not None and entry["timing"]["kill_ms"] is None
    assert "gateway_down" in {f.expectation for f in d15._check_gateway_down(entry)}
    assert "kill не запускали" in " ".join(d15.report(state))


@pytest.mark.parametrize("where", ["kill", "request", "heal"])
def test_sab6_d15_act4_heals_the_gateway_and_resets_the_mock_on_an_exception(
    monkeypatch: pytest.MonkeyPatch, where: str
) -> None:
    """Sab-6: an exception in the kill, in the request after the kill, or in the restart
    itself propagates, and the act has still tried to start the gateway and has reset
    the mock (its delay gone)."""
    mock: FakeMock

    def post(path_: str, body: dict, headers: dict) -> dict:
        mock.requests = 1
        time.sleep(0.2)
        if where == "request":
            raise RuntimeError("injected in the request")
        return _down_answer(headers["X-Request-ID"])

    mock = install(monkeypatch, post)

    def kill() -> None:
        mock.calls.append(("kill", {}))
        if where == "kill":
            raise RuntimeError("injected in the kill")

    def heal() -> float:
        mock.calls.append(("heal", {}))
        if where == "heal":
            raise RuntimeError("injected in the heal")
        return 8.5

    monkeypatch.setattr(stand, "kill_gateway", kill)
    monkeypatch.setattr(stand, "heal_gateway", heal)
    with pytest.raises(RuntimeError, match="injected"):
        d15.run_act(3, {})
    names = [name for name, _ in mock.calls]
    assert "kill" in names
    assert names[-2:] == ["heal", "reset"]


@pytest.fixture
def env_file(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """A `.env` for heal_gateway, so the unit tests do not depend on the checkout's."""
    path = tmp_path / ".env"
    path.write_text("LITELLM_PORT=4000\n", encoding="utf-8")
    monkeypatch.setattr(stand, "ENV_FILE", path)
    return path


class _Compose:
    """A fake `docker compose` for the gateway service: records the commands and moves
    the container's state; `ready_after` polls of readiness fail before it answers."""

    def __init__(self, state: str, ready_after: int) -> None:
        self.state, self.ready_after, self.commands, self.polls = state, ready_after, [], 0

    def compose(self, *args: str, root: Any = None) -> SimpleNamespace:
        self.commands.append(args)
        self.state = {"start": "running/healthy", "unpause": "running/healthy"}.get(
            args[0], self.state
        )
        return SimpleNamespace(returncode=0, stderr="")

    def ready(self) -> bool:
        self.polls += 1
        return self.state.startswith("running") and self.polls > self.ready_after


@pytest.mark.parametrize(
    ("state", "commands"),
    [
        ("running/healthy", []),
        ("exited/no healthcheck", [("start", "litellm")]),
        ("paused/healthy", [("unpause", "litellm")]),
    ],
)
@pytest.mark.usefixtures("env_file")
def test_sab6_heal_gateway_starts_a_stopped_gateway_and_waits_for_readiness(
    monkeypatch: pytest.MonkeyPatch, state: str, commands: list
) -> None:
    """Sab-6: heal_gateway leaves a running, ready gateway alone (None), unpauses a
    frozen one, and starts a killed one, then polls /health/readiness until it answers
    and returns the seconds it took."""
    fake = _Compose(state, ready_after=0)
    monkeypatch.setattr(stand, "_compose", fake.compose)
    monkeypatch.setattr(
        stand,
        "compose_health",
        lambda root=None: {"litellm": fake.state, "postgres": "running/healthy"},
    )
    monkeypatch.setattr(stand, "gateway_ready", fake.ready)
    monkeypatch.setattr(stand.time, "sleep", lambda _s: None)
    took = stand.heal_gateway()
    assert fake.commands == commands
    assert (took is None) == (state != "exited/no healthcheck")


@pytest.mark.usefixtures("env_file")
def test_sab6_heal_gateway_polls_until_ready_and_gives_up_after_the_timeout(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Sab-6: a started gateway is polled until ready (not a fixed sleep); one that never
    gets ready within the timeout is a StandError, not a silent pass."""
    fake = _Compose("exited/no healthcheck", ready_after=3)
    monkeypatch.setattr(stand, "_compose", fake.compose)
    monkeypatch.setattr(
        stand,
        "compose_health",
        lambda root=None: {"litellm": fake.state, "postgres": "running/healthy"},
    )
    monkeypatch.setattr(stand, "gateway_ready", fake.ready)
    monkeypatch.setattr(stand.time, "sleep", lambda _s: None)
    assert isinstance(stand.heal_gateway(), float)
    assert fake.polls == 4

    never = _Compose("exited/no healthcheck", ready_after=10**9)
    monkeypatch.setattr(stand, "_compose", never.compose)
    monkeypatch.setattr(
        stand,
        "compose_health",
        lambda root=None: {"litellm": never.state, "postgres": "running/healthy"},
    )
    monkeypatch.setattr(stand, "gateway_ready", never.ready)
    with pytest.raises(stand.StandError, match="not ready"):
        stand.heal_gateway(timeout=0.01)


class _OrderMock:
    def __init__(self, seen: list[str]) -> None:
        self.seen = seen

    def reset(self) -> None:
        self.seen.append("mock reset")
        raise _ResetStopped


def test_sab6_s10_shared_reset_heals_the_gateway_before_anything_else(
    files: tuple[Path, Path], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Sab-6, spec.md §10 reset contract: the shared `make reset` (stand.reset, also the
    e2e reset) first restores the workflow file, then starts a gateway an interrupted D15
    act 4 left stopped (or unpauses one D04 left paused) and waits for it, and only then
    writes the release and resets the mock; the root it heals is the reset's own."""
    path, kept = files
    interrupted(path, kept)
    seen: list[str] = []

    def heal(root: Path | None = None) -> None:
        seen.append(f"heal {root}")
        assert path.read_bytes() == ORIGINAL  # the file came back first

    real_write = stand.write_release

    def write(*args: Any, **kwargs: Any) -> None:
        seen.append("release")
        real_write(*args, **kwargs)

    monkeypatch.setattr(stand, "heal_gateway", heal)
    monkeypatch.setattr(stand, "write_release", write)
    with pytest.raises(_ResetStopped):
        stand.reset(None, _OrderMock(seen), root=tmp_path, phoenix=object())  # type: ignore[arg-type]
    assert seen == [f"heal {tmp_path}", "release", "mock reset"]


@pytest.mark.parametrize(
    "states",
    [{}, {"litellm": "exited/no healthcheck", "postgres": "exited/no healthcheck"}],
)
@pytest.mark.usefixtures("env_file")
def test_sab6_heal_gateway_leaves_a_stand_that_is_down_to_make_up(
    monkeypatch: pytest.MonkeyPatch, states: dict
) -> None:
    """Sab-6: with no gateway container, or with its database down (`make down`), there
    is nothing to heal: no command is run and the stand guard reports the stand down."""
    fake = _Compose(states.get("litellm", ""), ready_after=0)
    monkeypatch.setattr(stand, "_compose", fake.compose)
    monkeypatch.setattr(stand, "compose_health", lambda root=None: dict(states))
    monkeypatch.setattr(stand, "gateway_ready", lambda: False)
    assert stand.heal_gateway() is None
    assert fake.commands == []


def test_sab6_s10_heal_gateway_does_nothing_without_a_stand(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Sab-6, spec.md §10: with no `.env`, or with `docker compose ps` failing (Docker
    down), heal_gateway runs nothing and returns None; the stand guard after it speaks."""
    fake = _Compose("exited/no healthcheck", ready_after=0)
    monkeypatch.setattr(stand, "_compose", fake.compose)
    monkeypatch.setattr(stand, "gateway_ready", lambda: False)
    asked: list[str] = []

    def ps_fails(root: Any = None) -> dict:
        asked.append("ps")
        raise stand.StandError("docker compose ps failed: Cannot connect to the Docker daemon")

    monkeypatch.setattr(stand, "compose_health", ps_fails)
    monkeypatch.setattr(stand, "ENV_FILE", tmp_path / "missing.env")
    assert stand.heal_gateway() is None
    assert (fake.commands, asked) == ([], [])

    env = tmp_path / ".env"
    env.write_text("LITELLM_PORT=4000\n", encoding="utf-8")
    monkeypatch.setattr(stand, "ENV_FILE", env)
    assert stand.heal_gateway() is None
    assert fake.commands == []
    assert asked == ["ps"]


def test_sab6_make_reset_heals_the_gateway_before_its_stand_guard() -> None:
    """Sab-6, spec.md §10: `make reset` starts a stopped gateway before the stand guard
    (which would refuse a stopped gateway), then resets."""
    makefile = (stand.ROOT / "Makefile").read_text(encoding="utf-8")
    recipe = makefile.split("\nreset:", 1)[1].split("\n\n", 1)[0]
    steps = [line.strip() for line in recipe.splitlines()[1:]]
    assert steps == [
        "@$(STAND) heal-gateway",
        "@uv run python tests/_stand.py",
        "@$(STAND) reset",
    ]


def test_sab6_d15_gateway_log_lookup_is_the_alpha_keys_rows_of_this_request(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Sab-6: the spend-log lookup asks the gateway for the alpha key's rows (by its hash,
    not all keys), keeps only rows carrying this request's ID, polls while none is found
    (the gateway writes in batches), and reports the count, statuses and wait."""
    asked: list[dict] = []
    answers = [
        [],
        [{"status": "success", "metadata": {"requester_metadata": {"request_id": "other"}}}],
        [
            {"status": "failure", "metadata": {"requester_metadata": {"request_id": "rid"}}},
            {"status": "success", "metadata": {"requester_metadata": {"request_id": "other"}}},
        ],
    ]

    class Client:
        def spend_logs(self, **params: str) -> list:
            asked.append(params)
            return answers[min(len(asked), len(answers)) - 1]

        def close(self) -> None:
            pass

    monkeypatch.setattr(stand, "connect", lambda: (Client(), Client()))
    monkeypatch.setattr(stand, "read_env_file", lambda path: {"ALPHA_KEY": "sk-alpha"})
    monkeypatch.setattr(
        stand, "KEYS_BY_ALIAS", {"alpha-app": SimpleNamespace(env_name="ALPHA_KEY")}
    )
    monkeypatch.setattr(stand, "key_hash", lambda key: f"hash-of-{key}")
    monkeypatch.setattr(common.time, "sleep", lambda _s: None)
    out = d15._gateway_log("rid")
    assert out["records"] == 1 and out["statuses"] == ["failure"]
    assert len(asked) == 3 and all(p == {"api_key": "hash-of-sk-alpha"} for p in asked)


def test_sab6_heal_gateway_command_for_make_reset(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Sab-6, spec.md §10: `python -m scenarios.stand heal-gateway` (run by `make reset`
    before the stand guard) exits 0 and says so when it started the gateway, exits 0
    silently when there was nothing to do, and exits 1 with the reason when the gateway
    does not get ready."""
    monkeypatch.setattr(stand, "heal_gateway", lambda: 8.5)
    assert stand.main(["heal-gateway"]) == 0
    assert "started, ready after 8.5 s" in capsys.readouterr().out
    monkeypatch.setattr(stand, "heal_gateway", lambda: None)
    assert stand.main(["heal-gateway"]) == 0
    assert capsys.readouterr().out == ""

    def never() -> float:
        raise stand.StandError("the gateway is not ready 90 s after start")

    monkeypatch.setattr(stand, "heal_gateway", never)
    assert stand.main(["heal-gateway"]) == 1
    assert "not ready" in capsys.readouterr().err


# --- acts 5-7 against the fake stand (intent d15-more-failures) --------------------------


def _answer(rid: str, status: int, **error: Any) -> dict:
    body = {"error": {**error, "request_id": rid}} if error else {"request_id": rid}
    return {"status": status, "request_id_header": rid, "body": body}


@pytest.mark.parametrize("raises", [False, True])
def test_smf2_d15_act5_kills_before_the_request_and_heals_after(
    monkeypatch: pytest.MonkeyPatch, raises: bool
) -> None:
    """Smf-2: act 5 kills the gateway before its request and checks readiness; the
    request goes out with the gateway down; the counters are read, then the gateway is
    healed and the mock reset, also when the request raises."""
    down = {"killed": False}
    mock: FakeMock

    def post(path_: str, body: dict, headers: dict) -> dict:
        mock.calls.append(("post", {"gateway_down": down["killed"]}))
        if raises:
            raise RuntimeError("injected in the request")
        rid = headers["X-Request-ID"]
        return _answer(rid, 502, type="upstream_error", upstream_type="connection_error")

    mock = install(monkeypatch, post)
    monkeypatch.setattr(
        stand, "kill_gateway", lambda: (mock.calls.append(("kill", {})), down.update(killed=True))
    )
    monkeypatch.setattr(stand, "gateway_ready", lambda: not down["killed"])

    def heal() -> float:
        mock.calls.append(("heal", {}))
        down["killed"] = False
        return 8.5

    monkeypatch.setattr(stand, "heal_gateway", heal)
    state: dict = {}
    if raises:
        with pytest.raises(RuntimeError, match="injected"):
            d15.run_act(4, state)
    else:
        d15.run_act(4, state)
    names = [n for n, _ in mock.calls]
    assert names.index("kill") < names.index("post")
    assert ("post", {"gateway_down": True}) in mock.calls
    assert names[-2:] == ["heal", "reset"]
    if not raises:
        assert names[-3:] == ["counters", "heal", "reset"]
        entry = state["gateway_gone"]
        assert (entry["killed"], entry["down"]) == (True, True)
        assert entry["gateway"] == {"ready_s": 8.5, "restarted": True, "ready": True}
        assert entry["mock"]["primary"]["requests"] == 0


@pytest.mark.parametrize("raises", [False, True])
def test_smf3_d15_act6_sets_malformed_on_support_fast_and_resets_the_mock(
    monkeypatch: pytest.MonkeyPatch, raises: bool
) -> None:
    """Smf-3: act 6 puts the primary in `malformed` for support-fast only, sends the same
    request, reads the counters, and resets the mock, also when the request raises."""
    mock: FakeMock

    def post(path_: str, body: dict, headers: dict) -> dict:
        mock.calls.append(("post", {}))
        if raises:
            raise RuntimeError("injected in the request")
        mock.requests = 1
        rid = headers["X-Request-ID"]
        return _answer(
            rid, 502, type="upstream_error", upstream_status=200, upstream_type="bad_output"
        )

    mock = install(monkeypatch, post)
    state: dict = {}
    if raises:
        with pytest.raises(RuntimeError, match="injected"):
            d15.run_act(5, state)
    else:
        d15.run_act(5, state)
    assert ("primary", {"mode": "malformed", "model": "support-fast"}) in mock.calls
    names = [n for n, _ in mock.calls]
    assert names.index("primary") < names.index("post")
    assert names[-1] == "reset"
    if not raises:
        assert names[-2:] == ["counters", "reset"]
        assert state["garbage"]["mock"]["primary"]["requests"] == 1


@pytest.mark.parametrize("raises", [False, True])
def test_smf4_d15_act7_lowers_the_limit_in_place_and_restores_it_in_finally(
    monkeypatch: pytest.MonkeyPatch, raises: bool
) -> None:
    """Smf-4: act 7 lowers the alpha key's rpm limit with /key/update before its request
    and sets it back to the seed value after it, also when the request raises; the key
    is the same one (the token never changes, no reissue)."""
    mock: FakeMock

    def post(path_: str, body: dict, headers: dict) -> dict:
        mock.calls.append(("post", {"rpm_limit": mock.gateway.row["rpm_limit"]}))
        if raises:
            raise RuntimeError("injected in the request")
        rid = headers["X-Request-ID"]
        return _answer(
            rid, 502, type="upstream_error", upstream_status=429, upstream_type="throttling_error"
        )

    mock = install(monkeypatch, post)
    token = mock.gateway.row["token"]
    state: dict = {}
    if raises:
        with pytest.raises(RuntimeError, match="injected"):
            d15.run_act(6, state)
    else:
        d15.run_act(6, state)
    updates = [(n, a) for n, a in mock.calls if n in ("key_update", "post")]
    assert updates == [
        ("key_update", {"rpm_limit": 0}),
        ("post", {"rpm_limit": 0}),
        ("key_update", {"rpm_limit": 60}),
    ]
    assert mock.gateway.row["rpm_limit"] == 60 and mock.gateway.row["token"] == token
    if not raises:
        entry = state["limit"]
        assert entry["set"] == {"rpm_limit": 0, "status": 200}
        assert entry["key_lowered"] == {"rows": 1, "rpm_limit": 0, "same_key": True}
        assert entry["key_after"] == {"rows": 1, "rpm_limit": 60, "same_key": True, "status": 200}


def test_smf4_d15_act7_records_neither_the_key_nor_its_hash(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Smf-4, invariant 1: act 7's recorded entry, its report and its frames hold neither
    the key's value nor its hash, even when a gateway span's text names the hash."""
    import json

    def post(path_: str, body: dict, headers: dict) -> dict:
        rid = headers["X-Request-ID"]
        return _answer(
            rid, 502, type="upstream_error", upstream_status=429, upstream_type="throttling_error"
        )

    mock = install(monkeypatch, post)
    token = mock.gateway.row["token"]
    leaking = {
        "name": "litellm_request",
        "status_code": "ERROR",
        "status_message": f"Rate limit exceeded for key {token}; also sk-{ALPHA_VALUE}",
        "attributes": {"error.type": f"ProxyRateLimitError {token}"},
        "start_time": "2026-11-24T10:00:00+00:00",
        "end_time": "2026-11-24T10:00:00.010000+00:00",
    }
    monkeypatch.setattr(
        d15,
        "_read_trace",
        lambda rid, n: {
            "trace_id": "t",
            "trace_url": None,
            "spans": [d15._span_view(4, leaking)],
        },
    )
    state: dict = {}
    d15.run_act(6, state)
    act = common.act_result(d15.ACTS, 6, state)
    texts = [
        json.dumps(state, ensure_ascii=False),
        "\n".join(d15.report({**state, **{k: {} for k in d15.ACT_KEYS if k not in state}})),
        json.dumps(d15.frames(act), ensure_ascii=False, default=str),
    ]
    for text in texts:
        assert token not in text and ALPHA_VALUE not in text
    span = state["limit"]["spans"][0]
    assert span["message"] == d15.HIDDEN and span["error_type"] == d15.HIDDEN


def test_smf4_safe_keeps_plain_text_and_hides_a_key_or_a_hash() -> None:
    """Smf-4, invariant 1: a span's text is kept as is unless it holds a virtual key or a
    64-hex hash; empty text is None."""
    assert d15._safe(None) is None and d15._safe("") is None
    assert d15._safe("upstream_error bad_output") == "upstream_error bad_output"
    assert d15._safe("ProxyRateLimitError") == "ProxyRateLimitError"
    assert d15._safe("key " + "a1" * 32) == d15.HIDDEN
    assert d15._safe("Bearer sk-abcdefgh12") == d15.HIDDEN
    assert d15._safe("trace " + "a1" * 16) == "trace " + "a1" * 16  # a trace id stays


@pytest.fixture
def keys_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """A `.env` present for restore_limit, so the unit tests do not read the checkout's."""
    path = tmp_path / ".env"
    path.write_text("LITELLM_PORT=4000\n", encoding="utf-8")
    monkeypatch.setattr(stand, "ENV_FILE", path)
    return path


@pytest.mark.usefixtures("keys_env")
@pytest.mark.parametrize(
    ("rpm", "token_matches", "restored", "updates"),
    [(0, True, True, [{"rpm_limit": 60}]), (60, True, False, []), (0, False, False, [])],
)
def test_smf4_restore_limit_puts_a_lowered_limit_back_in_place(
    monkeypatch: pytest.MonkeyPatch, rpm: int, token_matches: bool, restored: bool, updates: list
) -> None:
    """Smf-4: restore_limit sets a lowered rpm limit back to the seed value with
    /key/update on the same token; a limit already at the seed value, or a key that is
    not the one in .env.keys (left to seed), is not touched."""
    mock = install(monkeypatch, lambda *_a, **_k: {})
    mock.gateway.row["rpm_limit"] = rpm
    token = mock.gateway.row["token"]
    if not token_matches:
        mock.gateway.row["token"] = stand.key_hash("another value")
    assert d15.restore_limit() is restored
    assert [a for n, a in mock.calls if n == "key_update"] == updates
    if token_matches:
        assert mock.gateway.row["token"] == token
        assert mock.gateway.row["rpm_limit"] == 60


def test_smf4_restore_limit_does_nothing_without_a_stand(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Smf-4, spec.md §10: with no `.env` restore_limit connects to nothing; with the
    gateway unreachable it returns False and the stand guard after it speaks."""
    import httpx

    asked: list[str] = []

    @contextmanager
    def connect():
        asked.append("connect")
        raise httpx.ConnectError("refused")
        yield

    monkeypatch.setattr(common, "connect", connect)
    monkeypatch.setattr(stand, "ENV_FILE", tmp_path / "missing.env")
    assert d15.restore_limit() is False and asked == []
    env = tmp_path / ".env"
    env.write_text("LITELLM_PORT=4000\n", encoding="utf-8")
    monkeypatch.setattr(stand, "ENV_FILE", env)
    assert d15.restore_limit() is False and asked == ["connect"]


@pytest.mark.usefixtures("keys_env")
@pytest.mark.parametrize("step", ["setup", "reset"])
def test_smf4_d15_setup_and_reset_restore_a_limit_left_by_an_interrupted_act7(
    files: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch, step: str
) -> None:
    """Smf-4: an act 7 interrupted between lowering and restoring (its restore raised)
    leaves rpm_limit 0; D15's setup and reset put it back to 60 via /key/update on the
    same token before seeding or resetting, so the key is never reissued."""

    def post(path_: str, body: dict, headers: dict) -> dict:
        return _answer(headers["X-Request-ID"], 502, type="upstream_error", upstream_status=429)

    mock = install(monkeypatch, post)
    token = mock.gateway.row["token"]
    mock.gateway.fail_update = 60
    with pytest.raises(RuntimeError, match="injected in key_update"):
        d15.run_act(6, {})
    assert mock.gateway.row["rpm_limit"] == 0
    mock.gateway.fail_update = None
    seeded: list[int] = []
    monkeypatch.setattr(stand, "heal_gateway", lambda: None)
    monkeypatch.setattr(common, "ensure_seed", lambda: seeded.append(mock.gateway.row["rpm_limit"]))
    monkeypatch.setattr(common, "reset_stand", lambda: seeded.append(mock.gateway.row["rpm_limit"]))
    getattr(d15, step)()
    assert seeded == [60]
    assert mock.gateway.row == {"token": token, "key_alias": "alpha-app", "rpm_limit": 60}


# --- review fixes: restores that fail (intent d15-more-failures, Smf-4) -----------------


def test_smf4_d15_act7_keeps_the_request_error_when_the_restore_fails_too(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Smf-4: when act 7's request raises and its restore then fails as well, the
    request's error is the one that goes on (setup and reset put the limit back later)."""

    def post(*_: Any, **__: Any) -> dict:
        raise RuntimeError("injected in the request")

    mock = install(monkeypatch, post)
    mock.gateway.fail_update = 60
    with pytest.raises(RuntimeError, match="injected in the request"):
        d15.run_act(6, {})
    assert [a for n, a in mock.calls if n == "key_update"] == [{"rpm_limit": 0}, {"rpm_limit": 60}]


class RequestBroke(Exception):
    """The act 7 request's own failure, a type nothing else in the act raises."""


@pytest.mark.usefixtures("keys_env")
def test_smf4_d15_act7_request_error_carries_a_note_that_the_limit_is_not_back(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Smf-4, invariant 1: when act 7's request raises and the restore's /key/update
    fails too, the request's error goes on with its own type, and carries one fixed note
    that the alpha-app limit is not back (make reset), naming neither the key, its hash
    nor the restore's message."""

    def post(*_: Any, **__: Any) -> dict:
        raise RequestBroke("injected in the request")

    mock = install(monkeypatch, post)
    mock.gateway.fail_update = 60
    with pytest.raises(RequestBroke) as caught:
        d15.run_act(6, {})
    notes = common.error_notes(caught.value)
    assert notes == ["лимит ключа alpha-app НЕ возвращён: RuntimeError; make reset"]
    for secret in (ALPHA_VALUE, stand.key_hash(ALPHA_VALUE), mock.gateway.row["token"]):
        assert secret not in notes[0]
    assert "injected in key_update" not in notes[0]


@pytest.mark.usefixtures("keys_env")
def test_smf4_restore_limit_reads_the_limit_back_before_it_reports_success(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Smf-4: a /key/update that answers 200 but leaves the limit lowered is not a
    success: restore_limit reads the key back and raises a StandError naming the limit."""
    mock = install(monkeypatch, lambda *_a, **_k: {})
    mock.gateway.row["rpm_limit"] = 0
    monkeypatch.setattr(mock.gateway, "key_update", lambda token, **fields: 200)
    with pytest.raises(stand.StandError, match="rpm_limit 0"):
        d15.restore_limit()


@pytest.mark.usefixtures("keys_env")
@pytest.mark.parametrize("reissued", [True, False])
def test_smf4_d15_reset_still_resets_when_the_limit_cannot_be_put_back(
    files: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch, reissued: bool
) -> None:
    """Smf-4: when /key/update keeps failing, D15's reset() still reaches the shared
    reset (which reissues the demo keys with their seed limits); the restore's error goes
    on only if the alpha key is still wrong after it. setup() raises it at once."""
    mock = install(monkeypatch, lambda *_a, **_k: {})
    mock.gateway.row["rpm_limit"] = 0
    mock.gateway.fail_update = 60
    monkeypatch.setattr(stand, "heal_gateway", lambda: None)
    done: list[str] = []

    def reset_stand() -> None:
        done.append("reset_stand")
        if reissued:
            mock.gateway.row["rpm_limit"] = 60

    monkeypatch.setattr(common, "reset_stand", reset_stand)
    if reissued:
        d15.reset()
    else:
        with pytest.raises(RuntimeError, match="injected in key_update"):
            d15.reset()
    assert done == ["reset_stand"]
    monkeypatch.setattr(common, "ensure_seed", lambda: done.append("seed"))
    mock.gateway.row["rpm_limit"] = 0
    with pytest.raises(RuntimeError, match="injected in key_update"):
        d15.setup()
    assert "seed" not in done


@pytest.mark.parametrize("k", [3, 4])
def test_smf2_d15_acts_4_5_keep_the_body_error_when_the_heal_fails(
    monkeypatch: pytest.MonkeyPatch, k: int
) -> None:
    """Sab-6, Smf-2: when the act's request raises and the gateway's start in its
    `finally` raises too, the request's error stays attached as the context of the heal's
    error, and the mock is still reset."""
    mock: FakeMock

    def post(path_: str, body: dict, headers: dict) -> dict:
        mock.requests = 1
        time.sleep(0.2)
        raise RuntimeError("injected in the request")

    mock = install(monkeypatch, post)

    def heal() -> float:
        mock.calls.append(("heal", {}))
        raise stand.StandError("шлюз не готов")

    monkeypatch.setattr(stand, "heal_gateway", heal)
    with pytest.raises(stand.StandError) as info:
        d15.run_act(k, {})
    assert isinstance(info.value.__context__, RuntimeError)
    assert "injected in the request" in str(info.value.__context__)
    assert [n for n, _ in mock.calls][-2:] == ["heal", "reset"]
