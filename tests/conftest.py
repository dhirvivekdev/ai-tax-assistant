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
