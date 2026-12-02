"""Guard of `make up PROFILE=real` (spec.md §10, D17).

Runs before any docker command of the real-provider profile and refuses
(exit 1, a Russian message on stderr) unless the external env file:

- lies outside this repository (invariant 2: it holds a real key);
- exists and is readable by its owner only (mode 600);
- sets REAL_LLM_API_BASE, REAL_LLM_API_KEY and REAL_LLM_MODEL to non-empty values;
- defines no other variable: Compose reads the file after `.env`, so a same-named
  variable in it (POSTGRES_PASSWORD, LITELLM_MASTER_KEY, ...) would override `.env`.

It never prints a value. Usage: real_profile_guard.py <env file>.
"""

from __future__ import annotations

import re
import stat
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
REQUIRED = ("REAL_LLM_API_BASE", "REAL_LLM_API_KEY", "REAL_LLM_MODEL")
NAME = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")
HINT = "Как создать файл и выпустить ключ курса: docs/deployment.md, «Профиль real»."


def parse_env(text: str) -> dict[str, str]:
    """KEY=VALUE lines as Compose reads an env file: blank lines and # comments
    skipped, an optional `export ` prefix, one pair of matching quotes removed."""
    values: dict[str, str] = {}
    for raw in text.splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, value = line.partition("=")
        key = key.strip().removeprefix("export ").strip()
        value = value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in "'\"":
            value = value[1:-1]
        values[key] = value
    return values


def extras(text: str) -> list[str]:
    """What the file defines besides REQUIRED, without a value: the variable names, and
    the numbers of the lines that are neither a comment nor `NAME=VALUE` (Compose reads
    a bare `NAME` as a variable from the shell). A line's text is printed only when it
    is a plain name, so a pasted key is never echoed."""
    found: list[str] = []
    for number, raw in enumerate(text.splitlines(), start=1):
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        key = line.partition("=")[0].strip().removeprefix("export ").strip()
        if key in REQUIRED and "=" in line:
            continue
        if NAME.fullmatch(key):
            if key not in found:
                found.append(key)
        else:
            found.append(f"строка {number}")
    return found


def problems(path: Path) -> list[str]:
    """Why the real profile must not start with this env file; [] when it may."""
    resolved = path.expanduser().resolve()
    if resolved == ROOT or ROOT in resolved.parents:
        return [
            f"файл {path} лежит внутри репозитория; ключ курса хранится только вне него "
            "(по умолчанию ~/.config/local-ai-platform/real.env)"
        ]
    if not resolved.is_file():
        return [f"нет файла {path} с переменными профиля real"]
    mode = stat.S_IMODE(resolved.stat().st_mode)
    if mode & 0o077:
        return [f"файл {path} доступен не только владельцу (права {mode:o}); выполните chmod 600"]
    text = resolved.read_text(encoding="utf-8")
    values = parse_env(text)
    found = [
        f"в файле {path} не задана переменная {name}" for name in REQUIRED if not values.get(name)
    ]
    if extra := extras(text):
        found.append(
            f"в файле {path} есть лишнее: {', '.join(extra)}; разрешены только "
            f"{', '.join(REQUIRED)} (Compose читает файл после .env, и одноимённая "
            "переменная подменила бы значение из .env)"
        )
    return found


def main(argv: list[str]) -> int:
    if len(argv) != 2 or not argv[1]:
        print("Профиль real: не указан файл с переменными (REAL_ENV_FILE).", file=sys.stderr)
        return 1
    found = problems(Path(argv[1]))
    if not found:
        return 0
    print("Профиль real не запущен:", file=sys.stderr)
    for problem in found:
        print(f"  - {problem}", file=sys.stderr)
    print(HINT, file=sys.stderr)
    return 1


if __name__ == "__main__":
    sys.exit(main(sys.argv))
