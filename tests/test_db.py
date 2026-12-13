"""
tests/test_db.py

The storage layer and the calculation audit trail.

Every test runs on SQLite. Set TEST_DATABASE_URL to also run them on PostgreSQL. With
the Docker database running, make a throwaway database once:
    docker compose exec db psql -U tax -d tax -c "CREATE DATABASE tax_test"
then:
    TEST_DATABASE_URL=postgresql+psycopg://tax:<password>@localhost:5432/tax_test pytest tests/test_db.py
The Postgres runs start by migrating the database down to nothing and up again, so
never point it at the app's own database.
"""

import os

import pytest
from alembic.autogenerate import compare_metadata
from alembic.migration import MigrationContext
from fastapi.testclient import TestClient
from sqlalchemy import inspect, text

from api import chat, db, security
from api.main import app
from api.tables import Base
from tests.test_conversation import FakeClient, _assistant_msg, _tool_call

PROFILE = {"salary": {"basic_salary": "1800000"}, "deductions": {"section_80c": "150000"}}

BACKENDS = ["sqlite"] + (["postgres"] if os.environ.get("TEST_DATABASE_URL") else [])


@pytest.fixture(params=BACKENDS)
def database(request, tmp_path, monkeypatch):
    """An empty, fully migrated database of each kind."""
    if request.param == "sqlite":
        monkeypatch.delenv("DATABASE_URL", raising=False)
        monkeypatch.setattr(db, "DB_PATH", tmp_path / "test.db")
    else:
        monkeypatch.setenv("DATABASE_URL", os.environ["TEST_DATABASE_URL"])
        db.downgrade("base")           # drop everything the migrations created
    db.migrate("head")
    return request.param


@pytest.fixture()
def client(database, monkeypatch):
    monkeypatch.setattr(chat, "_conversations", {})
    monkeypatch.setattr(chat, "_seen", {})
    monkeypatch.setattr(security, "limiter", security.MessageLimiter(1000, 1000))
    monkeypatch.delenv("APP_PASSWORD", raising=False)
    with TestClient(app) as c:
        yield c


# ------------------------------ migrations ---------------------------------- #

def test_migrations_create_the_tables(database):
    tables = set(inspect(db.get_engine()).get_table_names())
    assert {"chat_sessions", "calculations", "alembic_version"} <= tables
    with db.get_engine().connect() as conn:
        assert conn.execute(text("SELECT version_num FROM alembic_version")).scalar() == "0001"


def test_migrations_match_the_table_classes(database):
    """If api/tables.py changes without a matching migration, this fails. It is the
    same comparison `alembic revision --autogenerate` makes."""
    with db.get_engine().connect() as conn:
        diff = compare_metadata(MigrationContext.configure(conn, opts={"compare_type": True}), Base.metadata)
    assert diff == []


def test_downgrade_then_upgrade_round_trips(database):
    db.downgrade("base")
    assert "calculations" not in inspect(db.get_engine()).get_table_names()
    db.migrate("head")
    assert "calculations" in inspect(db.get_engine()).get_table_names()


# ------------------------------ sessions ------------------------------------ #

def test_session_round_trip(database):
    sid = db.create_session()
    assert len(sid) == 36
    db.save_profile(sid, PROFILE)
    db.save_result(sid, {"total_tax": "150800"})

    saved = db.get_session(sid)
    assert saved["profile"] == PROFILE
    assert saved["result"] == {"total_tax": "150800"}
    assert saved["updated_at"] >= saved["created_at"]
    assert db.get_session("no-such-session") is None


def test_decimals_are_stored_exactly(database):
    from decimal import Decimal
    sid = db.create_session()
    db.save_profile(sid, {"salary": {"basic_salary": Decimal("1234567.89")}})
    assert db.get_session(sid)["profile"]["salary"]["basic_salary"] == "1234567.89"


# ------------------------------ audit trail --------------------------------- #

def test_form_calculation_is_recorded_with_its_rules_version(client):
    sid = client.post("/sessions").json()["session_id"]
    shown = client.post(f"/compare?session_id={sid}", json=PROFILE).json()

    [record] = client.get(f"/sessions/{sid}/calculations").json()["calculations"]
    assert record["kind"] == "compare_regimes"
    assert record["source"] == "form"
    assert record["inputs"]["salary"]["basic_salary"] == "1800000"
    assert str(record["outputs"]["new_regime"]["total_tax"]) == str(shown["new_regime"]["total_tax"])
    assert record["rules_version"].startswith("AY2026-27@") and len(record["rules_version"]) == 22


def test_plain_api_calls_are_recorded_without_a_session(client):
    client.post("/calculate?regime=old", json=PROFILE)
    with db.get_engine().connect() as conn:
        row = conn.execute(text("SELECT kind, regime, source, session_id FROM calculations")).one()
    assert tuple(row) == ("calculate_tax", "old", "api", None)


def test_chat_tool_calls_are_recorded(client, monkeypatch):
    fake = FakeClient([
        _assistant_msg(tool_calls=[_tool_call("c1", "compare_regimes", {"profile": PROFILE})]),
        _assistant_msg(content="The new regime is cheaper."),
    ])
    monkeypatch.setattr(chat, "llm_client", lambda: fake)
    sid = client.post("/chat/sessions").json()["session_id"]
    client.post(f"/chat/{sid}/messages", json={"message": "18 lakh"})

    [record] = db.calculations_for(sid)
    assert (record["kind"], record["source"]) == ("compare_regimes", "chat")


def test_unknown_session_still_keeps_the_record(database):
    db.record_calculation("compare_regimes", PROFILE, {"x": 1}, source="form", session_id="gone")
    with db.get_engine().connect() as conn:
        assert conn.execute(text("SELECT session_id FROM calculations")).scalar() is None


def test_erasing_a_session_keeps_the_anonymous_calculation(database):
    """ON DELETE SET NULL: removing a person's session cuts the link, keeps the numbers."""
    sid = db.create_session()
    db.record_calculation("compare_regimes", PROFILE, {"x": 1}, source="form", session_id=sid)
    with db.get_engine().begin() as conn:
        conn.execute(text("DELETE FROM chat_sessions WHERE id = :id"), {"id": sid})
    with db.get_engine().connect() as conn:
        rows = conn.execute(text("SELECT session_id, kind FROM calculations")).all()
    assert [tuple(r) for r in rows] == [(None, "compare_regimes")]


def test_audit_trail_of_unknown_session_is_404(client):
    assert client.get("/sessions/nope/calculations").status_code == 404
