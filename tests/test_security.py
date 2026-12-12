"""
tests/test_security.py

The protections a public deployment relies on: the optional site password and the
limit on AI messages. Off by default (no APP_PASSWORD), so local use is unchanged.
"""

import base64

import pytest
from fastapi.testclient import TestClient

from api import chat, db, security
from api.main import app
from api.security import MessageLimiter, password_ok
from tests.test_conversation import FakeClient, _assistant_msg


def basic(password: str, user: str = "me") -> dict:
    token = base64.b64encode(f"{user}:{password}".encode()).decode()
    return {"Authorization": f"Basic {token}"}


@pytest.fixture()
def client(tmp_path, monkeypatch):
    monkeypatch.setattr(db, "DB_PATH", tmp_path / "test.db")
    monkeypatch.setattr(chat, "_conversations", {})
    monkeypatch.setattr(chat, "_seen", {})
    monkeypatch.delenv("APP_PASSWORD", raising=False)
    with TestClient(app) as c:
        yield c


# ------------------------------- password -------------------------------- #

def test_no_password_set_means_open(client):
    assert client.get("/").status_code == 200


def test_password_required_when_set(client, monkeypatch):
    monkeypatch.setenv("APP_PASSWORD", "s3cret")

    r = client.get("/")
    assert r.status_code == 401
    assert r.headers["www-authenticate"].startswith("Basic")   # makes the browser ask
    assert client.get("/", headers=basic("wrong")).status_code == 401
    assert client.get("/", headers=basic("s3cret")).status_code == 200
    assert client.post("/compare", json={}, headers=basic("s3cret")).status_code == 200


def test_health_check_stays_open(client, monkeypatch):
    monkeypatch.setenv("APP_PASSWORD", "s3cret")
    assert client.get("/health").status_code == 200


@pytest.mark.parametrize("header", [None, "", "Bearer s3cret", "Basic !!!not-base64", "Basic " +
                                    base64.b64encode(b"no-colon").decode()])
def test_malformed_auth_headers_are_refused(header):
    assert password_ok(header, "s3cret") is False


def test_any_username_works_and_colons_in_password_survive():
    assert password_ok(basic("a:b:c", user="anyone")["Authorization"], "a:b:c")


# ----------------------------- message limit ----------------------------- #

class Clock:
    def __init__(self):
        self.now = 1000.0

    def __call__(self):
        return self.now


def test_per_visitor_limit_and_window_slides():
    clock = Clock()
    limiter = MessageLimiter(per_visitor_hour=2, site_day=100, clock=clock)

    assert limiter.check("a") is None
    assert limiter.check("a") is None
    assert "2 AI messages an hour" in limiter.check("a")
    assert limiter.check("b") is None            # other visitors are unaffected

    clock.now += 3601                            # an hour later the oldest drop out
    assert limiter.check("a") is None


def test_site_wide_daily_cap():
    clock = Clock()
    limiter = MessageLimiter(per_visitor_hour=100, site_day=3, clock=clock)
    for visitor in "abc":
        assert limiter.check(visitor) is None
    assert "daily limit" in limiter.check("d")
    clock.now += 86401
    assert limiter.check("d") is None


def test_refused_messages_are_not_counted():
    limiter = MessageLimiter(per_visitor_hour=1, site_day=2, clock=Clock())
    limiter.check("a")
    for _ in range(5):
        limiter.check("a")                        # refused, so must not use site quota
    assert limiter.check("b") is None


def test_chat_endpoint_returns_429_over_the_limit(client, monkeypatch):
    monkeypatch.setattr(security, "limiter", MessageLimiter(per_visitor_hour=1, site_day=100))
    fake = FakeClient([_assistant_msg(content="Hi."), _assistant_msg(content="never")])
    monkeypatch.setattr(chat, "llm_client", lambda: fake)
    sid = client.post("/chat/sessions").json()["session_id"]

    assert client.post(f"/chat/{sid}/messages", json={"message": "hi"}).status_code == 200
    r = client.post(f"/chat/{sid}/messages", json={"message": "again"})

    assert r.status_code == 429
    assert "an hour" in r.json()["detail"]
    assert len(fake.calls) == 1                   # the model was never called


def test_engine_endpoints_are_not_limited(client, monkeypatch):
    monkeypatch.setattr(security, "limiter", MessageLimiter(per_visitor_hour=0, site_day=0))
    for _ in range(3):
        assert client.post("/compare", json={"salary": {"basic_salary": "1200000"}}).status_code == 200


# ------------------------------- settings -------------------------------- #

def test_db_path_comes_from_the_environment(monkeypatch, tmp_path):
    import importlib

    monkeypatch.setenv("TAX_DB_PATH", str(tmp_path / "data" / "x.db"))
    reloaded = importlib.reload(db)
    try:
        assert reloaded.DB_PATH == tmp_path / "data" / "x.db"
    finally:
        monkeypatch.delenv("TAX_DB_PATH")
        importlib.reload(db)
