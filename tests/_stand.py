"""Where the local stand is and whether it is up (PL3).

Integration and e2e tests never start the stand; they call `require_stand`
and stop early with a clear message when it is down. Run as a script it is
the guard of `make test` and `make e2e`.
"""

from __future__ import annotations

import os
import sys
from pathlib import Path

import httpx

ROOT = Path(__file__).resolve().parent.parent
ENV_FILE = ROOT / ".env"
# Default host port of the gateway (spec.md §2); LITELLM_PORT overrides it.
DEFAULT_LITELLM_PORT = "4100"
# Default host port of the mock provider (spec.md §2); MOCK_PORT overrides it.
DEFAULT_MOCK_PORT = "8180"
# Default host port of the app (spec.md §2); APP_PORT overrides it.
DEFAULT_APP_PORT = "8100"


def read_env(path: Path = ENV_FILE) -> dict[str, str]:
    """Parse the local .env (KEY=VALUE lines); missing file gives {}."""
    if not path.is_file():
        return {}
    values: dict[str, str] = {}
    for raw in path.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, value = line.partition("=")
        values[key.strip()] = value.strip()
    return values


def gateway_url(env: dict[str, str] | None = None) -> str:
    env = read_env() if env is None else env
    if url := os.environ.get("LITELLM_BASE_URL"):
        return url.rstrip("/")
    port = os.environ.get("LITELLM_PORT") or env.get("LITELLM_PORT") or DEFAULT_LITELLM_PORT
    return f"http://127.0.0.1:{port}"


def mock_url(env: dict[str, str] | None = None) -> str:
    env = read_env() if env is None else env
    port = os.environ.get("MOCK_PORT") or env.get("MOCK_PORT") or DEFAULT_MOCK_PORT
    return f"http://127.0.0.1:{port}"


def app_url(env: dict[str, str] | None = None) -> str:
    env = read_env() if env is None else env
    port = os.environ.get("APP_PORT") or env.get("APP_PORT") or DEFAULT_APP_PORT
    return f"http://127.0.0.1:{port}"


def stand_problem() -> str | None:
    """None when this project's gateway answers, else what is wrong.

    The master key check makes sure the answering gateway is this stand and
    not another service that happens to listen on the same port.
    """
    env = read_env()
    url = gateway_url(env)
    master_key = os.environ.get("LITELLM_MASTER_KEY") or env.get("LITELLM_MASTER_KEY")
    if not master_key:
        return "no .env with LITELLM_MASTER_KEY: run 'make up' first"
    try:
        httpx.get(f"{url}/health/liveliness", timeout=3).raise_for_status()
        auth = httpx.get(
            f"{url}/v1/models", headers={"Authorization": f"Bearer {master_key}"}, timeout=5
        )
    except httpx.HTTPError as exc:
        return f"the gateway does not answer at {url} ({exc.__class__.__name__}): run 'make up'"
    if auth.status_code != 200:
        return (
            f"the gateway at {url} rejects this stand's master key "
            f"(HTTP {auth.status_code}): another service may hold the port; "
            "set LITELLM_PORT in .env and run 'make up'"
        )
    return None


def require_stand() -> None:
    """Stop the pytest session at once when the stand is down (PL3)."""
    import pytest

    if problem := stand_problem():
        pytest.exit(f"The stand is down: {problem}", returncode=3)


if __name__ == "__main__":
    if problem := stand_problem():
        print(f"The stand is down: {problem}", file=sys.stderr)
        sys.exit(1)
