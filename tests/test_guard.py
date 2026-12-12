"""
tests/test_guard.py

The cardinal rule, enforced on the model's output. These tests drive run_turn with a
fake model that INVENTS a figure, and assert the user never sees it.
"""

import json
from decimal import Decimal as D
from types import SimpleNamespace

from assistant.conversation import message_text, run_turn
from assistant.guard import CORRECTION_MARKER, figures_in, ungrounded_figures

from tests.test_conversation import FakeClient, _assistant_msg, _tool_call

PROFILE = {"salary": {"basic_salary": "1275000"}}


def tool_msg(payload: dict) -> dict:
    return {"role": "tool", "tool_call_id": "c", "content": json.dumps(payload)}


# --- figure extraction ------------------------------------------------------- #

def test_figures_in_handles_symbols_commas_and_units():
    assert figures_in("You owe ₹1,20,000 and earn Rs. 12.75 lakh") == {D(120000), D(1275000)}
    assert figures_in("a crore") == set()
    assert figures_in("2 crore income") == {D(20000000)}


def test_years_and_small_numbers_are_not_money():
    assert figures_in("AY 2026-27, section 80C, 4% cess, 3 steps") == set()


def test_plain_large_numbers_count_as_money():
    assert figures_in("tax is 187200") == {D(187200)}


# --- grounding --------------------------------------------------------------- #

def test_figure_from_tool_result_is_grounded():
    msgs = [tool_msg({"total_tax": "187200"})]
    assert ungrounded_figures("You pay ₹1,87,200.", msgs) == []


def test_figure_in_sentence_inside_tool_result_is_grounded():
    msgs = [tool_msg({"note": "The new regime saves ₹60,000 for this profile."})]
    assert ungrounded_figures("That saves ₹60,000.", msgs) == []


def test_figure_the_user_said_is_grounded():
    msgs = [{"role": "user", "content": "I earn 12.75 lakh"}]
    assert ungrounded_figures("So your salary is ₹12,75,000.", msgs) == []


def test_rule_constants_are_grounded():
    assert ungrounded_figures("80C is capped at ₹1,50,000 and rebate up to ₹60,000.", []) == []


def test_invented_figure_is_flagged():
    msgs = [tool_msg({"total_tax": "187200"})]
    assert ungrounded_figures("Your tax is about ₹1,90,000.", msgs) == [D(190000)]


def test_correction_message_does_not_launder_the_bad_figure():
    msgs = [{"role": "user", "content": CORRECTION_MARKER + "You stated ₹1,90,000"}]
    assert ungrounded_figures("₹1,90,000", msgs) == [D(190000)]


# --- run_turn integration ---------------------------------------------------- #

def test_invented_figure_is_corrected_once_then_accepted():
    client = FakeClient([
        _assistant_msg(tool_calls=[_tool_call("c1", "compare_regimes", {"profile": PROFILE})]),
        _assistant_msg(content="You will pay roughly ₹91,234 in tax."),      # invented
        _assistant_msg(content="Under the new regime you owe nothing."),     # fixed
    ])
    msgs = run_turn([{"role": "user", "content": "My basic is 12.75 lakh"}], client=client, model="m")
    assert message_text(msgs[-1]) == "Under the new regime you owe nothing."
    # The model was shown the correction ...
    assert message_text(client.calls[2]["messages"][-1]).startswith(CORRECTION_MARKER)
    # ... and once fixed, neither the invented figure nor the correction stays in history.
    assert all("91,234" not in message_text(m) for m in msgs)
    assert not any(message_text(m).startswith(CORRECTION_MARKER) for m in msgs)


def test_persistent_invention_is_replaced_by_the_engines_own_text():
    client = FakeClient([
        _assistant_msg(tool_calls=[_tool_call("c1", "compare_regimes", {"profile": PROFILE})]),
        _assistant_msg(content="You owe ₹91,234."),
        _assistant_msg(content="Honestly I think ₹91,234."),
    ])
    msgs = run_turn([{"role": "user", "content": "My basic is 12.75 lakh"}], client=client, model="m")
    final = message_text(msgs[-1])
    assert "91,234" not in final
    assert "Recommended: new regime" in final          # the engine's rendering
    assert "Section 115BAC" in final                   # ... with its citations
    assert all("91,234" not in message_text(m) for m in msgs)   # the invention is gone from history


def test_no_tool_and_invented_figure_gets_a_safe_refusal():
    client = FakeClient([_assistant_msg(content="Probably ₹91,234."), _assistant_msg(content="₹91,234!")])
    msgs = run_turn([{"role": "user", "content": "How much tax do I pay?"}], client=client, model="m")
    assert "91,234" not in message_text(msgs[-1])
    assert "tax engine" in message_text(msgs[-1])


def test_on_tool_hook_receives_arguments_and_result():
    seen = []
    client = FakeClient([
        _assistant_msg(tool_calls=[_tool_call("c1", "calculate_tax", {"profile": PROFILE, "regime": "new"})]),
        _assistant_msg(content="Done."),
    ])
    run_turn([{"role": "user", "content": "go"}], client=client, model="m",
             on_tool=lambda n, a, r: seen.append((n, a["profile"], r["total_tax"])))
    assert seen == [("calculate_tax", PROFILE, "0")]


def test_filing_tools_are_dispatched():
    from assistant.tools import run_tool
    from datetime import date

    out = run_tool("check_filing_requirements", {"profile": PROFILE, "regime": "new"}, as_of=date(2026, 12, 12))
    assert out["status"] == "belated" and out["late_fee_234f"] == "5000"
    draft = run_tool("prepare_return", {"profile": PROFILE, "regime": "new"}, as_of=date(2026, 7, 1))
    assert draft["itr_form"].startswith("ITR-1") and draft["net_payable"] == "0"
