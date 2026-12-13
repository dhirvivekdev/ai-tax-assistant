"""
api/main.py

FastAPI wrapper that exposes the tested engine over HTTP and persists sessions in
SQLite. This layer does NO tax math — every endpoint calls into `engine` and
returns whatever the engine produced. If you ever feel tempted to adjust a number
here, the fix belongs in the engine instead.

Run:
    uvicorn api.main:app --reload
Then open http://127.0.0.1:8000 for the chat page, or /docs for the interactive API.
"""

from __future__ import annotations

import socket
from contextlib import asynccontextmanager
from datetime import date
from typing import Any
from pathlib import Path

from fastapi import FastAPI, HTTPException, UploadFile
from fastapi.responses import FileResponse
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

from . import db
from .chat import router as chat_router
from .security import require_password
from .uploads import read_form16

STATIC_DIR = Path(__file__).resolve().parent / "static"


@asynccontextmanager
async def lifespan(app: FastAPI):
    db.init_db()          # ensure the sessions table exists before serving
    from assistant.conversation import load_env_file
    load_env_file()       # LLM_* settings for the chat endpoints
    yield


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
app.include_router(chat_router)


@app.get("/", include_in_schema=False)
def home() -> FileResponse:
    """The chat page. Plain HTML + JS, no build step.

    no-cache makes the browser check for a newer page on every visit (a cheap "not
    modified" reply when nothing changed), so after a deploy nobody keeps running old
    JavaScript against the new API."""
    return FileResponse(STATIC_DIR / "index.html", headers={"Cache-Control": "no-cache"})


@app.get("/health")
def health() -> dict:
    # `instance` names the copy of the app that answered (in Docker, its container ID),
    # so you can watch the load balancer spread requests across copies.
    return {"status": "ok", "assessment_year": "2026-27", "instance": socket.gethostname()}


# ------------------------------- audit trail -------------------------------- #

def _audit(kind: str, profile: TaxProfile, result: Any, *, session_id: str | None,
           regime: Regime | None = None) -> None:
    """Save one engine computation to the calculations table (see api/tables.py).
    With a session id the call came from the page's details form, else straight to the API."""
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
def calculate(profile: TaxProfile, regime: Regime = Regime.NEW, session_id: str | None = None) -> TaxBreakdown:
    """Compute tax for one regime."""
    result = calculate_tax(profile, regime)
    _audit("calculate_tax", profile, result, session_id=session_id, regime=regime)
    return result


@app.post("/compare")
def compare(profile: TaxProfile, session_id: str | None = None) -> dict:
    """Run both regimes and recommend the cheaper one."""
    result = compare_regimes(profile)
    _audit("compare_regimes", profile, result, session_id=session_id)
    return result.model_dump()


@app.post("/suggest-deductions")
def suggest(profile: TaxProfile, session_id: str | None = None) -> dict:
    """Flag unused old-regime Chapter VI-A headroom (hints, not advice)."""
    result = {"suggestions": [s.__dict__ for s in suggest_deductions(profile)]}
    _audit("suggest_deductions", profile, result, session_id=session_id)
    return result


# ------------------------------- session state ------------------------------ #

@app.post("/sessions")
def new_session() -> dict:
    return {"session_id": db.create_session()}


@app.get("/sessions/{session_id}")
def read_session(session_id: str) -> dict:
    session = db.get_session(session_id)
    if session is None:
        raise HTTPException(status_code=404, detail="Session not found")
    return session


@app.put("/sessions/{session_id}/profile")
def update_profile(session_id: str, profile: TaxProfile) -> dict:
    if db.get_session(session_id) is None:
        raise HTTPException(status_code=404, detail="Session not found")
    db.save_profile(session_id, profile.model_dump())
    return {"session_id": session_id, "saved": True}


@app.post("/sessions/{session_id}/compare")
def compare_in_session(session_id: str) -> dict:
    """Compute using the profile stored on the session, persist the result, return it."""
    session = db.get_session(session_id)
    if session is None:
        raise HTTPException(status_code=404, detail="Session not found")
    profile = TaxProfile.model_validate(session["profile"])
    result = compare_regimes(profile)
    db.save_result(session_id, result.model_dump())
    _audit("compare_regimes", profile, result, session_id=session_id)
    return result.model_dump()


@app.get("/sessions/{session_id}/calculations")
def session_calculations(session_id: str) -> dict:
    """This session's audit trail: every computation, with its inputs, outputs and the
    rules version that produced it. Read-only; the app never changes these records."""
    if db.get_session(session_id) is None:
        raise HTTPException(status_code=404, detail="Session not found")
    return {"session_id": session_id, "calculations": db.calculations_for(session_id)}


# ------------------------------ filing + return ------------------------------ #

@app.post("/filing-requirements")
def filing(profile: TaxProfile, regime: Regime = Regime.NEW, session_id: str | None = None) -> dict:
    """Must the user file, which ITR form, by when, and what will a late return cost.
    `as_of` is today's date, supplied here so the engine itself stays clock-free."""
    result = filing_requirements(profile, regime, date.today()).model_dump(mode="json")
    _audit("check_filing_requirements", profile, result, session_id=session_id, regime=regime)
    return result


@app.post("/return-draft")
def return_draft(profile: TaxProfile, regime: Regime = Regime.NEW, session_id: str | None = None) -> dict:
    """Structured ITR-shaped draft with refund / payable. A worksheet, not a filing."""
    result = prepare_return(profile, regime, date.today()).model_dump(mode="json")
    _audit("prepare_return", profile, result, session_id=session_id, regime=regime)
    return result


@app.post("/sessions/{session_id}/return-draft")
def return_draft_for_session(session_id: str, regime: Regime | None = None) -> dict:
    """Build the draft from the session's stored profile. With no `regime`, use the
    cheaper one from the comparison (but the old regime only if it is still open)."""
    session = db.get_session(session_id)
    if session is None:
        raise HTTPException(status_code=404, detail="Session not found")
    profile = TaxProfile.model_validate(session["profile"])
    today = date.today()
    if regime is None:
        comparison = compare_regimes(profile)
        regime = comparison.recommended
        if regime is Regime.OLD and not filing_requirements(profile, Regime.OLD, today).old_regime_available:
            regime = Regime.NEW
    draft = prepare_return(profile, regime, today).model_dump(mode="json")
    db.save_result(session_id, draft)
    _audit("prepare_return", profile, draft, session_id=session_id, regime=regime)
    return draft


# ------------------------------ document prefill ----------------------------- #

@app.post("/sessions/{session_id}/documents/form16")
async def upload_form16(session_id: str, file: UploadFile) -> dict:
    """Parse a Form 16 / salary-slip PDF into a DRAFT profile.

    Nothing is saved yet: the parser is heuristic, so the client shows `detected` to the
    user and then PUTs the confirmed profile to /sessions/{id}/profile."""
    if db.get_session(session_id) is None:
        raise HTTPException(status_code=404, detail="Session not found")
    return await read_form16(file)
