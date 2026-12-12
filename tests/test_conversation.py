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

from assistant.conversation import run_turn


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
        self.calls.append(kwargs)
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
    assert messages[-1].content == "Under the new regime you owe nothing."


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
    assert messages[-1].content == "Hello!"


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
