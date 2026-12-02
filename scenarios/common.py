"""What every scenario shares (plan.md PL4, spec.md §8, §11).

A scenario module exports `setup()`, `run() -> Result`, `check(Result) ->
list[Failure]` and `reset()`, plus its Russian texts (PL5). `Result` is
plain JSON-like data: only what the app, the gateway and the mock returned,
so `check` can be tested on recorded results and the printed verdict is the
test verdict. This module holds the stand connection used by `run()`, the
spend polling, the normalization e2e compares two runs with, and the
fixed-width table of the output.
"""

from __future__ import annotations

import json
import time
from collections.abc import Callable, Iterator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime
from typing import Any

import httpx

from scenarios import stand

Result = dict[str, Any]

# Fields whose values differ between two runs of the same scenario by design:
# ids generated per request, per seeded key or per trace, durations (span
# durations measured by Phoenix, call and wait times), the number of polls a
# wait took (D05 recovery) and the free text of an alert (D11). Timestamps are
# never put into a Result. e2e compares results with these fields removed.
VOLATILE_FIELDS = frozenset(
    {
        "request_id",
        "request_id_header",
        "token",
        "key_name",
        "trace_id",
        "trace_url",
        "duration_ms",
        "polls",
        # Text of an alert as the gateway wrote it: holds measured times and spend.
        "alert_text",
        # D15 act 4's measured times (from the send, the gateway's restart, the log
        # lookup); what they must show is kept as flags next to them (`in_window`,
        # `restarted`) and checked by the scenario.
        "arrived_ms",
        "kill_ms",
        "answered_ms",
        "ready_s",
        "waited_s",
    }
)
# Costs are compared to 1e-9 test USD (T4); rounding removes float noise of
# the gateway summing the same costs in a different batch order.
FLOAT_DIGITS = 9


@dataclass(frozen=True)
class Failure:
    """One unmet expectation: the id of an entry of the scenario's EXPECTATIONS and
    what was observed, in Russian (PL5)."""

    expectation: str
    detail: str


@dataclass(frozen=True)
class Act:
    """One act of a scenario as the demo page runs it (spec.md §8.1): one click of
    "Обработать обращение". `keys` are the fields of the scenario's Result the act
    writes; the act's own result is those fields (`act_result`). The texts are Russian
    (D13): the act's name, the question to the room, and the demo settings shown in the
    app view (team, model, what is called). `direct` marks an act that calls the gateway
    itself rather than through the app; `wait` names a wait inside the act."""

    name: str
    question: str
    ticket: str
    keys: tuple[str, ...]
    team: str
    model: str
    call: str
    direct: bool = False
    wait: str | None = None


def act_result(acts: Sequence[Act], k: int, result: Mapping[str, Any]) -> Result:
    """The result of act `k`: its number and the Result fields it writes, taken from the
    Result as it stands after the act (the panel) or after the whole run (a recording)."""
    return {"act": k, **{key: result[key] for key in acts[k].keys if key in result}}


def run_acts(run_act: Callable[[int, Result], Result], count: int) -> Result:
    """The CLI's `run()`: every act in order on one state, which is the Result (PL4)."""
    state: Result = {}
    for k in range(count):
        run_act(k, state)
    return state


def normalize(value: Any) -> Any:
    """A Result without the fields that legitimately differ between runs (invariant 4)."""
    if isinstance(value, Mapping):
        return {k: normalize(v) for k, v in value.items() if k not in VOLATILE_FIELDS}
    if isinstance(value, list | tuple):
        return [normalize(v) for v in value]
    if isinstance(value, float):
        return round(value, FLOAT_DIGITS)
    return value


# --- fixtures ---------------------------------------------------------------


def fixtures() -> list[dict[str, str]]:
    """The 16 synthetic requests with their expected labels (spec.md §4)."""
    return json.loads(stand.FIXTURES_FILE.read_text(encoding="utf-8"))["requests"]


def fixture(ticket_id: str) -> dict[str, str]:
    return next(r for r in fixtures() if r["ticket_id"] == ticket_id)


# --- stand ------------------------------------------------------------------


@dataclass
class Stand:
    """Clients of one scenario step: gateway admin API, mock control, the app."""

    env: dict[str, str]
    keys: dict[str, str]
    gateway: stand.Gateway
    mock: stand.MockControl
    app: httpx.Client

    def mock_requests(self) -> dict[str, int]:
        """Requests that reached each mock deployment so far (spec.md §3)."""
        deployments = self.mock.state()["deployments"]
        return {name: d["requests"] for name, d in deployments.items()}

    def app_post(
        self, path: str, body: Mapping[str, Any], headers: Mapping[str, str] | None = None
    ) -> dict[str, Any]:
        """One app call as its caller sees it: status, X-Request-ID header and JSON body."""
        response = self.app.post(path, json=dict(body), headers=dict(headers or {}))
        return {
            "status": response.status_code,
            "request_id_header": response.headers.get("x-request-id"),
            "body": response.json(),
        }


@contextmanager
def connect() -> Iterator[Stand]:
    env = stand.read_env_file(stand.ENV_FILE)
    gateway, mock = stand.connect()
    app = httpx.Client(base_url=stand.app_url(env), timeout=60)
    try:
        keys = stand.read_env_file(stand.ENV_KEYS_FILE)
        yield Stand(env, keys, gateway, mock, app)
    finally:
        app.close()
        gateway.close()
        mock.close()


def ensure_seed() -> None:
    """Seeded teams and keys present, mock in `ok` with zero counters; spend is kept.

    For scenarios whose result does not depend on spend (cheap, no wait)."""
    with connect() as s:
        stand.seed(s.gateway)
        s.mock.reset()


def reset_stand() -> None:
    """`make reset`: the seed state, baseline spend written (spec.md §10)."""
    with connect() as s:
        stand.reset(s.gateway, s.mock)


def error_notes(error: BaseException) -> list[str]:
    """The notes a scenario attached to an act's error (`add_note`), for the CLI and the
    panel to show next to it: fixed texts that never carry a key or a response body
    (D15 act 7: the limit not put back)."""
    return [note for note in getattr(error, "__notes__", ()) if isinstance(note, str)]


def poll[T](read: Callable[[], T], done: Callable[[T], bool], timeout: float | None = None) -> T:
    """Call `read` until `done` holds or the spend write deadline passes (S7); return the
    last value either way, so `check` judges what the stand actually showed."""
    deadline = time.monotonic() + (stand.SPEND_WAIT_S if timeout is None else timeout)
    while True:
        value = read()
        if done(value) or time.monotonic() > deadline:
            return value
        time.sleep(0.25)


# --- traces -----------------------------------------------------------------


def span_duration_ms(span: Mapping[str, Any]) -> float:
    """Duration of a Phoenix span from its start and end times, in milliseconds."""
    start = datetime.fromisoformat(span["start_time"])
    end = datetime.fromisoformat(span["end_time"])
    return round((end - start).total_seconds() * 1000, 1)


def span_tree(spans: Sequence[Mapping[str, Any]]) -> list[tuple[int, Mapping[str, Any]]]:
    """Spans of one trace as Phoenix returned them, in tree order with their depth:
    each parent before its children, siblings by start time, then name. A span whose
    parent is not in the list is a root."""
    ids = {span["context"]["span_id"] for span in spans}
    children: dict[str | None, list[Mapping[str, Any]]] = {}
    for span in spans:
        parent = span["parent_id"] if span["parent_id"] in ids else None
        children.setdefault(parent, []).append(span)
    ordered: list[tuple[int, Mapping[str, Any]]] = []

    def visit(parent: str | None, depth: int) -> None:
        for span in sorted(children.get(parent, []), key=lambda s: (s["start_time"], s["name"])):
            ordered.append((depth, span))
            visit(span["context"]["span_id"], depth + 1)

    visit(None, 0)
    return ordered


# --- output -----------------------------------------------------------------


def urls(env: Mapping[str, str]) -> dict[str, str]:
    """Base URLs from the configured host ports (spec.md §2, §8)."""
    return {
        "gateway": stand.gateway_url(env),
        "app": stand.app_url(env),
        "mock": stand.mock_url(env),
        "phoenix": stand.phoenix_url(env),
        "alerts": stand.alerts_url(env),
    }


# The cell of an act that has not run (intent session2-ab-pairs, Sab-5): never the
# expected value.
NOT_RUN = "—"


@dataclass(frozen=True)
class Comparison:
    """The «Сравнение» table of a pair of acts (intent session2-ab-pairs, Sab-5): the one
    source of its rows for the CLI report and the demo page. A scenario with a pair
    exports `COMPARISON_ACTS` (the pair's act numbers) and `comparison(Result) ->
    Comparison`, built from the observed results only; a row of an act not yet run is
    NOT_RUN in every cell but its label. `notes` are sentences under the table. The
    panel shows it after the pair's last act, or after each act of an optional
    `COMPARISON_SHOWN_AFTER`. A scenario with several cases (D06, intent
    session3-limits-one-scenario, Sl-1) also exports `COMPARISON_CASES` and takes the act
    as `comparison(Result, after_act)`: one table per case."""

    title: str
    headers: tuple[str, ...]
    rows: list[list[Any]]
    notes: tuple[str, ...] = ()

    def table(self) -> list[str]:
        return table(self.headers, self.rows)

    def view(self) -> dict[str, Any]:
        """The same table for the demo page: cells as `table` prints them and which
        columns it right-aligns."""
        return {
            "title": self.title,
            "headers": list(self.headers),
            "rows": [[cell(c) for c in row] for row in self.rows],
            "numeric": numeric_columns(self.rows, len(self.headers)),
            "notes": list(self.notes),
        }


def not_run_row(label: Any, columns: int) -> list[Any]:
    return [label, *[NOT_RUN] * (columns - 1)]


def table(headers: Sequence[str], rows: Sequence[Sequence[Any]]) -> list[str]:
    """A fixed-width plain-text table; numbers right-aligned."""
    cells = [[str(h) for h in headers]] + [[cell(c) for c in r] for r in rows]
    widths = [max(len(row[i]) for row in cells) for i in range(len(headers))]
    numeric = numeric_columns(rows, len(headers))

    def line(row: Sequence[str]) -> str:
        parts = [
            c.rjust(w) if num else c.ljust(w)
            for c, w, num in zip(row, widths, numeric, strict=True)
        ]
        return "  ".join(parts).rstrip()

    rule = "  ".join("-" * w for w in widths)
    return [line(cells[0]), rule, *(line(r) for r in cells[1:])]


def cell(value: Any) -> str:
    """A table cell as `table` prints it."""
    return "" if value is None else str(value)


def numeric_columns(rows: Sequence[Sequence[Any]], columns: int) -> list[bool]:
    """Which columns `table` right-aligns: every value in them is a number."""
    return [
        all(_is_number(r[i]) for r in rows if r[i] is not None) and bool(rows)
        for i in range(columns)
    ]


def _is_number(value: Any) -> bool:
    return isinstance(value, int | float) and not isinstance(value, bool)


def usd(value: float | None) -> str:
    return "—" if value is None else f"{value:.6f}"


def error_type(body: Any) -> str | None:
    """`error.type` of a gateway or app error body."""
    if isinstance(body, Mapping) and isinstance(body.get("error"), Mapping):
        return body["error"].get("type")
    return None
