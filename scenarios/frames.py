"""Frames of the stand map on the demo page (spec.md §8.1, invariant 3).

A scenario's `frames(act_result)` turns the result of one act into the steps the page
shows: a caption, the edge the packet moves along, lit, successful and failed edges,
node states, badges, metric cards and, at the step where the employee sees it, the app
view. Frames are built after the act from its real result only; this module holds the
map's vocabulary, the frame builder that checks it, and the helpers that read app and
gateway calls, so every scenario draws the same things the same way. Texts are Russian
(D13).
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping, Sequence
from typing import Any

# Nodes and edges of the map (spec.md §8.1; geometry lives in the page).
NODES = ("client", "app", "gw", "primary", "backup", "real", "phoenix", "pg", "alerts")
EDGES = (
    "client_app",
    "app_gw",
    "gw_primary",
    "gw_backup",
    "gw_real",
    "app_phoenix",
    "gw_phoenix",
    "gw_pg",
    "gw_alerts",
)
NODE_STATES = ("active", "ok", "err", "cool", "off", "idle")
KINDS = ("ok", "err", "warn", "info", "")
PATH_OUT = ("client_app", "app_gw")
DIRECT = "запрос напрямую в шлюз"
DEPLOYMENT_EDGE = {"primary": "gw_primary", "backup": "gw_backup", "real": "gw_real"}

Frame = dict[str, Any]


def frame(
    caption: str,
    *,
    packet: str | None = None,
    back: bool = False,
    lit: Iterable[str] = (),
    ok: Iterable[str] = (),
    err: Iterable[str] = (),
    nodes: Mapping[str, str] | None = None,
    badges: Mapping[str, tuple[str, str]] | None = None,
    cards: Iterable[tuple[str, Any, str]] = (),
    view: Mapping[str, Any] | None = None,
    wait: str | None = None,
) -> Frame:
    """One step of the map. `badges` maps a node to (text, kind); `cards` are
    (label, value, kind) and accumulate on the page from step to step."""
    lit, ok, err = list(lit), list(ok), list(err)
    nodes = dict(nodes or {})
    badges = dict(badges or {})
    for edge in [*lit, *ok, *err, *([packet] if packet else [])]:
        if edge not in EDGES:
            raise ValueError(f"unknown edge {edge!r}")
    for node, state in nodes.items():
        if node not in NODES or state not in NODE_STATES:
            raise ValueError(f"unknown node state {node!r}={state!r}")
    for node, (_text, kind) in badges.items():
        if node not in NODES or kind not in KINDS:
            raise ValueError(f"unknown badge {node!r} {kind!r}")
    out: Frame = {
        "caption": caption,
        "packet": {"edge": packet, "back": back} if packet else None,
        "lit": lit,
        "ok": ok,
        "err": err,
        "nodes": nodes,
        "badges": {n: {"text": str(t), "kind": k} for n, (t, k) in badges.items()},
        "cards": [
            {"label": label, "value": text(value), "kind": kind} for label, value, kind in cards
        ],
    }
    if view is not None:
        out["view"] = dict(view)
    if wait is not None:
        out["wait"] = wait
    return out


def wait_step(
    reason: str,
    *,
    why: str | None = None,
    nodes: Mapping[str, str] | None = None,
    badges: Mapping[str, tuple[str, str]] | None = None,
) -> Frame:
    """A wait inside an act as its own step (spec.md §8.1): the caption is the wait and
    its reason, never appended to the caption of another step."""
    caption = reason[:1].upper() + reason[1:]
    return frame(f"{caption} — {why}" if why else caption, nodes=nodes, badges=badges, wait=reason)


# --- formatting -----------------------------------------------------------------


def text(value: Any) -> str:
    """A value as the page shows it; a missing one as a dash."""
    if value is None:
        return "—"
    if isinstance(value, bool):
        return "да" if value else "нет"
    if isinstance(value, float):
        return f"{value:.6f}".rstrip("0").rstrip(".")
    return str(value)


def usd(value: Any) -> str:
    """Test USD with up to six decimals ("$0.0009")."""
    if not isinstance(value, int | float) or isinstance(value, bool):
        return "—"
    return "$" + (f"{value:.6f}".rstrip("0").rstrip(".") or "0")


def seconds(ms: Any) -> str:
    """Milliseconds as seconds with a Russian decimal comma ("4,2 с")."""
    if not isinstance(ms, int | float) or isinstance(ms, bool):
        return "—"
    return f"{ms / 1000:.1f}".replace(".", ",") + " с"


def plural(n: int, one: str, few: str, many: str) -> str:
    """Russian plural form of a count: 1 вызов, 2 вызова, 5 вызовов."""
    if n % 10 == 1 and n % 100 != 11:
        return one
    if 2 <= n % 10 <= 4 and not 12 <= n % 100 <= 14:
        return few
    return many


def calls(n: Any) -> str:
    if not isinstance(n, int):
        return f"{text(n)} вызовов"
    return f"{n} {plural(n, 'вызов', 'вызова', 'вызовов')}"


def http_kind(status: Any) -> str:
    return "ok" if status == 200 else "err"


# --- reading calls ----------------------------------------------------------------


def body_of(call: Mapping[str, Any]) -> Mapping[str, Any]:
    body = call.get("body")
    return body if isinstance(body, Mapping) else {}


def app_error(call: Mapping[str, Any]) -> Mapping[str, Any]:
    """`error` of an app answer as the scenario recorded it, or {}."""
    error = body_of(call).get("error")
    return error if isinstance(error, Mapping) else {}


def app_view(call: Mapping[str, Any], ticket_id: str, **extra: Any) -> dict[str, Any]:
    """What the employee sees for one app call recorded as `Stand.app_post` returns it
    (status, header, body): the answer, or the error in plain words."""
    body = body_of(call)
    status = call.get("status")
    view: dict[str, Any] = {"kind": "answer" if status == 200 else "error", "status": status}
    view["ticket_id"] = ticket_id
    view["request_id"] = body.get("request_id") or app_error(call).get("request_id")
    if status == 200:
        for name in ("category", "priority", "summary", "suggested_reply", "model", "cost_usd"):
            view[name] = body.get(name)
        view["usage"] = body.get("usage")
        view["gateway"] = body.get("gateway")
    else:
        error = app_error(call)
        view["error_type"] = error.get("type")
        view["upstream_status"] = error.get("upstream_status")
        view["upstream_type"] = error.get("upstream_type")
    view.update(extra)
    return view


def brief_view(entry: Mapping[str, Any], ticket_id: str | None, **extra: Any) -> dict[str, Any]:
    """The app view of a call a scenario recorded in short form (status, model, cost,
    error fields), as in a series of requests."""
    status = entry.get("status")
    view: dict[str, Any] = {
        "kind": "answer" if status == 200 else "error",
        "brief": True,
        "status": status,
        "ticket_id": entry.get("ticket_id") or ticket_id,
        "model": entry.get("model"),
        "cost_usd": entry.get("cost_usd"),
        "usage": entry.get("usage"),
        "category": entry.get("category"),
        "priority": entry.get("priority"),
        "error_type": entry.get("error_type"),
        "upstream_status": entry.get("upstream_status"),
        "upstream_type": entry.get("upstream_type") or entry.get("error"),
    }
    view.update(extra)
    return view


def direct_view(call: Mapping[str, Any], ticket_id: str | None, **extra: Any) -> dict[str, Any]:
    """A call the scenario sent to the gateway itself: no app answer to show, only what
    the gateway returned."""
    headers = call.get("headers") if isinstance(call.get("headers"), Mapping) else {}
    view: dict[str, Any] = {
        "kind": "direct",
        "status": call.get("status"),
        "ticket_id": ticket_id,
        "model": call.get("model"),
        "served_by": call.get("served_by"),
        "error_type": call.get("error_type"),
        "cost_usd": call.get("cost_usd"),
        "headers": dict(headers),
    }
    view.update(extra)
    return view


def counted(mock: Mapping[str, Any], deployment: str) -> tuple[Any, Any]:
    """(requests, injected) of a deployment in the mock's counters, (None, None) if absent."""
    entry = mock.get(deployment) if isinstance(mock, Mapping) else None
    entry = entry if isinstance(entry, Mapping) else {}
    return entry.get("requests"), entry.get("injected")


def counter_badge(mock: Mapping[str, Any], deployment: str) -> tuple[str, str] | None:
    """A badge for a deployment from the mock's counters: "200 · 3 вызова" style, with the
    failures the mock injected; None when the deployment was not called."""
    requests, injected = counted(mock, deployment)
    if not requests:
        return None
    if injected:
        return f"сбой {injected}/{requests}", "err"
    return f"200 · {calls(requests)}", "ok"


# --- requests in order (spec.md §8.1, "Order of frames") ----------------------------
#
# A request is told hop by hop from its origin: out along the path, back the same way,
# and the app view changes only on the last return step. The helpers below build those
# steps from a path, so every scenario draws a request the same way; a scenario gives
# the caption of each step and the badges, cards and node states read from its result.

# Edges a request travels along; a packet on any other edge (spend, traces, alerts) is
# not part of a request.
REQUEST_EDGES = ("client_app", "app_gw", "gw_primary", "gw_backup", "gw_real")
EDGE_ENDS = {
    "client_app": ("client", "app"),
    "app_gw": ("app", "gw"),
    "gw_primary": ("gw", "primary"),
    "gw_backup": ("gw", "backup"),
    "gw_real": ("gw", "real"),
}
# A hop: (step name, edge or None for a step inside the app, back).
Hop = tuple[str, str | None, bool]


def app_call_path(deployment: str = "primary") -> list[Hop]:
    """One app request answered by a deployment: employee → app → gateway → deployment
    and back."""
    edge = DEPLOYMENT_EDGE[deployment]
    return [
        ("send", "client_app", False),
        ("gateway", "app_gw", False),
        ("call", edge, False),
        ("answer", edge, True),
        ("app", "app_gw", True),
        ("employee", "client_app", True),
    ]


def workflow_path(deployment: str = "primary") -> list[Hop]:
    """A workflow request (spec.md §7.1): classify (out to the deployment and back to the
    app), the app's own context step, respond (out and back), the answer to the employee."""
    edge = DEPLOYMENT_EDGE[deployment]
    return [
        ("send", "client_app", False),
        ("classify_gateway", "app_gw", False),
        ("classify_call", edge, False),
        ("classify_answer", edge, True),
        ("classify_app", "app_gw", True),
        ("context", None, False),
        ("respond_gateway", "app_gw", False),
        ("respond_call", edge, False),
        ("respond_answer", edge, True),
        ("respond_app", "app_gw", True),
        ("employee", "client_app", True),
    ]


def refused_path() -> list[Hop]:
    """An app request the gateway refuses itself: it never reaches a deployment."""
    return [
        ("send", "client_app", False),
        ("gateway", "app_gw", False),
        ("refused", "app_gw", True),
        ("employee", "client_app", True),
    ]


def direct_path(deployment: str = "primary") -> list[Hop]:
    """A request the scenario sends to the gateway itself, answered by a deployment."""
    edge = DEPLOYMENT_EDGE[deployment]
    return [("call", edge, False), ("answer", edge, True)]


def request(
    path: Sequence[Hop],
    captions: Mapping[str, str],
    *,
    view: Mapping[str, Any] | None,
    status: Any = None,
    extra: Mapping[str, Mapping[str, Any]] | None = None,
    counter: str | None = None,
) -> list[Frame]:
    """The steps of one request along `path`, one frame per hop, with the caption of
    each step. The packet moves forward on the way out and backward on the way back;
    edges a request went out on stay lit, edges it came back on turn ok. The last hop
    carries the app view (`view`) and the employee's state from `status`. `extra[step]`
    adds badges, cards, node states, failed edges (`err`) or a wait to a step. With
    `counter`, the last hop is a series' counter step: it names how many requests went
    and what the last one got (rule 4)."""
    extra = extra or {}
    lit: list[str] = []
    ok: list[str] = []
    failed: list[str] = []
    out: list[Frame] = []
    for i, (step, edge, back) in enumerate(path):
        more = dict(extra.get(step) or {})
        last = i == len(path) - 1
        nodes: dict[str, str] = {}
        if edge is None:
            nodes["app"] = "active"
        else:
            src, dst = EDGE_ENDS[edge]
            if back:
                lit = [e for e in lit if e != edge]
                if edge not in ok and edge not in failed:
                    ok.append(edge)
                nodes.update({dst: "ok", src: "active"})
            else:
                ok = [e for e in ok if e != edge]
                failed = [e for e in failed if e != edge]
                if edge not in lit:
                    lit.append(edge)
                nodes.update({src: "active", dst: "active"})
        for edge_ in more.pop("err", ()):
            lit = [e for e in lit if e != edge_]
            ok = [e for e in ok if e != edge_]
            if edge_ not in failed:
                failed.append(edge_)
        if last and view is not None:
            nodes["client" if edge == "client_app" else "gw"] = http_kind(status)
        nodes.update(more.pop("nodes", {}) or {})
        built = frame(
            captions[step],
            packet=edge,
            back=back,
            lit=lit,
            ok=ok,
            err=failed,
            nodes=nodes,
            view=view if last else None,
            **more,
        )
        if last and counter is not None:
            built["counter"] = counter
        out.append(built)
    return out


def series(
    path: Sequence[Hop],
    captions: Mapping[str, str],
    *,
    counter: str,
    view: Mapping[str, Any] | None,
    status: Any = None,
    extra: Mapping[str, Mapping[str, Any]] | None = None,
) -> list[Frame]:
    """A series of requests (rule 4): the way out once, captioned for the whole series,
    then one counter step back to the origin that names how many went and what the last
    one got (`captions["counter"]`). `path` is the way out only."""
    back_edge = path[0][1]
    hops = [*path, ("counter", back_edge, True)]
    frames_ = request(hops, captions, view=view, status=status, extra=extra, counter=counter)
    out_edges = [edge for _s, edge, _b in path if edge]
    frames_[-1]["lit"] = []
    frames_[-1]["ok"] = [e for e in out_edges if e not in frames_[-1]["err"]]
    return frames_


def workflow_calls(spans: Sequence[Mapping[str, Any]]) -> dict[str, dict[str, Any]]:
    """Steps of a workflow trace read back from Phoenix (spans in tree order, as a
    scenario recorded them): for each step (a span at depth 1) the step's span and the
    app's model call under it (`llm.chat`), None when the step called no model."""
    steps: dict[str, dict[str, Any]] = {}
    current: str | None = None
    for span in spans:
        if span.get("depth") == 1:
            current = span.get("name")
            steps[current] = {"step": span, "call": None}
        elif current and span.get("name") == "llm.chat" and steps[current]["call"] is None:
            steps[current]["call"] = span
    return steps
