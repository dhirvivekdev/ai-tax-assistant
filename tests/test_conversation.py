"""
tests/test_conversation.py

Tests the LLM tool-calling LOOP without any network or running model, by injecting a
fake OpenAI-compatible client (the same shape Ollama / Groq / any OpenAI server
returns). The point we're proving is the cardinal rule, mechanically:

  - When the model emits a tool call, run_turn dispatches it to the REAL engine
    (run_tool) and feeds the engine's actual numbers back as a tool message.
  - The figures the model "sees" are the engine's, not invented.
  - The loop terminates when the model stops asking for tools.

We do NOT test the model's prose (that needs a live model); we test the wiring that
guarantees every number originates in the engine.
"""

import json
from types import SimpleNamespace

from assistant.conversation import SYSTEM_PROMPT, run_turn
from assistant.tools import run_tool


# --- fakes mimicking the OpenAI chat-completions response shape ------------- #

def _assistant_msg(content=None, tool_calls=None):
    return SimpleNamespace(role="assistant", content=content, tool_calls=tool_calls)


def _tool_call(call_id, name, args_dict):
    return SimpleNamespace(
        id=call_id,
        type="function",
        function=SimpleNamespace(name=name, arguments=json.dumps(args_dict)),
    )


class _FakeCompletions:
    def __init__(self, responses):
        self._responses = list(responses)
        self.calls = []

    def create(self, **kwargs):
        # Snapshot the history: the real list keeps growing after this call.
        self.calls.append({**kwargs, "messages": list(kwargs["messages"])})
        message = self._responses.pop(0)
        return SimpleNamespace(choices=[SimpleNamespace(message=message)])


class FakeClient:
    def __init__(self, responses):
        self.chat = SimpleNamespace(completions=_FakeCompletions(responses))

    @property
    def calls(self):
        return self.chat.completions.calls


def test_tool_call_is_dispatched_to_the_real_engine():
    """First model response asks for compare_regimes; second is final text.
    Assert the tool message fed back contains the engine's real numbers."""
    profile = {"salary": {"basic_salary": "1275000"}}
    responses = [
        _assistant_msg(tool_calls=[_tool_call("c1", "compare_regimes", {"profile": profile})]),
        _assistant_msg(content="Under the new regime you owe nothing."),
    ]
    client = FakeClient(responses)

    messages = [{"role": "user", "content": "Here are my details."}]
    messages = run_turn(messages, client=client, model="llama3.1")

    # [user, assistant(tool_calls), tool(result), assistant(text)]
    tool_msg = messages[2]
    assert tool_msg["role"] == "tool"
    assert tool_msg["tool_call_id"] == "c1"

    engine_output = json.loads(tool_msg["content"])
    # Real engine numbers — the headline ₹12.75L → ₹0 under the new regime.
    assert engine_output["recommended"] == "new"
    assert engine_output["new_regime"]["total_tax"] == "0"

    # Loop terminated on a plain assistant message.
    assert messages[-1]["content"] == "Under the new regime you owe nothing."


def test_bad_tool_arguments_surface_as_error_not_crash():
    """If the model sends malformed arguments, the loop must feed an error back to the
    model (so it can recover) rather than raising out of run_turn."""
    responses = [
        _assistant_msg(tool_calls=[
            _tool_call("c1", "calculate_tax", {"profile": {"salary": {"basic_salary": "oops"}}, "regime": "new"})
        ]),
        _assistant_msg(content="Could you re-check that number?"),
    ]
    client = FakeClient(responses)

    messages = run_turn([{"role": "user", "content": "go"}], client=client)
    tool_msg = messages[2]
    assert tool_msg["role"] == "tool"
    assert "error" in json.loads(tool_msg["content"])


def test_no_tool_use_returns_immediately():
    """A plain text answer (no tool call) ends the turn after one model round-trip."""
    responses = [_assistant_msg(content="Hello!")]
    client = FakeClient(responses)

    messages = run_turn([{"role": "user", "content": "hi"}], client=client)
    assert len(client.calls) == 1
    assert messages[-1]["content"] == "Hello!"


def test_multiple_tool_calls_in_one_turn_all_dispatched():
    """A model may request several tools at once; each must get its own tool reply."""
    profile = {"salary": {"basic_salary": "1000000"}}
    responses = [
        _assistant_msg(tool_calls=[
            _tool_call("c1", "compare_regimes", {"profile": profile}),
            _tool_call("c2", "suggest_deductions", {"profile": profile}),
        ]),
        _assistant_msg(content="Here's the summary."),
    ]
    client = FakeClient(responses)

    messages = run_turn([{"role": "user", "content": "do both"}], client=client)
    tool_msgs = [m for m in messages if isinstance(m, dict) and m.get("role") == "tool"]
    assert {m["tool_call_id"] for m in tool_msgs} == {"c1", "c2"}


def test_load_env_file_reads_values_but_shell_wins(tmp_path, monkeypatch):
    from assistant.conversation import load_env_file

    env = tmp_path / ".env"
    env.write_text(
        "# comment\n\nLLM_BASE_URL=https://api.groq.com/openai/v1\n"
        'LLM_MODEL="from-file"\n# LLM_API_KEY=commented-out\n',
        encoding="utf-8",
    )
    monkeypatch.delenv("LLM_BASE_URL", raising=False)
    monkeypatch.delenv("LLM_API_KEY", raising=False)
    monkeypatch.setenv("LLM_MODEL", "from-shell")

    load_env_file(str(env))

    import os
    assert os.environ["LLM_BASE_URL"] == "https://api.groq.com/openai/v1"
    assert os.environ["LLM_MODEL"] == "from-shell"   # shell overrides the file
    assert "LLM_API_KEY" not in os.environ           # commented lines are ignored
    monkeypatch.delenv("LLM_BASE_URL")


def test_load_env_file_missing_is_a_no_op(tmp_path):
    from assistant.conversation import load_env_file

    load_env_file(str(tmp_path / "nope.env"))   # must not raise


# Regression from the first live Groq run: the model sent null for an unknown TDS
# amount, and Groq rejected the call because the schema only allowed number/string.

def test_tool_schema_accepts_null_for_profile_fields():
    from assistant.tools import _PROFILE_SCHEMA

    props = _PROFILE_SCHEMA["properties"]
    assert props["tds_deducted"]["type"] == ["number", "null"]
    assert props["salary"]["properties"]["basic_salary"]["type"] == ["number", "null"]
    assert "null" in props["salary"]["properties"]["lives_in_metro"]["type"]
    assert None in props["age_category"]["enum"]


def test_null_arguments_mean_not_provided():
    from assistant.tools import run_tool

    with_nulls = {"profile": {
        "salary": {"basic_salary": 1200000, "hra_received": None, "lives_in_metro": None},
        "age_category": None, "tds_deducted": None, "advance_tax_paid": None,
        "deductions": None,
    }}
    without = {"profile": {"salary": {"basic_salary": 1200000}}}
    assert run_tool("compare_regimes", with_nulls) == run_tool("compare_regimes", without)


def test_misnamed_field_goes_back_to_the_model_as_an_error():
    # The schema must not forbid extra keys (hosts would 400 the whole turn); the
    # engine rejects them instead and run_turn hands the error back to the model.
    from assistant.tools import _PROFILE_SCHEMA, run_tool
    import pytest
    from pydantic import ValidationError

    assert "additionalProperties" not in _PROFILE_SCHEMA["properties"]["salary"]
    with pytest.raises(ValidationError):
        run_tool("compare_regimes", {"profile": {"salary": {"basic": 1200000}}})


def test_every_tool_result_is_json_serialisable():
    # run_turn sends results to the model with json.dumps; suggest_deductions once
    # returned raw Decimals, so every call reached the model as an error.
    from assistant.tools import run_tool

    p = {"salary": {"basic_salary": 900000, "hra_received": 300000},
         "deductions": {"section_80c": 50000}}
    for name, args in [("calculate_tax", {"profile": p, "regime": "old"}),
                       ("compare_regimes", {"profile": p}),
                       ("suggest_deductions", {"profile": p}),
                       ("check_filing_requirements", {"profile": p, "regime": "new"}),
                       ("prepare_return", {"profile": p, "regime": "new"})]:
        json.dumps(run_tool(name, args))


def test_tool_schemas_stay_small():
    # Free hosted tiers cap tokens per minute (Groq: 8,000) and these schemas go out
    # with every request. The full pydantic schema was ~28k characters, which used the
    # whole minute's budget in one call. Keep it lean.
    from assistant.tools import OPENAI_TOOL_SCHEMAS, _PROFILE_SCHEMA

    assert len(json.dumps(OPENAI_TOOL_SCHEMAS)) < 18000
    assert "assessment_year" not in _PROFILE_SCHEMA["properties"]
    assert "title" not in json.dumps(_PROFILE_SCHEMA)


def test_model_is_offered_the_hra_inputs():
    # A model once told a user "the tool doesn't accept rent or city". It does; keep
    # these fields in the schema the model sees, and named in the prompt.
    from assistant.tools import _PROFILE_SCHEMA
    salary = _PROFILE_SCHEMA["properties"]["salary"]
    assert {"hra_received", "rent_paid_annual", "lives_in_metro"} <= set(salary["properties"])
    for field in ("rent_paid_annual", "lives_in_metro"):
        assert field in salary["description"] and field in SYSTEM_PROMPT


def test_prompt_asks_for_markdown_without_html():
    # A reply once filled table cells with "<br>", which the page shows as text, and
    # rebuilt the whole breakdown the side panel already shows.
    assert "Never write HTML tags" in SYSTEM_PROMPT
    assert "Do not rebuild it" in SYSTEM_PROMPT


def test_page_turns_only_a_bare_br_back_into_a_line_break():
    # The page escapes the model's text, then restores <br> alone. The pattern must not
    # let attributes through (an escaped "<br onload=...>" stays text).
    import re
    from pathlib import Path
    page = Path(__file__).parents[1].joinpath("api", "static", "index.html").read_text("utf-8")
    assert r'.replace(/&lt;br\s*\/?&gt;/gi, "<br>")' in page
    pattern = re.compile(r"&lt;br\s*/?&gt;", re.I)
    assert pattern.fullmatch("&lt;br&gt;") and pattern.fullmatch("&lt;BR /&gt;")
    assert not pattern.search("&lt;br onload=alert(1)&gt;")
    assert not pattern.search("&amp;lt;br&amp;gt;")


def test_hra_example_from_a_user_gets_an_exemption():
    # 18L salary = 14L basic + 4L HRA, rent 30k/month in Mumbai, 80C 1.5L.
    profile = {"salary": {"basic_salary": 1400000, "hra_received": 400000,
                          "rent_paid_annual": 360000, "lives_in_metro": True},
               "deductions": {"section_80c": 150000}}
    with_hra = run_tool("calculate_tax", {"profile": profile, "regime": "old"})
    no_rent = run_tool("calculate_tax", {"profile": {**profile, "salary": {
        **profile["salary"], "rent_paid_annual": 0}}, "regime": "old"})
    assert with_hra["total_tax"] < no_rent["total_tax"]


# Groq validates the model's tool call itself and answers a bad one with a 400. The
# loop should tell the model and let it retry, not fail the whole turn.

class _Rejected(Exception):
    status_code = 400


class _RejectThenAnswer(FakeClient):
    def __init__(self, rejections, responses):
        super().__init__(responses)
        create, left = self.chat.completions.create, [rejections]

        def flaky(**kwargs):
            if left[0]:
                left[0] -= 1
                self.chat.completions.calls.append({**kwargs, "messages": list(kwargs["messages"])})
                raise _Rejected("Error code: 400 - Tool call validation failed: /profile/salary")
            return create(**kwargs)
        self.chat.completions.create = flaky


def test_rejected_tool_call_is_retried_and_notes_removed():
    from assistant.conversation import _REJECTED_PREFIX, message_text, new_conversation

    client = _RejectThenAnswer(2, [_assistant_msg(content="Done.")])
    messages = new_conversation() + [{"role": "user", "content": "hi"}]

    out = run_turn(messages, client=client, model="m")

    assert message_text(out[-1]) == "Done."
    retry = client.calls[1]["messages"]
    assert message_text(retry[-1]).startswith(_REJECTED_PREFIX)   # the model saw the error
    assert not any(message_text(m).startswith(_REJECTED_PREFIX) for m in out)


def test_tool_call_rejections_give_up_after_the_limit():
    import pytest
    from assistant.conversation import new_conversation

    client = _RejectThenAnswer(3, [_assistant_msg(content="never")])
    with pytest.raises(_Rejected):
        run_turn(new_conversation() + [{"role": "user", "content": "hi"}], client=client, model="m")


def test_other_errors_are_not_retried():
    import pytest
    from assistant.conversation import new_conversation

    class Down:
        class chat:
            class completions:
                @staticmethod
                def create(**kwargs):
                    raise RuntimeError("connection refused")

    with pytest.raises(RuntimeError):
        run_turn(new_conversation() + [{"role": "user", "content": "hi"}], client=Down, model="m")


# Groq's free tier has a per-day token allowance PER MODEL. When the main model's runs
# out, the turn continues on a fallback model instead of failing.

class _DailyLimit(Exception):
    status_code = 429

    def __init__(self):
        super().__init__("Error code: 429 - Rate limit reached for model `big` on tokens per day "
                         "(TPD): Limit 200000, Used 198045, Requested 3027. Please try again in 7m43.104s.")


class _ModelAware(FakeClient):
    """Refuses `exhausted` models with a daily-limit error; answers the rest."""

    def __init__(self, exhausted, responses):
        super().__init__(responses)
        create = self.chat.completions.create

        def by_model(**kwargs):
            if kwargs["model"] in exhausted:
                self.chat.completions.calls.append({**kwargs, "messages": list(kwargs["messages"])})
                raise _DailyLimit()
            return create(**kwargs)
        self.chat.completions.create = by_model


def test_daily_limit_switches_to_the_fallback_model():
    from assistant.conversation import message_text, new_conversation

    client = _ModelAware({"big"}, [_assistant_msg(content="Hello from small.")])
    out = run_turn(new_conversation() + [{"role": "user", "content": "hi"}],
                   client=client, model="big", fallback_models=["small"])

    assert message_text(out[-1]) == "Hello from small."
    assert [c["model"] for c in client.calls] == ["big", "small"]


def test_daily_limit_without_fallback_still_fails():
    import pytest
    from assistant.conversation import new_conversation

    client = _ModelAware({"big", "small"}, [])
    with pytest.raises(_DailyLimit):
        run_turn(new_conversation() + [{"role": "user", "content": "hi"}],
                 client=client, model="big", fallback_models=["small"])


def test_fallback_models_come_from_the_environment(monkeypatch):
    from assistant.conversation import fallback_models_from_env

    monkeypatch.setenv("LLM_FALLBACK_MODEL", "a, b ,")
    assert fallback_models_from_env() == ["a", "b"]
    monkeypatch.delenv("LLM_FALLBACK_MODEL")
    assert fallback_models_from_env() == []


def test_history_drops_the_models_hidden_reasoning():
    # gpt-oss replies carry a `reasoning` field; sending it back on every request in a
    # turn pushed one request past Groq's 8,000 tokens a minute.
    from assistant.conversation import new_conversation

    thinking = _assistant_msg(tool_calls=[_tool_call("c1", "compare_regimes",
                                                     {"profile": {"salary": {"basic_salary": 1200000}}})])
    thinking.reasoning = "long hidden chain of thought " * 200
    answer = _assistant_msg(content="Done.")
    answer.reasoning = "more hidden thoughts"
    client = FakeClient([thinking, answer])

    out = run_turn(new_conversation() + [{"role": "user", "content": "hi"}], client=client, model="m")

    sent_back = client.calls[1]["messages"]
    assert not any("reasoning" in (m if isinstance(m, dict) else vars(m)) for m in sent_back)
    call = next(m for m in sent_back if m.get("tool_calls"))
    assert call["tool_calls"][0]["function"]["name"] == "compare_regimes"
    assert out[-1] == {"role": "assistant", "content": "Done."}


# Seen live: the model called compare_regimes, then replied with no text at all, and the
# page showed "(no reply)".

def _compare_call():
    return _assistant_msg(tool_calls=[_tool_call("c1", "compare_regimes",
                                                 {"profile": {"salary": {"basic_salary": 1200000}}})])


def test_empty_reply_gets_one_nudge():
    from assistant.conversation import EMPTY_REPLY, message_text, new_conversation

    client = FakeClient([_compare_call(), _assistant_msg(content=""),
                         _assistant_msg(content="The new regime is cheaper for you.")])
    out = run_turn(new_conversation() + [{"role": "user", "content": "12 lakh"}], client=client, model="m")

    assert message_text(client.calls[2]["messages"][-1]) == EMPTY_REPLY
    assert message_text(out[-1]) == "The new regime is cheaper for you."
    assert not any(message_text(m) == EMPTY_REPLY for m in out)   # the nudge is not kept


def test_empty_twice_shows_the_engine_summary():
    from assistant.conversation import message_text, new_conversation
    from assistant.render import render_tool_result
    from assistant.tools import run_tool

    client = FakeClient([_compare_call(), _assistant_msg(content=None), _assistant_msg(content="  ")])
    out = run_turn(new_conversation() + [{"role": "user", "content": "12 lakh"}], client=client, model="m")

    expected = render_tool_result("compare_regimes",
                                  run_tool("compare_regimes", {"profile": {"salary": {"basic_salary": 1200000}}}))
    assert message_text(out[-1]) == expected


def test_empty_twice_without_results_asks_to_resend():
    from assistant.conversation import message_text, new_conversation

    client = FakeClient([_assistant_msg(content=""), _assistant_msg(content="")])
    out = run_turn(new_conversation() + [{"role": "user", "content": "hi"}], client=client, model="m")
    assert "send it again" in message_text(out[-1])
