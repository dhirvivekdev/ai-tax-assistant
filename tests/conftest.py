"""Shared test setup. pytest loads this file automatically."""

import pytest

from api import state


@pytest.fixture(autouse=True)
def fresh_state(monkeypatch):
    """Every test gets its own empty in-memory chat state, even if REDIS_URL is set, so
    no test sees another's chats and none touches a real Redis by accident."""
    store = state.MemoryState()
    monkeypatch.setattr(state, "current", lambda: store)
    return store


@pytest.fixture(autouse=True)
def instant_retries(monkeypatch):
    """Retries wait seconds between attempts (assistant/conversation.py). Tests record the
    waits instead of sleeping through them; `instant_retries` lists them for tests that
    check the backoff."""
    from assistant import conversation

    waits: list[float] = []
    monkeypatch.setattr(conversation, "_sleep", waits.append)
    return waits
