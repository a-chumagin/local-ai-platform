"""JSON log lines without content (spec.md §7.1).

Every line carries `ts`, `level`, `event`, `request_id`, `trace_id`,
`model`, `duration_ms` and `status`. Ticket text, prompts and model output
are never passed to the logger: callers log identifiers and numbers only.
"""

from __future__ import annotations

import json
import logging
import sys
from contextvars import ContextVar
from datetime import UTC, datetime

from support_assistant.tracing import current_trace_id

LOGGER_NAME = "support_assistant"
FIELDS = ("ts", "level", "event", "request_id", "trace_id", "model", "duration_ms", "status")

# The request ID of the HTTP request being served; set by the API middleware.
request_id_var: ContextVar[str | None] = ContextVar("request_id", default=None)

logger = logging.getLogger(LOGGER_NAME)


class JsonFormatter(logging.Formatter):
    """One JSON object per line: the fields of §7.1, then any extra fields."""

    def format(self, record: logging.LogRecord) -> str:
        fields = getattr(record, "fields", {})
        line = {
            "ts": datetime.fromtimestamp(record.created, UTC).isoformat(timespec="milliseconds"),
            "level": record.levelname.lower(),
            "event": fields.get("event", record.getMessage()),
            "request_id": fields.get("request_id", request_id_var.get()),
            # The trace of the request (spec.md §7.1): find its trace in Phoenix.
            "trace_id": fields.get("trace_id") or current_trace_id(),
            "model": fields.get("model"),
            "duration_ms": fields.get("duration_ms"),
            "status": fields.get("status"),
        }
        line.update({k: v for k, v in fields.items() if k not in FIELDS})
        return json.dumps(line, ensure_ascii=False)


def log_event(event: str, level: int = logging.INFO, **fields: object) -> None:
    """Log one event. Pass identifiers and numbers only, never text from a ticket or model."""
    logger.log(level, event, extra={"fields": {"event": event, **fields}})


def configure_logging() -> None:
    """Send the app's and the server's log records to stdout as JSON lines."""
    handler = logging.StreamHandler(sys.stdout)
    handler.setFormatter(JsonFormatter())
    for name in (LOGGER_NAME, "uvicorn", "uvicorn.error"):
        named = logging.getLogger(name)
        named.handlers = [handler]
        named.propagate = False
        named.setLevel(logging.INFO)
