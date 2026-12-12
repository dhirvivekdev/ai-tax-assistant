"""
api/main.py

FastAPI wrapper that exposes the tested engine over HTTP and persists sessions in
SQLite. This layer does NO tax math — every endpoint calls into `engine` and
returns whatever the engine produced. If you ever feel tempted to adjust a number
here, the fix belongs in the engine instead.

Run:
    uvicorn api.main:app --reload
Then open http://127.0.0.1:8000/docs for the interactive API.
"""

from __future__ import annotations

import tempfile
from contextlib import asynccontextmanager
from datetime import date
from pathlib import Path

from fastapi import FastAPI, HTTPException, UploadFile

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


@asynccontextmanager
async def lifespan(app: FastAPI):
    db.init_db()          # ensure the sessions table exists before serving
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


@app.get("/health")
def health() -> dict:
    return {"status": "ok", "assessment_year": "2026-27"}


# ----------------------------- stateless compute ---------------------------- #

@app.post("/calculate", response_model=TaxBreakdown)
def calculate(profile: TaxProfile, regime: Regime = Regime.NEW) -> TaxBreakdown:
    """Compute tax for one regime."""
    return calculate_tax(profile, regime)


@app.post("/compare")
def compare(profile: TaxProfile) -> dict:
    """Run both regimes and recommend the cheaper one."""
    return compare_regimes(profile).model_dump()


@app.post("/suggest-deductions")
def suggest(profile: TaxProfile) -> dict:
    """Flag unused old-regime Chapter VI-A headroom (hints, not advice)."""
    return {"suggestions": [s.__dict__ for s in suggest_deductions(profile)]}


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
    return result.model_dump()


# ------------------------------ filing + return ------------------------------ #

@app.post("/filing-requirements")
def filing(profile: TaxProfile, regime: Regime = Regime.NEW) -> dict:
    """Must the user file, which ITR form, by when, and what will a late return cost.
    `as_of` is today's date, supplied here so the engine itself stays clock-free."""
    return filing_requirements(profile, regime, date.today()).model_dump(mode="json")


@app.post("/return-draft")
def return_draft(profile: TaxProfile, regime: Regime = Regime.NEW) -> dict:
    """Structured ITR-shaped draft with refund / payable. A worksheet, not a filing."""
    return prepare_return(profile, regime, date.today()).model_dump(mode="json")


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
    return draft


# ------------------------------ document prefill ----------------------------- #

MAX_UPLOAD_BYTES = 10 * 1024 * 1024


@app.post("/sessions/{session_id}/documents/form16")
async def upload_form16(session_id: str, file: UploadFile) -> dict:
    """Parse a Form 16 / salary-slip PDF into a DRAFT profile.

    Nothing is saved yet: the parser is heuristic, so the client shows `detected` to the
    user and then PUTs the confirmed profile to /sessions/{id}/profile."""
    if db.get_session(session_id) is None:
        raise HTTPException(status_code=404, detail="Session not found")
    data = await file.read(MAX_UPLOAD_BYTES + 1)
    if len(data) > MAX_UPLOAD_BYTES:
        raise HTTPException(status_code=413, detail="File too large (10 MB limit)")
    if not data.startswith(b"%PDF"):
        raise HTTPException(status_code=415, detail="Only PDF files are supported")

    from parsing.form16 import ALWAYS_ASK, describe_prefill, prefill_profile

    with tempfile.TemporaryDirectory() as tmp:
        path = Path(tmp) / "upload.pdf"      # our own name; never trust the client's filename
        path.write_bytes(data)
        try:
            profile, found = prefill_profile(path)
        except Exception as exc:             # corrupt / encrypted PDF
            raise HTTPException(status_code=422, detail=f"Could not read the PDF: {exc}") from exc

    return {
        "needs_confirmation": True,
        "detected": {k: str(v) for k, v in found.items()},
        "summary": describe_prefill(found),
        "draft_profile": profile.model_dump(mode="json"),
        "still_need_to_ask": ALWAYS_ASK,
    }
