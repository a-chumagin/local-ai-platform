"""Scenario runner (plan.md PL4, spec.md §8, §10).

`make scenario S=D01` runs one scenario: setup, run, check, then prints
the Russian report of spec.md §8. `make scenarios` lists the registered
IDs. The verdict and the exit code come only from the scenario's `check`;
the stand is left as the scenario made it, so the instructor can open the
UIs, and `make scenario S=D01 RESET=1` (`--reset`, the scenario's own
reset()) or `make reset` returns it to the seed state.
"""

from __future__ import annotations

import argparse
import os
import sys
import traceback
from types import ModuleType
from typing import TextIO

import httpx

from scenarios import (
    common,
    d01_happy_path,
    d02_multiple_clients,
    d03_unauthorized,
    d04_slow_provider,
    d05_provider_outage,
    d06_rate_limit,
    d07_expensive_workload,
    d09_cost_optimization,
    d10_sensitive_content,
    d11_alerts,
    d12_timeout,
    d13_wrong_answer,
    d14_release_rollback,
    d15_where_it_broke,
    r01_real_model,
    stand,
)
from scenarios.common import Failure, Result

REGISTRY: dict[str, ModuleType] = {
    module.ID: module
    for module in (
        d01_happy_path,
        d02_multiple_clients,
        d03_unauthorized,
        d04_slow_provider,
        d05_provider_outage,
        d06_rate_limit,
        d07_expensive_workload,
        d09_cost_optimization,
        d10_sensitive_content,
        d11_alerts,
        d12_timeout,
        d13_wrong_answer,
        d14_release_rollback,
        d15_where_it_broke,
    )
}
# Optional scenarios (spec.md §8.3): shown on the demo page only when the gateway serves
# their model. Deliberately not in REGISTRY: not run by the CLI, e2e or
# `make demo-outputs`, not required by any test or session-note check (invariant 4).
OPTIONAL: dict[str, ModuleType] = {r01_real_model.ID: r01_real_model}
WIDTH = 78
# Set to anything but "" or "0" to see the traceback of an unexpected error.
DEBUG_ENV = "SCENARIO_DEBUG"


def execute(module: ModuleType) -> tuple[Result, list[Failure]]:
    """setup → run → check: the one path both the CLI and the e2e tests take (PL4)."""
    module.setup()
    result = module.run()
    return result, module.check(result)


def listing() -> list[str]:
    return [f"{sid}  {module.TITLE}" for sid, module in REGISTRY.items()]


def header(module: ModuleType) -> list[str]:
    title = f"{module.ID} · {module.TITLE}"
    lines = [title, "=" * min(len(title), WIDTH), *wrap(f"Что показываем: {module.GOAL}"), ""]
    lines.append("Шаги:")
    for n, step in enumerate(module.STEPS, 1):
        lines += wrap(f"{n}. {step}", indent="  ", hang="     ")
    return lines


def verdict(module: ModuleType, result: Result, failures: list[Failure]) -> list[str]:
    lines = ["", "Результат:"]
    lines += [f"  {line}" if line else "" for line in module.report(result)]
    lines += ["", "Что открыть:"]
    base = common.urls(stand.read_env_file(stand.ENV_FILE))
    for label, target in module.links(base):
        lines += wrap(f"- {label}: {target}", indent="  ", hang="    ")
    lines += ["", "Ожидаемый результат:"]
    failed = {f.expectation for f in failures}
    for key, text in module.EXPECTATIONS.items():
        mark = "[FAIL]" if key in failed else "[ ok ]"
        lines += wrap(f"{mark} {text}", indent="  ", hang="         ")
        for failure in failures:
            if failure.expectation == key:
                lines += wrap(f"→ {failure.detail}", indent="         ", hang="           ")
    for failure in failures:
        if failure.expectation not in module.EXPECTATIONS:
            lines += wrap(f"[FAIL] {failure.detail}", indent="  ", hang="         ")
    outcome = "ПРОЙДЕН" if not failures else f"НЕ ПРОЙДЕН (замечаний: {len(failures)})"
    lines += ["", f"Итог: {outcome}", "", "Как читать результат:"]
    for note in module.HOW_TO_READ:
        lines += wrap(f"- {note}", indent="  ", hang="    ")
    lines += ["", reset_line(module)]
    return lines


def reset_line(module: ModuleType) -> str:
    """The scenario's own reset command (PRD §5); every current scenario's reset() is the
    full reset, so `make reset` is named as its equivalent."""
    return f"Сброс стенда: make scenario S={module.ID} RESET=1 (полный сброс, как make reset)"


def wrap(text: str, indent: str = "", hang: str | None = None) -> list[str]:
    """Words onto lines of at most WIDTH characters (the output is read over Zoom)."""
    hang = indent if hang is None else hang
    lines: list[str] = []
    current = indent
    for word in text.split():
        prefix = indent if not lines else hang
        if current.strip() and len(current) + 1 + len(word) > WIDTH:
            lines.append(current)
            current = hang + word
        elif current.strip():
            current += " " + word
        else:
            current = prefix + word
    lines.append(current)
    return lines


def main(argv: list[str] | None = None, out: TextIO | None = None) -> int:
    out = out or sys.stdout
    parser = argparse.ArgumentParser(prog="python -m scenarios.run", description=__doc__)
    parser.add_argument("scenario", nargs="?", help="scenario ID, e.g. D01")
    parser.add_argument("--list", action="store_true", help="list scenario IDs")
    parser.add_argument("--reset", action="store_true", help="return the stand to the seed state")
    parser.add_argument(
        "--debug",
        action="store_true",
        help=f"print the traceback of an unexpected error (or set {DEBUG_ENV}=1)",
    )
    args = parser.parse_args(argv)
    debug = args.debug or os.environ.get(DEBUG_ENV, "") not in ("", "0")

    def say(line: str = "") -> None:
        print(line, file=out)

    if args.list:
        for line in listing():
            say(line)
        return 0
    sid = (args.scenario or "").upper()
    module = REGISTRY.get(sid)
    if module is None:
        what = (
            f"Неизвестный сценарий {args.scenario!r}." if args.scenario else "Не указан сценарий."
        )
        print(f"{what} Запуск: make scenario S=<ID>. Доступны:", file=sys.stderr)
        for line in listing():
            print(f"  {line}", file=sys.stderr)
        return 2

    try:
        if args.reset:
            say(f"{sid}: сброс стенда в состояние seed…")
            module.reset()
            say("Готово.")
            return 0
        for line in header(module):
            say(line)
        out.flush()
        result, failures = execute(module)
        lines = verdict(module, result, failures)
    except (stand.StandError, httpx.HTTPError) as exc:
        print(f"\nСтенд не ответил: {exc}", file=sys.stderr)
        for note in common.error_notes(exc):
            print(note, file=sys.stderr)
        print("Проверьте make check; при необходимости make up и make reset.", file=sys.stderr)
        return 1
    except Exception as exc:  # noqa: BLE001 - no traceback and no verdict for the audience
        # A non-JSON answer (ValueError) or a bug in run()/check(): the run proved nothing,
        # so there is no verdict; the traceback is behind --debug.
        if debug:
            traceback.print_exc(file=sys.stderr)
        kind = "ответ не в формате JSON" if isinstance(exc, ValueError) else "внутренняя ошибка"
        print(f"\n{sid}: сценарий прерван ({kind}: {exc.__class__.__name__}).", file=sys.stderr)
        for note in common.error_notes(exc):
            print(note, file=sys.stderr)
        print(
            f"Вердикта нет. Подробности: make scenario S={sid} DEBUG=1; проверьте make check.",
            file=sys.stderr,
        )
        return 1
    for line in lines:
        say(line)
    return 0 if not failures else 1


if __name__ == "__main__":
    sys.exit(main())
