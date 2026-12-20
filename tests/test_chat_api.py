"""
tests/test_chat_api.py

The web chat endpoints, driven by a fake model (no network). What matters:
  - a reply comes back with the RAW engine results of that turn, so the page's
    results panel shows engine numbers, never the model's text;
  - a model failure is a clean 502 and leaves the history untouched for a retry;
  - the page itself is served.
"""

import pytest
from fastapi.testclient import TestClient

from api import chat, db, security
from api.main import app
from assistant.tools import run_tool
from tests.test_conversation import FakeClient, _assistant_msg, _tool_call

PROFILE = {"salary": {"basic_salary": 1200000}}


@pytest.fixture()
def client(tmp_path, monkeypatch):
    monkeypatch.setattr(db, "DB_PATH", tmp_path / "test.db")
    monkeypatch.setattr(security, "limiter", security.MessageLimiter(1000, 1000))
    with TestClient(app) as c:
        yield c


def use_model(monkeypatch, responses):
    fake = FakeClient(responses)
    monkeypatch.setattr(chat, "llm_client", lambda: fake)
    return fake


def test_home_page_is_served(client):
    r = client.get("/")
    assert r.status_code == 200
    assert "Tax engine results" in r.text
    # Browsers must re-check the page, or an old copy keeps calling the API the old way.
    assert r.headers["cache-control"] == "no-cache"


def test_reply_carries_the_engine_result(client, monkeypatch):
    use_model(monkeypatch, [
        _assistant_msg(tool_calls=[_tool_call("c1", "compare_regimes", {"profile": PROFILE})]),
        _assistant_msg(content="The new regime is cheaper."),
    ])
    sid = client.post("/chat/sessions").json()["session_id"]

    r = client.post(f"/chat/{sid}/messages", json={"message": "12 lakh salary"})

    assert r.status_code == 200
    body = r.json()
    assert body["reply"] == "The new regime is cheaper."
    [entry] = body["results"]
    assert entry["tool"] == "compare_regimes"
    assert entry["result"] == run_tool("compare_regimes", {"profile": PROFILE})
    assert entry["profile"]["salary"]["basic_salary"] == "1200000"   # what the engine was given
    saved = db.get_session(sid)
    assert saved["profile"]["salary"]["basic_salary"] == "1200000"


def test_history_carries_over_between_messages(client, monkeypatch):
    fake = use_model(monkeypatch, [_assistant_msg(content="What is your salary?"),
                                   _assistant_msg(content="Thanks.")])
    sid = client.post("/chat/sessions").json()["session_id"]
    client.post(f"/chat/{sid}/messages", json={"message": "hi"})
    client.post(f"/chat/{sid}/messages", json={"message": "12 lakh"})

    sent = [m["content"] for m in fake.calls[1]["messages"] if isinstance(m, dict) and m["role"] == "user"]
    assert sent == ["hi", "12 lakh"]


def test_model_failure_is_a_502_and_history_is_unchanged(client, monkeypatch, fresh_state):
    class Broken:
        class chat:
            class completions:
                @staticmethod
                def create(**kwargs):
                    raise RuntimeError("Invalid API Key")

    monkeypatch.setattr(chat, "llm_client", lambda: Broken)
    sid = client.post("/chat/sessions").json()["session_id"]
    before = fresh_state.load_chat(sid)

    r = client.post(f"/chat/{sid}/messages", json={"message": "hi"})

    assert r.status_code == 502
    assert "Invalid API Key" in r.json()["detail"]
    assert fresh_state.load_chat(sid) == before


def test_unknown_session_is_404(client, monkeypatch):
    use_model(monkeypatch, [])
    assert client.post("/chat/nope/messages", json={"message": "hi"}).status_code == 404


def test_empty_message_is_rejected(client):
    sid = client.post("/chat/sessions").json()["session_id"]
    assert client.post(f"/chat/{sid}/messages", json={"message": ""}).status_code == 422


def test_session_resumes_from_saved_profile_after_restart(client, monkeypatch, fresh_state):
    fake = use_model(monkeypatch, [_assistant_msg(content="Welcome back.")])
    sid = client.post("/chat/sessions").json()["session_id"]
    db.save_profile(sid, PROFILE)
    fresh_state._chats.clear()   # as if the history were lost (restart, Redis wiped, expired)

    client.post(f"/chat/{sid}/messages", json={"message": "continue"})

    first_user = next(m for m in fake.calls[0]["messages"] if isinstance(m, dict) and m["role"] == "user")
    assert "Resuming" in first_user["content"] and "1200000" in first_user["content"]


def test_non_pdf_upload_is_rejected(client):
    sid = client.post("/chat/sessions").json()["session_id"]
    r = client.post(f"/chat/{sid}/form16", files={"file": ("x.txt", b"hello", "text/plain")})
    assert r.status_code == 415


def test_rate_limit_gets_a_readable_message(client, monkeypatch):
    class RateLimited(Exception):
        status_code = 429

    class Limited:
        class chat:
            class completions:
                @staticmethod
                def create(**kwargs):
                    raise RateLimited("Error code: 429 - Rate limit reached")

    monkeypatch.setattr(chat, "llm_client", lambda: Limited)
    sid = client.post("/chat/sessions").json()["session_id"]
    r = client.post(f"/chat/{sid}/messages", json={"message": "hi"})
    assert r.status_code == 502
    assert "per-minute limit" in r.json()["detail"]


def test_null_arguments_are_saved_as_defaults(client, monkeypatch):
    use_model(monkeypatch, [
        _assistant_msg(tool_calls=[_tool_call("c1", "compare_regimes", {"profile": {
            "salary": {"basic_salary": 1200000, "hra_received": None}, "tds_deducted": None}})]),
        _assistant_msg(content="Done."),
    ])
    sid = client.post("/chat/sessions").json()["session_id"]
    body = client.post(f"/chat/{sid}/messages", json={"message": "12 lakh"}).json()

    assert body["results"][0]["result"].get("error") is None
    assert db.get_session(sid)["profile"]["tds_deducted"] == "0"


def test_form_edits_reach_the_model_once(client, monkeypatch):
    fake = use_model(monkeypatch, [
        _assistant_msg(tool_calls=[_tool_call("c1", "compare_regimes", {"profile": PROFILE})]),
        _assistant_msg(content="New regime."),
        _assistant_msg(content="Updated."),
        _assistant_msg(content="Still updated."),
    ])
    sid = client.post("/chat/sessions").json()["session_id"]
    client.post(f"/chat/{sid}/messages", json={"message": "12 lakh"})

    edited = {"salary": {"basic_salary": "1500000"}}
    assert client.put(f"/sessions/{sid}/profile", json=edited).status_code == 200
    client.post(f"/chat/{sid}/messages", json={"message": "what now?"})
    client.post(f"/chat/{sid}/messages", json={"message": "and now?"})

    def notes(call):
        return [m["content"] for m in call["messages"]
                if isinstance(m, dict) and m["role"] == "user" and "updated my details" in m["content"]]

    assert notes(fake.calls[0]) == []                       # nothing edited yet
    assert len(notes(fake.calls[2])) == 1 and "1500000" in notes(fake.calls[2])[0]
    assert len(notes(fake.calls[3])) == 1                    # told once, not again


def test_error_messages_say_which_limit_and_how_long():
    from api.chat import _explain, _retry_after

    class E(Exception):
        def __init__(self, status, text):
            super().__init__(text)
            self.status_code = status

    daily = _explain(E(429, "Rate limit reached on tokens per day (TPD). Please try again in 7m43.104s."))
    assert "today's free allowance" in daily and "8 minutes" in daily and "Your details" in daily

    minute = _explain(E(429, "Rate limit reached on tokens per minute (TPM). Please try again in 1.6875s."))
    assert "per-minute" in minute and "2 seconds" in minute

    assert _retry_after("try again in 2h5m3s") == "2 hours"
    assert _retry_after("no hint here") == ""


def test_page_offers_a_way_to_start_over_and_clear_the_form():
    """After a calculation the user can reset without reloading: 'Start over' on the
    result card (a fresh session, so the AI forgets the old details too) and 'Clear'
    beside Calculate."""
    from pathlib import Path
    page = Path(__file__).parents[1].joinpath("api", "static", "index.html").read_text("utf-8")
    assert 'data-act="start-over"' in page and "function resetAll(" in page
    assert 'id="clearForm"' in page
    assert "clearPage();" in page.split("function resetAll(")[1].split("}")[0]
    assert "sessionId = null" in page.split("function clearPage(")[1].split("}")[0]


def test_page_keeps_the_last_five_chats_in_the_browser():
    """Chats survive a reload without an account: saved in localStorage, capped at five,
    reopened on load, removable, and cleared on sign-out. The privacy notice says so."""
    from pathlib import Path
    static = Path(__file__).parents[1].joinpath("api", "static")
    page = static.joinpath("index.html").read_text("utf-8")
    assert "MAX_CHATS = 5" in page and "localStorage.setItem(CHATS_KEY" in page
    assert "slice(0, MAX_CHATS)" in page                      # never more than five
    assert "openChat(latest)" in page                         # reopened after a reload
    assert 'id="historyBtn"' in page and "data-del=" in page  # a list to reopen or remove
    logout = page.split("data-act=logout]")[1].split("};")[0]
    assert "forgetChats()" in logout
    # A saved chat whose server session is gone starts a new one instead of failing.
    assert "async function withSession(" in page and "e.status !== 404" in page
    assert "local storage" in static.joinpath("privacy.html").read_text("utf-8")
