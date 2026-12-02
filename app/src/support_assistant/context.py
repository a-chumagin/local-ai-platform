"""Synthetic customer context (spec.md §4, §7.1).

`context.json` next to this module maps each ticket to its customer and
holds an invented history per customer. The workflow sends the whole
history in `baseline` mode and only the records of the ticket's category
in `optimized` mode, so trimming visibly reduces prompt size and cost.
"""

from __future__ import annotations

import json
from functools import cache
from pathlib import Path
from typing import Any

CONTEXT_FILE = Path(__file__).with_name("context.json")


@cache
def load_context(path: Path = CONTEXT_FILE) -> dict[str, Any]:
    return json.loads(path.read_text(encoding="utf-8"))


def customer_of(ticket_id: str) -> str | None:
    """The customer a ticket belongs to; None for a ticket the app does not know."""
    return load_context()["tickets"].get(ticket_id)


def customer_history(ticket_id: str, category: str | None = None) -> list[dict[str, str]]:
    """History records of the ticket's customer: all of them, or one category only."""
    customer_id = customer_of(ticket_id)
    if customer_id is None:
        return []
    records = load_context()["customers"][customer_id]["history"]
    return [r for r in records if category is None or r["category"] == category]
