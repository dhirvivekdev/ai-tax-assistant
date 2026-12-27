"""
tests/test_accounts.py

Google sign-in, who may open which session, the data rights (download, delete), the
retention clean-up and per-user message limits.

Google itself is replaced by `FakeGoogle`, which plays its part of the exchange: it
reads what /auth/login sent (state, nonce, PKCE challenge) and answers the code swap
only if the PKCE verifier matches, as Google does.
"""

import base64
import hashlib
import os
import time
from datetime import timedelta
from urllib.parse import parse_qs, urlparse

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import DateTime, bindparam, text

from api import accounts, db, retention, security, state
from api.main import app
from api.tables import utc_now
from tests.test_conversation import FakeClient, _assistant_msg

CLIENT_ID = "test-client.apps.googleusercontent.com"
PROFILE = {"salary": {"basic_salary": "1800000"}}


@pytest.fixture(params=["sqlite"] + (["postgres"] if os.environ.get("TEST_DATABASE_URL") else []))
def client(request, tmp_path, monkeypatch):
    """On SQLite always, and on PostgreSQL too when TEST_DATABASE_URL is set (as in CI):
    times and foreign keys behave differently in the two, and both must be right."""
    if request.param == "sqlite":
        monkeypatch.setattr(db, "DB_PATH", tmp_path / "test.db")
        monkeypatch.delenv("DATABASE_URL", raising=False)
    else:
        monkeypatch.setenv("DATABASE_URL", os.environ["TEST_DATABASE_URL"])
        db.downgrade("base")
    monkeypatch.setattr(security, "limiter", security.MessageLimiter(1000, 1000))
    monkeypatch.setenv("GOOGLE_CLIENT_ID", CLIENT_ID)
    monkeypatch.setenv("GOOGLE_CLIENT_SECRET", "test-secret")
    monkeypatch.setenv("RETENTION_EVERY_HOURS", "0")
    with TestClient(app) as c:
        yield c


class FakeGoogle:
    def __init__(self, monkeypatch, **claims):
        self.claims = claims
        self.challenge = None
        monkeypatch.setattr(accounts, "exchange_code", self.exchange)

    def exchange(self, code, redirect_uri, verifier):
        assert code == "one-time-code"
        assert redirect_uri.endswith("/auth/callback")
        made = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()
        if made != self.challenge:
            raise RuntimeError("invalid_grant: PKCE verifier does not match")
        return self.claims_for

    def sign_in(self, c, sub="google-123", email="asha@example.com", **overrides):
        r = c.get("/auth/login", follow_redirects=False)
        assert r.status_code == 302
        query = parse_qs(urlparse(r.headers["location"]).query)
        self.challenge = query["code_challenge"][0]
        self.claims_for = {"iss": "https://accounts.google.com", "aud": CLIENT_ID, "sub": sub,
                           "email": email, "email_verified": True, "exp": time.time() + 3600,
                           "nonce": query["nonce"][0], **self.claims, **overrides}
        return c.get(f"/auth/callback?code=one-time-code&state={query['state'][0]}", follow_redirects=False)


def signed_in(client, monkeypatch, **kw):
    r = FakeGoogle(monkeypatch).sign_in(client, **kw)
    assert r.status_code == 303 and r.headers["location"] == "/"
    return client


def other_browser():
    """A second visitor: same app, its own cookies."""
    return TestClient(app)


# ---------------------------------- sign in ---------------------------------- #

def test_sign_in_is_off_without_google_settings(client, monkeypatch):
    monkeypatch.delenv("GOOGLE_CLIENT_ID")
    assert client.get("/auth/me").json() == {"enabled": False, "user": None}
    assert client.get("/auth/login", follow_redirects=False).status_code == 404


def test_login_sends_the_browser_to_google_with_state_nonce_and_pkce(client):
    r = client.get("/auth/login", follow_redirects=False)
    url = urlparse(r.headers["location"])
    query = parse_qs(url.query)
    assert url.netloc == "accounts.google.com"
    assert query["client_id"] == [CLIENT_ID]
    assert query["scope"] == ["openid email"]          # nothing beyond what is needed
    assert query["code_challenge_method"] == ["S256"]
    assert query["redirect_uri"] == ["http://testserver/auth/callback"]
    # The state is also in an HttpOnly cookie, to compare when Google sends the user back.
    assert r.cookies.get(accounts.STATE_COOKIE) == query["state"][0]
    assert "httponly" in r.headers["set-cookie"].lower()


def test_a_full_sign_in_sets_a_login_cookie(client, monkeypatch):
    assert client.get("/auth/me").json() == {"enabled": True, "user": None}
    signed_in(client, monkeypatch)
    assert client.get("/auth/me").json()["user"] == {"email": "asha@example.com"}
    # Only a hash of the cookie's token is stored.
    token = client.cookies.get(accounts.LOGIN_COOKIE)
    with db.get_engine().connect() as conn:
        stored = conn.execute(text("SELECT token_hash FROM login_sessions")).scalar()
    assert stored == hashlib.sha256(token.encode()).hexdigest() and token not in stored


def test_signing_in_again_finds_the_same_account(client, monkeypatch):
    signed_in(client, monkeypatch, email="old@example.com")
    signed_in(client, monkeypatch, email="new@example.com")
    with db.get_engine().connect() as conn:
        assert conn.execute(text("SELECT count(*), max(email) FROM users")).one() == (1, "new@example.com")


def test_a_callback_this_browser_did_not_start_is_refused(client, monkeypatch):
    google = FakeGoogle(monkeypatch)
    r = client.get("/auth/login", follow_redirects=False)
    client.cookies.clear()                         # e.g. an attacker's link, opened by the victim
    state_ = parse_qs(urlparse(r.headers["location"]).query)["state"][0]
    r = client.get(f"/auth/callback?code=one-time-code&state={state_}", follow_redirects=False)
    assert r.headers["location"] == "/?login=failed&reason=state"
    assert accounts.LOGIN_COOKIE not in client.cookies
    assert google.challenge is None                # never got as far as Google


def test_a_sign_in_attempt_works_only_once(client, monkeypatch):
    google = FakeGoogle(monkeypatch)
    r = google.sign_in(client)
    assert r.headers["location"] == "/"
    state_ = r.request.url.params["state"]
    client.cookies.set(accounts.STATE_COOKIE, state_)
    replay = client.get(f"/auth/callback?code=one-time-code&state={state_}", follow_redirects=False)
    assert replay.headers["location"] == "/?login=failed&reason=expired"


def test_cancelling_at_google_comes_back_with_a_reason(client):
    r = client.get("/auth/callback?error=access_denied", follow_redirects=False)
    assert r.headers["location"] == "/?login=failed&reason=cancelled"


@pytest.mark.parametrize("bad, why", [
    ({"aud": "someone-elses-app"}, "audience"),
    ({"iss": "https://evil.example"}, "issuer"),
    ({"exp": time.time() - 3600}, "expired"),
    ({"nonce": "replayed"}, "nonce"),
    ({"email_verified": False}, "email not verified"),
])
def test_id_token_claims_are_checked(bad, why):
    good = {"iss": "accounts.google.com", "aud": CLIENT_ID, "exp": time.time() + 60,
            "nonce": "n", "email_verified": True, "email": "a@b.c", "sub": "1"}
    assert accounts.check_claims(good, CLIENT_ID, "n", time.time()) is None
    assert accounts.check_claims({**good, **bad}, CLIENT_ID, "n", time.time()) == why


def test_a_bad_id_token_does_not_sign_in(client, monkeypatch):
    r = FakeGoogle(monkeypatch).sign_in(client, aud="someone-elses-app")
    assert r.headers["location"] == "/?login=failed&reason=token"
    assert client.get("/auth/me").json()["user"] is None


def test_wrong_pkce_verifier_is_refused_by_google(client, monkeypatch):
    google = FakeGoogle(monkeypatch)
    r = client.get("/auth/login", follow_redirects=False)
    query = parse_qs(urlparse(r.headers["location"]).query)
    google.challenge = "not-the-real-challenge"
    r = client.get(f"/auth/callback?code=one-time-code&state={query['state'][0]}", follow_redirects=False)
    assert r.headers["location"] == "/?login=failed&reason=google"


def test_sign_out_ends_the_login_on_the_server(client, monkeypatch):
    signed_in(client, monkeypatch)
    token = client.cookies.get(accounts.LOGIN_COOKIE)
    assert client.post("/auth/logout").json() == {"signed_out": True}
    assert db.user_for_token(token) is None        # a copied cookie is useless now too
    assert client.get("/auth/me").json()["user"] is None


def test_an_expired_login_is_not_accepted(client, monkeypatch):
    signed_in(client, monkeypatch)
    with db.get_engine().begin() as conn:
        conn.execute(_when(text("UPDATE login_sessions SET expires_at = :t")), {"t": utc_now() - timedelta(minutes=1)})
    assert client.get("/auth/me").json()["user"] is None


# ------------------------------ whose session -------------------------------- #

def test_a_signed_in_users_session_is_private(client, monkeypatch):
    signed_in(client, monkeypatch)
    sid = client.post("/sessions").json()["session_id"]
    assert client.put(f"/sessions/{sid}/profile", json=PROFILE).status_code == 200
    assert client.get(f"/sessions/{sid}").json()["user_id"]
    stranger = other_browser()
    for method, path, body in [("get", f"/sessions/{sid}", None), ("get", f"/sessions/{sid}/calculations", None),
                               ("put", f"/sessions/{sid}/profile", PROFILE), ("post", f"/sessions/{sid}/compare", None),
                               ("post", f"/chat/{sid}/messages", {"message": "hi"})]:
        r = getattr(stranger, method)(path, **({"json": body} if body else {}))
        assert r.status_code == 404, path          # same answer as "no such session"
    assert client.get(f"/sessions/{sid}/calculations").status_code == 200


def test_anonymous_sessions_work_as_before(client):
    sid = client.post("/sessions").json()["session_id"]
    assert client.get(f"/sessions/{sid}").json()["user_id"] is None
    assert other_browser().get(f"/sessions/{sid}").status_code == 200


def test_nobody_can_add_calculations_to_someone_elses_session(client, monkeypatch):
    signed_in(client, monkeypatch)
    sid = client.post("/sessions").json()["session_id"]
    other_browser().post(f"/compare?session_id={sid}", json=PROFILE)
    assert client.get(f"/sessions/{sid}/calculations").json()["calculations"] == []


def test_a_chat_started_while_signed_in_belongs_to_the_user(client, monkeypatch):
    signed_in(client, monkeypatch)
    sid = client.post("/chat/sessions").json()["session_id"]
    assert db.get_session(sid)["user_id"]
    from api import chat
    monkeypatch.setattr(chat, "llm_client", lambda: FakeClient([_assistant_msg("Hello!")]))
    assert client.post(f"/chat/{sid}/messages", json={"message": "hi"}).status_code == 200


# -------------------------------- data rights -------------------------------- #

def _user_with_data(client, monkeypatch, fresh_state):
    signed_in(client, monkeypatch)
    sid = client.post("/sessions").json()["session_id"]
    client.put(f"/sessions/{sid}/profile", json=PROFILE)
    client.post(f"/sessions/{sid}/compare")
    fresh_state.save_chat(sid, [{"role": "user", "content": "I earn 18 lakh"},
                                {"role": "assistant", "content": "Let me check."}], None)
    return sid


def test_download_my_data_has_everything(client, monkeypatch, fresh_state):
    sid = _user_with_data(client, monkeypatch, fresh_state)
    r = client.get("/account/data")
    assert r.status_code == 200
    assert "attachment" in r.headers["content-disposition"]
    data = r.json()
    assert data["account"]["email"] == "asha@example.com"
    [session] = data["sessions"]
    assert session["id"] == sid and session["profile"]["salary"]["basic_salary"] == "1800000"
    assert [c["kind"] for c in session["calculations"]] == ["compare_regimes"]
    assert session["chat_messages"][0] == {"role": "user", "text": "I earn 18 lakh"}
    # Readable by a person: says what it is, is laid out on many lines, keeps ₹ as ₹.
    assert "Times are UTC" in data["about"]
    assert r.text.count("\n") > 20 and "\\u20b9" not in r.text


def test_data_rights_need_a_signed_in_user(client):
    assert client.get("/account/data").status_code == 401
    assert client.delete("/account").status_code == 401


def test_delete_my_account_erases_everything(client, monkeypatch, fresh_state):
    sid = _user_with_data(client, monkeypatch, fresh_state)
    anonymous = other_browser().post("/sessions").json()["session_id"]
    assert client.delete("/account").json() == {"deleted": True}
    with db.get_engine().connect() as conn:
        for table in ("users", "login_sessions", "calculations"):
            assert conn.execute(text(f"SELECT count(*) FROM {table}")).scalar() == 0, table
        assert conn.execute(text("SELECT id FROM chat_sessions")).scalars().all() == [anonymous]
    assert fresh_state.load_chat(sid) is None
    assert client.get("/auth/me").json()["user"] is None


# --------------------------------- retention --------------------------------- #

def _when(statement):
    """Store :t the way the app's own DateTime columns do, on SQLite and Postgres alike."""
    return statement.bindparams(bindparam("t", type_=DateTime(timezone=True)))


def _age(table, column, days, where=""):
    with db.get_engine().begin() as conn:
        conn.execute(_when(text(f"UPDATE {table} SET {column} = :t {where}")), {"t": utc_now() - timedelta(days=days)})


def test_old_anonymous_data_is_deleted_and_recent_data_kept(client):
    old = client.post("/sessions").json()["session_id"]
    client.post(f"/compare?session_id={old}", json=PROFILE)
    client.post("/compare", json=PROFILE)                      # straight through the API
    _age("chat_sessions", "updated_at", 31)
    _age("calculations", "created_at", 31)
    new = client.post("/sessions").json()["session_id"]
    assert retention.run_once() == {"sessions": 1, "loose_calculations": 1, "accounts": 0, "telemetry": 0}
    assert db.get_session(old) is None and db.get_session(new) is not None


def test_an_active_users_old_sessions_are_kept(client, monkeypatch):
    signed_in(client, monkeypatch)
    sid = client.post("/sessions").json()["session_id"]
    _age("chat_sessions", "updated_at", 400)
    assert retention.run_once()["sessions"] == 0
    assert db.get_session(sid) is not None


def test_an_unused_account_is_deleted_with_its_data(client, monkeypatch):
    signed_in(client, monkeypatch)
    sid = client.post("/sessions").json()["session_id"]
    _age("users", "last_seen_at", 366)
    assert retention.run_once() == {"sessions": 1, "loose_calculations": 0, "accounts": 1, "telemetry": 0}
    assert db.get_session(sid) is None
    assert client.get("/auth/me").json()["user"] is None


def test_retention_periods_are_settings(monkeypatch):
    monkeypatch.setenv("ANONYMOUS_RETENTION_DAYS", "7")
    monkeypatch.setenv("ACCOUNT_RETENTION_DAYS", "nonsense")
    assert (retention.anonymous_days(), retention.account_days()) == (7, 365)


# ------------------------------ limits + notice ------------------------------ #

def test_signed_in_users_are_counted_by_account_with_their_own_limit():
    limiter = security.MessageLimiter(per_visitor_hour=2, site_day=100, per_user_hour=4, clock=lambda: 1000.0)
    assert [limiter.check("1.2.3.4") for _ in range(2)] == [None, None]
    refused = limiter.check("1.2.3.4", offer_sign_in=True)
    assert "limit of 2" in refused and "Signed-in users get 4" in refused
    # Same network, but signed in: a separate count with the higher limit.
    assert [limiter.check("1.2.3.4", "user-a") for _ in range(4)] == [None] * 4
    assert "limit of 4" in limiter.check("1.2.3.4", "user-a")
    assert limiter.check("1.2.3.4", "user-b") is None


def test_no_sign_in_hint_where_sign_in_is_not_offered():
    limiter = security.MessageLimiter(per_visitor_hour=1, site_day=100, per_user_hour=4, clock=lambda: 1000.0)
    limiter.check("1.2.3.4")
    assert "Signed-in" not in limiter.check("1.2.3.4")


def test_privacy_notice_shows_the_real_settings(client, monkeypatch):
    monkeypatch.setenv("ANONYMOUS_RETENTION_DAYS", "14")
    monkeypatch.setenv("PRIVACY_CONTACT", "privacy@example.com")
    page = client.get("/privacy").text
    assert "14 days" in page and "365 days" in page
    assert 'href="mailto:privacy@example.com"' in page
    assert "{{" not in page


def test_privacy_contact_is_escaped(client, monkeypatch):
    monkeypatch.setenv("PRIVACY_CONTACT", "<script>alert(1)</script>")
    assert "<script>alert" not in client.get("/privacy").text
