"""
tests/test_state.py

The chat state store (api/state.py), run against every backend:
  - memory      this process's dicts
  - fakeredis   an in-process imitation of Redis, so no server is needed
  - redis       a real server, only when TEST_REDIS_URL is set, e.g. with Docker running:
                TEST_REDIS_URL=redis://localhost:6379/15 pytest tests/test_state.py
                (database 15, so the app's own keys in database 0 are untouched; it is
                emptied before each test)

The point of Redis is that separate copies of the app share one state. The tests model
"two copies" as two RedisState objects talking to the same server.
"""

import os
import threading
import time

import fakeredis
import pytest
import redis
from fastapi.testclient import TestClient

from api import chat, db, security, state
from api.main import app
from api.security import MessageLimiter
from tests.test_conversation import FakeClient, _assistant_msg

BACKENDS = ["memory", "fakeredis"] + (["redis"] if os.environ.get("TEST_REDIS_URL") else [])


def _redis_client(kind: str):
    if kind == "fakeredis":
        return fakeredis.FakeRedis(server=fakeredis.FakeServer(), decode_responses=True)
    client = redis.Redis.from_url(os.environ["TEST_REDIS_URL"], decode_responses=True)
    client.flushdb()
    return client


@pytest.fixture(params=BACKENDS)
def make_store(request):
    """Returns a factory: each call is a new "copy of the app" on the same backend."""
    if request.param == "memory":
        shared = state.MemoryState(lock_wait=0.3)
        return lambda: shared          # memory can only be shared inside one process
    client = _redis_client(request.param)
    return lambda: state.RedisState(client, lock_wait=0.3)


# --------------------------------- chats ------------------------------------ #

def test_chat_round_trip(make_store):
    store = make_store()
    assert store.load_chat("s1") is None
    history = [{"role": "user", "content": "hi"}, {"role": "assistant", "content": "Hello"}]
    store.save_chat("s1", history, {"salary": {"basic_salary": "1"}})
    assert store.load_chat("s1") == (history, {"salary": {"basic_salary": "1"}})


def test_a_second_copy_sees_the_first_copys_chat(make_store):
    make_store().save_chat("s1", [{"role": "user", "content": "hi"}], None)
    assert make_store().load_chat("s1") == ([{"role": "user", "content": "hi"}], None)


def test_a_chat_can_be_deleted(make_store):
    make_store().save_chat("s1", [{"role": "user", "content": "hi"}], None)
    make_store().delete_chat("s1")
    assert make_store().load_chat("s1") is None


def test_a_value_can_be_taken_only_once_from_any_copy(make_store):
    # A sign-in attempt is stored by the copy that sent the user to Google and used by
    # whichever copy receives them back.
    make_store().put("oauth:abc", "secret", 60)
    assert make_store().take("oauth:abc") == "secret"
    assert make_store().take("oauth:abc") is None


def test_values_expire(make_store, monkeypatch):
    store = make_store()
    store.put("oauth:old", "x", 1)
    if isinstance(store, state.MemoryState):
        real = time.time
        monkeypatch.setattr(state.time, "time", lambda: real() + 2)
    else:
        store.r.pexpire("value:oauth:old", 1)
        time.sleep(0.01)
    assert store.take("oauth:old") is None


def test_redis_chats_expire(monkeypatch):
    client = fakeredis.FakeRedis(decode_responses=True)
    monkeypatch.setenv("CHAT_TTL_SECONDS", "600")
    state.RedisState(client).save_chat("s1", [], None)
    assert 0 < client.ttl("chat:s1") <= 600


# --------------------------------- locks ------------------------------------ #

def test_lock_lets_one_turn_in_at_a_time(make_store):
    a, b = make_store(), make_store()
    with a.lock("s1"):
        with pytest.raises(state.ChatBusy):
            with b.lock("s1"):
                pass
        with b.lock("s2"):             # other chats are not blocked
            pass
    with b.lock("s1"):                 # free again once released
        pass


def test_waiting_turn_gets_in_when_the_first_finishes(make_store):
    a, b = make_store(), make_store()
    order = []

    def first():
        with a.lock("s1"):
            order.append("first in")
            time.sleep(0.1)
            order.append("first out")

    t = threading.Thread(target=first)
    t.start()
    time.sleep(0.03)
    with b.lock("s1"):                 # waits up to 0.3 s, the first holds it 0.1 s
        order.append("second in")
    t.join()
    assert order == ["first in", "first out", "second in"]


def test_expired_lock_is_not_deleted_by_its_old_holder():
    client = fakeredis.FakeRedis(decode_responses=True)
    store = state.RedisState(client)
    with store.lock("s1"):
        # Our lock expired mid-turn and another request took it over.
        client.set("chat:s1:lock", "someone-else")
    assert client.get("chat:s1:lock") == "someone-else"


# ------------------------------ message limits ------------------------------ #

class Clock:
    def __init__(self):
        self.now = 1_000_000.0

    def __call__(self):
        return self.now


def test_limits_are_shared_between_copies(make_store):
    clock = Clock()
    a = MessageLimiter(per_visitor_hour=2, site_day=100, clock=clock, store=make_store())
    b = MessageLimiter(per_visitor_hour=2, site_day=100, clock=clock, store=make_store())
    assert a.check("v") is None
    assert b.check("v") is None
    assert "2 AI messages an hour" in a.check("v")
    assert "about 61 minutes" in b.check("v")      # the wait comes from the shared oldest message
    clock.now += 3601
    assert b.check("v") is None


def test_site_limit_and_refusals_dont_count(make_store):
    clock = Clock()
    limiter = MessageLimiter(per_visitor_hour=1, site_day=2, clock=clock, store=make_store())
    assert limiter.check("a") is None
    assert limiter.check("a") is not None      # refused: must not use the site's quota
    assert limiter.check("b") is None
    assert "daily limit" in limiter.check("c")
    clock.now += 86401
    assert limiter.check("c") is None


def test_simultaneous_messages_never_exceed_the_limit(make_store):
    limiter = MessageLimiter(per_visitor_hour=5, site_day=100, store=make_store())
    results = []
    threads = [threading.Thread(target=lambda: results.append(limiter.check("v"))) for _ in range(20)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert results.count(None) == 5


# ---------------------- the app with two copies behind ---------------------- #

def test_a_chat_continues_on_another_copy(tmp_path, monkeypatch):
    """Message 1 reaches copy A, message 2 copy B: B must know the conversation."""
    monkeypatch.setattr(db, "DB_PATH", tmp_path / "test.db")
    monkeypatch.setattr(security, "limiter", MessageLimiter(1000, 1000))
    server = fakeredis.FakeServer()
    copies = [state.RedisState(fakeredis.FakeRedis(server=server, decode_responses=True)) for _ in range(2)]
    fake = FakeClient([_assistant_msg(content="What is your salary?"), _assistant_msg(content="Thanks.")])
    monkeypatch.setattr(chat, "llm_client", lambda: fake)

    with TestClient(app) as client:
        monkeypatch.setattr(state, "current", lambda: copies[0])
        sid = client.post("/chat/sessions").json()["session_id"]
        client.post(f"/chat/{sid}/messages", json={"message": "hi"})
        monkeypatch.setattr(state, "current", lambda: copies[1])
        client.post(f"/chat/{sid}/messages", json={"message": "12 lakh"})

    sent = [m["content"] for m in fake.calls[1]["messages"] if isinstance(m, dict) and m["role"] == "user"]
    assert sent == ["hi", "12 lakh"]
    # The system prompt is added on load, not stored, so prompt fixes reach live chats.
    history, _ = copies[1].load_chat(sid)
    assert all(m["role"] != "system" for m in history)


def test_second_message_while_one_is_answering_is_a_409(tmp_path, monkeypatch):
    monkeypatch.setattr(db, "DB_PATH", tmp_path / "test.db")
    monkeypatch.setattr(security, "limiter", MessageLimiter(1000, 1000))
    store = state.RedisState(fakeredis.FakeRedis(decode_responses=True), lock_wait=0.1)
    monkeypatch.setattr(state, "current", lambda: store)

    with TestClient(app) as client:
        sid = client.post("/chat/sessions").json()["session_id"]
        with store.lock(sid):              # another copy is mid-turn on this chat
            r = client.post(f"/chat/{sid}/messages", json={"message": "hi"})
    assert r.status_code == 409
    assert "still answering" in r.json()["detail"]
