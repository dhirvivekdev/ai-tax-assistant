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

from contextlib import asynccontextmanager

from fastapi import FastAPI, HTTPException

from engine import (
    Regime,
    TaxBreakdown,
    TaxProfile,
    calculate_tax,
    compare_regimes,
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
