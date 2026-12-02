"""Saved scenario outputs for a failed live demo (spec.md §8.2, plan.md step 16; program,
"Проверка перед репетицией"; invariants 1, 2).

`make demo-outputs` writes docs/demo-output/<ID>.txt from a fresh run of every registered
scenario. These tests read the committed files: every scenario has one, it is the passing
CLI output of that scenario, and it holds nothing shaped like a key or a secret.
"""

from __future__ import annotations

import re

import pytest
from _repo import ROOT

from scenarios import demo_outputs, run, stand

OUTPUT_DIR = ROOT / "docs" / "demo-output"
# Independent of the module's own pattern: a gateway key, the mock provider's key, a
# bearer header, and any hex run of 40+ digits (salt, password, key hash).
SECRET_SHAPES = re.compile(
    r"sk-[A-Za-z0-9_-]{8,}|mock-[0-9a-f]{16,}|Bearer\s+\S+|[0-9a-fA-F]{40,}", re.I
)


def output(sid: str) -> str:
    return (OUTPUT_DIR / f"{sid}.txt").read_text(encoding="utf-8")


def test_s8_2_every_registered_scenario_has_a_saved_output() -> None:
    """§8.2: one file per registered scenario, and no file of a scenario that is not."""
    assert sorted(p.stem for p in OUTPUT_DIR.glob("*.txt")) == sorted(run.REGISTRY)


@pytest.mark.parametrize("sid", list(run.REGISTRY))
def test_s8_2_saved_output_is_the_passing_cli_output_in_russian(sid: str) -> None:
    """§8.2, D13: the file is the scenario's CLI output (title, steps, result, expected
    result, verdict, how to read) and its verdict is passed."""
    text = output(sid)
    module = run.REGISTRY[sid]
    assert text.startswith(f"{sid} · {module.TITLE}\n")
    for heading in ("Шаги:", "Результат:", "Ожидаемый результат:", "Как читать результат:"):
        assert f"\n{heading}\n" in text, heading
    assert "\nИтог: ПРОЙДЕН\n" in text
    assert "[FAIL]" not in text


@pytest.mark.parametrize("sid", list(run.REGISTRY))
def test_inv1_inv2_saved_output_holds_no_key_or_secret(sid: str) -> None:
    """Invariants 1, 2: no virtual key, master key, provider key, salt, password or key
    hash in a committed output, by shape (the values change on every reset)."""
    text = output(sid)
    assert SECRET_SHAPES.findall(text) == []
    assert demo_outputs.KEY_LIKE.findall(text) == []


def test_inv1_leaks_finds_known_values_and_key_shapes_without_printing_them() -> None:
    """Invariant 1: `make demo-outputs` refuses an output that holds a secret value of the
    stand or anything shaped like a key, and never repeats the value in its message."""
    known = "vk-not-shaped-like-a-key-123"
    gateway_key = "sk-" + "AbCdEf123456"
    text = f"ключ {known}; {gateway_key}; mock-{'a' * 24}; hash {'f' * 64}; трасса {'0' * 32}"
    found = demo_outputs.leaks(text, {known})
    assert len(found) == 4
    assert all(known not in line and "AbCdEf123456" not in line for line in found)
    assert demo_outputs.leaks(f"трасса {'0' * 32}, запрос req-1", {known}) == []


def test_s8_2_makefile_demo_outputs_target() -> None:
    """§8.2: `make demo-outputs` needs the stand and runs the saving module."""
    makefile = (ROOT / "Makefile").read_text(encoding="utf-8")
    recipe = makefile.split("\ndemo-outputs:", 1)[1].split("\n\n", 1)[0]
    assert "stand-required" in recipe
    assert "python -m scenarios.demo_outputs" in recipe


def test_inv1_secret_values_cover_the_cost_and_real_keys(monkeypatch, tmp_path) -> None:
    """Invariant 1, §5: `make demo-outputs` refuses an output holding any value of
    .env.keys, the cost-* keys and the real profile's REAL_APP_KEY among them."""
    names = ("COST_BASELINE_KEY", "COST_CONTEXT_KEY", "COST_OPTIMIZED_KEY", "COST_MODELS_KEY")
    values = {name: f"vk-{name.lower()}-not-key-shaped" for name in (*names, "REAL_APP_KEY")}
    keys = tmp_path / ".env.keys"
    keys.write_text("".join(f"{k}={v}\n" for k, v in values.items()), encoding="utf-8")
    monkeypatch.setattr(stand, "ENV_KEYS_FILE", keys)
    monkeypatch.setattr(stand, "ENV_FILE", tmp_path / ".env")
    secrets = demo_outputs.secret_values()
    for value in values.values():
        assert value in secrets
        assert demo_outputs.leaks(f"вывод {value} конец", secrets)
