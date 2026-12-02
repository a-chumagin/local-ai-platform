"""Clients of the stand and its known state: seed and reset (spec.md §5, §10).

Drives the stand only over public HTTP APIs (gateway admin API, mock
control API, Phoenix REST and GraphQL API, alert receiver) plus SQL run
through `docker compose exec postgres psql`: the one statement of reset that
empties the gateway's spend logs and daily aggregate tables (spec.md §2, §10),
and the seeded usage history those aggregate tables get (scenarios.history,
plan.md step 11); and `docker compose pause`/`unpause` of the gateway container, the
real freeze of D04 act 2 (spec.md §8.2); `docker compose kill`/`start` of the gateway,
the real crash of D15 act 4 (Sab-6); and the in-place break and restore of
config/app-workflows.yaml of D15 act 3 (Sab-3). The master key is read from the local
.env and used only for admin calls; it is never printed.

CLI (Makefile): `python -m scenarios.stand seed|reset|ensure-seed|check|release <name>`.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import math
import os
import subprocess
import sys
import threading
import time
import uuid
from collections.abc import Iterable, Iterator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Any

import httpx
import yaml

from scenarios import history as usage_history

ROOT = Path(__file__).resolve().parent.parent
ENV_FILE = ROOT / ".env"
# Virtual keys written by seed (spec.md §5); git-ignored, mode 600.
ENV_KEYS_FILE = ROOT / ".env.keys"
# Workflow configurations of the app and its active release (spec.md §7.3): the app
# mounts both read-only and reads them per request. `.app-release` is git-ignored.
APP_WORKFLOWS_FILE = ROOT / "config" / "app-workflows.yaml"
APP_RELEASE_FILE = ROOT / ".app-release"
# The original bytes of APP_WORKFLOWS_FILE while D15 act 3 holds it broken (Sab-3);
# git-ignored, deleted once the file is restored.
APP_WORKFLOWS_KEPT = ROOT / ".app-workflows.kept.yaml"
DEFAULT_RELEASE = "baseline"
# Default host ports (spec.md §2), overridable in .env or the environment.
DEFAULT_LITELLM_PORT = "4100"
DEFAULT_MOCK_PORT = "8180"
DEFAULT_APP_PORT = "8100"
DEFAULT_PHOENIX_PORT = "6006"
DEFAULT_ALERTS_PORT = "9100"
# Phoenix project of the app's and the gateway's spans (spec.md §8), and the root
# span attribute that finds a request's trace (§7.1).
PHOENIX_PROJECT = "support-assistant"
REQUEST_ID_ATTR = "app.request_id"
# Deadline of a trace poll: both exporters send within 0.5 s of a span's end
# (app and OTEL_BSP_SCHEDULE_DELAY of the gateway); Phoenix inserts in batches.
TRACE_WAIT_S = 15.0
FIXTURES_FILE = ROOT / "scenarios" / "fixtures" / "requests.json"
# Services of compose.yaml that `make check` expects running and healthy.
SERVICES = (
    "postgres",
    "litellm",
    "mock-provider",
    "app",
    "phoenix",
    "alert-receiver",
    "ingress",
)
# Longest time from a finished call to its spend in the database. LiteLLM
# 1.108.5 (proxy_server.py) schedules its spend writer once, at start, every
# `proxy_batch_write_at + random.randint(0, 5)` seconds; with
# `proxy_batch_write_at: 1` (config/litellm.yaml) that is 1-6 s, fixed per
# gateway process (measured 2.3-5.7 s on one start). Plus 1.5 s for the
# write itself. Reset waits this long after the last demo key is gone, so
# no late spend lands after the wipe; tests use it as their polling deadline.
SPEND_WRITE_MAX_S = 1 + 5 + 1.5
SPEND_LOGS_TABLE = "LiteLLM_SpendLogs"
# Gateway tables reset empties besides the spend logs (spec.md §10): every daily
# aggregate table (`LiteLLM_Daily%`: spend per user, team, tag, model, gateway
# requests and errors; they feed the Admin UI usage pages and survive
# /global/spend/reset), the spend logs' own index tables, the gateway's error log,
# and the copies it keeps of deleted keys and teams (each reset deletes the demo
# keys and teams, so these would grow by one set per reset).
# One statement, so it is atomic; the daily tables are found by name, so one a
# gateway version adds is emptied as well.
RESET_TABLES_SQL = """DO $$
DECLARE tables text;
BEGIN
  SELECT string_agg(format('%I', tablename), ', ' ORDER BY tablename) INTO tables
  FROM pg_tables
  WHERE schemaname = 'public'
    AND (tablename LIKE 'LiteLLM\\_Daily%'
         OR tablename IN ('LiteLLM_SpendLogs', 'LiteLLM_SpendLogToolIndex',
                          'LiteLLM_SpendLogGuardrailIndex', 'LiteLLM_ErrorLogs',
                          'LiteLLM_DeletedVerificationToken', 'LiteLLM_DeletedTeamTable'));
  EXECUTE 'TRUNCATE ' || tables;
END $$;
"""

# Test prices of spec.md §6.1 (test USD per token: input, output). The
# gateway reads its prices from config/litellm.yaml (S6); this table is the
# independent expectation that checks compare the gateway's numbers with.
TEST_PRICES: dict[str, tuple[float, float]] = {
    "support-fast": (0.00005, 0.00015),
    "support-smart": (0.0003, 0.0015),
    "support-premium": (0.0015, 0.0075),
}


@dataclass(frozen=True)
class TeamSpec:
    team_id: str
    models: tuple[str, ...]


@dataclass(frozen=True)
class KeySpec:
    alias: str
    team_id: str
    models: tuple[str, ...]
    max_budget: float | None
    rpm_limit: int
    env_name: str


# spec.md §5. Budgets and rpm limits are set on the keys; a team carries
# the models its keys may use.
TEAMS: tuple[TeamSpec, ...] = (
    TeamSpec("team-alpha", ("support-fast", "support-smart")),
    TeamSpec("team-beta", ("support-fast", "support-smart", "support-premium")),
)
KEYS: tuple[KeySpec, ...] = (
    KeySpec("alpha-app", "team-alpha", ("support-fast", "support-smart"), 100.00, 60, "ALPHA_KEY"),
    KeySpec(
        "beta-app",
        "team-beta",
        ("support-fast", "support-smart", "support-premium"),
        50.00,
        60,
        "BETA_KEY",
    ),
    KeySpec("ratelimit-demo", "team-alpha", ("support-fast",), None, 5, "RATELIMIT_DEMO_KEY"),
    # One key per workflow configuration of D09 (D14 uses the first and the third), so
    # the configurations sit side by side in the Admin UI by key and none shares
    # another's one-minute window (spec.md §5, refinement of 2026-11-14).
    KeySpec("cost-baseline", "team-beta", ("support-premium",), 100.00, 60, "COST_BASELINE_KEY"),
    KeySpec("cost-context", "team-beta", ("support-premium",), 100.00, 60, "COST_CONTEXT_KEY"),
    KeySpec(
        "cost-optimized",
        "team-alpha",
        ("support-fast", "support-smart"),
        100.00,
        60,
        "COST_OPTIMIZED_KEY",
    ),
    KeySpec(
        "cost-models",
        "team-alpha",
        ("support-fast", "support-smart"),
        100.00,
        60,
        "COST_MODELS_KEY",
    ),
)
# The real profile's client (spec.md §5, D17): issued by seed only when the gateway
# serves REAL_MODEL (`make up PROFILE=real`); in the offline profile neither the team
# nor the key exists and .env.keys has no REAL_APP_KEY. It gets no baseline traffic:
# seed never calls the real provider.
REAL_MODEL = "support-real"
REAL_TEAM = TeamSpec("team-real", (REAL_MODEL,))
REAL_KEY = KeySpec("real-app", "team-real", (REAL_MODEL,), 1.00, 10, "REAL_APP_KEY")
KEYS_BY_ALIAS: dict[str, KeySpec] = {spec.alias: spec for spec in (*KEYS, REAL_KEY)}


def seed_specs(models: Iterable[str]) -> tuple[tuple[TeamSpec, ...], tuple[KeySpec, ...]]:
    """Teams and keys seed issues on a gateway serving `models`: those of the offline
    profile, plus team-real and real-app when the real model is served (spec.md §5)."""
    if REAL_MODEL in set(models):
        return (*TEAMS, REAL_TEAM), (*KEYS, REAL_KEY)
    return TEAMS, KEYS


# Baseline traffic of seed (spec.md §10): a few classify calls per demo team,
# straight to the gateway with the team's key, so the Admin UI is not empty
# after `make up` or `make reset`. Sent once, right after a key is issued.
# (model, ticket_id) per call; the models differ from those D07 measures.
BASELINE_CALLS: dict[str, tuple[tuple[str, str], ...]] = {
    "alpha-app": (("support-smart", "T-01"), ("support-smart", "T-02")),
    "beta-app": (("support-smart", "T-03"), ("support-smart", "T-04"), ("support-smart", "T-05")),
}
# Spend of each key right after its baseline traffic, test USD: the mock's
# usage for the calls above times the test prices of §6.1. Known exactly, so
# tests and scenarios can assert the seed state (polling for it, S7); seed
# refuses to finish if the gateway's numbers differ.
BASELINE_SPEND: dict[str, float] = {
    "alpha-app": 0.1323,
    "beta-app": 0.1689,
}
# Deadline of a spend poll: the writer's longest interval plus a margin (S7).
SPEND_WAIT_S = SPEND_WRITE_MAX_S + 2.5
# Upper bound of an answer, as the app sends it (spec.md §7.1 refinement).
MAX_TOKENS = 1024

# Reliability policy of spec.md §6.4. The gateway reads it from config/litellm.yaml
# (router_settings); these are the independent expectations checks compare the mock's
# counters and the gateway's headers with.
UPSTREAM_TIMEOUT_S = 5
RETRIES = 2
COOLDOWN_S = 15
# Invariant 5: (1 + retries) on the primary + (1 + retries) on the backup.
MAX_UPSTREAM_CALLS = (1 + RETRIES) * 2

# Budget reset job of the gateway (S13, V11): config/litellm.yaml lowers its interval to
# 5-10 s (`proxy_budget_rescheduler_min_time` / `max_time`; LiteLLM 1.108.5 picks one
# value in that range at start). A periodic budget is reset at the first run of the job
# after the period ends, and a period of N minutes ends on a minute boundary (UTC).
BUDGET_RESET_MIN_S = 5
BUDGET_RESET_MAX_S = 10


def seconds_to_minute_boundary(now: float | None = None) -> float:
    """Seconds from `now` (epoch, default the current time) to the next whole minute: the
    end of the current period of a `budget_duration: 1m` budget."""
    now = time.time() if now is None else now
    return 60.0 - (now % 60.0)


# Gateway response headers that show where a call went and how many tries it took.
ROUTING_HEADERS = (
    "x-litellm-model-group",
    "x-litellm-model-api-base",
    "x-litellm-attempted-retries",
    "x-litellm-max-retries",
    "x-litellm-attempted-fallbacks",
)
# Path prefixes of the two mock deployments (spec.md §2, S4).
DEPLOYMENT_PATHS = {"primary": "/v1", "backup": "/backup/v1"}


def served_by(api_base: str | None) -> str | None:
    """Mock deployment named by the gateway's x-litellm-model-api-base header."""
    if not api_base:
        return None
    if api_base.rstrip("/").endswith(DEPLOYMENT_PATHS["backup"]):
        return "backup"
    if api_base.rstrip("/").endswith(DEPLOYMENT_PATHS["primary"]):
        return "primary"
    return None


class StandError(RuntimeError):
    """The stand refused or is unreachable; the message names the call, never a key."""


# --- pure helpers ---------------------------------------------------------


def expected_cost(model: str, usage: Mapping[str, int]) -> float:
    """Cost of one call from the provider's usage and the test prices (T4, spec.md §6.1)."""
    input_price, output_price = TEST_PRICES[model]
    return usage["prompt_tokens"] * input_price + usage["completion_tokens"] * output_price


def costs_equal(a: float, b: float, tolerance: float = 1e-9) -> bool:
    """T4: spend equality to 1e-9 test USD."""
    return math.isclose(a, b, rel_tol=0.0, abs_tol=tolerance)


def key_hash(key: str) -> str:
    """The token under which the gateway stores a virtual key (sha256 hex)."""
    return hashlib.sha256(key.encode()).hexdigest()


def parse_env(text: str) -> dict[str, str]:
    """KEY=VALUE lines; blank lines and comments are skipped."""
    values: dict[str, str] = {}
    for raw in text.splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        name, _, value = line.partition("=")
        values[name.strip()] = value.strip()
    return values


def render_env_keys(keys: Mapping[str, str], specs: Iterable[KeySpec] = KEYS) -> str:
    """Text of .env.keys: one line per seeded key, in the order of `specs`."""
    specs = tuple(specs)
    missing = [spec.alias for spec in specs if spec.env_name not in keys]
    if missing:
        raise ValueError(f"no virtual key for {missing}")
    lines = [
        "# Virtual keys of the demo clients, written by `make seed` (spec.md §5).",
        "# Local and worthless outside this stand; never commit this file.",
    ]
    lines += [f"{spec.env_name}={keys[spec.env_name]}" for spec in specs]
    return "\n".join(lines) + "\n"


def key_matches(spec: KeySpec, row: Mapping[str, Any]) -> bool:
    """A gateway key row has the team, models, budget and rpm limit of the spec."""
    return (
        row.get("team_id") == spec.team_id
        and sorted(row.get("models") or []) == sorted(spec.models)
        and row.get("max_budget") == spec.max_budget
        and row.get("rpm_limit") == spec.rpm_limit
    )


# --- environment ----------------------------------------------------------


def read_env_file(path: Path) -> dict[str, str]:
    return parse_env(path.read_text(encoding="utf-8")) if path.is_file() else {}


def write_env_keys(
    keys: Mapping[str, str], path: Path = ENV_KEYS_FILE, specs: Iterable[KeySpec] = KEYS
) -> None:
    """Write .env.keys with mode 600, in place.

    The app container bind-mounts this file and reads it per request; a
    bind mount follows the file's inode, so the file is rewritten in place,
    never replaced by a new one (rename or unlink would leave the app with
    the old keys until it is recreated).
    """
    text = render_env_keys(keys, specs).encode()
    fd = os.open(path, os.O_WRONLY | os.O_CREAT, 0o600)
    try:
        os.fchmod(fd, 0o600)
        os.ftruncate(fd, 0)
        os.write(fd, text)
    finally:
        os.close(fd)


@contextmanager
def app_key_lent(env_name: str, key: str, path: Path = ENV_KEYS_FILE) -> Iterator[None]:
    """For the duration, the app's client whose key is `env_name` in .env.keys sends with
    `key` instead (intent session3-limits-one-scenario, Sl-2: D06 shows the app's view of
    a key with an exhausted budget). The app reads the file per request; the file is
    rewritten in place and restored byte for byte afterwards, even on error."""
    original = path.read_bytes()
    lines = original.decode().splitlines()
    prefix = f"{env_name}="
    if not any(line.startswith(prefix) for line in lines):
        raise StandError(f"{path.name}: no {env_name}")
    lent = [prefix + key if line.startswith(prefix) else line for line in lines]
    try:
        _write_in_place(path, ("\n".join(lent) + "\n").encode())
        yield
    finally:
        _write_in_place(path, original)


def workflow_names(path: Path = APP_WORKFLOWS_FILE) -> list[str]:
    """Names of the app's workflow configurations (spec.md §7.3), in file order."""
    data = yaml.safe_load(path.read_text(encoding="utf-8"))
    entries = data.get("workflows") if isinstance(data, dict) else None
    if not isinstance(entries, dict) or not entries:
        raise StandError(f"{path.name}: no workflows")
    return [str(name) for name in entries]


# Configurations of config/app-workflows.yaml that are not releases: `real` belongs to
# the real profile (spec.md §8.3, R01) and runs only when a request names it. The app
# treats the same names in .app-release as unknown (support_assistant.workflow).
NOT_RELEASES = frozenset({"real"})


def release_names(path: Path = APP_WORKFLOWS_FILE) -> list[str]:
    """Names `make release` accepts: the configurations of the app's file but those of
    NOT_RELEASES, in file order."""
    return [name for name in workflow_names(path) if name not in NOT_RELEASES]


def read_release(path: Path = APP_RELEASE_FILE) -> str | None:
    """The name in `.app-release`, None when the file is absent or empty."""
    try:
        name = path.read_text(encoding="utf-8").strip()
    except FileNotFoundError:
        return None
    return name or None


def write_release(
    name: str, path: Path = APP_RELEASE_FILE, workflows: Path = APP_WORKFLOWS_FILE
) -> str | None:
    """Make `name` the app's active release (spec.md §7.3); return the previous one.

    The name must be a release of config/app-workflows.yaml (`release_names`). The file is
    rewritten in place, like .env.keys: the app's bind mount follows the inode, so the
    next request uses the new release without a restart."""
    names = release_names(workflows)
    if name not in names:
        raise StandError(f"unknown release {name!r}; known: {', '.join(names)}")
    old = read_release(path)
    fd = os.open(path, os.O_WRONLY | os.O_CREAT, 0o644)
    try:
        os.ftruncate(fd, 0)
        os.write(fd, f"{name}\n".encode())
    finally:
        os.close(fd)
    return old


def _write_in_place(path: Path, data: bytes) -> None:
    """Replace the file's bytes keeping its inode: the app's single-file bind mount
    follows the inode, a rename would leave the app on the old file."""
    fd = os.open(path, os.O_WRONLY)
    try:
        os.ftruncate(fd, 0)
        view = memoryview(data)
        while view:
            view = view[os.write(fd, view) :]
    finally:
        os.close(fd)


def restore_workflows(path: Path | None = None, kept: Path | None = None) -> bool:
    """Put back the original bytes of the workflow file if a D15 run left them in `kept`
    (an interrupted act 3, Sab-3); True when it restored something."""
    path, kept = path or APP_WORKFLOWS_FILE, kept or APP_WORKFLOWS_KEPT
    if not kept.exists():
        return False
    _write_in_place(path, kept.read_bytes())
    kept.unlink()
    return True


@contextmanager
def workflows_broken(
    broken: bytes, path: Path | None = None, kept: Path | None = None
) -> Iterator[None]:
    """The app's workflow file holds `broken` while the body runs (D15 act 3, Sab-3),
    then its original bytes again whatever happens. The original is first kept in
    `kept` (written whole, then renamed), so `restore_workflows` can put it back if the
    process dies before the `finally`. Paths default to the stand's files."""
    path, kept = path or APP_WORKFLOWS_FILE, kept or APP_WORKFLOWS_KEPT
    restore_workflows(path, kept)
    original = path.read_bytes()
    workflow_names(path)  # refuse to break a file that is not a valid configuration
    partial = kept.with_name(kept.name + ".tmp")
    partial.write_bytes(original)
    os.replace(partial, kept)
    try:
        _write_in_place(path, broken)
        yield
    finally:
        _write_in_place(path, original)
        kept.unlink(missing_ok=True)


def gateway_url(env: Mapping[str, str]) -> str:
    if url := os.environ.get("LITELLM_BASE_URL"):
        return url.rstrip("/")
    port = os.environ.get("LITELLM_PORT") or env.get("LITELLM_PORT") or DEFAULT_LITELLM_PORT
    return f"http://127.0.0.1:{port}"


def app_url(env: Mapping[str, str]) -> str:
    port = os.environ.get("APP_PORT") or env.get("APP_PORT") or DEFAULT_APP_PORT
    return f"http://127.0.0.1:{port}"


def mock_url(env: Mapping[str, str]) -> str:
    port = os.environ.get("MOCK_PORT") or env.get("MOCK_PORT") or DEFAULT_MOCK_PORT
    return f"http://127.0.0.1:{port}"


def phoenix_url(env: Mapping[str, str]) -> str:
    port = os.environ.get("PHOENIX_PORT") or env.get("PHOENIX_PORT") or DEFAULT_PHOENIX_PORT
    return f"http://127.0.0.1:{port}"


def alerts_url(env: Mapping[str, str]) -> str:
    port = os.environ.get("ALERTS_PORT") or env.get("ALERTS_PORT") or DEFAULT_ALERTS_PORT
    return f"http://127.0.0.1:{port}"


# --- clients --------------------------------------------------------------


def _check(response: httpx.Response, what: str) -> httpx.Response:
    if response.is_success:
        return response
    raise StandError(f"{what}: HTTP {response.status_code} {response.text[:300]}")


class Gateway:
    """Admin API of the gateway (spec.md §7.2), authenticated by the master key."""

    def __init__(self, base_url: str, master_key: str, timeout: float = 15.0) -> None:
        if not master_key:
            raise StandError("no LITELLM_MASTER_KEY in .env: run 'make up' first")
        self.base_url = base_url
        self._http = httpx.Client(
            base_url=base_url,
            headers={"Authorization": f"Bearer {master_key}"},
            timeout=timeout,
        )

    def close(self) -> None:
        self._http.close()

    def model_names(self) -> set[str]:
        """Model groups the gateway serves (`GET /v1/models`)."""
        response = _check(self._http.get("/v1/models"), "models")
        return {m["id"] for m in response.json().get("data", [])}

    def team_info(self, team_id: str) -> dict[str, Any] | None:
        response = self._http.get("/team/info", params={"team_id": team_id})
        if response.status_code == 404:
            return None
        return _check(response, f"team/info {team_id}").json()["team_info"]

    def team_new(self, team: TeamSpec) -> None:
        body = {"team_id": team.team_id, "team_alias": team.team_id, "models": list(team.models)}
        _check(self._http.post("/team/new", json=body), f"team/new {team.team_id}")

    def team_update(self, team: TeamSpec) -> None:
        body = {"team_id": team.team_id, "models": list(team.models)}
        _check(self._http.post("/team/update", json=body), f"team/update {team.team_id}")

    def team_delete(self, team_ids: Iterable[str]) -> None:
        body = {"team_ids": list(team_ids)}
        _check(self._http.post("/team/delete", json=body), "team/delete")

    def keys(self, *, alias: str | None = None, team_id: str | None = None) -> list[dict]:
        """Key rows from the database (not the auth cache), all pages."""
        params: dict[str, Any] = {"return_full_object": "true", "size": 100}
        if alias is not None:
            params["key_alias"] = alias
        if team_id is not None:
            params["team_id"] = team_id
        rows: list[dict] = []
        page = 1
        while True:
            response = self._http.get("/key/list", params={**params, "page": page})
            data = _check(response, "key/list").json()
            rows += data["keys"]
            if page >= (data.get("total_pages") or 1):
                return rows
            page += 1

    def key_generate(self, spec: KeySpec, budget_duration: str | None = None) -> str:
        """Issue a key; `budget_duration` (e.g. "1m") makes its budget periodic (S13)."""
        body: dict[str, Any] = {
            "key_alias": spec.alias,
            "team_id": spec.team_id,
            "models": list(spec.models),
            "rpm_limit": spec.rpm_limit,
        }
        if spec.max_budget is not None:
            body["max_budget"] = spec.max_budget
        if budget_duration is not None:
            body["budget_duration"] = budget_duration
        response = _check(self._http.post("/key/generate", json=body), f"key/generate {spec.alias}")
        return response.json()["key"]

    def key_delete(self, tokens: Iterable[str]) -> None:
        """Delete keys by their stored token (hash); also drops them from the auth cache."""
        tokens = list(tokens)
        if tokens:
            _check(self._http.post("/key/delete", json={"keys": tokens}), "key/delete")

    def key_update(self, token: str, **fields: Any) -> int:
        """Change fields of an existing key in place (`POST /key/update`; D15 act 7,
        Smf-4): its token and value stay. `token` is the key's stored hash (or its
        value). Returns only the HTTP status: the response body echoes the key, so it is
        never read, returned, logged or put in an error (invariant 1); read the fields
        back with `keys(alias=...)`."""
        response = self._http.post("/key/update", json={"key": token, **fields})
        if not response.is_success:
            raise StandError(f"key/update: HTTP {response.status_code}")
        return response.status_code

    def key_info(self, key: str) -> dict[str, Any]:
        response = self._http.get("/key/info", params={"key": key})
        return _check(response, "key/info").json()["info"]

    def spend_logs(self, **params: str) -> list[dict]:
        return _check(self._http.get("/spend/logs", params=params), "spend/logs").json()

    def daily_activity(self, path: str, start: date, end: date) -> dict[str, Any]:
        """A daily usage report of the Admin UI usage pages (`/user/daily/activity/aggregated`,
        `/team/...`, `/gateway/daily/activity` …) for the days `start`..`end` inclusive,
        today included when in range."""
        params = {
            "start_date": start.isoformat(),
            "end_date": end.isoformat(),
            "include_current_utc_day": "true",
        }
        return _check(self._http.get(path, params=params), path).json()

    def global_spend_reset(self) -> None:
        _check(self._http.post("/global/spend/reset"), "global/spend/reset")

    def chat(
        self,
        key: str | None,
        model: str,
        content: str,
        cache: Mapping[str, bool] | None = None,
        extra: Mapping[str, Any] | None = None,
    ) -> httpx.Response:
        """One chat completion as a client: with a virtual key, or with no key at all.

        `cache` is the request's cache control (S9, V9: the gateway caches only on
        request); `extra` adds top-level body fields as they are, such as
        `disable_fallbacks` (Sab-4). Sent without the admin client's master key header."""
        headers = {"Authorization": f"Bearer {key}"} if key is not None else {}
        body: dict[str, Any] = {
            "model": model,
            "messages": [{"role": "user", "content": content}],
            "max_tokens": MAX_TOKENS,
        }
        if cache is not None:
            body["cache"] = dict(cache)
        if extra is not None:
            body.update(extra)
        return httpx.post(
            f"{self.base_url}/v1/chat/completions",
            json=body,
            headers=headers,
            timeout=self._http.timeout,
        )


class MockControl:
    """Control API of the mock provider (spec.md §3); no auth, the stand is local."""

    def __init__(self, base_url: str, timeout: float = 10.0) -> None:
        self.base_url = base_url
        self._http = httpx.Client(base_url=base_url, timeout=timeout)

    def close(self) -> None:
        self._http.close()

    def state(self) -> dict[str, Any]:
        return _check(self._http.get("/control"), "mock control").json()

    def set_mode(self, deployment: str, **mode: Any) -> dict[str, Any]:
        response = self._http.put(f"/control/{deployment}", json=mode)
        return _check(response, f"mock control {deployment}").json()

    def reset(self) -> None:
        _check(self._http.post("/control/reset"), "mock control reset")

    def counters(self) -> dict[str, dict[str, int]]:
        """deployment -> requests that reached it and requests it failed on purpose."""
        deployments = self.state()["deployments"]
        return {
            name: {"requests": d["requests"], "injected": d["injected"]}
            for name, d in deployments.items()
        }


class AlertReceiver:
    """The local alert receiver (spec.md §6.5): alerts the gateway sent, oldest first."""

    def __init__(self, base_url: str, timeout: float = 10.0) -> None:
        self.base_url = base_url
        self._http = httpx.Client(base_url=base_url, timeout=timeout)

    def close(self) -> None:
        self._http.close()

    def alerts(self, alert_type: str | None = None) -> list[dict[str, Any]]:
        params = {"alert_type": alert_type} if alert_type is not None else {}
        return _check(self._http.get("/alerts", params=params), "alerts").json()["alerts"]

    def clear(self) -> None:
        _check(self._http.delete("/alerts"), "alerts clear")


CREATE_MODEL = "mutation($i: CreateModelMutationInput!) { createModel(input: $i) { model { id } } }"
UPDATE_MODEL = "mutation($i: UpdateModelMutationInput!) { updateModel(input: $i) { model { id } } }"


class Phoenix:
    """REST and GraphQL API of Phoenix (spec.md §2, §10); auth is off (S3).

    Traces of the stand are in one project; the app marks the root span of each
    request with `app.request_id`, so a request's trace is found by that attribute.
    """

    def __init__(self, base_url: str, timeout: float = 10.0) -> None:
        self.base_url = base_url
        self._http = httpx.Client(base_url=base_url, timeout=timeout)

    def close(self) -> None:
        self._http.close()

    def healthy(self) -> bool:
        return self._http.get("/healthz").status_code == 200

    def spans(self, **filters: Any) -> list[dict[str, Any]]:
        """Spans of the project, oldest first, all pages; `filters` are the query
        parameters of `GET /v1/projects/{project}/spans` (trace_id, name, attribute…).
        No project yet (nothing exported) is no spans."""
        params: dict[str, Any] = {"limit": 1000, "sort": "start_time", "order": "asc", **filters}
        spans: list[dict[str, Any]] = []
        while True:
            response = self._http.get(f"/v1/projects/{PHOENIX_PROJECT}/spans", params=params)
            if response.status_code == 404:
                return spans
            data = _check(response, "phoenix spans").json()
            spans += data["data"]
            if not data.get("next_cursor"):
                return spans
            params["cursor"] = data["next_cursor"]

    def trace_ids(self, request_id: str) -> list[str]:
        """Traces whose root span carries `app.request_id` = request_id (spec.md §7.1)."""
        # JSON-quoted, so an id that looks like a number is still matched as a string.
        attribute = f"{REQUEST_ID_ATTR}:{json.dumps(request_id)}"
        spans = self.spans(attribute=attribute, parent_id="null")
        return sorted({span["context"]["trace_id"] for span in spans})

    def project_id(self) -> str:
        """Phoenix's id of the stand's project, as its UI addresses it."""
        response = self._http.get(f"/v1/projects/{PHOENIX_PROJECT}")
        return _check(response, "phoenix project").json()["data"]["id"]

    def trace_url(self, trace_id: str) -> str:
        """The trace's page in the Phoenix UI (spec.md §8)."""
        return f"{self.base_url}/projects/{self.project_id()}/traces/{trace_id}"

    def trace_spans(self, trace_id: str) -> list[dict[str, Any]]:
        """Every span of one trace, the app's and the gateway's, oldest first."""
        return self.spans(trace_id=trace_id)

    def wait_for_trace(
        self, request_id: str, min_spans: int, timeout: float = TRACE_WAIT_S
    ) -> tuple[str | None, list[dict[str, Any]]]:
        """Poll until the request's trace holds at least `min_spans` spans or `timeout`
        has passed (export is asynchronous); return its id and spans, (None, []) if no
        trace was found."""
        deadline = time.monotonic() + timeout
        trace_id: str | None = None
        spans: list[dict[str, Any]] = []
        while True:
            ids = self.trace_ids(request_id)
            if ids:
                trace_id = ids[-1]
                spans = self.trace_spans(trace_id)
            if len(spans) >= min_spans or time.monotonic() > deadline:
                return trace_id, spans
            time.sleep(0.25)

    def trace_count(self) -> int:
        """Traces in the project (T16 compares it with the seed state)."""
        params: dict[str, Any] = {"limit": 1000}
        count = 0
        while True:
            response = self._http.get(f"/v1/projects/{PHOENIX_PROJECT}/traces", params=params)
            if response.status_code == 404:
                return count
            data = _check(response, "phoenix traces").json()
            count += len(data["data"])
            if not data.get("next_cursor"):
                return count
            params["cursor"] = data["next_cursor"]

    def delete_traces(self) -> None:
        """Delete every trace of the project and its spans; the project, its settings and
        the model prices stay (spec.md §10 reset)."""
        params = {
            "start_time": "1970-01-01T00:00:00Z",
            "end_time": (datetime.now(UTC) + timedelta(days=1)).isoformat(),
        }
        response = self._http.delete(f"/v1/projects/{PHOENIX_PROJECT}/traces", params=params)
        if response.status_code != 404:  # no project: nothing was ever exported
            _check(response, "phoenix delete traces")

    def graphql(self, query: str, variables: Mapping[str, Any] | None = None) -> dict[str, Any]:
        body = {"query": query, "variables": dict(variables or {})}
        data = _check(self._http.post("/graphql", json=body), "phoenix graphql").json()
        if data.get("errors"):
            raise StandError(f"phoenix graphql: {data['errors'][0].get('message')}")
        return data["data"]

    def custom_model_prices(self) -> dict[str, dict[str, Any]]:
        """Model name -> {id, pattern, input, output (test USD per token)} of the
        user-defined models in Phoenix's model settings."""
        data = self.graphql(
            "{ generativeModels(first: 1000) { edges { node { id name namePattern kind"
            " tokenPrices { tokenType kind costPerMillionTokens } } } } }"
        )
        models: dict[str, dict[str, Any]] = {}
        for edge in data["generativeModels"]["edges"]:
            node = edge["node"]
            if node["kind"] == "BUILT_IN":
                continue
            prices = {p["tokenType"]: p["costPerMillionTokens"] / 1e6 for p in node["tokenPrices"]}
            models[node["name"]] = {
                "id": node["id"],
                "pattern": node["namePattern"],
                "input": prices.get("input"),
                "output": prices.get("output"),
            }
        return models

    def ensure_model_prices(self) -> None:
        """The test prices of spec.md §6.1 in Phoenix's model settings, so Phoenix shows
        cost on LLM spans (§10, V8). Idempotent: a model with the right pattern and
        prices is kept, a drifted one is updated. Phoenix reloads its prices every
        few seconds; spans ingested before that get no cost."""
        existing = self.custom_model_prices()
        for model, (input_price, output_price) in TEST_PRICES.items():
            fields = {
                "name": model,
                # Model names of §6.1 hold no regex metacharacter.
                "namePattern": f"^{model}$",
                "costs": [
                    {
                        "tokenType": "input",
                        "kind": "PROMPT",
                        "costPerMillionTokens": input_price * 1e6,
                    },
                    {
                        "tokenType": "output",
                        "kind": "COMPLETION",
                        "costPerMillionTokens": output_price * 1e6,
                    },
                ],
            }
            current = existing.get(model)
            if current is None:
                self.graphql(CREATE_MODEL, {"i": fields})
            elif not (
                current["pattern"] == fields["namePattern"]
                and costs_equal(current["input"] or 0.0, input_price, 1e-15)
                and costs_equal(current["output"] or 0.0, output_price, 1e-15)
            ):
                self.graphql(UPDATE_MODEL, {"i": {"id": current["id"], "provider": None, **fields}})

    def trace_costs(self, trace_id: str) -> dict[str, float | None]:
        """Span ID -> the cost Phoenix computed for that span from its model prices
        (None when it has none)."""
        data = self.graphql(
            "query($t: String!) { getTraceByOtelId(traceId: $t) { spans(first: 1000) { edges"
            " { node { spanId costSummary { total { cost } } } } } } }",
            {"t": trace_id},
        )
        trace = data["getTraceByOtelId"]
        if trace is None:
            return {}
        costs: dict[str, float | None] = {}
        for edge in trace["spans"]["edges"]:
            node = edge["node"]
            summary = node["costSummary"]
            costs[node["spanId"]] = summary["total"]["cost"] if summary else None
        return costs


def run_sql(sql: str, what: str, root: Path = ROOT) -> None:
    """Run SQL on this project's postgres (spec.md §2, §10), from stdin, stopping at the
    first error."""
    command = [
        "docker",
        "compose",
        "exec",
        "-T",
        "postgres",
        "psql",
        "-U",
        "litellm",
        "-d",
        "litellm",
        "-v",
        "ON_ERROR_STOP=1",
        "-q",
    ]
    result = subprocess.run(  # noqa: S603
        command, cwd=root, input=sql, capture_output=True, text=True, check=False
    )
    if result.returncode != 0:
        raise StandError(f"{what} failed: {result.stderr.strip()[:500]}")


def truncate_spend_logs(root: Path = ROOT) -> None:
    """The one statement of reset (spec.md §10): RESET_TABLES_SQL."""
    run_sql(RESET_TABLES_SQL, "truncate of the gateway spend tables", root)


GATEWAY_SERVICE = "litellm"


def _compose(
    *args: str, root: Path = ROOT, timeout: float | None = None
) -> subprocess.CompletedProcess[str]:
    """`docker compose <args>`; with `timeout`, a command still running after it is
    killed and reported as a StandError instead of blocking the run."""
    command = ["docker", "compose", *args]
    try:
        return subprocess.run(  # noqa: S603
            command, cwd=root, capture_output=True, text=True, check=False, timeout=timeout
        )
    except subprocess.TimeoutExpired:
        raise StandError(
            f"docker compose {' '.join(args)} не завершилась за {timeout:.1f} с"
        ) from None


APP_SERVICE = "app"
# Where the app container reads config/app-workflows.yaml (compose.yaml, single-file
# bind mount).
APP_WORKFLOWS_MOUNT = "/run/config/app-workflows.yaml"
# How long the app container may take to read the bytes just written on the host.
APP_SEES_S = 10.0


def app_workflows_digest(root: Path = ROOT, timeout: float | None = None) -> str | None:
    """SHA-256 of the workflow file as the app container reads it, None if unreadable;
    StandError if `docker compose exec` runs longer than `timeout`."""
    result = _compose(
        "exec", "-T", APP_SERVICE, "sha256sum", APP_WORKFLOWS_MOUNT, root=root, timeout=timeout
    )
    words = result.stdout.split() if result.returncode == 0 else []
    return words[0] if words else None


def wait_app_sees(data: bytes, root: Path = ROOT, timeout: float = APP_SEES_S) -> None:
    """Return once the app container reads exactly `data` from its workflow file.

    Docker Desktop's file sharing on macOS serves the container a stale size for a
    moment after an in-place write on the host: observed 10-20 ms of the new bytes cut
    to the old length, or an empty file (2026-11-23, D15 act 3 → act 4). The app reads
    the file on every request, so a request sent in that moment gets a
    workflow_config_error the file no longer has. Polled, not slept; each `docker
    compose exec` gets the time left, so a hung one cannot block the run; StandError if
    the container still reads other bytes after `timeout`."""
    want = hashlib.sha256(data).hexdigest()
    deadline = time.monotonic() + timeout
    while (seen := app_workflows_digest(root, max(deadline - time.monotonic(), 0.1))) != want:
        if time.monotonic() > deadline:
            raise StandError(
                f"приложение через {timeout:.0f} с после записи всё ещё читает другой "
                f"{APP_WORKFLOWS_MOUNT} (sha256 {seen})"
            )
        time.sleep(0.05)


@contextmanager
def gateway_frozen(seconds: float, root: Path = ROOT) -> Iterator[None]:
    """The real gateway container frozen (`docker compose pause`) for `seconds` from
    entry, then thawed by a timer, while the body sends its request (D04, act 2). The
    process stops, the kernel still accepts connections: a request waits until the
    gateway runs again. On exit the gateway is running whatever happened."""
    result = _compose("pause", GATEWAY_SERVICE, root=root)
    if result.returncode != 0:
        raise StandError(f"docker compose pause failed: {result.stderr.strip()[:300]}")
    timer = threading.Timer(seconds, thaw_gateway, kwargs={"root": root})
    timer.start()
    try:
        yield
    finally:
        timer.join()
        thaw_gateway(root)


def thaw_gateway(root: Path = ROOT) -> None:
    """Unpause the gateway if it is paused; a running gateway is left as it is."""
    if compose_health(root).get(GATEWAY_SERVICE, "").startswith("paused"):
        _compose("unpause", GATEWAY_SERVICE, root=root)


# How long a started gateway may take to answer /health/readiness (observed ≈ 9 s,
# 2026-11-23, intent session2-ab-pairs Sab-6).
GATEWAY_START_S = 90.0


def kill_gateway(root: Path = ROOT) -> None:
    """The real gateway container killed (`docker compose kill`, SIGKILL): the LiteLLM
    process dies with its open connections and whatever it held in memory (D15 act 4,
    Sab-6)."""
    result = _compose("kill", GATEWAY_SERVICE, root=root)
    if result.returncode != 0:
        raise StandError(f"docker compose kill failed: {result.stderr.strip()[:300]}")


def gateway_ready(env: Mapping[str, str] | None = None) -> bool:
    """The gateway answers /health/readiness with its database connected."""
    url = f"{gateway_url(env if env is not None else read_env_file(ENV_FILE))}/health/readiness"
    try:
        response = httpx.get(url, timeout=2)
        return response.status_code == 200 and response.json().get("db") == "connected"
    except (httpx.HTTPError, ValueError):
        return False


def heal_gateway(root: Path = ROOT, timeout: float = GATEWAY_START_S) -> float | None:
    """The gateway running and ready whatever a run left (Sab-6): unpaused if paused,
    started if stopped while the rest of the stand runs, then polled on
    /health/readiness. Returns the seconds from the start to readiness when it had to be
    started, None when it was running or there is no stand to heal (no `.env`, `docker
    compose ps` failing, no gateway container, or its database down: `make up` is the
    remedy, and the stand guard that runs next says so, spec.md §10); raises StandError
    if it is not ready within `timeout`."""
    if not ENV_FILE.is_file():
        return None
    try:
        thaw_gateway(root)
        states = compose_health(root)
    except StandError:
        return None
    state = states.get(GATEWAY_SERVICE, "")
    if state.startswith("running") and gateway_ready():
        return None
    if not state or not states.get("postgres", "").startswith("running"):
        return None
    started = time.monotonic()
    result = _compose("start", GATEWAY_SERVICE, root=root)
    if result.returncode != 0:
        raise StandError(f"docker compose start failed: {result.stderr.strip()[:300]}")
    while not gateway_ready():
        if time.monotonic() - started > timeout:
            raise StandError(f"the gateway is not ready {timeout:.0f} s after start")
        time.sleep(0.5)
    return round(time.monotonic() - started, 1)


def restart_gateway(root: Path = ROOT, timeout: float = GATEWAY_START_S) -> float:
    """The gateway restarted (`docker compose restart`, SIGTERM then start) and polled on
    /health/readiness; returns the seconds to readiness, StandError if not ready within
    `timeout`.

    It empties the gateway's in-memory usage cache, where the rpm limiter keeps its
    windows without Redis (S2). LiteLLM 1.108.5 bounds that cache at 200 items and,
    when full, evicts the items that expire first; each key that served a request leaves
    `:tokens` counters there for 10 minutes, so after a few scenarios (each reset issues
    new keys) the cache is full and a fresh 60-second rpm window is evicted right after
    it is written: the limit is not enforced (D06 act 2 after D14, 2026-12-01)."""
    thaw_gateway(root)
    started = time.monotonic()
    result = _compose("restart", GATEWAY_SERVICE, root=root)
    if result.returncode != 0:
        raise StandError(f"docker compose restart failed: {result.stderr.strip()[:300]}")
    while not gateway_ready():
        if time.monotonic() - started > timeout:
            raise StandError(f"the gateway is not ready {timeout:.0f} s after restart")
        time.sleep(0.5)
    return round(time.monotonic() - started, 1)


def utc_today() -> date:
    """Today in UTC, as the gateway dates its daily rows."""
    return datetime.now(UTC).date()


def write_history(keys: Mapping[str, str], root: Path, seed_day: date) -> None:
    """The seeded usage history (scenarios.history) for the demo keys `keys` (env name ->
    value), ending the day before `seed_day`."""
    tokens = {spec.alias: key_hash(keys[spec.env_name]) for spec in KEYS}
    run_sql(usage_history.history_sql(seed_day, tokens), "seeded usage history", root)


# --- seed and reset -------------------------------------------------------


def _ensure_team(gateway: Gateway, team: TeamSpec) -> None:
    info = gateway.team_info(team.team_id)
    if info is None:
        gateway.team_new(team)
    elif sorted(info.get("models") or []) != sorted(team.models):
        gateway.team_update(team)


def _ensure_key(gateway: Gateway, spec: KeySpec, known: str | None) -> tuple[str, bool]:
    """Keep the existing key when it is the one in .env.keys and matches the spec.

    The gateway returns a key's value only when it is generated, so a key
    whose value is lost or whose settings drifted is replaced. Returns the
    value and whether it was issued now.
    """
    rows = gateway.keys(alias=spec.alias)
    if (
        known
        and len(rows) == 1
        and rows[0].get("token") == key_hash(known)
        and key_matches(spec, rows[0])
    ):
        return known, False
    gateway.key_delete(row["token"] for row in rows)
    return gateway.key_generate(spec), True


def fixture_texts(path: Path = FIXTURES_FILE) -> dict[str, str]:
    """ticket_id -> synthetic request text of the fixtures (spec.md §4)."""
    requests = json.loads(path.read_text(encoding="utf-8"))["requests"]
    return {r["ticket_id"]: r["text"] for r in requests}


def classify_prompt(ticket_id: str, text: str) -> str:
    """A classify prompt with the header lines the mock reads (spec.md §6.2)."""
    return f"task: classify\nticket_id: {ticket_id}\n\n{text}"


def wait_for_spend(gateway: Gateway, key: str, expected: float) -> float:
    """Poll the key's spend until it equals `expected` to 1e-9 or SPEND_WAIT_S has passed
    (S7: spend is written in batches); return the last value."""
    deadline = time.monotonic() + SPEND_WAIT_S
    while True:
        spend = gateway.key_info(key)["spend"]
        if costs_equal(spend, expected) or time.monotonic() > deadline:
            return spend
        time.sleep(0.25)


def send_baseline(gateway: Gateway, spec: KeySpec, key: str) -> None:
    """Baseline traffic of a newly issued key (spec.md §10); its cost by the mock's usage
    must be BASELINE_SPEND. Does not wait for the spend: wait_for_baseline does that for
    every new key at once."""
    calls = BASELINE_CALLS.get(spec.alias, ())
    if not calls:
        return
    texts = fixture_texts()
    total = 0.0
    for model, ticket_id in calls:
        response = gateway.chat(key, model, classify_prompt(ticket_id, texts[ticket_id]))
        _check(response, f"baseline call {spec.alias} {model} {ticket_id}")
        total += expected_cost(model, response.json()["usage"])
    expected = BASELINE_SPEND[spec.alias]
    if not costs_equal(total, expected):
        raise StandError(
            f"baseline traffic of {spec.alias} costs {total!r} by the mock's usage, "
            f"expected {expected!r}: the mock answers or the prices changed"
        )


def wait_for_baseline(gateway: Gateway, keys: Mapping[str, str]) -> None:
    """Poll every key of `keys` (alias -> value) with baseline traffic until the gateway
    has written its BASELINE_SPEND (S7), so the seed state is settled when seed returns.
    All keys are polled together: their spend lands in the same batched write, so the
    wait is one write interval, not one per key."""
    pending = {alias: key for alias, key in keys.items() if alias in BASELINE_SPEND}
    last: dict[str, float] = {}
    deadline = time.monotonic() + SPEND_WAIT_S
    while pending:
        for alias, key in list(pending.items()):
            last[alias] = gateway.key_info(key)["spend"]
            if costs_equal(last[alias], BASELINE_SPEND[alias]):
                del pending[alias]
        if not pending:
            return
        if time.monotonic() > deadline:
            raise StandError(
                "baseline spend after "
                f"{SPEND_WAIT_S} s: "
                + ", ".join(
                    f"{alias} {last[alias]!r}, expected {BASELINE_SPEND[alias]!r}"
                    for alias in pending
                )
            )
        time.sleep(0.25)


def served_models(gateway: Gateway) -> set[str]:
    """Model groups the gateway serves: decides whether seed issues real-app (§5)."""
    return gateway.model_names()


def _real_left(gateway: Gateway) -> bool:
    """A real-app key or team-real is in the gateway (from an earlier real profile)."""
    return bool(gateway.keys(alias=REAL_KEY.alias)) or (
        gateway.team_info(REAL_TEAM.team_id) is not None
    )


def _remove_real(gateway: Gateway) -> None:
    """Delete real-app and team-real when the gateway no longer serves the real model, so
    the offline profile holds nothing of the real one (spec.md §5)."""
    gateway.key_delete(row["token"] for row in gateway.keys(alias=REAL_KEY.alias))
    if gateway.team_info(REAL_TEAM.team_id) is not None:
        gateway.key_delete(row["token"] for row in gateway.keys(team_id=REAL_TEAM.team_id))
        gateway.team_delete([REAL_TEAM.team_id])


def seed_needed(gateway: Gateway, keys_file: Path = ENV_KEYS_FILE) -> bool:
    """True when a demo team or key is missing, drifted, or not in .env.keys, or when
    real-app is left over or missing for the profile the gateway runs."""
    known = read_env_file(keys_file)
    teams, specs = seed_specs(served_models(gateway))
    if REAL_KEY not in specs and (REAL_KEY.env_name in known or _real_left(gateway)):
        return True
    if any(gateway.team_info(team.team_id) is None for team in teams):
        return True
    for spec in specs:
        rows = gateway.keys(alias=spec.alias)
        value = known.get(spec.env_name)
        if not (
            value
            and len(rows) == 1
            and rows[0].get("token") == key_hash(value)
            and key_matches(spec, rows[0])
        ):
            return True
    return False


def seed(
    gateway: Gateway,
    keys_file: Path = ENV_KEYS_FILE,
    mock: MockControl | None = None,
    phoenix: Phoenix | None = None,
    root: Path = ROOT,
) -> dict[str, str]:
    """Teams and keys of spec.md §5, written to .env.keys, and the baseline traffic of
    every key issued by this call (§10); idempotent: a kept key gets no traffic.

    A seed that issued a key also writes the seeded usage history for the current keys
    (scenarios.history), replacing the history of the keys it replaced.
    With `mock`, a seed that sent baseline traffic zeroes the mock counters after it, so
    the seed state is the same after `make up`/`make seed` as after `make reset` (T16).
    With `phoenix`, the test prices go to Phoenix's model settings first (§10, V8)."""
    # The seed day is read once, before the baseline traffic the gateway dates today:
    # a seed crossing 00:00 UTC still ends the history before the baseline's day.
    seed_day = utc_today()
    if phoenix is not None:
        phoenix.ensure_model_prices()
    teams, specs = seed_specs(served_models(gateway))
    if REAL_KEY not in specs:
        _remove_real(gateway)
    for team in teams:
        _ensure_team(gateway, team)
    known = read_env_file(keys_file)
    keys: dict[str, str] = {}
    issued: list[KeySpec] = []
    for spec in specs:
        keys[spec.env_name], new = _ensure_key(gateway, spec, known.get(spec.env_name))
        if new:
            issued.append(spec)
    write_env_keys(keys, keys_file, specs)
    for spec in issued:
        send_baseline(gateway, spec, keys[spec.env_name])
    if issued:
        wait_for_baseline(gateway, {spec.alias: keys[spec.env_name] for spec in issued})
        write_history(keys, root, seed_day)
    if issued and mock is not None:
        mock.reset()
    return keys


def demo_key_tokens(gateway: Gateway) -> set[str]:
    """Tokens of the seeded aliases and of every key in a demo team, real-app and
    team-real included whichever profile runs."""
    tokens = {row["token"] for spec in (*KEYS, REAL_KEY) for row in gateway.keys(alias=spec.alias)}
    for team in (*TEAMS, REAL_TEAM):
        tokens |= {row["token"] for row in gateway.keys(team_id=team.team_id)}
    return tokens


def reset(
    gateway: Gateway,
    mock: MockControl,
    keys_file: Path = ENV_KEYS_FILE,
    root: Path = ROOT,
    phoenix: Phoenix | None = None,
) -> dict[str, str]:
    """Return the stand to the seed state without recreating containers (spec.md §10).

    Phoenix is reached at its local port unless a client is given: its traces are part
    of the state every reset clears."""
    # A D15 run that died while act 3 held the workflow file broken left its original in
    # the kept copy (Sab-3): put it back before anything parses the file. One that died
    # in act 4 left the gateway stopped, or D04 act 2 paused (Sab-6): start it and wait
    # for readiness before any admin call.
    restore_workflows()
    if phoenix is None:
        phoenix = connect_phoenix()
        try:
            return reset(gateway, mock, keys_file, root, phoenix)
        finally:
            phoenix.close()
    heal_gateway(root)
    # The app's active release is part of the known state (spec.md §7.3).
    write_release(DEFAULT_RELEASE, root / APP_RELEASE_FILE.name, APP_WORKFLOWS_FILE)
    mock.reset()
    gateway.key_delete(demo_key_tokens(gateway))
    existing = [
        team.team_id for team in (*TEAMS, REAL_TEAM) if gateway.team_info(team.team_id) is not None
    ]
    if existing:
        gateway.team_delete(existing)
    # No demo key can send traffic now; let the last batched spend write land
    # before it is wiped. The gateway exposes no way to see its pending batch,
    # so the wait is the writer's maximum interval, not a condition.
    time.sleep(SPEND_WRITE_MAX_S)
    gateway.global_spend_reset()
    # Spend logs and every daily aggregate table, the seeded history with them: seed
    # writes it again below, so resets never accumulate it.
    truncate_spend_logs(root)
    # Traces of the project. The wait above also covers trace export: the app and
    # the gateway send their spans within 0.5 s of a request's end.
    phoenix.delete_traces()
    # Alerts of the run before; the gateway sends them within its 1 s flush
    # interval (compose.yaml), which the spend wait above also covers.
    clear_alerts()
    # The old keys are gone from the gateway, so seed issues new ones and
    # rewrites .env.keys in place (the app's bind mount keeps following it).
    # The baseline traffic of seed went through the mock; seed zeroes its
    # counters afterwards, so they start from zero in the seed state (T16).
    return seed(gateway, keys_file, mock, phoenix, root)


# --- check ----------------------------------------------------------------


def compose_health(root: Path = ROOT) -> dict[str, str]:
    """Service -> "running/healthy"-style state of this Compose project's containers."""
    command = ["docker", "compose", "ps", "--all", "--format", "json"]
    result = subprocess.run(command, cwd=root, capture_output=True, text=True, check=False)  # noqa: S603
    if result.returncode != 0:
        raise StandError(f"docker compose ps failed: {result.stderr.strip()}")
    states: dict[str, str] = {}
    for line in result.stdout.splitlines():
        if line.strip():
            row = json.loads(line)
            states[row["Service"]] = f"{row['State']}/{row.get('Health') or 'no healthcheck'}"
    return states


def check(env: Mapping[str, str], root: Path = ROOT) -> list[tuple[str, bool, str]]:
    """`make check` (spec.md §10): health of every service, then one request through
    app → gateway → mock and its trace in Phoenix. Returns (what, passed, detail) lines."""
    lines: list[tuple[str, bool, str]] = []
    states = compose_health(root)
    for service in SERVICES:
        state = states.get(service, "absent")
        lines.append((f"container {service}", state == "running/healthy", state))

    probes = {
        "app /health": f"{app_url(env)}/health",
        "gateway /health/readiness": f"{gateway_url(env)}/health/readiness",
        "mock-provider /health": f"{mock_url(env)}/health",
        "alert-receiver /health": f"{alerts_url(env)}/health",
    }
    for what, url in probes.items():
        try:
            response = httpx.get(url, timeout=5)
            body = response.json()
            ok = response.status_code == 200 and (
                body.get("db") == "connected" if "readiness" in url else body["status"] == "ok"
            )
            lines.append((what, ok, f"HTTP {response.status_code}"))
        except (httpx.HTTPError, ValueError, KeyError) as exc:
            lines.append((what, False, exc.__class__.__name__))
    phoenix = Phoenix(phoenix_url(env))
    try:
        healthy = phoenix.healthy()
        lines.append(("phoenix /healthz", healthy, "HTTP 200" if healthy else "not healthy"))
    except httpx.HTTPError as exc:
        lines.append(("phoenix /healthz", False, exc.__class__.__name__))

    ticket = json.loads(FIXTURES_FILE.read_text(encoding="utf-8"))["requests"][0]
    # A fresh request ID per run, so its trace is this run's and no earlier one's.
    request_id = f"make-check-{uuid.uuid4().hex[:12]}"
    mock = MockControl(mock_url(env))
    try:
        before = mock.state()["deployments"]["primary"]["requests"]
        response = httpx.post(
            f"{app_url(env)}/analyze",
            json={"ticket_id": ticket["ticket_id"], "text": ticket["text"], "client": "alpha"},
            headers={"X-Request-ID": request_id},
            timeout=60,
        )
        after = mock.state()["deployments"]["primary"]["requests"]
    except (StandError, httpx.HTTPError) as exc:
        lines.append(("app → gateway → mock", False, exc.__class__.__name__))
        phoenix.close()
        return lines
    finally:
        mock.close()
    body = response.json()
    ok = (
        response.status_code == 200
        and body.get("category") == ticket["category"]
        and (body.get("cost_usd") or 0) > 0
        and response.headers.get("x-request-id") == request_id
        and after > before
    )
    detail = (
        f"HTTP {response.status_code}, category {body.get('category')}, "
        f"cost_usd {body.get('cost_usd')}, mock primary requests {before} → {after}"
    )
    lines.append(("app → gateway → mock", ok, detail))
    lines.append(check_trace(phoenix, request_id))
    phoenix.close()
    return lines


# Spans of one /analyze request: the app's root, classify step and LLM call, and
# the gateway's two (litellm_proxy_request, litellm_request). The gateway's
# raw_gen_ai_request span is off (compose.yaml, spec.md §9, V7).
ANALYZE_TRACE_SPANS = 5
# Spans of one /analyze/workflow request: root, three steps, two LLM calls of the
# app, and the gateway's two spans per call.
WORKFLOW_TRACE_SPANS = 1 + 3 + 2 + 2 * 2


def check_trace(phoenix: Phoenix, request_id: str) -> tuple[str, bool, str]:
    """The request's trace is in Phoenix, found by its request ID, and holds the
    gateway's spans as well as the app's (spec.md §10, V6)."""
    try:
        trace_id, spans = phoenix.wait_for_trace(request_id, ANALYZE_TRACE_SPANS)
    except (StandError, httpx.HTTPError) as exc:
        return ("trace in Phoenix", False, exc.__class__.__name__)
    names = {span["name"] for span in spans}
    ok = trace_id is not None and "llm.chat" in names and "litellm_proxy_request" in names
    detail = f"request {request_id}, trace {trace_id}, {len(spans)} spans"
    return ("trace in Phoenix", ok, detail)


# --- CLI ------------------------------------------------------------------


def connect() -> tuple[Gateway, MockControl]:
    env = read_env_file(ENV_FILE)
    master_key = os.environ.get("LITELLM_MASTER_KEY") or env.get("LITELLM_MASTER_KEY", "")
    return Gateway(gateway_url(env), master_key), MockControl(mock_url(env))


def connect_phoenix() -> Phoenix:
    return Phoenix(phoenix_url(read_env_file(ENV_FILE)))


def connect_alerts() -> AlertReceiver:
    return AlertReceiver(alerts_url(read_env_file(ENV_FILE)))


def clear_alerts() -> None:
    receiver = connect_alerts()
    try:
        receiver.clear()
    finally:
        receiver.close()


def release_command(name: str | None) -> int:
    """`make release V=<name>` (spec.md §7.3): validate, write, print old → new."""
    names = release_names()
    if not name or name not in names:
        given = f"Неизвестная конфигурация {name!r}." if name else "Не указана конфигурация."
        if name in NOT_RELEASES:
            given = (
                f"Конфигурация {name!r} — для профиля real (сценарий R01), а не выпуск приложения."
            )
        usage = f"Запуск: make release V=<имя>. Доступны: {', '.join(names)}."
        print(f"{given} {usage}", file=sys.stderr)
        return 2
    old = write_release(name, APP_RELEASE_FILE)
    print(f"Активный выпуск приложения: {old or f'нет ({DEFAULT_RELEASE})'} → {name}.")
    print("Приложение читает .app-release на каждый запрос: перезапуск не нужен.")
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m scenarios.stand", description=__doc__)
    parser.add_argument(
        "command", choices=["seed", "reset", "ensure-seed", "check", "release", "heal-gateway"]
    )
    parser.add_argument("name", nargs="?", help="release: a name of config/app-workflows.yaml")
    args = parser.parse_args(argv)
    if args.command == "release":
        return release_command(args.name)
    if args.command == "heal-gateway":
        # Before the stand guard of `make reset` (Sab-6): a gateway an interrupted D15
        # act 4 killed, or D04 act 2 paused, is started and waited for.
        try:
            took = heal_gateway()
        except StandError as exc:
            print(f"stand: {exc}", file=sys.stderr)
            return 1
        if took is not None:
            print(f"Gateway was stopped: started, ready after {took} s.")
        return 0
    if args.command == "check":
        try:
            lines = check(read_env_file(ENV_FILE))
        except StandError as exc:
            print(f"stand: {exc}", file=sys.stderr)
            return 1
        for what, ok, detail in lines:
            print(f"{'ok  ' if ok else 'FAIL'} {what}: {detail}")
        return 0 if all(ok for _, ok, _ in lines) else 1
    gateway, mock = connect()
    phoenix = connect_phoenix()
    try:
        if args.command == "ensure-seed" and not seed_needed(gateway):
            # Prices in Phoenix are settings, not demo data: kept up to date on every
            # `make up`, even when the keys need no seed.
            phoenix.ensure_model_prices()
            print("Demo teams and keys are present; seed skipped; Phoenix prices checked.")
            return 0
        if args.command == "reset":
            reset(gateway, mock, phoenix=phoenix)
            print(
                "Stand reset: mock, demo keys and teams, spend, spend logs and daily "
                "aggregates, Phoenix traces, alerts; seeded again."
            )
        else:
            seed(gateway, mock=mock, phoenix=phoenix)
        aliases = ", ".join(spec.alias for spec in KEYS)
        print(f"Seeded teams {', '.join(t.team_id for t in TEAMS)}; keys {aliases}.")
        print("Newly issued keys got their baseline traffic (spec.md §10).")
        print(
            f"Seeded usage history (synthetic, not traffic): {usage_history.HISTORY_DAYS} days "
            "before today in the gateway's daily aggregate tables only, for the Admin UI "
            "usage charts; key and team spend and spend logs hold real calls only."
        )
        print(f"Virtual keys written to {ENV_KEYS_FILE.name} (mode 600).")
        return 0
    except (StandError, httpx.HTTPError) as exc:
        print(f"stand: {exc}", file=sys.stderr)
        return 1
    finally:
        gateway.close()
        mock.close()
        phoenix.close()


if __name__ == "__main__":
    sys.exit(main())
