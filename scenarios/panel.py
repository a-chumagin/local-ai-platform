"""Demo page of the stand (spec.md §8.1, intent D20, plan.md step 17).

`make panel` serves one page on 127.0.0.1:${PANEL_PORT:-8200}. The page is static
HTML, CSS and JavaScript from `scenarios/panel_page/` with no external assets; it
talks only to this process's `/api/` endpoints. The process is on the `scenarios/`
side: it runs a scenario's `setup()` and its acts (`run_act`) one by one, builds the
map's frames from each act's real result (`frames`) and the verdict from the same
`check` as the CLI (PL4). It imports no service code and reaches the stand only
through the public APIs the scenarios already use.

No key or secret reaches the page: every response is scrubbed of the values in
`.env` and `.env.keys` and of the gateway's hashes of the virtual keys, and the
fields that hold a key (`token`, `key_name`) are masked.

A state-changing request (setup, an act: anything but GET, HEAD, OPTIONS) is refused
with 403 unless its Host is the panel's own (127.0.0.1 or localhost on its port) and
its Origin, when sent, is the panel's own too: another page in the same browser must
not reset the stand or run acts, directly or through DNS rebinding.
"""

from __future__ import annotations

import json
import os
import struct
import threading
import zlib
from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from pathlib import Path
from types import ModuleType
from typing import Any

import httpx
from fastapi import FastAPI, Request
from fastapi.responses import FileResponse, JSONResponse, RedirectResponse, Response

from scenarios import common, stand
from scenarios.run import OPTIONAL, REGISTRY

HOST = "127.0.0.1"
DEFAULT_PORT = "8200"
PAGE_DIR = Path(__file__).resolve().parent / "panel_page"
PAGE_FILES = {"panel.css": "text/css", "panel.js": "text/javascript"}

# The three parts of docs/scenarios.md and the short names of the mockup.
SESSIONS = (
    (
        "Занятие 1 · От прототипа к сервису",
        (("D01", "Обычный запрос"), ("D02", "Две команды"), ("D03", "Чужой ключ")),
    ),
    (
        "Занятие 2 · Надёжность и наблюдаемость",
        (
            ("D15", "Где сломалось"),
            ("D04", "Медленный провайдер или шлюз"),
            ("D05", "Провайдер упал"),
            ("D12", "Таймаут"),
            ("D13", "200, но неверно"),
            ("D10", "Персональные данные"),
            ("D11", "Алерты"),
        ),
    ),
    (
        "Занятие 3 · Стоимость и изменения",
        (
            ("D06", "Лимиты ключа"),
            ("D07", "Дорогая нагрузка"),
            ("D09", "Оптимизация"),
            ("D14", "Выпуск и откат"),
        ),
    ),
)
# The real-provider profile's model (spec.md §10); the map shows that node on only when
# the gateway lists it.
REAL_MODEL = "support-real"
# Optional scenarios (spec.md §8.3): index of their session in SESSIONS and the short
# name. They are listed, and may be set up or run, only while the gateway serves
# REAL_MODEL; offline the page shows nothing of them.
OPTIONAL_ITEMS = {"R01": (0, "Реальная модель")}
PROFILE_OFF = "Профиль real выключен: R01 доступен после make up PROFILE=real"
# Result fields that hold a key or its gateway hash; masked whatever their value.
MASKED_FIELDS = frozenset({"token", "key_name"})
MASK = "***"
# Names in .env whose values are secrets (spec.md §10).
ENV_SECRETS = ("LITELLM_MASTER_KEY", "LITELLM_SALT_KEY", "MOCK_PROVIDER_KEY", "POSTGRES_PASSWORD")


class Busy(RuntimeError):
    pass


class Panel:
    """The one scenario the page has picked and the state its acts share (the Result).
    One action at a time: the stand is a single shared thing."""

    def __init__(self, registry: Mapping[str, ModuleType]) -> None:
        self.registry = registry
        self.lock = threading.Lock()
        self.scenario: str | None = None
        self.state: common.Result = {}
        self.next_act = 0

    def setup(self, sid: str) -> dict[str, Any]:
        module = self.registry[sid]
        with self._exclusive():
            self.scenario, self.state, self.next_act = None, {}, 0
            module.setup()
            self.scenario = sid
        return {"scenario": sid, "next_act": 0}

    def act(self, sid: str, k: int) -> dict[str, Any]:
        module = self.registry[sid]
        with self._exclusive():
            if self.scenario != sid:
                raise OrderError("Сначала выберите сценарий: его подготовка ещё не выполнена")
            if k != self.next_act:
                raise OrderError(f"Следующий акт — {self.next_act + 1}, акты идут по порядку")
            result = module.run_act(k, self.state)
            self.next_act = k + 1
            out: dict[str, Any] = {
                "act": k,
                "result": result,
                "frames": module.frames(result),
                "last": self.next_act == len(module.ACTS),
            }
            if out["last"]:
                out["verdict"] = verdict(module, self.state)
            if (table := comparison(module, k, self.state)) is not None:
                out["comparison"] = table
            return out

    @contextmanager
    def _exclusive(self) -> Iterator[None]:
        if not self.lock.acquire(blocking=False):
            raise Busy("Стенд занят: дождитесь конца текущего шага")
        try:
            yield
        finally:
            self.lock.release()


class OrderError(RuntimeError):
    pass


def verdict(module: ModuleType, result: common.Result) -> dict[str, Any]:
    """The scenario's verdict from its own `check`, as the CLI prints it (PL4)."""
    failures = module.check(result)
    failed: dict[str, list[str]] = {}
    for failure in failures:
        failed.setdefault(failure.expectation, []).append(failure.detail)
    expectations = [
        {"text": text, "ok": key not in failed, "details": failed.get(key, [])}
        for key, text in module.EXPECTATIONS.items()
    ]
    other = [f.detail for f in failures if f.expectation not in module.EXPECTATIONS]
    return {
        "passed": not failures,
        "outcome": "ПРОЙДЕН" if not failures else f"НЕ ПРОЙДЕН (замечаний: {len(failures)})",
        "expectations": expectations,
        "other": other,
    }


def comparison_shown_after(module: ModuleType) -> tuple[int, ...]:
    """The acts after which the panel shows the scenario's «Сравнение» table: the pair's
    last act (intent session2-ab-pairs, Sab-5), or the acts a scenario names in
    `COMPARISON_SHOWN_AFTER` (D15: after act 4 and each later act, intent
    d15-more-failures); none for a scenario without a pair."""
    acts = getattr(module, "COMPARISON_ACTS", None)
    if not acts:
        return ()
    return tuple(getattr(module, "COMPARISON_SHOWN_AFTER", None) or (max(acts),))


def comparison(module: ModuleType, k: int, result: common.Result) -> dict[str, Any] | None:
    """The scenario's «Сравнение» table after act `k` when it is one of the acts the table
    is shown after: the same rows as the CLI report, from this session's observed
    results, an act not yet run a row of dashes; None for any other act or a scenario
    without a pair. A scenario with `COMPARISON_CASES` (D06, intent
    session3-limits-one-scenario, Sl-1) has one table per case: the one of act `k`."""
    if k not in comparison_shown_after(module):
        return None
    if hasattr(module, "COMPARISON_CASES"):
        return module.comparison(result, k).view()
    return module.comparison(result).view()


# --- secrets ------------------------------------------------------------------------


def secrets() -> set[str]:
    """Every secret value of the stand as it is now: .env secrets, virtual keys and their
    gateway hashes. Read per response: a scenario's setup may issue new keys."""
    values: set[str] = set()
    env = stand.read_env_file(stand.ENV_FILE) if stand.ENV_FILE.exists() else {}
    for name in ENV_SECRETS:
        if value := os.environ.get(name) or env.get(name):
            values.add(value)
    if stand.ENV_KEYS_FILE.exists():
        for value in stand.read_env_file(stand.ENV_KEYS_FILE).values():
            if value:
                values |= {value, stand.key_hash(value)}
    return {v for v in values if len(v) >= 8}


def scrub(value: Any, hidden: set[str]) -> Any:
    """`value` with key fields masked and every secret replaced, recursively."""
    if isinstance(value, Mapping):
        return {
            k: (MASK if k in MASKED_FIELDS and v is not None else scrub(v, hidden))
            for k, v in value.items()
        }
    if isinstance(value, list | tuple):
        return [scrub(v, hidden) for v in value]
    if isinstance(value, str):
        for secret in hidden:
            if secret in value:
                value = value.replace(secret, MASK)
        return value
    return value


# --- catalogue ------------------------------------------------------------------------


def catalogue(
    registry: Mapping[str, ModuleType], optional: Mapping[str, ModuleType] | None = None
) -> dict[str, Any]:
    """What the page needs to draw itself: sessions, scenarios with their acts, the 16
    fixtures, the URLs of the real UIs and whether the real profile is up. Optional
    scenarios join their session only while the real profile is up (spec.md §8.3)."""
    data = json.loads(stand.FIXTURES_FILE.read_text(encoding="utf-8"))
    env = stand.read_env_file(stand.ENV_FILE) if stand.ENV_FILE.exists() else {}
    base = common.urls(env)
    real = real_profile()
    shown = {sid: m for sid, m in (optional or {}).items() if real and sid in OPTIONAL_ITEMS}
    sessions = [
        {
            "name": name,
            "items": [
                {"id": sid, "label": label, "available": sid in registry} for sid, label in items
            ],
        }
        for name, items in SESSIONS
    ]
    for sid in shown:
        index, label = OPTIONAL_ITEMS[sid]
        sessions[index]["items"].append({"id": sid, "label": label, "available": True})
    return {
        "sessions": sessions,
        "scenarios": {sid: describe(module) for sid, module in {**registry, **shown}.items()},
        "fixtures": [{"ticket_id": r["ticket_id"], "text": r["text"]} for r in data["requests"]],
        "ui": {
            "gw": f"{base['gateway']}/ui",
            "phoenix": base["phoenix"],
            "mock": f"{base['mock']}/control",
            "alerts": f"{base['alerts']}/alerts",
        },
        "ports": {
            "app": base["app"].rsplit(":", 1)[-1],
            "phoenix": base["phoenix"].rsplit(":", 1)[-1],
            "alerts": base["alerts"].rsplit(":", 1)[-1],
        },
        "real_profile": real,
    }


def describe(module: ModuleType) -> dict[str, Any]:
    return {
        "id": module.ID,
        "title": module.TITLE,
        "goal": module.GOAL,
        "imitation": module.IMITATION,
        "acts": [
            {
                "name": a.name,
                "question": a.question,
                "ticket": a.ticket,
                "team": a.team,
                "model": a.model,
                "call": a.call,
                "direct": a.direct,
                "wait": a.wait,
            }
            for a in module.ACTS
        ],
    }


def real_profile() -> bool:
    """The gateway lists the real profile's model (`make up PROFILE=real`)."""
    try:
        gateway, mock = stand.connect()
    except stand.StandError:
        return False
    try:
        return REAL_MODEL in gateway.model_names()
    except (httpx.HTTPError, stand.StandError, ValueError, KeyError):
        return False
    finally:
        gateway.close()
        mock.close()


def trace_target(request_id: str) -> str:
    """The Phoenix page of a request's trace, or the Phoenix home if none is found."""
    phoenix = stand.connect_phoenix()
    try:
        ids = phoenix.trace_ids(request_id)
        return phoenix.trace_url(ids[-1]) if ids else phoenix.base_url
    except (httpx.HTTPError, stand.StandError):
        return phoenix.base_url
    finally:
        phoenix.close()


# --- favicon --------------------------------------------------------------------------


def favicon_png(size: int = 32) -> bytes:
    """The page's icon, drawn here so the page has no binary asset: a blue rounded square
    with a white request packet on a line (the map's colours)."""
    blue, white = (0x1A, 0x6B, 0xE0, 0xFF), (0xFF, 0xFF, 0xFF, 0xFF)
    clear = (0, 0, 0, 0)
    r, c = size * 0.2, size / 2
    rows = []
    for y in range(size):
        row = bytearray([0])  # filter: none
        for x in range(size):
            px, py = x + 0.5, y + 0.5
            dx = max(r - px, 0, px - (size - r))
            dy = max(r - py, 0, py - (size - r))
            pixel = blue if dx * dx + dy * dy <= r * r else clear
            if pixel is blue and (
                (px - c) ** 2 + (py - c) ** 2 <= (size * 0.17) ** 2
                or (abs(py - c) <= size * 0.05 and size * 0.16 <= px <= size * 0.84)
            ):
                pixel = white
            row += bytes(pixel)
        rows.append(bytes(row))

    def chunk(kind: bytes, data: bytes) -> bytes:
        body = kind + data
        return struct.pack(">I", len(data)) + body + struct.pack(">I", zlib.crc32(body))

    header = struct.pack(">IIBBBBB", size, size, 8, 6, 0, 0, 0)
    return (
        b"\x89PNG\r\n\x1a\n"
        + chunk(b"IHDR", header)
        + chunk(b"IDAT", zlib.compress(b"".join(rows)))
        + chunk(b"IEND", b"")
    )


FAVICON = favicon_png()


# Methods that change nothing; every other one passes `same_site` first.
SAFE_METHODS = frozenset({"GET", "HEAD", "OPTIONS"})
LOCAL_NAMES = ("127.0.0.1", "localhost")


def same_site(host: str | None, origin: str | None, panel_port: int) -> bool:
    """Whether a state-changing request comes from the panel's own page: Host is
    127.0.0.1 or localhost on the panel's port (not a rebound DNS name) and Origin, when
    the browser sends one, is http:// on that same host and port."""
    own = {f"{name}:{panel_port}" for name in LOCAL_NAMES}
    if (host or "").lower() not in own:
        return False
    return origin is None or origin.lower() in {f"http://{h}" for h in own}


# --- HTTP -----------------------------------------------------------------------------


def create_app(
    registry: Mapping[str, ModuleType] | None = None,
    panel_port: int | None = None,
    optional: Mapping[str, ModuleType] | None = None,
) -> FastAPI:
    registry = dict(REGISTRY if registry is None else registry)
    optional = {sid: m for sid, m in (OPTIONAL if optional is None else optional).items()}
    every = {**optional, **registry}
    panel = Panel(every)
    own_port = port() if panel_port is None else panel_port
    api = FastAPI(title="Демо-стенд", docs_url=None, redoc_url=None, openapi_url=None)

    @api.middleware("http")
    async def own_page_only(request: Request, call_next: Any) -> Response:
        if request.method not in SAFE_METHODS and not same_site(
            request.headers.get("host"), request.headers.get("origin"), own_port
        ):
            return JSONResponse({"error": "Запрос не со страницы панели отклонён"}, status_code=403)
        return await call_next(request)

    def reply(body: Any, status: int = 200) -> JSONResponse:
        return JSONResponse(scrub(body, secrets()), status_code=status)

    def failed(error: Exception) -> JSONResponse:
        message, status = failure(error)
        # What the act left undone (D15 act 7: the limit not put back), next to the error.
        return reply({"error": "\n".join([message, *common.error_notes(error)])}, status)

    def failure(error: Exception) -> tuple[str, int]:
        if isinstance(error, Busy | OrderError):
            return str(error), 409
        if isinstance(error, stand.StandError):
            return f"Стенд ответил ошибкой: {error}", 502
        if isinstance(error, httpx.HTTPError):
            return f"Стенд недоступен ({type(error).__name__}). Запущен ли make up?", 502
        return f"Непредвиденная ошибка панели: {type(error).__name__}", 500

    def known(sid: str) -> JSONResponse | None:
        if sid not in every:
            return reply({"error": f"Сценария {sid} пока нет на стенде"}, 404)
        if sid not in registry and not real_profile():
            # An optional scenario outside the real profile (spec.md §8.3): refused before
            # its setup or an act touches the stand.
            return reply({"error": PROFILE_OFF}, 409)
        return None

    @api.get("/", include_in_schema=False)
    def page() -> FileResponse:
        return FileResponse(PAGE_DIR / "index.html", media_type="text/html; charset=utf-8")

    @api.get("/favicon.ico", include_in_schema=False)
    def favicon() -> Response:
        return Response(FAVICON, media_type="image/png")

    @api.get("/{name}", include_in_schema=False)
    def asset(name: str) -> Any:
        if name not in PAGE_FILES:
            return reply({"error": "Не найдено"}, 404)
        return FileResponse(PAGE_DIR / name, media_type=f"{PAGE_FILES[name]}; charset=utf-8")

    @api.get("/api/scenarios")
    def scenarios() -> JSONResponse:
        return reply(catalogue(registry, optional))

    @api.post("/api/scenarios/{sid}/setup")
    def setup(sid: str) -> JSONResponse:
        if missing := known(sid):
            return missing
        try:
            return reply(panel.setup(sid))
        except Exception as error:  # every failure becomes a message on the page
            return failed(error)

    @api.post("/api/scenarios/{sid}/acts/{k}")
    def act(sid: str, k: int) -> JSONResponse:
        if missing := known(sid):
            return missing
        if not 0 <= k < len(every[sid].ACTS):
            return reply({"error": f"У сценария {sid} нет акта {k + 1}"}, 404)
        try:
            return reply(panel.act(sid, k))
        except Exception as error:  # every failure becomes a message on the page
            return failed(error)

    @api.get("/api/trace/{request_id}")
    def trace(request_id: str) -> RedirectResponse:
        return RedirectResponse(trace_target(request_id), status_code=307)

    return api


def port() -> int:
    env = stand.read_env_file(stand.ENV_FILE) if stand.ENV_FILE.exists() else {}
    return int(os.environ.get("PANEL_PORT") or env.get("PANEL_PORT") or DEFAULT_PORT)


def main() -> None:
    import uvicorn

    print(f"Демо-стенд: http://{HOST}:{port()}  (Ctrl+C — остановить)", flush=True)
    uvicorn.run(create_app(), host=HOST, port=port(), log_level="warning")


if __name__ == "__main__":
    main()
