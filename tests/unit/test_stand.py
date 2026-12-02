"""Pure logic of scenarios/stand.py and the gateway configuration it relies on
(spec.md §5, §6.1, §10, S6, S7). No stand needed."""

from __future__ import annotations

import hashlib
import json
import stat

import httpx
import pytest
import yaml
from _repo import ROOT

from scenarios import stand

CONFIG = ROOT / "config" / "litellm.yaml"


def gateway_config() -> dict:
    return yaml.safe_load(CONFIG.read_text(encoding="utf-8"))


def deployments() -> dict[str, dict]:
    return {m["model_name"]: m for m in gateway_config()["model_list"]}


def test_s6_expected_cost_is_tokens_times_test_prices() -> None:
    """T4, §6.1: cost = prompt_tokens × input price + completion_tokens × output price."""
    usage = {"prompt_tokens": 10, "completion_tokens": 23}
    assert stand.costs_equal(stand.expected_cost("support-fast", usage), 0.00395)
    assert stand.costs_equal(stand.expected_cost("support-smart", usage), 0.0375)
    assert stand.costs_equal(stand.expected_cost("support-premium", usage), 0.1875)


def test_t4_costs_equal_uses_absolute_tolerance_1e9() -> None:
    """T4: equality to 1e-9 test USD, absolute, not relative."""
    assert stand.costs_equal(0.5, 0.5 + 9e-10)
    assert not stand.costs_equal(0.5, 0.5 + 2e-9)
    assert not stand.costs_equal(0.0, 2e-9)


def test_s6_gateway_prices_equal_spec_table() -> None:
    """§6.1, S6: model_info prices of each logical model equal the spec table; the backup
    deployment of support-smart has the support-smart prices."""
    models = deployments()
    for name, (input_price, output_price) in stand.TEST_PRICES.items():
        info = models[name]["model_info"]
        assert (info["input_cost_per_token"], info["output_cost_per_token"]) == (
            input_price,
            output_price,
        ), name
    backup = models["support-smart-backup"]["model_info"]
    smart = stand.TEST_PRICES["support-smart"]
    assert (backup["input_cost_per_token"], backup["output_cost_per_token"]) == smart


def test_s4_models_are_served_by_the_mock_under_their_logical_names() -> None:
    """§3 (refinement of step 1), S4, §6.1: every deployment calls the mock with the
    logical model name; support-smart-backup sends support-smart to the backup prefix;
    the provider key comes from the environment (invariant 1, never inline)."""
    expected = {
        "support-fast": ("openai/support-fast", "http://mock-provider:8000/v1"),
        "support-smart": ("openai/support-smart", "http://mock-provider:8000/v1"),
        "support-premium": ("openai/support-premium", "http://mock-provider:8000/v1"),
        "support-smart-backup": ("openai/support-smart", "http://mock-provider:8000/backup/v1"),
    }
    models = deployments()
    assert set(models) == set(expected)
    for name, (model, api_base) in expected.items():
        params = models[name]["litellm_params"]
        assert (params["model"], params["api_base"]) == (model, api_base), name
        assert params["api_key"] == "os.environ/MOCK_PROVIDER_KEY", name


def test_s7_spend_written_every_second_and_budget_refusal_is_429() -> None:
    """§10, S7: proxy_batch_write_at 1; §5: budget_exceeded_status_code 429."""
    config = gateway_config()
    assert config["general_settings"]["proxy_batch_write_at"] == 1
    assert config["litellm_settings"]["budget_exceeded_status_code"] == 429


def test_inv1_provider_key_only_for_gateway_and_mock() -> None:
    """Invariant 1, §9: MOCK_PROVIDER_KEY is passed only to litellm and mock-provider."""
    compose = yaml.safe_load((ROOT / "compose.yaml").read_text(encoding="utf-8"))
    holders = {
        name
        for name, service in compose["services"].items()
        if "MOCK_PROVIDER_KEY" in (service.get("environment") or {})
    }
    assert holders == {"litellm", "mock-provider"}


def test_s5_seed_teams_and_keys_match_access_model() -> None:
    """§5: teams, aliases, models, budgets and rpm limits of the access model; every key's
    models are within its team's models."""
    keys = {k.alias: (k.team_id, set(k.models), k.max_budget, k.rpm_limit) for k in stand.KEYS}
    assert keys == {
        "alpha-app": ("team-alpha", {"support-fast", "support-smart"}, 100.00, 60),
        "beta-app": ("team-beta", {"support-fast", "support-smart", "support-premium"}, 50.00, 60),
        "ratelimit-demo": ("team-alpha", {"support-fast"}, None, 5),
        "cost-baseline": ("team-beta", {"support-premium"}, 100.00, 60),
        "cost-context": ("team-beta", {"support-premium"}, 100.00, 60),
        "cost-optimized": ("team-alpha", {"support-fast", "support-smart"}, 100.00, 60),
        "cost-models": ("team-alpha", {"support-fast", "support-smart"}, 100.00, 60),
    }
    teams = {t.team_id: set(t.models) for t in stand.TEAMS}
    assert set(teams) == {"team-alpha", "team-beta"}
    for key in stand.KEYS:
        assert set(key.models) <= teams[key.team_id], key.alias
    assert len({k.env_name for k in stand.KEYS}) == len(stand.KEYS)
    rk = stand.REAL_KEY
    assert (rk.alias, rk.team_id, set(rk.models), rk.max_budget, rk.rpm_limit) == (
        "real-app",
        "team-real",
        {"support-real"},
        1.00,
        10,
    )
    assert stand.TeamSpec("team-real", ("support-real",)) == stand.REAL_TEAM
    assert rk.env_name == "REAL_APP_KEY"
    # No seeded key, the real one included, gets baseline traffic beyond alpha and beta:
    # seed never calls the real provider.
    assert set(stand.BASELINE_CALLS) == {"alpha-app", "beta-app"}


def test_s5_env_keys_names_of_the_cost_keys() -> None:
    """§5 (refinement of 2026-11-14): .env.keys gains COST_BASELINE_KEY, COST_CONTEXT_KEY,
    COST_OPTIMIZED_KEY and COST_MODELS_KEY next to the client keys."""
    assert [k.env_name for k in stand.KEYS] == [
        "ALPHA_KEY",
        "BETA_KEY",
        "RATELIMIT_DEMO_KEY",
        "COST_BASELINE_KEY",
        "COST_CONTEXT_KEY",
        "COST_OPTIMIZED_KEY",
        "COST_MODELS_KEY",
    ]


class _FakeGateway:
    """An in-memory gateway admin API: the model list it serves, teams and keys."""

    def __init__(self, models: set[str]) -> None:
        self.models = set(models)
        self.teams: dict[str, tuple[str, ...]] = {}
        self.rows: dict[str, dict] = {}
        self.issued = 0

    def model_names(self) -> set[str]:
        return set(self.models)

    def chat(self, *args, **kwargs):
        raise AssertionError("seed sent traffic through the fake gateway")

    def team_info(self, team_id: str) -> dict | None:
        if team_id not in self.teams:
            return None
        return {"team_id": team_id, "models": list(self.teams[team_id])}

    def team_new(self, team: stand.TeamSpec) -> None:
        self.teams[team.team_id] = team.models

    def team_update(self, team: stand.TeamSpec) -> None:
        self.teams[team.team_id] = team.models

    def team_delete(self, team_ids) -> None:
        for team_id in team_ids:
            del self.teams[team_id]

    def keys(self, *, alias: str | None = None, team_id: str | None = None) -> list[dict]:
        return [
            row
            for row in self.rows.values()
            if (alias is None or row["key_alias"] == alias)
            and (team_id is None or row["team_id"] == team_id)
        ]

    def key_generate(self, spec: stand.KeySpec, budget_duration: str | None = None) -> str:
        assert spec.team_id in self.teams, spec.alias
        self.issued += 1
        value = f"sk-fake-{spec.alias}-{self.issued}"
        self.rows[stand.key_hash(value)] = {
            "token": stand.key_hash(value),
            "key_alias": spec.alias,
            "team_id": spec.team_id,
            "models": list(spec.models),
            "max_budget": spec.max_budget,
            "rpm_limit": spec.rpm_limit,
        }
        return value

    def key_delete(self, tokens) -> None:
        for token in list(tokens):
            self.rows.pop(token, None)

    def aliases(self) -> set[str]:
        return {row["key_alias"] for row in self.rows.values()}


def _seed_offline_parts(monkeypatch, sent: list[str]) -> None:
    """Baseline traffic, spend polling and history reach the stand; record the traffic."""
    monkeypatch.setattr(stand, "send_baseline", lambda gateway, spec, key: sent.append(spec.alias))
    monkeypatch.setattr(stand, "wait_for_baseline", lambda gateway, keys: None)
    monkeypatch.setattr(stand, "write_history", lambda keys, root, seed_day: None)


OFFLINE_MODELS = {"support-fast", "support-smart", "support-smart-backup", "support-premium"}
OFFLINE_ALIASES = {
    "alpha-app",
    "beta-app",
    "ratelimit-demo",
    "cost-baseline",
    "cost-context",
    "cost-optimized",
    "cost-models",
}


def test_s5_offline_seed_issues_the_cost_keys_and_nothing_of_the_real_profile(
    monkeypatch, tmp_path
) -> None:
    """§5, D17: on a gateway without support-real, seed issues exactly the offline keys
    (the four cost-* among them) and teams; no team-real, no real-app, no REAL_APP_KEY."""
    sent: list[str] = []
    _seed_offline_parts(monkeypatch, sent)
    gateway = _FakeGateway(OFFLINE_MODELS)
    keys_file = tmp_path / ".env.keys"
    values = stand.seed(gateway, keys_file)  # type: ignore[arg-type]
    assert gateway.aliases() == OFFLINE_ALIASES
    assert set(gateway.teams) == {"team-alpha", "team-beta"}
    written = stand.parse_env(keys_file.read_text(encoding="utf-8"))
    assert set(written) == {spec.env_name for spec in stand.KEYS} == set(values)
    assert "REAL_APP_KEY" not in keys_file.read_text(encoding="utf-8")
    assert "real" not in " ".join(sent)
    assert stand.seed_needed(gateway, keys_file) is False  # type: ignore[arg-type]


def test_s5_real_profile_seed_issues_real_app_without_traffic(monkeypatch, tmp_path) -> None:
    """§5, D17: when the gateway serves support-real, seed also issues team-real and
    real-app (support-real, 1.00 test USD, 10 rpm) and writes REAL_APP_KEY; real-app gets
    no baseline traffic, so seed never calls the real provider."""
    sent: list[str] = []
    _seed_offline_parts(monkeypatch, sent)
    gateway = _FakeGateway(OFFLINE_MODELS | {"support-real"})
    keys_file = tmp_path / ".env.keys"
    stand.seed(gateway, keys_file)  # type: ignore[arg-type]
    assert gateway.aliases() == OFFLINE_ALIASES | {"real-app"}
    assert set(gateway.teams) == {"team-alpha", "team-beta", "team-real"}
    (row,) = gateway.keys(alias="real-app")
    assert stand.key_matches(stand.REAL_KEY, row)
    written = stand.parse_env(keys_file.read_text(encoding="utf-8"))
    assert set(written) == {spec.env_name for spec in stand.KEYS} | {"REAL_APP_KEY"}
    assert row["token"] == stand.key_hash(written["REAL_APP_KEY"])
    # send_baseline is a no-op for real-app: it never reaches the gateway's chat.
    stand.send_baseline(gateway, stand.REAL_KEY, written["REAL_APP_KEY"])  # type: ignore[arg-type]
    assert stand.seed_needed(gateway, keys_file) is False  # type: ignore[arg-type]


def test_s5_back_to_offline_seed_removes_real_app(monkeypatch, tmp_path) -> None:
    """§5, D17: after the real profile, a seed on the offline gateway deletes real-app and
    team-real and drops REAL_APP_KEY, so nothing of the real profile stays."""
    _seed_offline_parts(monkeypatch, [])
    gateway = _FakeGateway(OFFLINE_MODELS | {"support-real"})
    keys_file = tmp_path / ".env.keys"
    stand.seed(gateway, keys_file)  # type: ignore[arg-type]
    gateway.models.discard("support-real")
    assert stand.seed_needed(gateway, keys_file) is True  # type: ignore[arg-type]
    stand.seed(gateway, keys_file)  # type: ignore[arg-type]
    assert gateway.aliases() == OFFLINE_ALIASES
    assert set(gateway.teams) == {"team-alpha", "team-beta"}
    assert "REAL_APP_KEY" not in stand.parse_env(keys_file.read_text(encoding="utf-8"))
    assert stand.seed_needed(gateway, keys_file) is False  # type: ignore[arg-type]


def test_s5_reset_removes_every_demo_key_the_real_one_included() -> None:
    """§5, §10: reset deletes the cost-* keys with the others, and real-app and team-real
    whichever profile runs, so seed reissues them."""
    gateway = _FakeGateway(OFFLINE_MODELS | {"support-real"})
    for team in (*stand.TEAMS, stand.REAL_TEAM):
        gateway.team_new(team)
    made = {gateway.key_generate(spec) for spec in (*stand.KEYS, stand.REAL_KEY)}
    tokens = stand.demo_key_tokens(gateway)  # type: ignore[arg-type]
    assert tokens == {stand.key_hash(v) for v in made}


def test_s5_render_env_keys_one_line_per_key_in_order() -> None:
    """§5, §10: .env.keys has one NAME=value line per seeded key and parses back."""
    values = {k.env_name: f"sk-test-{i}" for i, k in enumerate(stand.KEYS)}
    text = stand.render_env_keys(values)
    assert stand.parse_env(text) == values
    lines = [ln for ln in text.splitlines() if ln and not ln.startswith("#")]
    assert [ln.split("=")[0] for ln in lines] == [k.env_name for k in stand.KEYS]


def test_s5_render_env_keys_refuses_missing_key() -> None:
    """§5: a seed that lost a key does not write a partial .env.keys."""
    with pytest.raises(ValueError, match="ratelimit-demo"):
        stand.render_env_keys({"ALPHA_KEY": "a", "BETA_KEY": "b"})


def test_inv2_env_keys_written_with_mode_600(tmp_path) -> None:
    """Invariant 2, §10: .env.keys is mode 600, also when an older file was readable."""
    path = tmp_path / ".env.keys"
    path.write_text("old\n", encoding="utf-8")
    path.chmod(0o644)
    values = {k.env_name: f"v{i}" for i, k in enumerate(stand.KEYS)}
    stand.write_env_keys(values, path)
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    assert stand.read_env_file(path) == values
    assert [p.name for p in tmp_path.iterdir()] == [".env.keys"]


def test_s5_env_keys_rewritten_in_place(tmp_path) -> None:
    """§5, §10: seed and reset rewrite .env.keys in place (same inode), so the app's
    bind mount of the file sees new keys without recreating the container."""
    path = tmp_path / ".env.keys"
    first = {k.env_name: f"old{i}" for i, k in enumerate(stand.KEYS)}
    second = {k.env_name: f"new-longer-value-{i}" for i, k in enumerate(stand.KEYS)}
    stand.write_env_keys(second, path)
    inode = path.stat().st_ino
    stand.write_env_keys(first, path)
    assert path.stat().st_ino == inode
    assert stand.read_env_file(path) == first


def test_sl2_app_key_lent_swaps_one_key_in_place_and_restores_it(tmp_path) -> None:
    """Intent session3-limits-one-scenario, Sl-2: D06 lends a scenario key to one app
    client for one request: inside, only that client's line carries the lent key (same
    inode, the app's bind mount sees it); afterwards, and after an error inside, the file
    is the original byte for byte; an unknown client is refused before any write."""
    path = tmp_path / ".env.keys"
    keys = {k.env_name: f"value{i}" for i, k in enumerate(stand.KEYS)}
    stand.write_env_keys(keys, path)
    original, inode = path.read_bytes(), path.stat().st_ino
    with stand.app_key_lent("BETA_KEY", "lent-key", path):
        assert stand.read_env_file(path) == {**keys, "BETA_KEY": "lent-key"}
        assert path.stat().st_ino == inode
    assert path.read_bytes() == original
    with pytest.raises(RuntimeError), stand.app_key_lent("BETA_KEY", "lent-key", path):
        raise RuntimeError("request failed")
    assert path.read_bytes() == original and path.stat().st_ino == inode
    with pytest.raises(stand.StandError), stand.app_key_lent("NO_SUCH_KEY", "x", path):
        pass
    assert path.read_bytes() == original


def test_sl2_app_key_lent_restores_the_file_when_the_lending_write_fails(
    tmp_path, monkeypatch
) -> None:
    """Intent session3-limits-one-scenario, Sl-2: the write that lends the key truncates
    the file first; if it fails after that (disk full), the file is restored byte for
    byte and the error propagates, so the app is never left with an empty .env.keys."""
    path = tmp_path / ".env.keys"
    stand.write_env_keys({k.env_name: f"value{i}" for i, k in enumerate(stand.KEYS)}, path)
    original = path.read_bytes()
    real = stand._write_in_place
    writes: list[bytes] = []

    def failing_first(p, data: bytes) -> None:
        writes.append(data)
        if len(writes) == 1:
            p.write_bytes(b"")  # truncated, then the write fails
            raise OSError("No space left on device")
        real(p, data)

    monkeypatch.setattr(stand, "_write_in_place", failing_first)
    with pytest.raises(OSError), stand.app_key_lent("BETA_KEY", "lent-key", path):
        pytest.fail("the body must not run when lending failed")
    assert path.read_bytes() == original
    assert len(writes) == 2


def test_s5_key_matches_compares_team_models_budget_rpm() -> None:
    """§5, seed idempotency: a key row matches only with the same team, models, budget
    and rpm limit; model order does not matter."""
    spec = stand.KEYS[0]
    row = {
        "team_id": spec.team_id,
        "models": list(reversed(spec.models)),
        "max_budget": spec.max_budget,
        "rpm_limit": spec.rpm_limit,
    }
    assert stand.key_matches(spec, row)
    for field, value in [
        ("team_id", "team-beta"),
        ("models", ["support-fast"]),
        ("max_budget", 2.0),
        ("rpm_limit", 5),
    ]:
        assert not stand.key_matches(spec, {**row, field: value}), field


def test_s7_spend_wait_covers_the_gateway_write_interval() -> None:
    """S7, §10 reset: the spend wait is at least the gateway's longest batch interval,
    proxy_batch_write_at from config/litellm.yaml plus LiteLLM's random 0-5 s."""
    batch_write_at = gateway_config()["general_settings"]["proxy_batch_write_at"]
    assert batch_write_at + 5 + 1 <= stand.SPEND_WRITE_MAX_S


def test_s5_key_hash_is_sha256_hex() -> None:
    """§5, seed idempotency: a known key is recognized by the gateway's stored token."""
    assert stand.key_hash("sk-abc") == hashlib.sha256(b"sk-abc").hexdigest()


def test_s10_gateway_client_refuses_without_master_key() -> None:
    """§10: admin calls need the master key from .env; without it the client says so."""
    with pytest.raises(stand.StandError, match="LITELLM_MASTER_KEY"):
        stand.Gateway("http://127.0.0.1:1", "")


def test_s10_baseline_traffic_uses_allowed_models_and_fixture_tickets() -> None:
    """§10 seed baseline: each baseline call uses a model its key may use and a fixture
    ticket; both demo teams get traffic; the expected spend is known for each of them."""
    tickets = stand.fixture_texts()
    assert set(stand.BASELINE_CALLS) == {"alpha-app", "beta-app"}
    assert set(stand.BASELINE_SPEND) == set(stand.BASELINE_CALLS)
    for alias, calls in stand.BASELINE_CALLS.items():
        allowed = stand.KEYS_BY_ALIAS[alias].models
        assert calls
        for model, ticket_id in calls:
            assert model in allowed and ticket_id in tickets, (alias, model, ticket_id)
        assert stand.BASELINE_SPEND[alias] > 0


def test_s10_baseline_spend_differs_between_teams() -> None:
    """§10, plan.md step 4: after seed the Admin UI shows two teams with different spend."""
    assert stand.BASELINE_SPEND["alpha-app"] != stand.BASELINE_SPEND["beta-app"]


def test_s10_classify_prompt_starts_with_the_mock_header_lines() -> None:
    """§6.2: the baseline prompt carries `task: classify` and `ticket_id` for the mock."""
    assert stand.classify_prompt("T-07", "текст").splitlines()[:2] == [
        "task: classify",
        "ticket_id: T-07",
    ]


class _RecordingMock:
    """Stands in for MockControl; records the calls in order with the gateway's."""

    def __init__(self, calls: list[str]) -> None:
        self.calls = calls

    def reset(self) -> None:
        self.calls.append("mock.reset")


def _patch_seed(monkeypatch, calls: list[str], *, issue: bool) -> None:
    # The offline profile's gateway: no support-real, no real-app left over (§5).
    monkeypatch.setattr(stand, "served_models", lambda gateway: set())
    monkeypatch.setattr(stand, "_remove_real", lambda gateway: None)
    monkeypatch.setattr(stand, "_ensure_team", lambda gateway, team: None)
    monkeypatch.setattr(
        stand, "_ensure_key", lambda gateway, spec, known: (f"value-{spec.alias}", issue)
    )
    monkeypatch.setattr(
        stand, "send_baseline", lambda gateway, spec, key: calls.append(f"baseline {spec.alias}")
    )
    # Spend polling and the seeded history reach the stand; recorded only by the tests
    # of the history below.
    monkeypatch.setattr(stand, "wait_for_baseline", lambda gateway, keys: None)
    monkeypatch.setattr(stand, "write_history", lambda keys, root, seed_day: None)


def test_t16_fresh_seed_zeroes_mock_counters_after_baseline(monkeypatch, tmp_path) -> None:
    """§10, T16: a seed that issues keys (make up, make seed) zeroes the mock counters after
    the baseline traffic, so the seed state matches the one make reset leaves."""
    calls: list[str] = []
    _patch_seed(monkeypatch, calls, issue=True)
    stand.seed(object(), tmp_path / ".env.keys", _RecordingMock(calls))  # type: ignore[arg-type]
    assert calls == [f"baseline {spec.alias}" for spec in stand.KEYS] + ["mock.reset"]


def test_t16_idempotent_seed_leaves_mock_counters_alone(monkeypatch, tmp_path) -> None:
    """§10, T16: a seed that keeps every key sends no traffic and does not touch the mock,
    so counters of a scenario in progress survive `make up` on a seeded stand."""
    calls: list[str] = []
    _patch_seed(monkeypatch, calls, issue=False)
    stand.seed(object(), tmp_path / ".env.keys", _RecordingMock(calls))  # type: ignore[arg-type]
    assert calls == []


def test_t16_cli_seed_and_ensure_seed_pass_the_mock(monkeypatch) -> None:
    """§10, T16, V8: `make seed` and `make up` (ensure-seed) call seed with the mock
    control, so a fresh seed reached through them ends with zero counters, and with
    Phoenix, so the test prices reach its model settings."""
    seen: list[object] = []

    class _Closable:
        def close(self) -> None:
            pass

    gateway, mock, phoenix = _Closable(), _Closable(), _Closable()
    monkeypatch.setattr(stand, "connect", lambda: (gateway, mock))
    monkeypatch.setattr(stand, "connect_phoenix", lambda: phoenix)
    monkeypatch.setattr(stand, "seed_needed", lambda g: True)
    monkeypatch.setattr(
        stand,
        "seed",
        lambda g, keys_file=None, mock=None, phoenix=None: seen.append((mock, phoenix)),
    )
    assert stand.main(["seed"]) == 0
    assert stand.main(["ensure-seed"]) == 0
    assert seen == [(mock, phoenix), (mock, phoenix)]


# --- reliability policy (spec.md §6.4, invariant 5) ---------------------------------


def router_settings() -> dict:
    return gateway_config()["router_settings"]


def test_s6_4_router_settings_equal_the_reliability_policy() -> None:
    """§6.4: 5 s per upstream call, 2 retries, at least 1 s between tries, cooldown after
    2 allowed fails for 15 s; the scenarios' expectations are the same numbers."""
    settings = router_settings()
    got = (
        settings["timeout"],
        settings["num_retries"],
        settings["retry_after"],
        settings["allowed_fails"],
        settings["cooldown_time"],
    )
    assert got == (stand.UPSTREAM_TIMEOUT_S, stand.RETRIES, 1, 2, stand.COOLDOWN_S)
    assert (stand.UPSTREAM_TIMEOUT_S, stand.RETRIES, stand.COOLDOWN_S) == (5, 2, 15)


def test_s6_4_retry_policy_names_429_timeout_and_5xx_and_nothing_else() -> None:
    """§6.4: the explicit retry_policy retries 429, timeouts and 5xx twice; refusals and
    every other failure are not retried."""
    policy = router_settings()["retry_policy"]
    retried = {
        "RateLimitErrorRetries",
        "TimeoutErrorRetries",
        "InternalServerErrorRetries",
        "ServiceUnavailableErrorRetries",
    }
    assert {k for k, v in policy.items() if v} == retried
    assert all(policy[k] == stand.RETRIES for k in retried)
    assert all(v == 0 for k, v in policy.items() if k not in retried)
    assert policy["DefaultRetries"] == 0


def test_s6_4_one_level_fallback_from_support_smart_to_its_backup_only() -> None:
    """§6.4, S4: support-smart falls back to support-smart-backup, one level; the backup
    has no fallback of its own; the backup is the same model on the /backup/v1 prefix."""
    settings = router_settings()
    fallbacks: dict[str, list[str]] = {}
    for entry in settings["fallbacks"]:
        fallbacks.update(entry)
    assert fallbacks == {"support-smart": ["support-smart-backup"]}
    assert settings["max_fallbacks"] == 1
    for key in ("context_window_fallbacks", "content_policy_fallbacks", "default_fallbacks"):
        assert not settings.get(key), key
    backup = deployments()["support-smart-backup"]["litellm_params"]
    assert backup["model"] == "openai/support-smart"
    assert backup["api_base"].endswith("/backup/v1")


def test_inv5_upstream_calls_per_request_are_bounded_by_the_config() -> None:
    """Invariant 5, §6.4: from the config, the worst case of upstream calls for one client
    request is (1 + max retries) × (1 + fallback groups) = 6 for support-smart and 3 for
    every other model; no retry count or fallback chain can make it larger."""
    settings = router_settings()
    max_retries = max(
        [settings["num_retries"], *(v or 0 for v in settings["retry_policy"].values())]
    )
    fallbacks: dict[str, list[str]] = {}
    for entry in settings["fallbacks"]:
        fallbacks.update(entry)
    for model in deployments():
        groups = [model, *fallbacks.get(model, [])]
        # A fallback group never has a fallback of its own (one level).
        assert all(not fallbacks.get(g) for g in groups[1:]), model
        bound = (1 + max_retries) * len(groups)
        assert bound <= stand.MAX_UPSTREAM_CALLS, model
    assert stand.MAX_UPSTREAM_CALLS == 6
    assert (1 + max_retries) * (1 + len(fallbacks["support-smart"])) == 6


def test_s6_4_fallback_target_check_is_off_and_keys_keep_their_models() -> None:
    """§6.4, §5: the demo keys do not list support-smart-backup, so the gateway's check of
    router fallback targets against the key is off (config only), and
    the keys' model lists stay those of the access model."""
    config = gateway_config()
    assert config["general_settings"]["enforce_fallback_model_access"] is False
    assert all("support-smart-backup" not in spec.models for spec in stand.KEYS)
    assert all("support-smart-backup" not in team.models for team in stand.TEAMS)


@pytest.mark.parametrize(
    ("api_base", "deployment"),
    [
        ("http://mock-provider:8000/v1", "primary"),
        ("http://mock-provider:8000/v1/", "primary"),
        ("http://mock-provider:8000/backup/v1", "backup"),
        ("http://elsewhere:9000/other", None),
        (None, None),
        ("", None),
    ],
)
def test_s4_served_by_names_the_mock_deployment_from_the_api_base_header(
    api_base: str | None, deployment: str | None
) -> None:
    """S4, T8: the gateway's x-litellm-model-api-base names the deployment that answered."""
    assert stand.served_by(api_base) == deployment


# --- budgets (spec.md S13, V11, plan.md step 8) ------------------------------------


def test_s13_budget_reset_job_runs_every_5_to_10_seconds() -> None:
    """S13: the gateway's budget reset job interval is lowered to 5-10 s in the config;
    the scenarios' expectations are the same numbers."""
    general = gateway_config()["general_settings"]
    got = (
        general["proxy_budget_rescheduler_min_time"],
        general["proxy_budget_rescheduler_max_time"],
    )
    assert got == (stand.BUDGET_RESET_MIN_S, stand.BUDGET_RESET_MAX_S) == (5, 10)


def test_s13_seconds_to_minute_boundary() -> None:
    """S13: a `1m` period ends on the next whole minute; at a boundary a whole period
    is left."""
    assert stand.seconds_to_minute_boundary(1_800_000_000.0) == 60.0
    assert stand.seconds_to_minute_boundary(1_800_000_045.5) == 14.5
    assert stand.seconds_to_minute_boundary(1_800_000_059.0) == 1.0


def test_s13_key_generate_sends_budget_duration_only_when_given() -> None:
    """S13: a periodic key is issued with `budget_duration`; seeded keys (§5) are not."""
    bodies: list[dict] = []

    def handler(request: httpx.Request) -> httpx.Response:
        bodies.append(json.loads(request.content))
        return httpx.Response(200, json={"key": "sk-test"})

    gateway = stand.Gateway("http://gateway.test", "master")
    gateway._http = httpx.Client(
        base_url="http://gateway.test", transport=httpx.MockTransport(handler)
    )
    spec = stand.KeySpec("budget-period-demo", "team-beta", ("support-smart",), 0.1, 60, "")
    gateway.key_generate(spec, budget_duration="1m")
    gateway.key_generate(stand.KEYS_BY_ALIAS["beta-app"])
    gateway.close()
    assert bodies[0]["budget_duration"] == "1m" and bodies[0]["max_budget"] == 0.1
    assert "budget_duration" not in bodies[1]


def test_s9_chat_sends_cache_control_only_when_given(monkeypatch) -> None:
    """S9, V9: the cache is opt-in per request (`mode: default_off`); a client call carries
    `cache` only when the caller passes it, so seed and the other scenarios never use it."""
    bodies: list[dict] = []

    def post(url: str, json: dict, headers: dict, timeout: float) -> httpx.Response:
        bodies.append(json)
        return httpx.Response(200, json={})

    monkeypatch.setattr(stand.httpx, "post", post)
    gateway = stand.Gateway("http://gateway.test", "master")
    gateway.chat("sk-test", "support-smart", "x")
    gateway.chat("sk-test", "support-smart", "x", cache={"use-cache": True})
    gateway.close()
    assert "cache" not in bodies[0]
    assert bodies[1]["cache"] == {"use-cache": True}


# --- active release of the app (§7.3, step 16) ---------------------------------------


def test_s7_3_release_is_validated_written_in_place_and_returns_the_old_one(tmp_path) -> None:
    """§7.3, T27: `make release` takes only a name of config/app-workflows.yaml, rewrites
    `.app-release` in place (same inode, so the app's bind mount follows it without a
    restart) and returns the previous release; an unknown name leaves the file alone."""
    path = tmp_path / ".app-release"
    assert stand.read_release(path) is None
    assert stand.write_release("context-only", path) is None
    inode = path.stat().st_ino
    assert stand.write_release("baseline", path) == "context-only"
    assert path.stat().st_ino == inode
    assert path.read_text(encoding="utf-8") == "baseline\n"
    assert stand.read_release(path) == "baseline"
    with pytest.raises(stand.StandError):
        stand.write_release("nightly", path)
    assert stand.read_release(path) == "baseline"


def test_s7_3_release_names_come_from_the_app_workflows_file() -> None:
    """§7.3: the names `make release` accepts are the configurations of the app's file,
    and `make reset` writes the default, baseline. `real` is R01's configuration (§8.3)."""
    assert stand.workflow_names() == [
        "baseline",
        "optimized",
        "context-only",
        "models-only",
        "real",
    ]
    assert stand.DEFAULT_RELEASE == "baseline"


def test_s7_3_release_command_prints_old_and_new_and_refuses_unknown(
    tmp_path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """§7.3: `make release V=<name>` prints old → new; without a name or with an unknown
    one it fails with the list of names and writes nothing."""
    path = tmp_path / ".app-release"
    monkeypatch.setattr(stand, "APP_RELEASE_FILE", path)
    path.write_text("baseline\n", encoding="utf-8")
    assert stand.main(["release", "optimized"]) == 0
    assert "baseline → optimized" in capsys.readouterr().out
    assert path.read_text(encoding="utf-8") == "optimized\n"
    for argv in (["release"], ["release", "nightly"]):
        assert stand.main(argv) == 2
        assert "baseline, optimized, context-only, models-only" in capsys.readouterr().err
    assert path.read_text(encoding="utf-8") == "optimized\n"


def test_s7_3_makefile_release_and_reset_targets() -> None:
    """§7.3, §10: `make release V=<name>` goes through the stand helper; `make up` creates
    `.app-release` (baseline) before the first start, since the app mounts it."""
    makefile = (ROOT / "Makefile").read_text(encoding="utf-8")
    assert "release:\n\t@$(STAND) release $(V)" in makefile
    assert ".app-release:\n\t@echo baseline > .app-release" in makefile
    assert any(line.startswith("up:") and ".app-release" in line for line in makefile.splitlines())


def test_s8_3_release_refuses_the_real_profiles_configuration(
    tmp_path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """§8.3, §7.3: `real` is a configuration of the real profile, not a release: the
    names `make release` accepts leave it out, `write_release` refuses it, and `make
    release V=real` fails with a Russian message and the list of releases without it,
    writing nothing."""
    assert stand.release_names() == ["baseline", "optimized", "context-only", "models-only"]
    path = tmp_path / ".app-release"
    path.write_text("optimized\n", encoding="utf-8")
    with pytest.raises(stand.StandError):
        stand.write_release("real", path)
    monkeypatch.setattr(stand, "APP_RELEASE_FILE", path)
    assert stand.main(["release", "real"]) == 2
    err = capsys.readouterr().err
    assert "для профиля real" in err and "не выпуск" in err
    assert "Доступны: baseline, optimized, context-only, models-only." in err
    assert path.read_text(encoding="utf-8") == "optimized\n"


@pytest.mark.parametrize("status", [200, 400])
def test_smf4_key_update_posts_the_fields_and_returns_only_the_status(status: int) -> None:
    """Smf-4, invariant 1: Gateway.key_update posts {key: token, **fields} to /key/update
    and returns only the HTTP status, never the response body (which echoes the key); a
    refused update is a StandError that names the status and not the body."""
    seen: list[tuple[str, dict]] = []
    echoed = "sk-" + "e" * 20

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append((request.url.path, json.loads(request.content)))
        return httpx.Response(status, json={"key": echoed, "token": "f" * 64})

    gateway = stand.Gateway("http://gateway.test", "m" * 8)
    gateway._http = httpx.Client(
        base_url="http://gateway.test", transport=httpx.MockTransport(handler)
    )
    token = stand.key_hash("value")
    if status == 200:
        assert gateway.key_update(token, rpm_limit=0) == 200
    else:
        with pytest.raises(stand.StandError) as info:
            gateway.key_update(token, rpm_limit=0)
        assert str(info.value) == "key/update: HTTP 400"
        assert echoed not in str(info.value) and "f" * 64 not in str(info.value)
    assert seen == [("/key/update", {"key": token, "rpm_limit": 0})]
