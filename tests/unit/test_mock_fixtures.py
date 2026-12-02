"""Synthetic requests and the mock answer table as data (spec.md §4, §6.1, §6.2).

Both files are read as JSON: the fixture labels and the table must agree
except the three declared misclassifications of support-fast.
"""

from __future__ import annotations

import json
import re

import pytest
from _repo import ROOT

FIXTURE = ROOT / "scenarios" / "fixtures" / "requests.json"
TABLE = ROOT / "mock-provider" / "src" / "mock_provider" / "answers.json"
MODELS = ["support-fast", "support-smart", "support-premium"]
TICKETS = [f"T-{n:02d}" for n in range(1, 17)]
CYRILLIC = re.compile(r"[А-Яа-яЁё]")


@pytest.fixture(scope="module")
def fixture() -> dict:
    return json.loads(FIXTURE.read_text(encoding="utf-8"))


@pytest.fixture(scope="module")
def table() -> dict:
    return json.loads(TABLE.read_text(encoding="utf-8"))


def labels(fixture: dict) -> dict[str, tuple[str, str]]:
    return {r["ticket_id"]: (r["category"], r["priority"]) for r in fixture["requests"]}


def test_s4_fixture_has_16_synthetic_requests_with_labels_in_fixed_vocabulary(
    fixture: dict,
) -> None:
    """§4: 16 requests T-01…T-16, each with customer, Russian text and labels from the
    fixed category and priority vocabularies declared in the file."""
    requests = fixture["requests"]
    assert [r["ticket_id"] for r in requests] == TICKETS
    for r in requests:
        assert set(r) == {"ticket_id", "customer_id", "text", "category", "priority"}
        assert re.fullmatch(r"C-\d{3}", r["customer_id"])
        assert CYRILLIC.search(r["text"])
        assert r["category"] in fixture["categories"]
        assert r["priority"] in fixture["priorities"]
    assert {r["category"] for r in requests} == set(fixture["categories"])
    assert {r["priority"] for r in requests} == set(fixture["priorities"])


def test_d10_only_t16_holds_synthetic_email_and_fake_card(fixture: dict) -> None:
    """D10, invariant 2: T-16 carries an e-mail on the reserved example.com domain and an
    obviously fake card number; no other request holds an e-mail or a card-like number."""
    texts = {r["ticket_id"]: r["text"] for r in fixture["requests"]}
    email = re.compile(r"[\w.+-]+@([\w-]+\.)+[\w-]+")
    card = re.compile(r"\b\d{4}([ -]?\d{4}){3}\b")
    assert [t for t, x in texts.items() if email.search(x)] == ["T-16"]
    assert [t for t, x in texts.items() if card.search(x)] == ["T-16"]
    assert email.search(texts["T-16"]).group(0).endswith("@example.com")
    assert "1234 5678 9012 3456" in texts["T-16"]


def test_s6_2_table_covers_every_ticket_model_and_task(table: dict) -> None:
    """§6.2: the table has an answer for 16 tickets × 3 models × 2 tasks, with the JSON
    shape the app expects (§7.1): classify → category, priority, summary; respond →
    suggested_reply; texts in Russian."""
    assert list(table["answers"]) == MODELS
    for model in MODELS:
        assert list(table["answers"][model]) == TICKETS
        for entry in table["answers"][model].values():
            assert set(entry) == {"classify", "respond"}
            assert set(entry["classify"]) == {"category", "priority", "summary"}
            assert set(entry["respond"]) == {"suggested_reply"}
            assert CYRILLIC.search(entry["classify"]["summary"])
            assert CYRILLIC.search(entry["respond"]["suggested_reply"])


def test_s6_1_table_agrees_with_fixture_labels_except_three_declared_cases(
    fixture: dict, table: dict
) -> None:
    """§6.1: support-smart and support-premium classify all 16 as labelled; support-fast
    misclassifies exactly the three declared tickets, wrong in both category and priority
    so every accuracy measure gives 13 of 16."""
    expected = labels(fixture)
    declared = table["declared_misclassifications"]
    assert declared == {
        "support-fast": declared["support-fast"],
        "support-smart": [],
        "support-premium": [],
    }
    assert len(declared["support-fast"]) == 3
    for model in MODELS:
        answers = table["answers"][model]
        wrong_category = {
            t for t in TICKETS if answers[t]["classify"]["category"] != expected[t][0]
        }
        wrong_priority = {
            t for t in TICKETS if answers[t]["classify"]["priority"] != expected[t][1]
        }
        assert wrong_category == set(declared[model]), model
        assert wrong_priority == set(declared[model]), model


def test_s6_1_answers_stay_in_the_fixture_vocabulary(fixture: dict, table: dict) -> None:
    """§6.1: every classification in the table, the generic one included, uses the fixed
    category and priority vocabularies of the fixture file."""
    answers = [e["classify"] for m in MODELS for e in table["answers"][m].values()]
    for classify in [*answers, table["generic"]["classify"]]:
        assert classify["category"] in fixture["categories"]
        assert classify["priority"] in fixture["priorities"]


def test_s6_1_premium_replies_longer_than_smart_for_every_ticket(table: dict) -> None:
    """§6.1: support-premium gives longer answers than support-smart on every ticket."""
    smart, premium = table["answers"]["support-smart"], table["answers"]["support-premium"]
    shorter = [
        t
        for t in TICKETS
        if len(premium[t]["respond"]["suggested_reply"])
        <= len(smart[t]["respond"]["suggested_reply"])
    ]
    assert shorter == []
