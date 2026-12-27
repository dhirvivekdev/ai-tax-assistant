"""
tests/test_observability.py

Request ids, structured logs, telemetry, and above all the privacy rules: these tests
fail if a figure, a message, an email or a session id reaches a log line.
"""

from __future__ import annotations

import json
import logging
from datetime import timedelta
from decimal import Decimal
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from api import chat, db, observability, security
from api.main import app
from api.tables import LlmCall, utc_now
from assistant import telemetry
from assistant.conversation import new_conversation, run_turn
from tests.test_conversation import FakeClient, _assistant_msg, _tool_call

PROFILE = {"salary": {"basic_salary": 1834567}}     # a figure that is easy to search for


@pytest.fixture()
def client(tmp_path, monkeypatch):
    monkeypatch.setattr(db, "DB_PATH", tmp_path / "test.db")
    monkeypatch.setattr(security, "limiter", security.MessageLimiter(1000, 1000))
    with TestClient(app) as c:
        yield c


def log_lines(capsys) -> list[dict]:
    """The JSON log lines printed so far (the app logs to stdout)."""
    out = capsys.readouterr().out
    return [json.loads(line) for line in out.splitlines() if line.startswith("{")]


def with_usage(message, prompt=1200, completion=80):
    """A fake model whose replies report token usage, like real providers do."""
    class Client(FakeClient):
        def __init__(self, responses):
            super().__init__(responses)
            create = self.chat.completions.create

            def counted(**kwargs):
                response = create(**kwargs)
                response.usage = SimpleNamespace(prompt_tokens=prompt, completion_tokens=completion,
                                                 total_tokens=prompt + completion)
                return response
            self.chat.completions.create = counted
    return Client(message)


# -------------------------------- request ids ---------------------------------- #

def test_every_response_carries_a_request_id(client):
    r = client.get("/health")
    assert len(r.headers["X-Request-ID"]) == 32


def test_a_well_formed_incoming_request_id_is_kept(client):
    r = client.get("/health", headers={"X-Request-ID": "trace-from-caddy-123"})
    assert r.headers["X-Request-ID"] == "trace-from-caddy-123"


@pytest.mark.parametrize("bad", ["short", "has spaces in it ok", "x" * 65, '{"inject":1}'])
def test_a_malformed_incoming_request_id_is_replaced(client, bad):
    """It goes into every log line, so it must not be able to forge or break one."""
    assert client.get("/health", headers={"X-Request-ID": bad}).headers["X-Request-ID"] != bad


# --------------------------------- access log ---------------------------------- #

def test_access_log_uses_route_templates_not_session_ids(client, capsys, monkeypatch):
    monkeypatch.setattr(chat, "llm_client", lambda: FakeClient([_assistant_msg(content="Hi there.")]))
    sid = client.post("/chat/sessions").json()["session_id"]
    r = client.post(f"/chat/{sid}/messages", json={"message": "my salary is 1834567, email me@x.in"})
    lines = log_lines(capsys)
    access = [l for l in lines if l["msg"] == "request" and l["route"] == "/chat/{session_id}/messages"]
    assert access and access[0]["status"] == 200 and access[0]["method"] == "POST"
    assert access[0]["request_id"] == r.headers["X-Request-ID"]
    everything = json.dumps(lines)
    assert sid not in everything                       # the key to an anonymous chat
    assert "1834567" not in everything and "me@x.in" not in everything


def test_unmatched_paths_have_ids_masked(client, capsys):
    client.get("/nothing/0b5a3c1e-1111-2222-3333-444455556666/here")
    [line] = [l for l in log_lines(capsys) if l["msg"] == "request"]
    assert line["route"] == "/nothing/{id}/here" and line["status"] == 404


def test_health_checks_are_not_logged(client, capsys):
    client.get("/health")
    client.get("/ready")
    assert not [l for l in log_lines(capsys) if l["msg"] == "request"]


# ---------------------------------- redaction ----------------------------------- #

def test_fields_outside_the_allow_list_are_dropped(capsys):
    observability.configure_logging()
    logging.getLogger("app").info("event", extra={"route": "/x", "profile": PROFILE, "email": "a@b.in"})
    [line] = log_lines(capsys)
    assert line["route"] == "/x" and "profile" not in line and "email" not in line


def test_exceptions_are_logged_without_their_message(capsys):
    observability.configure_logging()
    try:
        raise ValueError("input_value=1834567 for salary.basic_salary")
    except ValueError as exc:
        logging.getLogger("app").error("failed", exc_info=exc)
    [line] = log_lines(capsys)
    assert line["error_type"] == "ValueError"
    assert any("test_observability.py" in f for f in line["frames"])
    assert "1834567" not in json.dumps(line)


def test_an_unhandled_error_returns_a_safe_500_with_the_request_id(client, capsys, monkeypatch):
    def broken(user_id=None):
        raise RuntimeError("database said: salary 1834567 violates constraint")
    monkeypatch.setattr(db, "create_session", broken)
    r = client.post("/sessions")
    assert r.status_code == 500
    assert r.json()["request_id"] == r.headers["X-Request-ID"]
    assert "1834567" not in r.text
    errors = [l for l in log_lines(capsys) if l["msg"] == "unhandled error"]
    assert errors and errors[0]["error_type"] == "RuntimeError" and errors[0]["route"] == "/sessions"
    assert "1834567" not in json.dumps(errors)


# ---------------------------------- telemetry ----------------------------------- #

def test_a_turn_emits_model_and_tool_events_without_content():
    responses = [_assistant_msg(tool_calls=[_tool_call("c1", "compare_regimes", {"profile": PROFILE})]),
                 _assistant_msg(content="The new regime is cheaper for you.")]
    with telemetry.capture() as events:
        run_turn(new_conversation() + [{"role": "user", "content": "1834567"}],
                 client=with_usage(responses), model="m")
    kinds = [type(e).__name__ for e in events]
    assert kinds == ["ModelCall", "ToolCall", "ModelCall"]
    assert events[0].prompt_tokens == 1200 and events[0].total_tokens == 1280
    assert events[1].tool == "compare_regimes" and events[1].ok
    assert "1834567" not in json.dumps([telemetry.as_dict(e) for e in events])


def test_a_failing_tool_is_recorded_as_failed():
    responses = [_assistant_msg(tool_calls=[_tool_call("c1", "compare_regimes", {"profile": {"salary": {"basic": 1}}})]),
                 _assistant_msg(content="Let me fix that.")]
    with telemetry.capture() as events:
        run_turn(new_conversation() + [{"role": "user", "content": "hi"}], client=FakeClient(responses), model="m")
    [tool] = [e for e in events if isinstance(e, telemetry.ToolCall)]
    assert not tool.ok and tool.error_type == "ValidationError"


def test_a_broken_sink_never_breaks_a_turn():
    def explode(event):
        raise RuntimeError("telemetry database is down")
    remove = telemetry.add_sink(explode)
    try:
        out = run_turn(new_conversation() + [{"role": "user", "content": "hi"}],
                       client=FakeClient([_assistant_msg(content="Hello.")]), model="m")
    finally:
        remove()
    assert out[-1]["content"] == "Hello."


def test_chat_turns_are_stored_with_request_and_session(client, monkeypatch):
    responses = [_assistant_msg(tool_calls=[_tool_call("c1", "compare_regimes", {"profile": PROFILE})]),
                 _assistant_msg(content="The new regime is cheaper.")]
    monkeypatch.setattr(chat, "llm_client", lambda: with_usage(responses))
    sid = client.post("/chat/sessions").json()["session_id"]
    r = client.post(f"/chat/{sid}/messages", json={"message": "hi"})
    with db._session() as s:
        calls = s.query(LlmCall).all()
        tools = s.query(db.ToolCallRecord).all()
        assert len(calls) == 2 and len(tools) == 1
        assert {c.session_id for c in calls} == {sid}
        assert {c.request_id for c in calls} == {r.headers["X-Request-ID"]}
        assert calls[0].prompt_tokens == 1200 and calls[0].purpose == "chat"


def test_log_lines_for_telemetry_never_include_the_session_id(client, capsys, monkeypatch):
    monkeypatch.setattr(chat, "llm_client", lambda: FakeClient([_assistant_msg(content="Hi.")]))
    sid = client.post("/chat/sessions").json()["session_id"]
    client.post(f"/chat/{sid}/messages", json={"message": "hi"})
    lines = log_lines(capsys)
    assert [l for l in lines if l["msg"] == "model_call"]
    assert sid not in json.dumps(lines)


def test_erasing_a_session_erases_its_telemetry(client):
    sid = client.post("/chat/sessions").json()["session_id"]
    db.record_llm_call({"session_id": sid, "purpose": "chat", "model": "m", "attempt": 1,
                        "outcome": "ok", "latency_ms": 5})
    db.record_tool_call({"session_id": sid, "purpose": "chat", "tool": "compare_regimes",
                         "latency_ms": 1, "ok": True})
    with db._session() as s:
        db._delete_sessions(s, [sid])
    with db._session() as s:
        assert s.query(LlmCall).count() == 0 and s.query(db.ToolCallRecord).count() == 0


def test_old_telemetry_is_deleted_by_retention(client):
    with db._session() as s:
        s.add(LlmCall(created_at=utc_now() - timedelta(days=40), purpose="chat", model="m",
                      attempt=1, outcome="ok", latency_ms=5))
        s.add(LlmCall(purpose="chat", model="m", attempt=1, outcome="ok", latency_ms=5))
    assert db.purge_expired(30, 365, 30)["telemetry"] == 1
    with db._session() as s:
        assert s.query(LlmCall).count() == 1


# ----------------------------- summary and costs -------------------------------- #

def test_summary_reports_latency_percentiles_tokens_and_cost(client):
    for ms in range(1, 21):                       # 20 successful calls taking 1..20 ms
        db.record_llm_call({"purpose": "chat", "model": "big", "attempt": 1, "outcome": "ok",
                            "latency_ms": ms, "prompt_tokens": 1000, "completion_tokens": 100})
    db.record_llm_call({"purpose": "chat", "model": "big", "attempt": 1, "outcome": "retry", "latency_ms": 900})
    db.record_tool_call({"purpose": "chat", "tool": "compare_regimes", "latency_ms": 3, "ok": False})
    summary = db.telemetry_summary(24, {"big": (Decimal("0.15"), Decimal("0.60"))})
    big = summary["models"]["big"]
    assert (big["ok"], big["retry"], big["p50_ms"], big["p95_ms"]) == (20, 1, 10, 19)
    assert big["prompt_tokens"] == 20000 and big["completion_tokens"] == 2000
    # 20,000 x 0.15 + 2,000 x 0.60 = 4,200 dollar-tokens per million = $0.0042
    assert big["estimated_cost_usd"] == "0.0042"
    assert summary["tools"]["compare_regimes"] == {"runs": 1, "failed": 1, "p50_ms": 3, "p95_ms": 3}


def test_no_price_means_no_estimate_rather_than_a_guess(client):
    db.record_llm_call({"purpose": "chat", "model": "unpriced", "attempt": 1, "outcome": "ok",
                        "latency_ms": 5, "prompt_tokens": 10, "completion_tokens": 10})
    assert db.telemetry_summary(24, {})["models"]["unpriced"]["estimated_cost_usd"] is None


def test_prices_are_parsed_from_the_environment_and_bad_entries_skipped():
    prices = telemetry.prices_from_env("openai/gpt-oss-120b=0.15:0.60; broken ; x=abc:1;small=0.05:0.1")
    assert prices == {"openai/gpt-oss-120b": (Decimal("0.15"), Decimal("0.60")),
                      "small": (Decimal("0.05"), Decimal("0.1"))}
    assert telemetry.prices_from_env("") == {}


def test_cost_arithmetic_is_exact_decimal():
    cost = telemetry.estimate_cost_usd("m", 1_000_000, 500_000, {"m": (Decimal("0.15"), Decimal("0.60"))})
    assert cost == Decimal("0.45")
    assert telemetry.estimate_cost_usd("m", None, 5, {"m": (Decimal(1), Decimal(1))}) is None


def test_privacy_page_describes_telemetry_with_its_real_retention(client, monkeypatch):
    monkeypatch.setenv("TELEMETRY_RETENTION_DAYS", "21")
    page = client.get("/privacy").text
    assert "Operational records" in page and "21 days" in page and "{{" not in page
