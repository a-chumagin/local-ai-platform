"""HTTP API of the alert receiver (spec.md §6.5).

Run in the container with `uvicorn --factory alert_receiver.api:create_app`.

- `POST /alerts` — a Slack incoming-webhook body `{"text": "..."}`; stored and
  printed as one JSON line. The gateway's text starts with
  ``Alert type: `<type>` `` and ``Level: `<level>` ``; a batch of identical
  alerts is prefixed with `[Num Alerts: N]`. Those three are parsed out.
- `GET /alerts` — the stored alerts, oldest first; `?alert_type=` filters.
- `DELETE /alerts` — forget every stored alert.
"""

from __future__ import annotations

import json
import re
import sys
from collections import deque
from datetime import UTC, datetime
from typing import Any, TextIO

from fastapi import FastAPI, HTTPException, Request

# spec.md §6.5: the last 100 alerts are kept.
MAX_ALERTS = 100
ALERT_TYPE_RE = re.compile(r"Alert type: `([^`]+)`")
LEVEL_RE = re.compile(r"Level: `([^`]+)`")
COUNT_RE = re.compile(r"^\[Num Alerts: (\d+)\]")


def parse(text: str) -> dict[str, Any]:
    """Alert type, level and batch count of a gateway alert text; None where absent."""
    alert_type = ALERT_TYPE_RE.search(text)
    level = LEVEL_RE.search(text)
    count = COUNT_RE.match(text)
    return {
        "alert_type": alert_type.group(1) if alert_type else None,
        "level": level.group(1) if level else None,
        "count": int(count.group(1)) if count else 1,
    }


def create_app(log: TextIO | None = None, max_alerts: int = MAX_ALERTS) -> FastAPI:
    out = log or sys.stdout
    alerts: deque[dict[str, Any]] = deque(maxlen=max_alerts)
    next_id = 1
    app = FastAPI(title="alert-receiver", docs_url=None, redoc_url=None, openapi_url=None)

    @app.get("/health")
    async def health() -> dict[str, str]:
        return {"status": "ok"}

    @app.post("/alerts")
    async def receive(request: Request) -> dict[str, Any]:
        nonlocal next_id
        try:
            body = await request.json()
        except ValueError as exc:
            raise HTTPException(400, "body is not JSON") from exc
        text = body.get("text") if isinstance(body, dict) else None
        if not isinstance(text, str):
            raise HTTPException(422, 'expected a Slack webhook body {"text": "..."}')
        alert = {
            "id": next_id,
            "received_at": datetime.now(UTC).isoformat(timespec="milliseconds"),
            **parse(text),
            "text": text,
        }
        next_id += 1
        alerts.append(alert)
        print(json.dumps({"event": "alert", **alert}, ensure_ascii=False), file=out, flush=True)
        return {"ok": True, "id": alert["id"]}

    @app.get("/alerts")
    async def listing(alert_type: str | None = None) -> dict[str, Any]:
        items = [a for a in alerts if alert_type is None or a["alert_type"] == alert_type]
        return {"alerts": items}

    @app.delete("/alerts")
    async def clear() -> dict[str, int]:
        cleared = len(alerts)
        alerts.clear()
        return {"cleared": cleared}

    return app
