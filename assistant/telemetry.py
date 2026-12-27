"""
assistant/telemetry.py

Measurements of what the assistant did: every model call (which model, how long, how
many tokens, did it fail and why) and every tool call (which tool, how long, ok or not).

Why it lives here and not in api/: the conversation loop that makes these calls is also
used by the terminal REPL and by the evaluation runner, which have no web server. So
this module only *describes* events and hands them to whoever is listening ("sinks").
The web app adds two sinks (a structured log line and a database row, api/observability.py);
the eval runner adds its own; tests use `capture()`.

Privacy rule: events carry numbers and names only. No prompt, no reply, no tool
arguments, no figures: nothing a user typed can reach a log or a telemetry table
through here.

Two context variables carry the request id and session id to the events without passing
them through every function. A context variable is like a global that is separate for
each request, even when many requests run at once in different threads.
"""

from __future__ import annotations

import logging
import os
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import asdict, dataclass, field
from decimal import Decimal, InvalidOperation
from typing import Callable, Iterator, Union

log = logging.getLogger("app.telemetry")

request_id: ContextVar[str | None] = ContextVar("request_id", default=None)
session_id: ContextVar[str | None] = ContextVar("session_id", default=None)
# What the calls are for: "chat" for real users, "eval" for the evaluation runner, so
# the dashboard and the cost figures can tell them apart.
purpose: ContextVar[str] = ContextVar("purpose", default="chat")


@dataclass(frozen=True)
class ModelCall:
    model: str
    latency_ms: int
    outcome: str                      # "ok", "retry" (failed, will be retried) or "error"
    attempt: int = 1                  # 1 for the first try of a request, 2 for its retry...
    status_code: int | None = None
    error_type: str | None = None     # the exception's class name, never its message
    prompt_tokens: int | None = None
    completion_tokens: int | None = None
    total_tokens: int | None = None
    request_id: str | None = field(default_factory=request_id.get)
    session_id: str | None = field(default_factory=session_id.get)
    purpose: str = field(default_factory=purpose.get)


@dataclass(frozen=True)
class ToolCall:
    tool: str
    latency_ms: int
    ok: bool
    error_type: str | None = None
    request_id: str | None = field(default_factory=request_id.get)
    session_id: str | None = field(default_factory=session_id.get)
    purpose: str = field(default_factory=purpose.get)


@dataclass(frozen=True)
class TurnEvent:
    """Something the conversation loop did to protect the user, worth counting:
      action "correction": the guard rejected a reply and asked the model to rewrite it;
      action "fallback":   the user was shown the engine's own text instead of the model's.
    `reason` says why ("invented_figures", "empty_reply", "call_cap", "time_budget");
    `count` is how many invented figures there were. Never the figures themselves."""
    action: str
    reason: str
    count: int = 0
    request_id: str | None = field(default_factory=request_id.get)
    session_id: str | None = field(default_factory=session_id.get)
    purpose: str = field(default_factory=purpose.get)


Event = Union[ModelCall, ToolCall, TurnEvent]
Sink = Callable[[Event], None]

_sinks: list[Sink] = []


def add_sink(sink: Sink) -> Callable[[], None]:
    """Start sending events to `sink`. Returns a function that stops it."""
    _sinks.append(sink)
    return lambda: _sinks.remove(sink) if sink in _sinks else None


def emit(event: Event) -> None:
    """Hand an event to every sink. A broken sink (the database is down, say) must never
    break the user's turn, so its error is logged and swallowed."""
    for sink in list(_sinks):
        try:
            sink(event)
        except Exception as exc:   # noqa: BLE001 - telemetry is best effort by design
            log.warning("telemetry sink failed", extra={"error_type": type(exc).__name__})


@contextmanager
def capture() -> Iterator[list[Event]]:
    """Collect the events emitted inside the block, e.g. in a test or one eval case."""
    events: list[Event] = []
    remove = add_sink(events.append)
    try:
        yield events
    finally:
        remove()


def as_dict(event: Event) -> dict:
    kind = ("model_call" if isinstance(event, ModelCall)
            else "tool_call" if isinstance(event, ToolCall) else "turn_event")
    return {"kind": kind, **asdict(event)}


def usage_of(response: object) -> tuple[int | None, int | None, int | None]:
    """(prompt, completion, total) tokens from an OpenAI-style response, if it has them."""
    usage = getattr(response, "usage", None)
    if usage is None:
        return None, None, None

    def num(name: str) -> int | None:
        value = getattr(usage, name, None)
        return value if isinstance(value, int) else None

    return num("prompt_tokens"), num("completion_tokens"), num("total_tokens")


# ------------------------------- cost estimates ------------------------------- #
# Prices change and differ between providers, so none are written into the code: they come
# from LLM_PRICES, in US dollars per million tokens, input and output:
#     LLM_PRICES=openai/gpt-oss-120b=0.15:0.60;openai/gpt-oss-20b=0.075:0.30
# (an example of the format, not a quote: check the provider's pricing page). A model
# without a price gets no estimate (None), rather than a guessed one. On a free tier the
# real cost is zero; the estimate says what the same traffic would cost at list price.

Prices = dict[str, tuple[Decimal, Decimal]]


def prices_from_env(raw: str | None = None) -> Prices:
    raw = os.environ.get("LLM_PRICES", "") if raw is None else raw
    prices: Prices = {}
    for item in raw.split(";"):
        model, _, pair = item.strip().rpartition("=")
        price_in, _, price_out = pair.partition(":")
        try:
            prices[model.strip()] = (Decimal(price_in), Decimal(price_out))
        except (InvalidOperation, ValueError):
            continue          # skip a malformed entry instead of failing start-up
    return {m: p for m, p in prices.items() if m}


def estimate_cost_usd(model: str, prompt_tokens: int | None, completion_tokens: int | None,
                      prices: Prices) -> Decimal | None:
    if model not in prices or prompt_tokens is None or completion_tokens is None:
        return None
    price_in, price_out = prices[model]
    return (Decimal(prompt_tokens) * price_in + Decimal(completion_tokens) * price_out) / Decimal(1_000_000)
