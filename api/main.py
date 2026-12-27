"""
api/main.py

FastAPI wrapper that exposes the tested engine over HTTP and persists sessions in
the database. This layer does NO tax math — every endpoint calls into `engine` and
returns whatever the engine produced. If you ever feel tempted to adjust a number
here, the fix belongs in the engine instead.

Run:
    uvicorn api.main:app --reload
Then open http://127.0.0.1:8000 for the chat page, or /docs for the interactive API.
"""

from __future__ import annotations

import asyncio
import os
import socket
from contextlib import asynccontextmanager
from datetime import date
from typing import Any
from pathlib import Path

from fastapi import Depends, FastAPI, HTTPException, UploadFile
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse
from pydantic_core import to_jsonable_python

from engine import (
    Regime,
    TaxBreakdown,
    TaxProfile,
    calculate_tax,
    compare_regimes,
    filing_requirements,
    prepare_return,
    suggest_deductions,
)

from . import db, observability, retention, state
from .accounts import current_user, owned_session
from .accounts import router as accounts_router
from .chat import router as chat_router
from .security import require_password
from .uploads import read_form16

STATIC_DIR = Path(__file__).resolve().parent / "static"


@asynccontextmanager
async def lifespan(app: FastAPI):
    observability.configure_logging(os.environ.get("LOG_LEVEL", "INFO"))
    stop_telemetry = observability.install_sinks()
    db.init_db()          # ensure the sessions table exists before serving
    from assistant.conversation import load_env_file
    load_env_file()       # LLM_* settings for the chat endpoints
    # Delete data past its retention period every few hours (api/retention.py).
    cleaner = asyncio.create_task(retention.run_forever()) if retention.every_hours() > 0 else None
    yield
    # Shutdown. uvicorn first stops accepting requests and lets the running ones finish
    # (up to --timeout-graceful-shutdown, see the Dockerfile); only then does this run.
    if cleaner:
        cleaner.cancel()
    stop_telemetry()


app = FastAPI(
    title="AI Tax Filing Assistant — Engine API",
    version="0.1.0",
    description=(
        "HTTP surface over the deterministic, unit-tested Indian income-tax engine "
        "(AY 2026-27). The engine is the source of truth; this API never computes tax."
    ),
    lifespan=lifespan,
)


app.middleware("http")(require_password)   # no-op unless APP_PASSWORD is set
# Added last, so it runs first (outermost): every request, even one refused by the
# password check, gets a request id and an access-log line.
app.middleware("http")(observability.request_context)
app.include_router(chat_router)
app.include_router(accounts_router)

User = dict | None          # the signed-in user, or None (see api/accounts.py)


@app.get("/", include_in_schema=False)
def home() -> FileResponse:
    """The chat page. Plain HTML + JS, no build step.

    no-cache makes the browser check for a newer page on every visit (a cheap "not
    modified" reply when nothing changed), so after a deploy nobody keeps running old
    JavaScript against the new API."""
    return FileResponse(STATIC_DIR / "index.html", headers={"Cache-Control": "no-cache"})


@app.get("/privacy", include_in_schema=False)
def privacy() -> HTMLResponse:
    """The privacy notice. Its numbers come from the same settings the code uses, so the
    notice cannot drift from what actually happens."""
    contact = os.environ.get("PRIVACY_CONTACT", "").strip()
    page = (STATIC_DIR / "privacy.html").read_text("utf-8")
    page = (page.replace("{{ANONYMOUS_DAYS}}", str(retention.anonymous_days()))
                .replace("{{ACCOUNT_DAYS}}", str(retention.account_days()))
                .replace("{{TELEMETRY_DAYS}}", str(retention.telemetry_days()))
                .replace("{{CONTACT}}", _contact_html(contact)))
    return HTMLResponse(page, headers={"Cache-Control": "no-cache"})


@app.get("/updates", include_in_schema=False)
def updates() -> HTMLResponse:
    """Tax news with official links. The entries are data in api/tax_updates.py, checked by
    tests, so the page cannot show an entry without a source and a date."""
    from datetime import datetime, timedelta, timezone
    from . import tax_updates
    today_in_india = datetime.now(timezone(timedelta(hours=5, minutes=30))).date()
    page = (STATIC_DIR / "updates.html").read_text("utf-8")
    page = (page.replace("{{LAST_CHECKED}}", tax_updates.day_label(tax_updates.last_checked()))
                .replace("{{SITES}}", tax_updates.render_sites())
                .replace("{{UPDATES}}", tax_updates.render(today_in_india))
                .replace("{{TIPS}}", tax_updates.render(today_in_india, tips=True)))
    return HTMLResponse(page, headers={"Cache-Control": "no-cache"})


def _contact_html(contact: str) -> str:
    from html import escape
    if "@" in contact and " " not in contact:
        return f'<a href="mailto:{escape(contact)}">{escape(contact)}</a>'
    if contact.startswith("https://"):
        return f'<a href="{escape(contact)}">{escape(contact)}</a>'
    return escape(contact) if contact else "the contact given by the person running this site"


@app.get("/health")
def health() -> dict:
    """LIVENESS: the process is up and answering. Deliberately checks nothing else, so a
    database outage does not make every copy look dead at once.

    `instance` names the copy of the app that answered (in Docker, its container ID),
    so you can watch the load balancer spread requests across copies."""
    return {"status": "ok", "assessment_year": "2026-27", "instance": socket.gethostname()}


@app.get("/ready")
def ready() -> JSONResponse:
    """READINESS: this copy can do real work, meaning it can reach the database and the
    shared state store. Docker's health check uses this (see the Dockerfile), so a
    release that cannot reach its database (a wrong password in .env, say) never counts
    as healthy, and deploy.sh rolls it back.

    The answer says which check failed but not why: error text can contain hostnames or
    connection details. The reason goes to the log, under this request's id."""
    checks: dict[str, str] = {}
    for name, probe in (("database", db.ping), ("state", lambda: state.current().ping())):
        try:
            probe()
            checks[name] = "ok"
        except Exception as exc:  # noqa: BLE001 - any failure means "not ready"
            checks[name] = "fail"
            observability.log.warning("readiness check failed", exc_info=exc, extra={"checks": name})
    ok = all(v == "ok" for v in checks.values())
    return JSONResponse({"status": "ready" if ok else "not ready", "checks": checks},
                        status_code=200 if ok else 503)


# ------------------------------- audit trail -------------------------------- #

def _audit(kind: str, profile: TaxProfile, result: Any, *, session_id: str | None, user: User,
           regime: Regime | None = None) -> None:
    """Save one engine computation to the calculations table (see api/tables.py).
    With a session id the call came from the page's details form, else straight to the API.
    A session id that is not this visitor's is ignored, so nobody can add to another
    person's records."""
    if session_id is not None:
        try:
            owned_session(session_id, user)
        except HTTPException:
            session_id = None
    db.record_calculation(
        kind,
        profile.model_dump(mode="json"),
        to_jsonable_python(result),
        source="form" if session_id else "api",
        session_id=session_id,
        regime=regime.value if regime else None,
    )


# ----------------------------- stateless compute ---------------------------- #
# `session_id` is optional on these: it only links the audit record to a session.

@app.post("/calculate", response_model=TaxBreakdown)
def calculate(profile: TaxProfile, regime: Regime = Regime.NEW, session_id: str | None = None, user: User = Depends(current_user)) -> TaxBreakdown:
    """Compute tax for one regime."""
    result = calculate_tax(profile, regime)
    _audit("calculate_tax", profile, result, session_id=session_id, user=user, regime=regime)
    return result


@app.post("/compare")
def compare(profile: TaxProfile, session_id: str | None = None, user: User = Depends(current_user)) -> dict:
    """Run both regimes and recommend the cheaper one."""
    result = compare_regimes(profile)
    _audit("compare_regimes", profile, result, session_id=session_id, user=user)
    return result.model_dump()


@app.post("/suggest-deductions")
def suggest(profile: TaxProfile, session_id: str | None = None, user: User = Depends(current_user)) -> dict:
    """Flag unused old-regime Chapter VI-A headroom (hints, not advice)."""
    result = {"suggestions": [s.__dict__ for s in suggest_deductions(profile)]}
    _audit("suggest_deductions", profile, result, session_id=session_id, user=user)
    return result


# ------------------------------- session state ------------------------------ #

@app.post("/sessions")
def new_session(user: User = Depends(current_user)) -> dict:
    return {"session_id": db.create_session(user["id"] if user else None)}


@app.get("/sessions/{session_id}")
def read_session(session_id: str, user: User = Depends(current_user)) -> dict:
    return owned_session(session_id, user)


@app.put("/sessions/{session_id}/profile")
def update_profile(session_id: str, profile: TaxProfile, user: User = Depends(current_user)) -> dict:
    owned_session(session_id, user)
    db.save_profile(session_id, profile.model_dump())
    return {"session_id": session_id, "saved": True}


@app.post("/sessions/{session_id}/compare")
def compare_in_session(session_id: str, user: User = Depends(current_user)) -> dict:
    """Compute using the profile stored on the session, persist the result, return it."""
    session = owned_session(session_id, user)
    profile = TaxProfile.model_validate(session["profile"])
    result = compare_regimes(profile)
    db.save_result(session_id, result.model_dump())
    _audit("compare_regimes", profile, result, session_id=session_id, user=user)
    return result.model_dump()


@app.get("/sessions/{session_id}/calculations")
def session_calculations(session_id: str, user: User = Depends(current_user)) -> dict:
    """This session's audit trail: every computation, with its inputs, outputs and the
    rules version that produced it. Read-only; the app never changes these records."""
    owned_session(session_id, user)
    return {"session_id": session_id, "calculations": db.calculations_for(session_id)}


# ------------------------------ filing + return ------------------------------ #

@app.post("/filing-requirements")
def filing(profile: TaxProfile, regime: Regime = Regime.NEW, session_id: str | None = None, user: User = Depends(current_user)) -> dict:
    """Must the user file, which ITR form, by when, and what will a late return cost.
    `as_of` is today's date, supplied here so the engine itself stays clock-free."""
    result = filing_requirements(profile, regime, date.today()).model_dump(mode="json")
    _audit("check_filing_requirements", profile, result, session_id=session_id, user=user, regime=regime)
    return result


@app.post("/return-draft")
def return_draft(profile: TaxProfile, regime: Regime = Regime.NEW, session_id: str | None = None, user: User = Depends(current_user)) -> dict:
    """Structured ITR-shaped draft with refund / payable. A worksheet, not a filing."""
    result = prepare_return(profile, regime, date.today()).model_dump(mode="json")
    _audit("prepare_return", profile, result, session_id=session_id, user=user, regime=regime)
    return result


@app.post("/sessions/{session_id}/return-draft")
def return_draft_for_session(session_id: str, regime: Regime | None = None,
                             user: User = Depends(current_user)) -> dict:
    """Build the draft from the session's stored profile. With no `regime`, use the
    cheaper one from the comparison (but the old regime only if it is still open)."""
    session = owned_session(session_id, user)
    profile = TaxProfile.model_validate(session["profile"])
    today = date.today()
    if regime is None:
        comparison = compare_regimes(profile)
        regime = comparison.recommended
        if regime is Regime.OLD and not filing_requirements(profile, Regime.OLD, today).old_regime_available:
            regime = Regime.NEW
    draft = prepare_return(profile, regime, today).model_dump(mode="json")
    db.save_result(session_id, draft)
    _audit("prepare_return", profile, draft, session_id=session_id, user=user, regime=regime)
    return draft


# ------------------------------ document prefill ----------------------------- #

@app.post("/sessions/{session_id}/documents/form16")
async def upload_form16(session_id: str, file: UploadFile, user: User = Depends(current_user)) -> dict:
    """Parse a Form 16 / salary-slip PDF into a DRAFT profile.

    Nothing is saved yet: the parser is heuristic, so the client shows `detected` to the
    user and then PUTs the confirmed profile to /sessions/{id}/profile."""
    owned_session(session_id, user)
    return await read_form16(file)
