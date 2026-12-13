"""
tests/test_retrieval.py

The retrieval half of RAG: questions find the right knowledge-base entries, the tool
hands them to the model with their links, and the figure guard still holds.
"""

from __future__ import annotations

import json
from datetime import date
from urllib.parse import urlparse

import pytest

from assistant.conversation import CORRECTION_MARKER, message_text, new_conversation, run_turn
from assistant.knowledge import OFFICIAL_SITES, UPDATES
from assistant.retrieval import search, tokens, upcoming_deadlines
from assistant.tools import OPENAI_TOOL_SCHEMAS, run_tool
from tests.test_conversation import FakeClient, _assistant_msg, _tool_call

DEC_14 = date(2026, 12, 14)


@pytest.mark.parametrize("question, expected_title_start", [
    ("I missed the deadline, can I still file late?", "Last date for a late (belated) return"),
    ("what is the new income tax act about", "The Income-tax Act, 2025 is in force"),
    ("did the budget change the slabs", "Budget 2026-27: income tax slabs unchanged"),
    ("how do I correct a mistake in my return", "More time to correct (revise) a return"),
    ("my TDS does not match", "Tip: match your TDS with AIS"),
    ("do I need to verify after filing", "Tip: a return is not complete until it is verified"),
    ("which ITR forms are out", "ITR forms and utilities"),
    ("what is an updated return ITR-U", "Tip: missed 31 December? An updated return"),
])
def test_questions_find_the_right_entry(question, expected_title_start):
    hits = search(question)
    assert hits, question
    assert hits[0].entry.title.startswith(expected_title_start)


def test_an_unrelated_question_finds_nothing():
    assert search("quantum physics homework") == []


def test_results_are_ranked_and_limited():
    hits = search("return", limit=2)
    assert len(hits) == 2
    assert hits[0].score >= hits[1].score


def test_tokens_drop_filler_words_and_plural_s():
    assert tokens("What are the new ITR forms?") == ["new", "itr", "form"]
    assert tokens("Rules, 2026") == ["rule", "2026"]


def test_upcoming_deadlines_follow_the_date():
    assert [u.title for u in upcoming_deadlines(DEC_14)] == [
        "Last date for a late (belated) return for AY 2026-27"]
    assert upcoming_deadlines(date(2027, 1, 1)) == []


def test_tool_is_offered_and_returns_entries_with_official_links():
    names = [t["function"]["name"] for t in OPENAI_TOOL_SCHEMAS]
    assert "search_tax_updates" in names
    result = run_tool("search_tax_updates", {"query": "late return"}, as_of=DEC_14)
    assert result["matches"] and result["upcoming_deadlines"]
    for e in result["matches"] + result["upcoming_deadlines"]:
        assert urlparse(e["link"]).hostname in OFFICIAL_SITES
        assert e["status"] in ("checked", "reported") and e["checked_on"]
    assert "not answer from memory" in result["how_to_use"]
    json.dumps(result)                                   # must be sendable to the model


def test_tool_with_no_match_says_so_without_inventing():
    result = run_tool("search_tax_updates", {"query": "quantum physics"}, as_of=DEC_14)
    assert result["matches"] == []


def test_model_may_quote_a_fee_from_a_retrieved_entry():
    """The late fee is in the entry the tool returned, so the guard accepts it: the model
    is quoting a source, not calculating."""
    client = FakeClient([
        _assistant_msg(tool_calls=[_tool_call("s1", "search_tax_updates", {"query": "late return fee"})]),
        _assistant_msg(content="You can still file until 31 December 2026; the fee is reported as "
                               "₹1,000 if your income is up to ₹5 lakh. [e-Filing portal]"
                               "(https://www.incometax.gov.in/iec/foportal/)"),
    ])
    messages = run_turn(new_conversation() + [{"role": "user", "content": "I missed July, now what?"}],
                        client=client, model="m")
    assert "₹1,000" in message_text(messages[-1])
    assert len(client.calls) == 2                        # no correction was needed


def test_figures_not_in_the_entries_are_still_rejected():
    client = FakeClient([
        _assistant_msg(tool_calls=[_tool_call("s1", "search_tax_updates", {"query": "late return fee"})]),
        _assistant_msg(content="The late fee is ₹2,500."),
        _assistant_msg(content="The fee is reported as ₹1,000 for income up to ₹5 lakh."),
    ])
    messages = run_turn(new_conversation() + [{"role": "user", "content": "late fee?"}],
                        client=client, model="m")
    correction = message_text(client.calls[2]["messages"][-1])
    assert correction.startswith(CORRECTION_MARKER) and "2,500" in correction
    assert "₹1,000" in message_text(messages[-1])


def test_page_links_only_https_addresses():
    """Replies may now carry source links. The page builds them only from https
    addresses in already-escaped text, so javascript: or markup can never become a link."""
    from pathlib import Path
    page = Path(__file__).parents[1].joinpath("api", "static", "index.html").read_text("utf-8")
    assert r"\[([^\]]+)\]\((https:\/\/[^\s)]+)\)" in page
    assert r"(https:\/\/[^\s<)]+" in page
    assert 'r.tool !== "search_tax_updates"' in page     # sources are not engine figures


def test_every_entry_can_be_found_by_its_own_title():
    for u in UPDATES:
        assert search(u.title)[0].entry == u
