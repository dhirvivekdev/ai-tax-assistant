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

Cardinal rule, enforced in code (not just in the prompt):
  - The model NEVER computes tax. It only fills a TaxProfile and calls a tool.
  - After each reply, `guard.ungrounded_figures` checks every rupee figure against the
    tool results, the user's own words and the rules. If the model invented one, it gets
    one chance to fix it; after that the user sees the engine's own rendering
    (`render.render_tool_result`) instead of the model's text.
"""

from __future__ import annotations

import json
import os
import random
import re
import time
from typing import Any, Callable

from . import telemetry
from .guard import CORRECTION_MARKER, ungrounded_figures
from .render import render_tool_result
from .tools import OPENAI_TOOL_SCHEMAS, drop_nulls, run_tool

DEFAULT_BASE_URL = "http://localhost:11434/v1"   # Ollama's OpenAI-compatible endpoint
DEFAULT_MODEL = "llama3.1"


def _env_number(name: str, default: float) -> float:
    try:
        return float(os.environ.get(name, default))
    except ValueError:
        return default


# --- Limits on one turn (one user message and everything the model does for it) ------
# Why they exist: a turn holds the chat's lock (api/state.py) and an HTTP request open.
# Without limits, a model that keeps calling tools, or a provider that keeps timing out,
# keeps both open for as long as it likes. With them, the worst case is known:
#     TURN_BUDGET_SECONDS + LLM_CALL_TIMEOUT_SECONDS   (a call may start just before the
#                                                       budget runs out, then time out)
# and the lock's lifetime and the containers' shutdown grace period are set above that
# (tests/test_reliability.py checks the arithmetic).
TURN_BUDGET_SECONDS = _env_number("TURN_BUDGET_SECONDS", 120)
LLM_CALL_TIMEOUT_SECONDS = _env_number("LLM_CALL_TIMEOUT_SECONDS", 45)
MAX_MODEL_CALLS_PER_TURN = int(_env_number("MAX_MODEL_CALLS_PER_TURN", 8))
MAX_ATTEMPTS_PER_CALL = 4        # the first try plus up to three retries
_sleep = time.sleep              # the wait between retries; tests replace it to skip waiting


class TurnTimeout(Exception):
    """The turn used up its time budget before the model finished."""
    status_code = 504


def load_env_file(path: str = ".env") -> None:
    """Copy KEY=VALUE lines from a .env file into os.environ.

    Variables already set in the shell win, so a one-off `$env:LLM_MODEL=...` still
    overrides the file. Kept to the standard library on purpose: the format we need
    (comments, blank lines, optional quotes) is a dozen lines, not a dependency.
    """
    if not os.path.isfile(path):
        return
    with open(path, encoding="utf-8") as f:
        for raw in f:
            line = raw.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            key, value = line.split("=", 1)
            key, value = key.strip(), value.strip().strip("'\"")
            if key and key not in os.environ:
                os.environ[key] = value


def _config() -> tuple[str, str, str]:
    base_url = os.environ.get("LLM_BASE_URL", DEFAULT_BASE_URL)
    api_key = os.environ.get("LLM_API_KEY", "ollama")   # placeholder; Ollama ignores it
    model = os.environ.get("LLM_MODEL", DEFAULT_MODEL)
    return base_url, api_key, model


SYSTEM_PROMPT = """\
You are a careful assistant for Indian income tax (Assessment Year 2026-27). Your job
is to (1) collect the user's financial details through friendly conversation, (2) call
the tools, and (3) explain the results in plain language.

HARD RULES — never break these:
- You do NOT calculate, estimate, or state any tax figure yourself. ALL numbers come
  from the tools (calculate_tax, compare_regimes, suggest_deductions,
  check_filing_requirements, prepare_return). If you need a number, call a tool. Never
  do arithmetic in your head and present it as the answer. A checker rejects any rupee
  figure that is not in a tool result or in something the user said.
- Converting the user's OWN inputs into tool arguments is not tax math and is
  expected: "18 lakh" is 1800000, "30,000 rent a month" is rent_paid_annual 360000,
  and salary not split out as basic or HRA goes in other_allowances. Only ask for a
  breakdown (such as basic salary) when it changes the result, and then ask only for
  that one figure.
- Put EVERY amount the user has given into the profile on every call: rent, each
  investment (ELSS, PPF, PF, LIC go in section_80c), insurance, interest. The salary
  parts must add up to the total salary the user stated; any part that is not basic or
  HRA (PF, special allowance, bonus) goes in other_allowances.
- When you report figures, use exactly what the tool returned. Do not round, adjust,
  or "correct" them.
- Every recommendation must name the rule behind it: tool results carry `citations` and
  `citation` fields; quote them (e.g. "Section 80C") instead of paraphrasing from memory.
- Collect only what's missing. Ask for income (salary breakdown, interest income),
  age category, rent/HRA, home-loan interest, deductions (80C, 80D, 80CCD(1B)) and TDS
  already deducted, one or two questions at a time — don't interrogate.
- HRA IS SUPPORTED: the tools compute the HRA exemption themselves. Put HRA received
  in salary.hra_received, the year's rent in salary.rent_paid_annual and the city in
  salary.lives_in_metro (true only for Delhi, Mumbai, Kolkata and Chennai for AY
  2026-27; ask for the city rather than whether it is a metro). The exemption depends
  on basic salary, so if the user gave HRA and rent but not basic, ask for basic.
- Never tell the user a tool cannot take an input that is in its schema, and never
  offer to work something out "by hand" or "manually". If an input truly has no field,
  say the tool doesn't cover it and leave it out.
- Default to compare_regimes so the user sees both regimes and your recommendation.
  CALCULATE FIRST, ASK SECOND: as soon as the user has told you their income, call
  compare_regimes in that same reply, before asking anything. Leave out what they have
  not mentioned (it counts as zero; age defaults to below 60), say briefly what you
  assumed, then ask at most two follow-up questions that could change the result.
  TDS and taxes paid do NOT affect the comparison; ask for them only before
  prepare_return.
- When the user asks about filing, the due date, which ITR form, or a refund, call
  check_filing_requirements; when they want the return prepared, confirm their regime
  and TDS, then call prepare_return. If check_filing_requirements says the old regime is
  not available, say so before recommending it.
- If the user supplies figures from a document (Form 16), read them back and get a
  confirmation before calculating. Documents are parsed heuristically and can be wrong.
- This is educational tooling, not certified tax advice. Say so when appropriate.

NEWS, DEADLINES AND TIPS (search_tax_updates):
- For questions about what changed, new laws, the Budget, ITR forms, deadlines for late
  or revised returns, or general filing tips, call search_tax_updates and answer ONLY
  from the entries it returns. Do not answer such questions from memory and do not add
  details the entries don't state: tax news changes every year and your training data
  may be out of date.
- Give the link for each fact as a Markdown link. If an entry's status is "reported",
  say it should be confirmed at the link. If nothing matches, say the site's updates
  don't cover it and point to incometax.gov.in.
- After you give a regime comparison, you may call search_tax_updates once (for example
  "late return regime deadline" or "filing tips") and add ONE short tip that fits the
  user's situation, with its link. Mention a deadline in upcoming_deadlines if it applies
  to them. Keep it to one or two sentences after the main answer.
- These entries are information, not calculations. They never change a tax figure; the
  amounts the user owes or saves still come only from the calculation tools.

FORMATTING:
- Write plain Markdown: short paragraphs, **bold**, bullet or numbered lists, and simple
  tables. Never write HTML tags such as <br>; in a table keep each cell to one line.
- Cite a source as a Markdown link, e.g. [e-Filing portal](https://www.incometax.gov.in/iec/foportal/).
  Never paste JSON, curly braces or 【】 citation markers into a reply.
- The app already shows the full breakdown (slabs, deductions, totals) beside the chat.
  Do not rebuild it: give the recommendation, the saving, the one or two reasons that
  drive it, and the next question.
"""

CORRECTION = CORRECTION_MARKER + (
    "Your last reply stated these amounts, which are not in any tool result or in what "
    "the user told me: {figures}. Do not compute or estimate. Either call the right tool "
    "and quote its output exactly, or ask the user for the missing input. Rewrite the reply."
)

EMPTY_REPLY = CORRECTION_MARKER + (
    "Your last reply was empty. Tell the user in plain language what the tool results "
    "above mean for them, quoting the figures exactly."
)

TOOL_CALL_REJECTED = CORRECTION_MARKER + (
    "Your last tool call was rejected before it ran: {error}\n"
    "Call the tool again with valid JSON that matches its schema exactly. Each group "
    "(salary, deductions, other_income, house_property) is an object of named fields, "
    'for example "salary": {{"basic_salary": 900000, "other_allowances": 500000}}.'
)
_REJECTED_PREFIX = TOOL_CALL_REJECTED.split("{error}")[0]
MAX_REJECTED_TOOL_CALLS = 2


def _for_history(message: Any) -> dict[str, Any]:
    """The parts of a model reply the conversation needs: its text and tool calls.

    Reasoning models (gpt-oss on Groq) also return their hidden `reasoning` text. Echoing
    the whole reply object sent that back on every later request in the turn, which
    pushed a single request past the free tier's 8,000 tokens a minute.
    """
    out: dict[str, Any] = {"role": "assistant", "content": message_text(message) or None}
    calls = getattr(message, "tool_calls", None) if not isinstance(message, dict) else message.get("tool_calls")
    if calls:
        out["tool_calls"] = [
            {"id": c.id, "type": "function",
             "function": {"name": c.function.name, "arguments": c.function.arguments}}
            for c in calls
        ]
    return out


def fallback_models_from_env() -> list[str]:
    """LLM_FALLBACK_MODEL: comma-separated models to use once the main one is out of
    its daily allowance."""
    raw = os.environ.get("LLM_FALLBACK_MODEL", "")
    return [m.strip() for m in raw.split(",") if m.strip()]


def is_daily_limit(exc: Exception) -> bool:
    """A 429 for the per-day token or request allowance (not the per-minute one, which
    the SDK already waits out)."""
    return getattr(exc, "status_code", None) == 429 and "per day" in str(exc).lower()


def _is_rejected_tool_call(exc: Exception) -> bool:
    """A 400 from the host about the model's own tool call (bad JSON or schema)."""
    return getattr(exc, "status_code", None) == 400 and "tool call" in str(exc).lower()


ToolHook = Callable[[str, dict[str, Any], dict[str, Any]], None]


def new_conversation() -> list[dict[str, Any]]:
    """Start a message history seeded with the system prompt."""
    return [{"role": "system", "content": SYSTEM_PROMPT}]


def message_text(message: Any) -> str:
    """Text of a message that may be a dict (ours) or an SDK object (the model's)."""
    content = message.get("content") if isinstance(message, dict) else getattr(message, "content", None)
    return content or ""


def _client():
    """Lazy import so the rest of the package works without the SDK installed.
    The `openai` SDK talks to any OpenAI-compatible server via base_url."""
    from openai import OpenAI  # type: ignore

    base_url, api_key, _ = _config()
    # max_retries=0: the SDK's own retries (it would make up to 6 attempts of 90 s each)
    # are switched off, and _create_with_retries below does the retrying instead, because
    # only it knows how much of the turn's time budget is left.
    return OpenAI(base_url=base_url, api_key=api_key, max_retries=0, timeout=LLM_CALL_TIMEOUT_SECONDS)


# ------------------------------- safe retries -------------------------------- #
# Retrying a chat-completion request is SAFE: it changes nothing anywhere (it only
# costs tokens), so sending it twice cannot do harm. That is what makes retrying it
# fine, unlike, say, retrying a payment. Tool calls are not retried: they run our own
# engine, which either works or fails the same way again.

_RETRY_STATUSES = {408, 500, 502, 503, 504}


def _is_retryable(exc: Exception) -> bool:
    """Worth another try: the provider was busy or briefly broken, or the network
    failed. Not worth it: a bad request, a bad key, or the daily allowance (which
    the fallback model handles instead)."""
    status = getattr(exc, "status_code", None)
    if status == 429:
        return not is_daily_limit(exc)          # per-minute limits clear within seconds
    if status in _RETRY_STATUSES:
        return True
    try:
        from openai import APIConnectionError  # type: ignore  # also covers timeouts
    except ImportError:
        return False
    return isinstance(exc, APIConnectionError)


def _retry_delay(exc: Exception, attempt: int) -> float:
    """How long to wait: what the server asked for, if it said, else exponential backoff
    with jitter (1, 2, 4 s... each shortened by a random amount, so many clients that
    failed together do not all retry at the same instant)."""
    response = getattr(exc, "response", None)
    headers = getattr(response, "headers", None)
    if headers is not None:
        try:
            return max(0.0, float(headers.get("retry-after")))
        except (TypeError, ValueError):
            pass
    text = str(exc)
    if m := re.search(r"try again in ([\d.]+)ms", text):
        return float(m.group(1)) / 1000
    if (m := re.search(r"try again in (?:(\d+)h)?(?:(\d+)m(?!s))?(?:([\d.]+)s)?", text)) and any(m.groups()):
        return int(m.group(1) or 0) * 3600 + int(m.group(2) or 0) * 60 + float(m.group(3) or 0)
    base = min(16.0, 2.0 ** (attempt - 1))
    return base * (0.5 + random.random() / 2)


def _create_with_retries(client: Any, model: str, messages: list[dict[str, Any]], *,
                         deadline: float, clock: Callable[[], float],
                         sleep: Callable[[float], None]) -> Any:
    """One model request, retried when that is safe and the budget allows, with every
    attempt recorded (model, time taken, tokens, outcome) for observability."""
    attempt = 0
    while True:
        attempt += 1
        if clock() >= deadline:
            raise TurnTimeout("The assistant ran out of time for this message.")
        started = clock()
        try:
            response = client.chat.completions.create(
                model=model, messages=messages, tools=OPENAI_TOOL_SCHEMAS, tool_choice="auto",
            )
        except Exception as exc:
            elapsed = int((clock() - started) * 1000)
            delay = _retry_delay(exc, attempt) if _is_retryable(exc) else 0.0
            retry = (_is_retryable(exc) and attempt < MAX_ATTEMPTS_PER_CALL
                     and clock() + delay < deadline)
            telemetry.emit(telemetry.ModelCall(
                model=model, latency_ms=elapsed, outcome="retry" if retry else "error",
                attempt=attempt, status_code=getattr(exc, "status_code", None),
                error_type=type(exc).__name__))
            if not retry:
                raise
            sleep(delay)
            continue
        prompt, completion, total = telemetry.usage_of(response)
        telemetry.emit(telemetry.ModelCall(
            model=model, latency_ms=int((clock() - started) * 1000), outcome="ok", attempt=attempt,
            prompt_tokens=prompt, completion_tokens=completion, total_tokens=total))
        return response


def _engine_fallback(turn_results: list[tuple[str, dict[str, Any]]], invented: bool) -> str:
    """What the user sees when the model's own reply can't be used: the engine's
    rendering of the latest calculation if there is one, else a plain message."""
    if turn_results:
        # Prefer the latest calculation over a search: figures matter most.
        engine = [r for r in turn_results if r[0] != "search_tax_updates"]
        name, result = (engine or turn_results)[-1]
        return render_tool_result(name, result)
    if invented:
        return ("I can only quote figures the tax engine has calculated. "
                "Please share your income details and I'll run the numbers.")
    return "Sorry, I didn't manage to reply to that. Please send it again."


def run_turn(
    messages: list[dict[str, Any]],
    client: Any | None = None,
    model: str | None = None,
    on_tool: ToolHook | None = None,
    fallback_models: list[str] | None = None,
    *,
    budget_seconds: float | None = None,
    max_model_calls: int | None = None,
    clock: Callable[[], float] = time.monotonic,
    sleep: Callable[[float], None] | None = None,
) -> list[dict[str, Any]]:
    """Advance the conversation by one user turn, resolving any tool calls the model
    makes against the real engine, and return the updated message list.

    `messages` is the running OpenAI-format history. `client`/`model` can be injected
    (the test suite passes a fake client) — otherwise they come from the environment.
    `on_tool(name, arguments, result)` is called after each successful tool run (the CLI
    uses it to persist the profile and result to SQLite).

    The final message is guard-checked: if it quotes a figure the engine never produced,
    the model is asked once to fix it, and failing that the engine's own rendering of the
    latest tool result replaces it. The last message's text is what the user sees.

    Limits: at most `max_model_calls` model requests (MAX_MODEL_CALLS_PER_TURN) and
    `budget_seconds` (TURN_BUDGET_SECONDS) per turn. When either runs out after the
    engine has produced figures, the user gets the engine's rendering of them; before
    that, the turn fails with an error the page can show. `clock` and `sleep` are
    injectable so tests can run "two minutes" in no time.
    """
    client = client or _client()
    sleep = sleep or _sleep
    if model is None:
        model = _config()[2]
        if fallback_models is None:
            fallback_models = fallback_models_from_env()
    spare_models = list(fallback_models or [])
    deadline = clock() + (TURN_BUDGET_SECONDS if budget_seconds is None else budget_seconds)
    call_limit = MAX_MODEL_CALLS_PER_TURN if max_model_calls is None else max_model_calls

    turn_results: list[tuple[str, dict[str, Any]]] = []
    first_bad: int | None = None   # index of the first rejected assistant message

    rejected_calls = 0
    model_calls = 0

    while True:
        if model_calls >= call_limit:
            # A model that keeps asking for tools (or keeps failing the checker) would
            # otherwise loop until the quota runs out. Stop and show the engine's result.
            if first_bad is not None:
                del messages[first_bad:]
            if not turn_results:
                raise TurnTimeout("The assistant took too many steps on this message.")
            telemetry.emit(telemetry.TurnEvent(action="fallback", reason="call_cap"))
            messages.append({"role": "assistant", "content": _engine_fallback(turn_results, False)})
            return messages
        model_calls += 1
        try:
            response = _create_with_retries(client, model, messages, deadline=deadline,
                                            clock=clock, sleep=sleep)
        except TurnTimeout:
            if not turn_results:
                raise
            if first_bad is not None:
                del messages[first_bad:]
            telemetry.emit(telemetry.TurnEvent(action="fallback", reason="time_budget"))
            messages.append({"role": "assistant", "content": _engine_fallback(turn_results, False)})
            return messages
        except Exception as exc:
            # Hosts such as Groq check the model's tool call themselves and answer a
            # malformed one with a 400, so it never reaches run_tool's error handling.
            # Tell the model what was wrong and let it try again, a limited number of times.
            if is_daily_limit(exc) and spare_models:
                # Groq's daily token allowance is per model: another model still has its own.
                model = spare_models.pop(0)
                continue
            if not _is_rejected_tool_call(exc) or rejected_calls >= MAX_REJECTED_TOOL_CALLS:
                raise
            rejected_calls += 1
            messages.append({"role": "user", "content": TOOL_CALL_REJECTED.format(error=str(exc)[:500])})
            continue
        while message_text(messages[-1]).startswith(_REJECTED_PREFIX):
            messages.pop()   # the retry notes did their job; keep them out of the history
        message = response.choices[0].message
        messages.append(_for_history(message))   # echo the assistant turn (incl. any tool_calls)

        tool_calls = getattr(message, "tool_calls", None)
        if not tool_calls:
            # Two ways a final reply can fail: it quotes figures the engine never
            # produced, or it is empty (seen live: a tool call, then no text at all).
            reply = message_text(message).strip()
            bad = ungrounded_figures(reply, messages[:-1]) if reply else []
            if reply and not bad:
                if first_bad is not None:
                    # Drop the failed reply and our correction: an empty assistant
                    # message can make later requests fail, and a rejected one carries
                    # figures the engine never produced.
                    del messages[first_bad:-1]
                return messages
            reason = "invented_figures" if bad else "empty_reply"
            if first_bad is None:
                first_bad = len(messages) - 1
                telemetry.emit(telemetry.TurnEvent(action="correction", reason=reason, count=len(bad)))
                if bad:
                    figures = ", ".join(f"₹{b:,}" for b in bad)
                    messages.append({"role": "user", "content": CORRECTION.format(figures=figures)})
                else:
                    messages.append({"role": "user", "content": EMPTY_REPLY})
                continue
            # Second failure: show the engine's words, not the model's.
            telemetry.emit(telemetry.TurnEvent(action="fallback", reason=reason, count=len(bad)))
            del messages[first_bad:]   # drop both rejected replies and the correction request
            messages.append({"role": "assistant", "content": _engine_fallback(turn_results, bool(bad))})
            return messages

        # Run every tool the model asked for against the engine, feed results back.
        for call in tool_calls:
            started = clock()
            name = str(call.function.name)
            try:
                # Cleaned once, so the engine and the on_tool hook see the same input.
                arguments = drop_nulls(json.loads(call.function.arguments or "{}"))
                result = run_tool(name, arguments)
            except Exception as exc:  # surface engine/validation errors to the model
                telemetry.emit(telemetry.ToolCall(tool=name[:40], latency_ms=int((clock() - started) * 1000),
                                                  ok=False, error_type=type(exc).__name__))
                content = json.dumps({"error": str(exc)})
            else:
                telemetry.emit(telemetry.ToolCall(tool=name[:40], latency_ms=int((clock() - started) * 1000), ok=True))
                content = json.dumps(result)
                turn_results.append((name, result))
                if on_tool is not None:
                    try:
                        on_tool(name, arguments, result)
                    except Exception as exc:   # saving failed: tell the model, as before
                        content = json.dumps({"error": str(exc)})
            messages.append({
                "role": "tool",
                "tool_call_id": call.id,
                "content": content,
            })


def form_update_message(profile: dict[str, Any]) -> dict[str, str]:
    """User-role message telling the model the details form changed the profile. The chat
    API adds it before the next user message; the evaluation runner replays it."""
    return {"role": "user", "content": (
        "I have updated my details in the form. Use exactly these from now on: "
        + json.dumps(profile))}


def document_message(summary: str, draft_profile: dict[str, Any], still_need: list[str]) -> dict[str, str]:
    """User-role message carrying figures read from an uploaded document. They enter the
    guard's allowed set (they came from the user's own paperwork) but the model is told
    to confirm them first, since the parser is heuristic."""
    return {
        "role": "user",
        "content": (
            "I uploaded my Form 16. Please confirm these figures with me before calculating "
            "anything, and ask for what the document cannot tell you "
            f"({', '.join(still_need)}).\n{summary}\n"
            f"Draft profile: {json.dumps(draft_profile)}"
        ),
    }


def chat_repl(session_id: str | None = None) -> None:
    """Terminal REPL. Persists the profile and last result to SQLite so a chat can be
    resumed with `python -m assistant.conversation <session_id>`. Type `/load file.pdf`
    to pre-fill from a Form 16."""
    from api import db
    from engine import TaxProfile

    db.init_db()
    load_env_file()
    base_url, _, model = _config()
    messages = new_conversation()
    if session_id and db.get_session(session_id):
        saved = db.get_session(session_id)["profile"]
        if saved:
            messages.append({"role": "user", "content": f"Resuming. My saved details: {json.dumps(saved)}"})
    else:
        session_id = db.create_session()

    def persist(name: str, arguments: dict[str, Any], result: dict[str, Any]) -> None:
        if "profile" in arguments:
            profile = TaxProfile.model_validate(arguments["profile"]).model_dump(mode="json")
            db.save_profile(session_id, profile)
            db.save_result(session_id, result)
            db.record_calculation(name, profile, result, source="cli", session_id=session_id,
                                  regime=arguments.get("regime"))

    print("AI Tax Assistant (AY 2026-27). Educational only — not tax advice.")
    print(f"Using model '{model}' at {base_url}   |   session {session_id}")
    print("Type your question, '/load <form16.pdf>' to pre-fill, or 'quit' to exit.\n")
    while True:
        user = input("you > ").strip()
        if user.lower() in {"quit", "exit"}:
            break
        if user.startswith("/load "):
            from parsing.form16 import ALWAYS_ASK, describe_prefill, prefill_profile

            try:
                profile, found = prefill_profile(user[6:].strip().strip('"'))
            except Exception as exc:
                print(f"\nCould not read that file: {exc}\n")
                continue
            summary = describe_prefill(found)
            print(f"\n{summary}\n")
            messages.append(document_message(summary, profile.model_dump(mode="json"), ALWAYS_ASK))
        else:
            messages.append({"role": "user", "content": user})
        messages = run_turn(messages, on_tool=persist)
        print(f"\nassistant > {message_text(messages[-1])}\n")


if __name__ == "__main__":
    import sys

    chat_repl(sys.argv[1] if len(sys.argv) > 1 else None)
