"""Saved outputs for a failed live demo (spec.md §8.2; program, "Проверка перед
репетицией": "Подготовить сохранённые результаты на случай сбоя живого демо").

`make demo-outputs` resets the stand before every registered scenario, runs it the way
`make scenario S=<ID>` does (`run.main`) and writes its Russian output to
`docs/demo-output/<ID>.txt`; the stand is reset once more at the end. An output is
written only if the scenario passed and the text holds no secret: no value of `.env` or
`.env.keys` (read after the run, so the keys the run used) and nothing shaped like a key
(invariants 1, 2). A failed or refused scenario keeps its previous file and makes the
command fail.
"""

from __future__ import annotations

import io
import re
import sys
from pathlib import Path

from scenarios import common, run, stand

OUTPUT_DIR = stand.ROOT / "docs" / "demo-output"
# Shapes of a secret that must never be in a saved output: a gateway key (master or
# virtual, `sk-…`), the mock provider's key (`mock-<hex>`), and a long hex string (the
# salt key, the database password, a gateway hash of a key). Trace ids are 32 hex digits
# and stay below the bound.
KEY_LIKE = re.compile(r"sk-[A-Za-z0-9_-]{8,}|mock-[0-9a-f]{16,}|[0-9a-fA-F]{40,}")
# Names in .env whose values are secrets (spec.md §10).
ENV_SECRETS = ("LITELLM_MASTER_KEY", "LITELLM_SALT_KEY", "MOCK_PROVIDER_KEY", "POSTGRES_PASSWORD")


def secret_values() -> set[str]:
    """Secret values of the stand right now: the .env secrets and every virtual key."""
    env = stand.read_env_file(stand.ENV_FILE)
    values = {env[name] for name in ENV_SECRETS if env.get(name)}
    values |= {v for v in stand.read_env_file(stand.ENV_KEYS_FILE).values() if v}
    return values


def leaks(text: str, secrets: set[str]) -> list[str]:
    """What in `text` is a known secret or looks like a key; never the value itself."""
    found = [f"значение секрета ({len(s)} символов)" for s in secrets if s in text]
    found += [f"похоже на ключ: {m.group()[:6]}…" for m in KEY_LIKE.finditer(text)]
    return found


def save(sid: str, out_dir: Path = OUTPUT_DIR) -> tuple[bool, str]:
    """Reset, run one scenario, write its output; (written, what happened)."""
    common.reset_stand()
    buffer = io.StringIO()
    code = run.main([sid], out=buffer)
    text = buffer.getvalue()
    if code != 0:
        return False, f"сценарий не пройден (код {code}), файл не обновлён"
    found = leaks(text, secret_values())
    if found:
        return False, f"в выводе секрет: {'; '.join(found)}; файл не записан"
    out_dir.mkdir(parents=True, exist_ok=True)
    (out_dir / f"{sid}.txt").write_text(text, encoding="utf-8")
    return True, f"{out_dir.relative_to(stand.ROOT) / f'{sid}.txt'}"


def main(argv: list[str] | None = None) -> int:
    ids = [s.upper() for s in (argv if argv is not None else sys.argv[1:])] or list(run.REGISTRY)
    unknown = [sid for sid in ids if sid not in run.REGISTRY]
    if unknown:
        print(f"Неизвестные сценарии: {', '.join(unknown)}", file=sys.stderr)
        return 2
    failed = []
    try:
        for sid in ids:
            print(f"{sid}: сброс стенда и прогон…", flush=True)
            written, what = save(sid)
            print(f"{sid}: {what}", flush=True)
            if not written:
                failed.append(sid)
    finally:
        common.reset_stand()
        print("Стенд сброшен (make reset).")
    if failed:
        print(f"Не сохранены: {', '.join(failed)}", file=sys.stderr)
        return 1
    print(f"Сохранено выводов: {len(ids)} в {OUTPUT_DIR.relative_to(stand.ROOT)}/")
    return 0


if __name__ == "__main__":
    sys.exit(main())
