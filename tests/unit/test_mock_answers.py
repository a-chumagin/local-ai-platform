"""Deterministic answers and the usage rule of the mock (spec.md §6.2, §6.3)."""

from __future__ import annotations

import json
import math

from mock_provider.answers import answer, load_table, prompt_header


def prompt(task: str, ticket: str, text: str = "Текст обращения") -> list[dict]:
    return [
        {"role": "system", "content": "Ты помощник службы поддержки."},
        {"role": "user", "content": f"task: {task}\nticket_id: {ticket}\n\n{text}"},
    ]


def test_s6_2_answer_is_the_table_entry_for_model_task_and_ticket() -> None:
    """§6.2: (model, task, ticket_id) from the header lines selects the stored JSON answer."""
    table = load_table()
    for model in ("support-fast", "support-smart", "support-premium"):
        for task in ("classify", "respond"):
            got = json.loads(answer(model, prompt(task, "T-09")).content)
            assert got == table["answers"][model]["T-09"][task]


def test_s6_2_header_lines_found_in_any_message_and_content_parts() -> None:
    """§6.2: the header may sit in the system message or in list-form content parts."""
    assert prompt_header(["task: respond\nticket_id: T-03", "x"]) == ("respond", "T-03")
    messages = [
        {"role": "system", "content": [{"type": "text", "text": "  task: classify  "}]},
        {"role": "user", "content": [{"type": "text", "text": "intro\nticket_id: T-11\n"}]},
    ]
    got = json.loads(answer("support-smart", messages).content)
    assert got == load_table()["answers"]["support-smart"]["T-11"]["classify"]


def test_s6_2_header_must_be_a_whole_line() -> None:
    """§6.2: 'task:' inside a sentence is not a header line."""
    assert prompt_header(["please do task: classify now", "my ticket_id: T-01 here"]) == (
        None,
        None,
    )


def test_s6_2_unknown_ticket_gets_the_fixed_generic_answer() -> None:
    """§6.2: a ticket outside the table, or no ticket line, gets the generic answer."""
    generic = load_table()["generic"]
    for messages in (prompt("classify", "T-99"), [{"role": "user", "content": "task: classify"}]):
        assert json.loads(answer("support-fast", messages).content) == generic["classify"]
    assert (
        json.loads(answer("support-smart", prompt("respond", "T-77")).content)
        == (generic["respond"])
    )


def test_s6_2_prompt_without_task_line_gets_the_fixed_no_task_answer() -> None:
    """§6.2 (assumption): without a task header the answer is the fixed generic text."""
    got = answer("support-smart", [{"role": "user", "content": "ticket_id: T-01\nПривет"}])
    assert got.content == load_table()["generic"]["no_task"]


def test_s6_3_usage_is_ceil_of_characters_over_four() -> None:
    """§6.3: prompt_tokens = ceil(chars of all message contents / 4), completion_tokens =
    ceil(chars of the answer / 4); characters are Unicode code points."""
    messages = prompt("classify", "T-01", "Ж" * 13)
    result = answer("support-premium", messages)
    prompt_chars = sum(len(m["content"]) for m in messages)
    assert result.prompt_tokens == math.ceil(prompt_chars / 4)
    assert result.completion_tokens == math.ceil(len(result.content) / 4)
    assert result.total_tokens == result.prompt_tokens + result.completion_tokens


def test_s6_3_longer_context_gives_more_prompt_tokens_same_answer() -> None:
    """§6.3: usage depends on prompt size, so trimming context visibly lowers cost."""
    short = answer("support-smart", prompt("respond", "T-05", "a" * 40))
    long = answer("support-smart", prompt("respond", "T-05", "a" * 400))
    assert long.content == short.content
    assert long.prompt_tokens - short.prompt_tokens == 90


def test_s6_2_answers_and_usage_are_deterministic() -> None:
    """§6.2, invariant 4: the same request gives the same content and usage every time."""
    first = [
        answer(m, prompt(t, "T-16"))
        for m in ("support-fast", "support-premium")
        for t in ("classify", "respond")
    ]
    second = [
        answer(m, prompt(t, "T-16"))
        for m in ("support-fast", "support-premium")
        for t in ("classify", "respond")
    ]
    assert first == second


def test_s6_3_usage_golden_numbers() -> None:
    """§6.3 with literal expectations, not the rule restated: a prompt of 37 characters
    is 10 tokens (rounded up from 9.25), one of 36 characters is 9; the stored answers of
    T-01 are 89, 140 and 227 characters for classify (23, 35, 57 tokens) and 167 characters
    on support-smart for respond (42 tokens); the usage block adds up."""

    def one(model: str, task: str):
        return answer(
            model, [{"role": "user", "content": f"task: {task}\nticket_id: T-01\n\nxxxxx"}]
        )

    got = {
        (m, t): (one(m, t).prompt_tokens, one(m, t).completion_tokens)
        for m, t in (
            ("support-fast", "classify"),
            ("support-smart", "classify"),
            ("support-premium", "classify"),
            ("support-smart", "respond"),
        )
    }
    assert got == {
        ("support-fast", "classify"): (10, 23),
        ("support-smart", "classify"): (10, 35),
        ("support-premium", "classify"): (10, 57),
        ("support-smart", "respond"): (9, 42),
    }
    assert answer("support-fast", [{"role": "user", "content": "abcde"}]).prompt_tokens == 2
    assert answer("support-fast", [{"role": "user", "content": "abcd"}]).prompt_tokens == 1
