"""
api/state.py

The chat's short-lived state: each conversation's message history, the profile the
model last saw, a lock so one chat answers one message at a time, and the counts the
AI-message limiter keeps.

Two interchangeable implementations:

- MemoryState: Python dicts inside this one process. The default; tests and the single
  Render instance use it.
- RedisState: a Redis server that every copy of the app shares. Used when REDIS_URL is set.

Why it matters: with two copies of the app behind a load balancer, message 1 of a chat
may reach copy A and message 2 copy B. If the history lived only in A's memory, B would
start the chat from nothing, and each copy would count message limits separately. In
Redis, every copy sees the same chats and the same counts. That makes the app
"stateless": any copy can answer any request, so copies can be added, restarted or
crash without anyone losing their conversation.

PostgreSQL stays the source of truth for what must last (profiles, the audit trail).
Redis holds only what can be rebuilt: it keeps nothing on disk, and a chat's history
expires after CHAT_TTL_SECONDS without a message. If Redis is wiped, a chat resumes
from its saved profile, exactly as after a restart.
"""

from __future__ import annotations

import functools
import json
import os
import threading
import time
import uuid
from collections import deque
from contextlib import contextmanager
from typing import Any, Iterator, Protocol

# How long a lock lives before Redis drops it on its own, in case the copy holding it
# crashed. It MUST outlast the longest possible turn, or a slow turn's lock would expire
# while it still runs, a second message could start a second turn on the same chat, and
# the history would interleave. The longest turn is bounded in assistant/conversation.py:
# TURN_BUDGET_SECONDS + LLM_CALL_TIMEOUT_SECONDS (120 + 45 = 165 s by default), and
# tests/test_reliability.py fails if a change to those numbers breaks this margin.
LOCK_TTL_SECONDS = 300
# How long a second message to the same chat waits for the first to finish.
LOCK_WAIT_SECONDS = 120


class ChatBusy(Exception):
    """The chat is still answering an earlier message."""


# (name, limit, window in seconds), e.g. ("visitor:1.2.3.4", 30, 3600)
Window = tuple[str, int, int]


class State(Protocol):
    def load_chat(self, session_id: str) -> tuple[list[dict[str, Any]], dict[str, Any] | None] | None:
        """(history, profile the model last saw), or None if there is no live chat."""

    def save_chat(self, session_id: str, history: list[dict[str, Any]], seen: dict[str, Any] | None) -> None: ...

    def lock(self, session_id: str) -> Any:
        """Context manager: hold the chat for one turn. Raises ChatBusy if it stays taken."""

    def record_hit(self, windows: list[Window], now: float) -> tuple[int | None, float]:
        """Count one message in every window, unless one is full.

        Returns (None, now) when counted, or (index of the first full window, time of
        its oldest message) when refused; a refused message is counted nowhere."""

    def delete_chat(self, session_id: str) -> None:
        """Forget a chat's history (erasure)."""

    def put(self, key: str, value: str, ttl_seconds: int) -> None:
        """Keep a short-lived value, such as a sign-in attempt."""

    def take(self, key: str) -> str | None:
        """Read a value and delete it in one step, so it can be used only once."""

    def ping(self) -> None:
        """Raise if the store cannot answer. Used by /ready."""


def _ttl() -> int:
    try:
        return int(os.environ.get("CHAT_TTL_SECONDS", 86400))
    except ValueError:
        return 86400


# ---------------------------------- memory ---------------------------------- #

class MemoryState:
    def __init__(self, lock_wait: float = LOCK_WAIT_SECONDS) -> None:
        self.lock_wait = lock_wait
        # Stored as JSON text, like Redis, so both behave the same: a caller gets a
        # fresh copy and must save it back for a change to count.
        self._chats: dict[str, str] = {}
        self._locks: dict[str, threading.Lock] = {}
        self._windows: dict[str, deque[float]] = {}
        self._values: dict[str, tuple[str, float]] = {}
        self._guard = threading.Lock()

    def load_chat(self, session_id: str):
        raw = self._chats.get(session_id)
        if raw is None:
            return None
        data = json.loads(raw)
        return data["messages"], data["seen"]

    def save_chat(self, session_id, history, seen) -> None:
        self._chats[session_id] = json.dumps({"messages": history, "seen": seen})

    def delete_chat(self, session_id: str) -> None:
        self._chats.pop(session_id, None)

    def put(self, key: str, value: str, ttl_seconds: int) -> None:
        with self._guard:
            self._values[key] = (value, time.time() + ttl_seconds)

    def take(self, key: str) -> str | None:
        with self._guard:
            value, expires = self._values.pop(key, (None, 0.0))
        return value if expires > time.time() else None

    def ping(self) -> None:
        return None                # this process's own memory is always there

    @contextmanager
    def lock(self, session_id: str) -> Iterator[None]:
        with self._guard:
            lock = self._locks.setdefault(session_id, threading.Lock())
        if not lock.acquire(timeout=self.lock_wait):
            raise ChatBusy(session_id)
        try:
            yield
        finally:
            lock.release()

    def record_hit(self, windows: list[Window], now: float) -> tuple[int | None, float]:
        with self._guard:
            queues = [self._windows.setdefault(name, deque()) for name, _, _ in windows]
            for queue, (_, _, span) in zip(queues, windows):
                while queue and queue[0] <= now - span:
                    queue.popleft()
            for i, (queue, (_, limit, _)) in enumerate(zip(queues, windows)):
                if len(queue) >= limit:
                    return i, (queue[0] if queue else now)
            for queue in queues:
                queue.append(now)
            return None, now


# ---------------------------------- redis ----------------------------------- #

class RedisState:
    """Keys, all of which expire on their own:
        chat:<session id>        JSON {"messages": [...], "seen": {...}}
        chat:<session id>:lock   a random token while a turn runs
        limit:<window name>      a sorted set: one member per message, scored by time
        value:<key>              short-lived values, e.g. a sign-in attempt (put / take)
    """

    def __init__(self, client: Any, lock_wait: float = LOCK_WAIT_SECONDS) -> None:
        self.r = client            # a redis.Redis created with decode_responses=True
        self.lock_wait = lock_wait

    def load_chat(self, session_id: str):
        raw = self.r.get(f"chat:{session_id}")
        if raw is None:
            return None
        data = json.loads(raw)
        return data["messages"], data["seen"]

    def save_chat(self, session_id, history, seen) -> None:
        # ex= sets the expiry; saving again after each message restarts the clock.
        self.r.set(f"chat:{session_id}", json.dumps({"messages": history, "seen": seen}), ex=_ttl())

    def delete_chat(self, session_id: str) -> None:
        self.r.delete(f"chat:{session_id}")

    def put(self, key: str, value: str, ttl_seconds: int) -> None:
        self.r.set(f"value:{key}", value, ex=ttl_seconds)

    def take(self, key: str) -> str | None:
        # GETDEL reads and deletes as one command: two requests racing with the same
        # key cannot both get the value.
        return self.r.getdel(f"value:{key}")

    def ping(self) -> None:
        self.r.ping()

    @contextmanager
    def lock(self, session_id: str) -> Iterator[None]:
        key, token = f"chat:{session_id}:lock", uuid.uuid4().hex
        deadline = time.monotonic() + self.lock_wait
        # SET ... NX only succeeds if the key does not exist yet: whoever creates it holds
        # the lock. PX makes Redis delete it by itself if the holder crashes.
        while not self.r.set(key, token, nx=True, px=LOCK_TTL_SECONDS * 1000):
            if time.monotonic() > deadline:
                raise ChatBusy(session_id)
            time.sleep(0.1)
        try:
            yield
        finally:
            self._release(key, token)

    def _release(self, key: str, token: str) -> None:
        """Delete the lock only if it is still ours. If our turn outlived the lock's
        expiry, another request may hold it now, and deleting theirs would let a third in.
        WATCH makes the delete fail if the key changes between our check and the delete."""
        import redis

        with self.r.pipeline() as pipe:
            try:
                pipe.watch(key)
                if pipe.get(key) == token:
                    pipe.multi()
                    pipe.delete(key)
                    pipe.execute()
                else:
                    pipe.unwatch()
            except redis.WatchError:
                pass   # it changed hands while we looked: not ours to delete

    def record_hit(self, windows: list[Window], now: float) -> tuple[int | None, float]:
        """Add first, then count, all in one transaction (MULTI/EXEC: no other client's
        command can run in between). Two copies of the app recording at the same moment
        are therefore counted one after the other, never both against the same total.
        If a window turns out to be over its limit, the message is taken back out."""
        member = f"{now}:{uuid.uuid4().hex}"
        pipe = self.r.pipeline(transaction=True)
        for name, _, span in windows:
            key = f"limit:{name}"
            pipe.zremrangebyscore(key, "-inf", now - span)   # forget messages outside the window
            pipe.zadd(key, {member: now})
            pipe.zcard(key)                                  # how many are in the window now
            pipe.zrange(key, 0, 0, withscores=True)          # the oldest one
            pipe.expire(key, span)
        replies = pipe.execute()
        for i, (_, limit, _) in enumerate(windows):
            count, oldest = replies[i * 5 + 2], replies[i * 5 + 3]
            if count > limit:
                undo = self.r.pipeline(transaction=True)
                for name, _, _ in windows:
                    undo.zrem(f"limit:{name}", member)
                undo.execute()
                return i, (oldest[0][1] if oldest else now)
        return None, now


# --------------------------------- choosing --------------------------------- #

@functools.cache
def _for_url(url: str | None) -> State:
    if not url:
        return MemoryState()
    import redis

    # Timeouts: without them, a Redis that stops answering (but keeps the connection
    # open) makes every request that touches it wait forever. With them, it fails in
    # seconds with an error, and /ready reports the problem. health_check_interval
    # re-checks a connection that sat idle, the same idea as the database's pre-ping.
    return RedisState(redis.Redis.from_url(url, decode_responses=True, socket_timeout=5,
                                           socket_connect_timeout=3, health_check_interval=30))


def current() -> State:
    """The state store for this process: Redis if REDIS_URL is set, else memory.
    Looked up on each use, so .env (read at start-up) is respected."""
    return _for_url(os.environ.get("REDIS_URL") or None)


class _Current:
    """Stands in for `current()` where an object is needed up front (the limiter is
    created when the module loads, before .env is read)."""

    def record_hit(self, windows: list[Window], now: float) -> tuple[int | None, float]:
        return current().record_hit(windows, now)


shared = _Current()
