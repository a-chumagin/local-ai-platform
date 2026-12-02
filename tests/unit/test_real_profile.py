"""Real-provider profile as configuration only (spec.md §10, D7, D17, S12 e; plan.md step 12).

Only the refusal path is ever run: the guard and `make up PROFILE=real` with a
missing or incomplete env file, with docker replaced by `echo`. No test starts
the profile (invariant 4, D17 (4)).
"""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

import pytest
import yaml
from _repo import ROOT
from test_no_secrets import denylisted_hosts, load_denylist, secret_hits

GUARD = ROOT / "scripts" / "real_profile_guard.py"
REAL_CONFIG = ROOT / "config" / "litellm.real.yaml"
REAL_COMPOSE = ROOT / "compose.real.yaml"
REQUIRED = ("REAL_LLM_API_BASE", "REAL_LLM_API_KEY", "REAL_LLM_MODEL")
# Made-up values: a reserved .test domain and words no real key looks like.
VALUES = {
    "REAL_LLM_API_BASE": "https://llm.made-up.test/v1",
    "REAL_LLM_API_KEY": "course-key-value-not-real",
    "REAL_LLM_MODEL": "made-up-model",
}
DOCS = ("architecture.md", "deployment.md", "troubleshooting.md")


def write_env(path: Path, values: dict[str, str], mode: int = 0o600) -> Path:
    path.write_text("".join(f"{k}={v}\n" for k, v in values.items()), encoding="utf-8")
    path.chmod(mode)
    return path


def run_guard(path: Path) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, str(GUARD), str(path)], capture_output=True, text=True, check=False
    )


def run_make_up_real(env_file: Path) -> subprocess.CompletedProcess[str]:
    """`make up PROFILE=real` with every command that could touch Docker or the stand
    replaced by `echo`, so even a broken guard cannot start anything."""
    env = {k: v for k, v in os.environ.items() if not k.startswith("REAL_LLM_")}
    return subprocess.run(
        [
            "make",
            "--no-print-directory",
            "-C",
            str(ROOT),
            "up",
            "PROFILE=real",
            f"REAL_ENV_FILE={env_file}",
            "COMPOSE=echo COMPOSE-CALLED",
            "STAND=echo STAND-CALLED",
        ],
        capture_output=True,
        text=True,
        check=False,
        env=env,
    )


# --- the guard


def test_d17_guard_refuses_without_the_env_file(tmp_path: Path) -> None:
    """§10, D17: without the external env file the real profile refuses in Russian."""
    result = run_guard(tmp_path / "real.env")
    assert result.returncode == 1
    assert "нет файла" in result.stderr and "docs/deployment.md" in result.stderr


@pytest.mark.parametrize("missing", REQUIRED)
def test_d17_guard_refuses_without_each_variable(tmp_path: Path, missing: str) -> None:
    """§10, D17: each of the three variables is required; the refusal names it."""
    values = {k: v for k, v in VALUES.items() if k != missing}
    result = run_guard(write_env(tmp_path / "real.env", values))
    assert result.returncode == 1
    assert f"не задана переменная {missing}" in result.stderr
    assert [n for n in REQUIRED if n in result.stderr] == [missing]


@pytest.mark.parametrize("missing", REQUIRED)
def test_d17_guard_refuses_an_empty_variable(tmp_path: Path, missing: str) -> None:
    """§10, D17: a variable set to an empty value counts as missing."""
    values = {**VALUES, missing: ""}
    result = run_guard(write_env(tmp_path / "real.env", values))
    assert result.returncode == 1
    assert f"не задана переменная {missing}" in result.stderr


def test_d17_guard_refuses_a_file_readable_by_others(tmp_path: Path) -> None:
    """§10 (mode 600): the file with the course key must be readable by its owner only."""
    result = run_guard(write_env(tmp_path / "real.env", VALUES, mode=0o644))
    assert result.returncode == 1
    assert "chmod 600" in result.stderr


def test_d17_guard_refuses_an_env_file_inside_the_repository() -> None:
    """Invariant 2, D17 (1): the env file lives outside the repository, never in it."""
    result = run_guard(ROOT / "config" / "real.env")
    assert result.returncode == 1
    assert "внутри репозитория" in result.stderr


def test_d17_guard_accepts_a_complete_file_and_prints_no_value(tmp_path: Path) -> None:
    """§10: a complete mode-600 file passes; quotes, `export` and comments are read the way
    Compose reads them; nothing of the file is ever printed (invariant 1)."""
    path = tmp_path / "real.env"
    path.write_text(
        "# course key, expires at the end of the session\n"
        f'export REAL_LLM_API_BASE="{VALUES["REAL_LLM_API_BASE"]}"\n'
        f"REAL_LLM_API_KEY='{VALUES['REAL_LLM_API_KEY']}'\n"
        f"REAL_LLM_MODEL={VALUES['REAL_LLM_MODEL']}\n",
        encoding="utf-8",
    )
    path.chmod(0o600)
    result = run_guard(path)
    assert result.returncode == 0, result.stderr
    assert not [v for v in VALUES.values() if v in result.stdout + result.stderr]


@pytest.mark.parametrize("extra", ["POSTGRES_PASSWORD", "LITELLM_MASTER_KEY", "export PANEL_PORT"])
def test_d17_guard_refuses_a_variable_that_would_override_env(tmp_path: Path, extra: str) -> None:
    """Invariant 1, §10: the file is passed to Compose after .env, so any variable besides
    the three REAL_LLM_* would override .env; the guard names it, never its value."""
    value = "override-value-not-real"
    path = write_env(tmp_path / "real.env", VALUES)
    path.write_text(path.read_text(encoding="utf-8") + f"{extra}={value}\n", encoding="utf-8")
    result = run_guard(path)
    assert result.returncode == 1
    name = extra.removeprefix("export ")
    assert name in result.stderr and "лишнее" in result.stderr
    assert not [v for v in [value, *VALUES.values()] if v in result.stdout + result.stderr]


def test_d17_guard_refuses_a_bare_line_without_echoing_it(tmp_path: Path) -> None:
    """Invariant 1, §10: a line that is neither a comment nor NAME=VALUE is refused (Compose
    reads a bare NAME from the shell); a line that is not a plain name, such as a pasted
    key, is named by its number only."""
    pasted = "sk-pasted/key+value-not-real"
    path = tmp_path / "real.env"
    write_env(path, VALUES)
    path.write_text(
        path.read_text(encoding="utf-8") + "\n# note\nPOSTGRES_USER\n" + pasted + "\n",
        encoding="utf-8",
    )
    result = run_guard(path)
    assert result.returncode == 1
    assert "POSTGRES_USER" in result.stderr and "строка 7" in result.stderr
    assert pasted not in result.stdout + result.stderr


# --- make up PROFILE=real


def test_d17_make_up_real_refuses_without_env_file_before_any_docker_command(
    tmp_path: Path,
) -> None:
    """§10, D17 (4): `make up PROFILE=real` without the env file stops at the guard; no
    compose or stand command runs."""
    result = run_make_up_real(tmp_path / "absent.env")
    assert result.returncode != 0
    assert "Профиль real не запущен" in result.stderr
    assert "COMPOSE-CALLED" not in result.stdout + result.stderr
    assert "STAND-CALLED" not in result.stdout + result.stderr


def test_d17_make_up_real_refuses_without_a_variable_before_any_docker_command(
    tmp_path: Path,
) -> None:
    """§10, D17: an env file without the key stops `make up PROFILE=real` at the guard."""
    values = {k: v for k, v in VALUES.items() if k != "REAL_LLM_API_KEY"}
    result = run_make_up_real(write_env(tmp_path / "real.env", values))
    assert result.returncode != 0
    assert "REAL_LLM_API_KEY" in result.stderr
    assert "COMPOSE-CALLED" not in result.stdout + result.stderr


def dry_run_up(*args: str) -> list[str]:
    out = subprocess.run(
        ["make", "--no-print-directory", "-n", "-C", str(ROOT), "up", *args],
        capture_output=True,
        text=True,
        check=True,
    ).stdout
    return out.splitlines()


def test_d17_real_profile_runs_the_guard_first_and_loads_only_the_external_file() -> None:
    """§10: in the real profile the guard is the first command; compose then reads .env and
    the external file and adds compose.real.yaml."""
    lines = dry_run_up("PROFILE=real", "REAL_ENV_FILE=/elsewhere/real.env")
    assert "real_profile_guard.py" in lines[0] and "/elsewhere/real.env" in lines[0]
    compose = [ln for ln in lines if " up -d " in ln]
    assert compose == [
        "docker compose -f compose.yaml -f compose.real.yaml --env-file .env "
        '--env-file "/elsewhere/real.env" up -d --build --wait --wait-timeout 300'
    ]


def test_d7_default_make_up_is_the_offline_profile() -> None:
    """D7: plain `make up` neither runs the guard nor reads the real profile."""
    text = "\n".join(dry_run_up())
    assert "real_profile_guard" not in text
    assert "compose.real.yaml" not in text and "--env-file" not in text
    assert "docker compose up -d --build --wait --wait-timeout 300" in text


def test_d7_make_up_refuses_an_unknown_profile() -> None:
    """D7: only `offline` and `real` exist; a typo does not silently start offline."""
    result = subprocess.run(
        ["make", "-C", str(ROOT), "up", "PROFILE=reall", "COMPOSE=echo COMPOSE-CALLED"],
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode != 0
    assert "Неизвестный профиль" in result.stderr
    assert "COMPOSE-CALLED" not in result.stdout


def test_plan12_make_up_prints_the_admin_ui_login_without_the_key() -> None:
    """plan.md step 12: `make up` names the Admin UI login (fixed admin / admin of
    compose.yaml, owner 2026-11-17) and never prints the master key."""
    text = "\n".join(dry_run_up())
    hint = [ln for ln in text.splitlines() if "Admin UI" in ln]
    assert hint and "user: ${user:-admin}" in hint[0]
    assert "password: ${pass:-admin}" in hint[0]
    assert "$LITELLM_MASTER_KEY" not in text and "${LITELLM_MASTER_KEY" not in text


# --- the configuration


def test_d17_real_config_has_one_model_from_the_environment_only() -> None:
    """§10, D17 (1): config/litellm.real.yaml includes the offline config and adds only
    support-real on an OpenAI-compatible upstream whose host, model and key are
    os.environ references, with explicit test prices (S6)."""
    config = yaml.safe_load(REAL_CONFIG.read_text(encoding="utf-8"))
    assert set(config) == {"include", "model_list"}
    assert config["include"] == ["litellm.yaml"]
    [model] = config["model_list"]
    assert model["model_name"] == "support-real"
    assert model["litellm_params"] == {
        "model": "os.environ/REAL_LLM_MODEL",
        "custom_llm_provider": "openai",
        "api_base": "os.environ/REAL_LLM_API_BASE",
        "api_key": "os.environ/REAL_LLM_API_KEY",
    }
    prices = model["model_info"]
    assert prices["input_cost_per_token"] > 0 and prices["output_cost_per_token"] > 0


def test_d17_real_config_holds_no_secret_host_or_azure_model() -> None:
    """Invariant 2, S1: no secret pattern, no URL or host name, no azure/ model in the
    real profile's config and compose override."""
    for path in (REAL_CONFIG, REAL_COMPOSE):
        text = path.read_text(encoding="utf-8")
        assert secret_hits(text) == [], path
        assert "://" not in "\n".join(
            ln for ln in text.splitlines() if not ln.lstrip().startswith("#")
        ), path
        assert "azure" not in text.lower(), path
        assert denylisted_hosts(text, load_denylist()) == set(), path


def test_d17_real_variables_reach_only_the_gateway_and_only_it_gets_a_route_out() -> None:
    """§10, S12 (b, e): compose.real.yaml touches only the gateway: the three variables come
    from interpolation (the external file), never with a default, and the gateway alone
    joins the `edge` bridge; compose.yaml never names them."""
    override = yaml.safe_load(REAL_COMPOSE.read_text(encoding="utf-8"))
    assert set(override) == {"services"}
    assert set(override["services"]) == {"litellm"}
    litellm = override["services"]["litellm"]
    assert litellm["environment"] == {
        name: f"${{{name}:?missing in the real profile env file}}" for name in REQUIRED
    }
    assert sorted(litellm["networks"]) == ["edge", "stand"]
    assert "/app/config/litellm.real.yaml" in litellm["command"]
    base = yaml.safe_load((ROOT / "compose.yaml").read_text(encoding="utf-8"))["services"]
    assert litellm["image"] == base["litellm"]["image"]
    assert "REAL_LLM" not in (ROOT / "compose.yaml").read_text(encoding="utf-8")
    assert "REAL_LLM" not in (ROOT / ".env.example").read_text(encoding="utf-8")


def test_d17_no_test_or_scenario_starts_the_real_profile() -> None:
    """Invariant 4, D17 (4): apart from this file's refusal-path calls, no code under tests/
    or scenarios/ names what would load the real profile: its compose override, its gateway
    config, its guard, its env file or variables. (The demo page may only read whether the
    gateway lists `support-real`.)"""
    markers = (
        "compose.real.yaml",
        "litellm.real.yaml",
        "real_profile_guard",
        "REAL_ENV_FILE",
        "REAL_LLM_",
        "real.env",
    )
    hits = []
    for base in (ROOT / "tests", ROOT / "scenarios"):
        for path in base.rglob("*.py"):
            if path == Path(__file__):
                continue
            text = path.read_text(encoding="utf-8")
            hits += [f"{path.relative_to(ROOT)}: {m}" for m in markers if m in text]
    assert hits == []


# --- the documents


@pytest.mark.parametrize("name", DOCS)
def test_inv2_operations_docs_exist_and_name_no_denylisted_host_or_secret(name: str) -> None:
    """Invariant 2, plan.md step 12: the three operations documents exist and hold no
    denylisted host and no secret pattern."""
    text = (ROOT / "docs" / name).read_text(encoding="utf-8")
    assert denylisted_hosts(text, load_denylist()) == set()
    assert secret_hits(text) == []


def test_spx5_real_config_prices_and_real_app_budget_stay_unscaled() -> None:
    """intent test-prices-x100, Spx-5, D17: the x100 change does not touch support-real's
    prices (0.000002 / 0.000008) in config/litellm.real.yaml nor real-app's 1.00 budget."""
    from scenarios import stand

    config = yaml.safe_load(REAL_CONFIG.read_text(encoding="utf-8"))
    [model] = config["model_list"]
    assert model["model_info"] == {
        "input_cost_per_token": 0.000002,
        "output_cost_per_token": 0.000008,
    }
    assert stand.REAL_KEY.max_budget == 1.00
