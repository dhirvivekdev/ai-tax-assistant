"""
assistant/conversation.py

The LLM conversation layer (Phase 3). It collects the user's financial details in
natural language, calls the engine via the tools in `tools.py`, and narrates the
engine's breakdown back in plain English.

Provider: an OpenAI-COMPATIBLE chat-completions endpoint with tool calling, so you
can run a free Llama model during early development and swap hosts without code
changes — just environment variables:

    LLM_BASE_URL   default http://localhost:11434/v1   (Ollama, fully local & free)
    LLM_API_KEY    default "ollama"                     (Ollama ignores it)
    LLM_MODEL      default "llama3.1"                    (any tool-calling model)

Examples
  • Ollama (local, free):   `ollama pull llama3.1` then run with the defaults.
  • Groq (free tier, fast): set LLM_BASE_URL=https://api.groq.com/openai/v1,
    LLM_API_KEY=<your groq key>, LLM_MODEL=llama-3.3-70b-versatile.

Cardinal rule, enforced structurally:
  - The model NEVER computes tax. It only fills a TaxProfile and calls a tool.
  - Engine output is the source of truth; we display the engine's numbers, never the
    model's restatement of them. The system prompt says so, and the only figures we
    ever surface come from `run_tool(...)` output.
"""

from __future__ import annotations

import json
import os
from typing import Any

from .tools import OPENAI_TOOL_SCHEMAS, run_tool

DEFAULT_BASE_URL = "http://localhost:11434/v1"   # Ollama's OpenAI-compatible endpoint
DEFAULT_MODEL = "llama3.1"


def _config() -> tuple[str, str, str]:
    base_url = os.environ.get("LLM_BASE_URL", DEFAULT_BASE_URL)
    api_key = os.environ.get("LLM_API_KEY", "ollama")   # placeholder; Ollama ignores it
    model = os.environ.get("LLM_MODEL", DEFAULT_MODEL)
    return base_url, api_key, model


SYSTEM_PROMPT = """\
You are a careful assistant for Indian income tax (Assessment Year 2026-27). Your job
is to (1) collect the user's financial details through friendly conversation, (2) call
the calculation tools, and (3) explain the results in plain language.

HARD RULES — never break these:
- You do NOT calculate, estimate, or state any tax figure yourself. ALL numbers come
  from the tools (calculate_tax, compare_regimes, suggest_deductions). If you need a
  number, call a tool. Never do arithmetic in your head and present it as the answer.
- When you report figures, use exactly what the tool returned. Do not round, adjust,
  or "correct" them.
- Collect only what's missing. Ask for income (salary breakdown, interest income),
  age category, rent/HRA, home-loan interest, and deductions (80C, 80D, 80CCD(1B)),
  one or two questions at a time — don't interrogate.
- Default to compare_regimes so the user sees both regimes and your recommendation.
- This is educational tooling, not certified tax advice. Say so when appropriate.
"""


def new_conversation() -> list[dict[str, Any]]:
    """Start a message history seeded with the system prompt."""
    return [{"role": "system", "content": SYSTEM_PROMPT}]


def _client():
    """Lazy import so the rest of the package works without the SDK installed.
    The `openai` SDK talks to any OpenAI-compatible server via base_url."""
    from openai import OpenAI  # type: ignore

    base_url, api_key, _ = _config()
    return OpenAI(base_url=base_url, api_key=api_key)


def run_turn(messages: list[dict[str, Any]], client: Any | None = None, model: str | None = None) -> list[dict[str, Any]]:
    """Advance the conversation by one user turn, resolving any tool calls the model
    makes against the real engine, and return the updated message list.

    `messages` is the running OpenAI-format history. `client`/`model` can be injected
    (the test suite passes a fake client) — otherwise they come from the environment.
    The final assistant message after this returns holds the text shown to the user.
    """
    client = client or _client()
    if model is None:
        model = _config()[2]

    while True:
        response = client.chat.completions.create(
            model=model,
            messages=messages,
            tools=OPENAI_TOOL_SCHEMAS,
            tool_choice="auto",
        )
        message = response.choices[0].message
        messages.append(message)   # echo the assistant turn (incl. any tool_calls)

        tool_calls = getattr(message, "tool_calls", None)
        if not tool_calls:
            return messages

        # Run every tool the model asked for against the engine, feed results back.
        for call in tool_calls:
            try:
                arguments = json.loads(call.function.arguments or "{}")
                result = run_tool(call.function.name, arguments)
                content = json.dumps(result)
            except Exception as exc:  # surface engine/validation errors to the model
                content = json.dumps({"error": str(exc)})
            messages.append({
                "role": "tool",
                "tool_call_id": call.id,
                "content": content,
            })


def chat_repl() -> None:
    """Minimal terminal REPL for manual testing of the conversation layer."""
    base_url, _, model = _config()
    print("AI Tax Assistant (AY 2026-27). Educational only — not tax advice.")
    print(f"Using model '{model}' at {base_url}")
    print("Type your question, or 'quit' to exit.\n")
    messages = new_conversation()
    while True:
        user = input("you > ").strip()
        if user.lower() in {"quit", "exit"}:
            break
        messages.append({"role": "user", "content": user})
        messages = run_turn(messages)
        print(f"\nassistant > {messages[-1].content}\n")


if __name__ == "__main__":
    chat_repl()
