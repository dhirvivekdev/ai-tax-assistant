"""
api/security.py

What a public deployment needs that a local one does not:

- An optional shared password (APP_PASSWORD). HTTP Basic auth is used on purpose: the
  browser shows its own login prompt and then sends the password with every request,
  including the page's fetch calls, so the page needs no login screen or cookies.
- A limit on AI messages, per visitor and for the whole site. Every chat message is
  paid for from one model quota (Groq's free tier: 8,000 tokens a minute, 200,000 a
  day), so one busy visitor, or a bot, could otherwise use it all up. The engine-only
  endpoints cost nothing and are not limited.

Both read their settings from environment variables, so the same code runs locally
(no password, generous limits) and on a host.
"""

from __future__ import annotations

import base64
import os
import secrets
import time
from typing import Any, Callable

from fastapi import HTTPException, Request
from fastapi.responses import Response

from . import state

OPEN_PATHS = {"/health"}   # the host's health check must work without the password


def _int_env(name: str, default: int) -> int:
    try:
        return int(os.environ.get(name, default))
    except ValueError:
        return default


def password_ok(header: str | None, password: str) -> bool:
    """True if an `Authorization: Basic ...` header carries the password (any username)."""
    if not header or not header.lower().startswith("basic "):
        return False
    try:
        decoded = base64.b64decode(header[6:].strip()).decode("utf-8")
    except Exception:
        return False
    _, _, given = decoded.partition(":")
    # compare_digest takes the same time whatever the input, so the response time
    # does not hint at how much of a guess was right.
    return secrets.compare_digest(given.encode(), password.encode())


async def require_password(request: Request, call_next: Callable) -> Response:
    password = os.environ.get("APP_PASSWORD", "")
    if not password or request.url.path in OPEN_PATHS:
        return await call_next(request)
    if password_ok(request.headers.get("authorization"), password):
        return await call_next(request)
    return Response(
        "Password required.",
        status_code=401,
        headers={"WWW-Authenticate": 'Basic realm="AI Tax Assistant", charset="UTF-8"'},
    )


class MessageLimiter:
    """Sliding-window counts of AI messages: per visitor per hour, and site-wide per day.

    The counts live in a state store (api/state.py): this process's memory by default,
    or Redis when REDIS_URL is set, so that every copy of the app shares one count
    instead of each allowing the full limit. `clock` is injectable so tests don't have
    to wait an hour; it is wall-clock time because several machines must agree on it.
    """

    def __init__(self, per_visitor_hour: int, site_day: int,
                 clock: Callable[[], float] = time.time, store: Any = None,
                 per_user_hour: int | None = None):
        self.per_visitor_hour = per_visitor_hour
        self.per_user_hour = per_user_hour if per_user_hour is not None else per_visitor_hour
        self.site_day = site_day
        self.clock = clock
        self.store = store if store is not None else state.MemoryState()

    def check(self, visitor: str, user_id: str | None = None, offer_sign_in: bool = False) -> str | None:
        """Record one message and return None, or return why it is refused.

        A signed-in user is counted by account, with its own (higher) limit. Anyone else
        is counted by IP address, which people on one office or college network share."""
        now = self.clock()
        name, per_hour = (f"user:{user_id}", self.per_user_hour) if user_id else (f"visitor:{visitor}", self.per_visitor_hour)
        full, oldest = self.store.record_hit([("site", self.site_day, 86400), (name, per_hour, 3600)], now)
        if full == 0:
            return ("This demo has reached its daily limit of AI messages. The "
                    "Your details form still works; the chat resets within a day.")
        if full == 1:
            wait = int(oldest + 3600 - now) // 60 + 1
            hint = "" if user_id or not offer_sign_in or self.per_user_hour <= self.per_visitor_hour else (
                f" Signed-in users get {self.per_user_hour} an hour.")
            return (f"You've reached the limit of {per_hour} AI messages an hour. "
                    f"Try again in about {wait} minutes; the Your details form still works.{hint}")
        return None


limiter = MessageLimiter(
    per_visitor_hour=_int_env("CHAT_LIMIT_PER_HOUR", 30),
    per_user_hour=_int_env("CHAT_LIMIT_PER_HOUR_SIGNED_IN", 60),
    site_day=_int_env("CHAT_LIMIT_PER_DAY", 150),
    store=state.shared,   # memory or Redis, decided when the first message arrives
)


def visitor_id(request: Request) -> str:
    """The client's address. Behind a proxy (Render's, or Caddy in compose.yaml) this is
    only right when uvicorn runs with --proxy-headers and trusts the proxy through
    FORWARDED_ALLOW_IPS; otherwise every visitor would look like the proxy and share
    one limit."""
    return request.client.host if request.client else "unknown"


def limit_messages(request: Request) -> None:
    """FastAPI dependency for the endpoints that call the model."""
    from .accounts import current_user, google_config

    user = current_user(request)
    reason = limiter.check(visitor_id(request), user["id"] if user else None,
                           offer_sign_in=google_config() is not None)
    if reason:
        raise HTTPException(status_code=429, detail=reason)
