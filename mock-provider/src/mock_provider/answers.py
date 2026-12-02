"""Deterministic answers and synthetic usage (spec.md §6.2, §6.3).

The answer table is data: `answers.json` next to this module is the single
source of what the mock says. No randomness, no clock.
"""

from __future__ import annotations

import json
import math
import re
from dataclasses import dataclass
from functools import cache
from pathlib import Path
from typing import Any

TABLE_FILE = Path(__file__).with_name("answers.json")
TASKS = ("classify", "respond")

# Header lines of a prompt (spec.md §6.2): "task: classify" and "ticket_id: T-07".
TASK_RE = re.compile(r"^[ \t]*task:[ \t]*(classify|respond)[ \t]*$", re.M)
TICKET_RE = re.compile(r"^[ \t]*ticket_id:[ \t]*(T-\d+)[ \t]*$", re.M)


@dataclass(frozen=True)
class Answer:
    content: str
    prompt_tokens: int
    completion_tokens: int

    @property
    def total_tokens(self) -> int:
        return self.prompt_tokens + self.completion_tokens


@cache
def load_table(path: Path = TABLE_FILE) -> dict[str, Any]:
    return json.loads(path.read_text(encoding="utf-8"))


def models() -> list[str]:
    return list(load_table()["answers"])


def message_text(content: object) -> str:
    """Text of one message content: a string or a list of OpenAI content parts."""
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return "".join(
            part["text"]
            for part in content
            if isinstance(part, dict) and isinstance(part.get("text"), str)
        )
    return ""


def prompt_header(texts: list[str]) -> tuple[str | None, str | None]:
    """(task, ticket_id) from the first header lines found across the messages."""
    task = ticket = None
    for text in texts:
        if task is None and (m := TASK_RE.search(text)):
            task = m.group(1)
        if ticket is None and (m := TICKET_RE.search(text)):
            ticket = m.group(1)
    return task, ticket


def tokens(chars: int) -> int:
    """§6.3: one token per four characters, rounded up."""
    return math.ceil(chars / 4)


def serialize(answer: object) -> str:
    if isinstance(answer, str):
        return answer
    return json.dumps(answer, ensure_ascii=False)


def lookup(model: str, task: str | None, ticket_id: str | None) -> str:
    """Completion content for (model, task, ticket_id); generic when not in the table."""
    table = load_table()
    if task is None:
        return serialize(table["generic"]["no_task"])
    entry = table["answers"].get(model, {}).get(ticket_id or "")
    if entry is None:
        return serialize(table["generic"][task])
    return serialize(entry[task])


def answer(model: str, messages: list[dict[str, Any]]) -> Answer:
    """The deterministic completion and its usage (§6.2, §6.3).

    prompt_tokens counts the characters of all message contents together;
    completion_tokens the characters of the returned content.
    """
    texts = [message_text(m.get("content")) for m in messages]
    content = lookup(model, *prompt_header(texts))
    return Answer(
        content=content,
        prompt_tokens=tokens(sum(len(t) for t in texts)),
        completion_tokens=tokens(len(content)),
    )
