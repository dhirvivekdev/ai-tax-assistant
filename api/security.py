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
import threading
import time
from collections import deque
from typing import Callable

from fastapi import HTTPException, Request
from fastapi.responses import Response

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

    Kept in memory: a free host runs one process and restarts often, and losing the
    counts on a restart only errs towards letting people in. `clock` is injectable so
    tests don't have to wait an hour.
    """

    def __init__(self, per_visitor_hour: int, site_day: int, clock: Callable[[], float] = time.monotonic):
        self.per_visitor_hour = per_visitor_hour
        self.site_day = site_day
        self.clock = clock
        self._visitors: dict[str, deque[float]] = {}
        self._site: deque[float] = deque()
        self._lock = threading.Lock()

    def check(self, visitor: str) -> str | None:
        """Record one message and return None, or return why it is refused."""
        now = self.clock()
        with self._lock:
            mine = self._visitors.setdefault(visitor, deque())
            for window, span in ((mine, 3600), (self._site, 86400)):
                while window and window[0] <= now - span:
                    window.popleft()
            if len(self._site) >= self.site_day:
                return ("This demo has reached its daily limit of AI messages. The "
                        "Your details form still works; the chat resets within a day.")
            if len(mine) >= self.per_visitor_hour:
                wait = int(mine[0] + 3600 - now) // 60 + 1
                return (f"You've reached the limit of {self.per_visitor_hour} AI messages an hour. "
                        f"Try again in about {wait} minutes; the Your details form still works.")
            mine.append(now)
            self._site.append(now)
            return None


limiter = MessageLimiter(
    per_visitor_hour=_int_env("CHAT_LIMIT_PER_HOUR", 30),
    site_day=_int_env("CHAT_LIMIT_PER_DAY", 150),
)


def visitor_id(request: Request) -> str:
    """The client's address. Behind a host's proxy this is only right when uvicorn runs
    with --proxy-headers, which render.yaml sets."""
    return request.client.host if request.client else "unknown"


def limit_messages(request: Request) -> None:
    """FastAPI dependency for the endpoints that call the model."""
    reason = limiter.check(visitor_id(request))
    if reason:
        raise HTTPException(status_code=429, detail=reason)
