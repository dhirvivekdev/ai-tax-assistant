"""
tests/test_api.py

Endpoint tests for the FastAPI layer. These confirm the HTTP surface correctly
delegates to the engine and persists sessions — they do NOT re-test tax math (that's
covered by test_calculator.py). Each test points the DB at a temp file so nothing
touches the real session store.

The key assertion throughout: the API returns exactly the engine's numbers. We
cross-check a couple of endpoint responses against a direct engine call.
"""

from decimal import Decimal

import pytest
from fastapi.testclient import TestClient

from api import db
from api.main import app
from engine import Regime, TaxProfile, calculate_tax
from engine.models import SalaryIncome


@pytest.fixture()
def client(tmp_path, monkeypatch):
    """A TestClient whose session DB is an isolated temp file."""
    monkeypatch.setattr(db, "DB_PATH", tmp_path / "test.db")
    with TestClient(app) as c:   # triggers startup → init_db on the temp path
        yield c


def test_health(client):
    r = client.get("/health")
    assert r.status_code == 200
    assert r.json()["assessment_year"] == "2026-27"


def test_calculate_matches_engine(client):
    """The /calculate response must equal a direct engine call, number for number."""
    profile = {"salary": {"basic_salary": "1275000"}}
    r = client.post("/calculate?regime=new", json=profile)
    assert r.status_code == 200
    body = r.json()

    engine_bd = calculate_tax(
        TaxProfile(salary=SalaryIncome(basic_salary=Decimal("1275000"))), Regime.NEW
    )
    assert Decimal(body["total_tax"]) == engine_bd.total_tax == Decimal("0")
    assert Decimal(body["taxable_income"]) == Decimal("1200000")


def test_calculate_defaults_to_new_regime(client):
    r = client.post("/calculate", json={"salary": {"basic_salary": "1275000"}})
    assert r.status_code == 200
    assert r.json()["regime"] == "new"


def test_compare_returns_both_and_recommendation(client):
    r = client.post("/compare", json={"salary": {"basic_salary": "1200000"}})
    assert r.status_code == 200
    body = r.json()
    assert body["recommended"] in {"old", "new"}
    assert "old_regime" in body and "new_regime" in body
    assert Decimal(body["tax_saved"]) >= Decimal("0")


def test_suggest_deductions_flags_headroom(client):
    profile = {"salary": {"basic_salary": "1000000"}, "deductions": {"section_80c": "50000"}}
    r = client.post("/suggest-deductions", json=profile)
    assert r.status_code == 200
    sections = {s["section"] for s in r.json()["suggestions"]}
    assert "80C" in sections


def test_session_lifecycle(client):
    # create
    sid = client.post("/sessions").json()["session_id"]
    assert sid

    # save profile
    profile = {"salary": {"basic_salary": "1000000"}}
    r = client.put(f"/sessions/{sid}/profile", json=profile)
    assert r.status_code == 200 and r.json()["saved"] is True

    # read back
    session = client.get(f"/sessions/{sid}").json()
    assert session["profile"]["salary"]["basic_salary"] == "1000000"

    # compute in session → result is persisted and returned
    r = client.post(f"/sessions/{sid}/compare")
    assert r.status_code == 200
    assert r.json()["recommended"] in {"old", "new"}
    assert client.get(f"/sessions/{sid}").json()["result"] is not None


def test_unknown_session_is_404(client):
    assert client.get("/sessions/does-not-exist").status_code == 404
    assert client.post("/sessions/does-not-exist/compare").status_code == 404


# --- filing, return draft and Form 16 upload ---------------------------------- #

from tests.pdf_helper import make_pdf


def test_filing_requirements_endpoint(client):
    r = client.post("/filing-requirements?regime=new", json={"salary": {"basic_salary": "1275000"}})
    assert r.status_code == 200
    body = r.json()
    assert body["itr_form"].startswith("ITR-1")
    assert body["filing_required"] is True


def test_return_draft_endpoint_matches_engine(client):
    r = client.post("/return-draft?regime=new", json={"salary": {"basic_salary": "1275000"}, "tds_deducted": "10000"})
    assert r.status_code == 200
    body = r.json()
    assert Decimal(body["taxes_paid"]) == 10000
    assert Decimal(body["refund_due"]) >= 10000 - 5000   # tax is 0; refund is TDS less any late fee
    assert body["disclaimer"]


def test_session_return_draft_is_saved_with_the_session(client):
    sid = client.post("/sessions").json()["session_id"]
    client.put(f"/sessions/{sid}/profile", json={"salary": {"basic_salary": "1275000"}})
    r = client.post(f"/sessions/{sid}/return-draft")
    assert r.status_code == 200
    assert client.get(f"/sessions/{sid}").json()["result"]["itr_form"].startswith("ITR-1")


def test_session_return_draft_unknown_session_404(client):
    assert client.post("/sessions/nope/return-draft").status_code == 404


def test_form16_upload_returns_draft_for_confirmation(client):
    sid = client.post("/sessions").json()["session_id"]
    pdf = make_pdf(["Gross Salary 12,75,000.00", "Basic Salary 6,00,000.00", "Tax Deducted at Source 45,000.00"])
    r = client.post(f"/sessions/{sid}/documents/form16", files={"file": ("f16.pdf", pdf, "application/pdf")})
    assert r.status_code == 200
    body = r.json()
    assert body["needs_confirmation"] is True
    assert Decimal(body["detected"]["gross_salary"]) == 1275000
    assert Decimal(body["draft_profile"]["tds_deducted"]) == 45000
    assert "age category" in body["still_need_to_ask"]
    # Not persisted until the user confirms:
    assert client.get(f"/sessions/{sid}").json()["profile"] == {}


def test_form16_upload_rejects_non_pdf(client):
    sid = client.post("/sessions").json()["session_id"]
    r = client.post(f"/sessions/{sid}/documents/form16", files={"file": ("x.pdf", b"not a pdf", "application/pdf")})
    assert r.status_code == 415


def test_form16_upload_rejects_unknown_session(client):
    r = client.post("/sessions/nope/documents/form16", files={"file": ("x.pdf", make_pdf(["hi"]), "application/pdf")})
    assert r.status_code == 404
