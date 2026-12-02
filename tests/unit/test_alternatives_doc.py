"""docs/alternatives.md (PRD §11, plan.md step 14, S11, D19).

Every tool claim has a source link: each row of an alternatives table and
each layer section carries an https link. Layers answer the five
questions; required tools are covered; Phoenix's licence is stated.
"""

from __future__ import annotations

import re

import pytest
from _repo import ROOT

DOC = ROOT / "docs" / "alternatives.md"
LINK_RE = re.compile(r"\]\(https://[^)\s]+\)")

LAYER_SECTIONS = [
    "Шлюз",
    "Трассировка и LLM-наблюдаемость",
    "Метрики",
    "Алерты",
    "Секреты",
    "Развёртывание",
]
FIVE_QUESTIONS = [
    "**Задача.**",
    "**В стенде.**",
    "**Альтернативы.**",
    "**В промышленной эксплуатации.**",
    "**Риски и ограничения.**",
]


def text() -> str:
    return DOC.read_text(encoding="utf-8")


def sections() -> dict[str, str]:
    """Level-2 heading -> body up to the next level-2 heading."""
    parts = re.split(r"^## (.+)$", text(), flags=re.M)
    return {parts[i].strip(): parts[i + 1] for i in range(1, len(parts), 2)}


def tool_rows() -> list[str]:
    """Data rows of every table whose first column is "Инструмент"."""
    rows, in_tool_table = [], False
    for line in text().splitlines():
        if not line.startswith("|"):
            in_tool_table = False
            continue
        cells = [c.strip() for c in line.strip("|").split("|")]
        if cells[0] == "Инструмент":
            in_tool_table = True
        elif in_tool_table and not set(cells[0]) <= set("-: "):
            rows.append(line)
    return rows


@pytest.mark.parametrize("layer", LAYER_SECTIONS)
def test_prd11_each_layer_answers_five_questions_with_sources(layer: str) -> None:
    """PRD §11: every layer answers the five questions and cites a source."""
    body = sections()[layer]
    missing = [q for q in FIVE_QUESTIONS if q not in body]
    assert not missing, f"{layer}: missing {missing}"
    assert LINK_RE.search(body), f"{layer}: no source link"


def test_step14_every_tool_row_has_a_source_link() -> None:
    """plan.md step 14 Done-when: every claim about a tool has a source link."""
    rows = tool_rows()
    assert len(rows) >= 15
    unlinked = [r[:60] for r in rows if not LINK_RE.search(r) and "](#" not in r]
    assert not unlinked, unlinked


def test_step14_connection_options_and_required_tools_covered() -> None:
    """Step 14, D19: connection options of session 1 and the tracing tools to tell."""
    doc = text()
    assert "Как подключать модель" in sections()
    for name in (
        "Напрямую к провайдеру",
        "Через внешний сервис",
        "Через собственный шлюз",
        "Langfuse",
        "LiteLLM Lens",
        "LangSmith",
        "Datadog",
        "Portkey",
        "Kong",
        "Envoy AI Gateway",
        "Alertmanager",
        "Grafana Alerting",
        "Vault",
        "Kubernetes",
    ):
        assert name in doc, name


def test_s11_phoenix_licence_is_elastic_not_osi() -> None:
    """S11: the document states Phoenix is under Elastic License 2.0, not OSI."""
    doc = text()
    assert "Elastic License 2.0" in doc
    assert "OSI" in doc


def test_step14_check_date_is_stated() -> None:
    """Step 14: facts are dated by the day they were checked."""
    assert "2026-11-13" in text()
