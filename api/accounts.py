"""
api/accounts.py

Optional sign-in with Google, and the data rights a signed-in user has (see the privacy
notice at /privacy): download everything stored about them, and delete it all.

How "Sign in with Google" works (OpenID Connect, "authorization code flow"):

  1. /auth/login sends the browser to Google with our client id, the address to come
     back to, and three random values (below).
  2. The user picks an account at Google and agrees. Google sends the browser back to
     /auth/callback with a one-time CODE. The code alone proves nothing and is useless
     to anyone without our client secret.
  3. The server (not the browser) swaps the code at Google's token endpoint, sending the
     client secret. Google answers with an ID TOKEN: a signed JSON statement "this is
     account <sub>, email <email>, issued for <our client id>".
  4. We check that statement, find or create the user, and set our own login cookie.

The three random values each stop a specific attack:
  - state: ties the callback to a login THIS browser started. Without it, an attacker
    could make your browser finish THEIR login (you'd be signed in as them, and what you
    type would land in their account). It is in a cookie and must match the callback.
  - PKCE code_verifier: we send only its hash to Google, and the verifier itself when
    swapping the code. A stolen code is worthless without it.
  - nonce: Google copies it into the ID token, so an old token cannot be replayed.

Signature check: the ID token comes straight from Google's token endpoint over HTTPS,
which already proves Google sent it. The OpenID Connect spec (Core 3.1.3.7) allows the
TLS connection to stand in for checking the signature in exactly this case, so we
check the claims (issuer, audience, expiry, nonce) and skip the key download.

Settings (all optional; without the first two, sign-in is simply off):
  GOOGLE_CLIENT_ID, GOOGLE_CLIENT_SECRET   from Google Cloud Console
  LOGIN_DAYS                               how long a sign-in lasts (default 30)
"""

from __future__ import annotations

import base64
import hashlib
import json
import os
import secrets
import time
from typing import Any
from urllib.parse import urlencode

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import JSONResponse, RedirectResponse, Response

from . import db, state
from .tables import utc_now

router = APIRouter(tags=["account"])

AUTHORIZE_URL = "https://accounts.google.com/o/oauth2/v2/auth"
TOKEN_URL = "https://oauth2.googleapis.com/token"
ISSUERS = {"accounts.google.com", "https://accounts.google.com"}

LOGIN_COOKIE = "tax_login"
STATE_COOKIE = "tax_oauth_state"
ATTEMPT_SECONDS = 600            # a sign-in must finish within 10 minutes


def google_config() -> tuple[str, str] | None:
    client_id = os.environ.get("GOOGLE_CLIENT_ID", "").strip()
    secret = os.environ.get("GOOGLE_CLIENT_SECRET", "").strip()
    return (client_id, secret) if client_id and secret else None


def login_days() -> int:
    try:
        return max(1, int(os.environ.get("LOGIN_DAYS", 30)))
    except ValueError:
        return 30


# --------------------------------- who is it --------------------------------- #

def current_user(request: Request) -> dict[str, str] | None:
    """The signed-in user ({"id", "email"}), or None. A FastAPI dependency."""
    return db.user_for_token(request.cookies.get(LOGIN_COOKIE))


def owned_session(session_id: str, user: dict[str, str] | None) -> dict:
    """A session this visitor may use, or a 404. Sessions without an owner work for
    anyone holding the (unguessable) id, as before accounts existed. A session with an
    owner works only for that owner; others get the same 404 as for a missing session,
    so they cannot even learn that it exists."""
    session = db.get_session(session_id)
    if session is None or (session["user_id"] and (user is None or user["id"] != session["user_id"])):
        raise HTTPException(status_code=404, detail="Session not found")
    return session


def _cookie(response: Response, request: Request, name: str, value: str, max_age: int) -> None:
    """HttpOnly: page scripts cannot read it, so injected script cannot steal it.
    Secure: sent only over HTTPS (left off for plain-http local runs).
    SameSite=Lax: other sites cannot make the browser send it with their requests
    (form posts, fetch), which is what stops cross-site request forgery here. Lax still
    sends it on the top-level redirect back from Google, which the login needs."""
    response.set_cookie(name, value, max_age=max_age, httponly=True, samesite="lax",
                        secure=request.url.scheme == "https", path="/")


# ---------------------------------- sign in ---------------------------------- #

def _b64url(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode()


@router.get("/auth/me")
def me(user: dict | None = Depends(current_user)) -> dict:
    """What the page needs for its header: is sign-in offered, and who is signed in."""
    return {"enabled": google_config() is not None, "user": {"email": user["email"]} if user else None}


@router.get("/auth/login", include_in_schema=False)
def login(request: Request) -> RedirectResponse:
    config = google_config()
    if config is None:
        raise HTTPException(status_code=404, detail="Sign-in is not set up on this server")
    attempt, verifier, nonce = secrets.token_urlsafe(24), secrets.token_urlsafe(48), secrets.token_urlsafe(24)
    # The verifier and nonce stay on the server (any copy of the app can read them from
    # Redis); the browser only carries the state, in a cookie and in the URL.
    state.current().put(f"oauth:{attempt}", json.dumps({"verifier": verifier, "nonce": nonce}), ATTEMPT_SECONDS)
    query = urlencode({
        "client_id": config[0],
        "redirect_uri": str(request.url_for("auth_callback")),
        "response_type": "code",
        "scope": "openid email",          # only what we need: no name, photo or contacts
        "state": attempt,
        "nonce": nonce,
        "code_challenge": _b64url(hashlib.sha256(verifier.encode()).digest()),
        "code_challenge_method": "S256",
        "prompt": "select_account",
    })
    response = RedirectResponse(f"{AUTHORIZE_URL}?{query}", status_code=302)
    _cookie(response, request, STATE_COOKIE, attempt, ATTEMPT_SECONDS)
    return response


def exchange_code(code: str, redirect_uri: str, verifier: str) -> dict[str, Any]:
    """Swap the one-time code for Google's ID token and return its claims.
    A separate function so tests can stand in for Google."""
    import httpx

    client_id, secret = google_config()  # type: ignore[misc]
    reply = httpx.post(TOKEN_URL, timeout=10, data={
        "code": code, "client_id": client_id, "client_secret": secret,
        "redirect_uri": redirect_uri, "grant_type": "authorization_code", "code_verifier": verifier,
    })
    reply.raise_for_status()
    payload = reply.json()["id_token"].split(".")[1]
    return json.loads(base64.urlsafe_b64decode(payload + "=" * (-len(payload) % 4)))


def check_claims(claims: dict[str, Any], client_id: str, nonce: str, now: float) -> str | None:
    """Why the ID token is not acceptable, or None if it is."""
    if claims.get("iss") not in ISSUERS:
        return "issuer"
    if claims.get("aud") != client_id:
        return "audience"                 # issued for some other app
    if float(claims.get("exp", 0)) < now - 60:
        return "expired"
    if not secrets.compare_digest(str(claims.get("nonce", "")), nonce):
        return "nonce"
    if claims.get("email_verified") is not True or not claims.get("email") or not claims.get("sub"):
        return "email not verified"
    return None


def _failed(request: Request, why: str) -> RedirectResponse:
    # Back to the page, which explains. Only a short reason word goes in the URL.
    response = RedirectResponse(f"/?login=failed&reason={why}", status_code=303)
    response.delete_cookie(STATE_COOKIE, path="/")
    return response


@router.get("/auth/callback", name="auth_callback", include_in_schema=False)
def callback(request: Request, code: str = "", error: str = "") -> RedirectResponse:
    # Read directly: a parameter named `state` would hide the `state` module in here.
    state_ = request.query_params.get("state", "")
    config = google_config()
    if config is None:
        raise HTTPException(status_code=404, detail="Sign-in is not set up on this server")
    if error:
        return _failed(request, "cancelled")
    expected = request.cookies.get(STATE_COOKIE, "")
    if not code or not state_ or not expected or not secrets.compare_digest(state_, expected):
        return _failed(request, "state")
    stored = state.current().take(f"oauth:{state_}")       # usable once only
    if stored is None:
        return _failed(request, "expired")
    attempt = json.loads(stored)
    try:
        claims = exchange_code(code, str(request.url_for("auth_callback")), attempt["verifier"])
    except Exception:
        return _failed(request, "google")
    problem = check_claims(claims, config[0], attempt["nonce"], time.time())
    if problem:
        return _failed(request, "token")
    user_id = db.upsert_google_user(str(claims["sub"]), str(claims["email"]))
    token = db.create_login(user_id, login_days())
    response = RedirectResponse("/", status_code=303)
    response.delete_cookie(STATE_COOKIE, path="/")
    _cookie(response, request, LOGIN_COOKIE, token, login_days() * 86400)
    return response


@router.post("/auth/logout")
def logout(request: Request) -> Response:
    db.end_login(request.cookies.get(LOGIN_COOKIE))
    response = JSONResponse({"signed_out": True})
    response.delete_cookie(LOGIN_COOKIE, path="/")
    return response


# ------------------------------- data rights --------------------------------- #

def _signed_in(user: dict | None = Depends(current_user)) -> dict:
    if user is None:
        raise HTTPException(status_code=401, detail="Sign in first")
    return user


@router.get("/account/data")
def download_my_data(user: dict = Depends(_signed_in)) -> JSONResponse:
    """Right of access: everything stored about you, as one JSON file."""
    data = db.export_user(user["id"])
    store = state.current()
    for session in data["sessions"]:
        stored = store.load_chat(session["id"])
        # The live chat text, while it still exists (it expires a day after the last message).
        session["chat_messages"] = [
            {"role": m.get("role"), "text": m.get("content")}
            for m in (stored[0] if stored else [])
            if isinstance(m, dict) and m.get("role") in ("user", "assistant") and m.get("content")
        ]
    data.pop("session_ids", None)
    about = {"about": ("Everything AI Tax Assistant stores about you, as of the time below. "
                       "Times are UTC (India is 5 hours 30 minutes ahead). Amounts are rupees. "
                       "See /privacy for what each part is for and how long it is kept."),
             "downloaded_at": utc_now().isoformat()}
    # Laid out for people to read (the right of access is for people, not programs):
    # indented, and with ₹ kept as ₹ rather than escaped as ₹.
    body = json.dumps({**about, **data}, indent=2, ensure_ascii=False)
    return Response(body, media_type="application/json; charset=utf-8",
                    headers={"Content-Disposition": 'attachment; filename="my-tax-assistant-data.json"'})


@router.delete("/account")
def delete_my_account(request: Request, user: dict = Depends(_signed_in)) -> JSONResponse:
    """Right to erasure: the account, its logins, sessions, calculations and live chats."""
    store = state.current()
    for session_id in db.delete_user(user["id"]):
        store.delete_chat(session_id)
    response = JSONResponse({"deleted": True})
    response.delete_cookie(LOGIN_COOKIE, path="/")
    return response
