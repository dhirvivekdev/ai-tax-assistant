"""
tests/test_reliability.py

Phase 1 reliability: each test below pins down one failure mode found in the code review
(docs/production-plan.md, section 1) so it cannot come back.

  - a model that keeps calling tools loops forever          -> call cap per turn
  - a slow provider holds the chat lock past its expiry      -> time budget per turn
  - retries: which errors, how long to wait, when to stop    -> safe retries
  - /health says OK with the database down                   -> /ready
  - PDF parsing freezes the event loop, any page count       -> worker thread, page limit
  - timing numbers that must fit together                     -> the arithmetic, checked
"""

from __future__ import annotations

import io
import re
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from api import chat, db, security, state, uploads
from api.main import app
from assistant import conversation, telemetry
from assistant.conversation import TurnTimeout, new_conversation, run_turn
from tests.pdf_helper import make_pdf
from tests.test_conversation import FakeClient, _assistant_msg, _tool_call

ROOT = Path(__file__).resolve().parents[1]
PROFILE = {"salary": {"basic_salary": 1200000}}


def user(text: str = "I earn 12 lakh") -> list:
    return new_conversation() + [{"role": "user", "content": text}]


class ApiError(Exception):
    """Shaped like the openai SDK's errors: a status code, maybe response headers."""

    def __init__(self, status: int, message: str = "", headers: dict | None = None):
        super().__init__(message or f"Error code: {status}")
        self.status_code = status
        self.response = SimpleNamespace(headers=headers or {})


class Scripted:
    """A fake model whose create() raises or answers from a list, in order."""

    def __init__(self, *steps):
        self.steps, self.calls = list(steps), 0
        self.chat = SimpleNamespace(completions=SimpleNamespace(create=self._create))

    def _create(self, **kwargs):
        self.calls += 1
        step = self.steps.pop(0)
        if isinstance(step, Exception):
            raise step
        return SimpleNamespace(choices=[SimpleNamespace(message=step)])


# ------------------------------- loop and budget ------------------------------- #

def test_a_model_that_never_stops_calling_tools_is_cut_off():
    calls = [_assistant_msg(tool_calls=[_tool_call(f"c{i}", "compare_regimes", {"profile": PROFILE})])
             for i in range(50)]
    client = FakeClient(calls)
    out = run_turn(user(), client=client, model="m", max_model_calls=4)
    assert len(client.calls) == 4                                   # not 50
    assert out[-1]["role"] == "assistant"
    assert "regime" in out[-1]["content"].lower()                   # the engine's own rendering


def test_cut_off_before_any_result_is_an_error_not_a_made_up_answer():
    calls = [_assistant_msg(tool_calls=[_tool_call(f"c{i}", "no_such_tool", {})]) for i in range(10)]
    with pytest.raises(TurnTimeout):
        run_turn(user(), client=FakeClient(calls), model="m", max_model_calls=3)


class SlowModel(FakeClient):
    """Each model call takes `seconds` on a fake clock."""

    def __init__(self, responses, clock, seconds):
        super().__init__(responses)
        create = self.chat.completions.create

        def slow(**kwargs):
            clock.now += seconds
            return create(**kwargs)
        self.chat.completions.create = slow


class FakeClock:
    def __init__(self):
        self.now = 0.0

    def __call__(self) -> float:
        return self.now


def test_the_time_budget_stops_a_slow_turn_and_keeps_the_engine_result():
    clock = FakeClock()
    responses = [_assistant_msg(tool_calls=[_tool_call(f"c{i}", "compare_regimes", {"profile": PROFILE})])
                 for i in range(10)]
    client = SlowModel(responses, clock, seconds=50)
    out = run_turn(user(), client=client, model="m", budget_seconds=120, clock=clock)
    assert len(client.calls) == 3                     # 0 s, 50 s, 100 s; the 4th would start at 150 s
    assert "regime" in out[-1]["content"].lower()


def test_the_time_budget_without_any_result_raises():
    clock = FakeClock()
    clock.now = 0
    with pytest.raises(TurnTimeout):
        run_turn(user(), client=Scripted(), model="m", budget_seconds=0, clock=clock)


# ---------------------------------- retries ------------------------------------ #

def test_a_busy_provider_is_retried_then_succeeds(instant_retries):
    client = Scripted(ApiError(503), ApiError(502), _assistant_msg(content="Hello."))
    with telemetry.capture() as events:
        out = run_turn(user("hi"), client=client, model="m")
    assert out[-1]["content"] == "Hello." and client.calls == 3
    assert len(instant_retries) == 2 and instant_retries[1] >= instant_retries[0] * 0.5 > 0
    assert [e.outcome for e in events] == ["retry", "retry", "ok"]
    assert [e.attempt for e in events] == [1, 2, 3]


def test_the_servers_retry_after_is_obeyed(instant_retries):
    client = Scripted(ApiError(429, "Rate limit reached", {"retry-after": "7"}), _assistant_msg(content="ok"))
    run_turn(user("hi"), client=client, model="m")
    assert instant_retries == [7.0]


@pytest.mark.parametrize("message,wait", [
    ("Please try again in 2.5s.", 2.5),
    ("Please try again in 640ms.", 0.64),
    ("Please try again in 1m30s.", 90.0),
])
def test_the_wait_in_the_error_message_is_obeyed(instant_retries, message, wait):
    client = Scripted(ApiError(429, f"Rate limit reached for model on tokens per minute. {message}"),
                      _assistant_msg(content="ok"))
    run_turn(user("hi"), client=client, model="m")
    assert instant_retries == [pytest.approx(wait)]


def test_a_wait_longer_than_the_budget_fails_at_once(instant_retries):
    client = Scripted(ApiError(429, "Rate limit", {"retry-after": "500"}))
    with pytest.raises(ApiError):
        run_turn(user("hi"), client=client, model="m", budget_seconds=120)
    assert client.calls == 1 and instant_retries == []        # no pointless 500 s wait


def test_retries_stop_after_four_attempts(instant_retries):
    client = Scripted(*[ApiError(503) for _ in range(10)])
    with telemetry.capture() as events:
        with pytest.raises(ApiError):
            run_turn(user("hi"), client=client, model="m")
    assert client.calls == conversation.MAX_ATTEMPTS_PER_CALL == 4
    assert [e.outcome for e in events] == ["retry", "retry", "retry", "error"]


@pytest.mark.parametrize("status", [400, 401, 403, 404])
def test_errors_that_will_not_fix_themselves_are_not_retried(instant_retries, status):
    client = Scripted(ApiError(status, "bad request"))
    with pytest.raises(ApiError):
        run_turn(user("hi"), client=client, model="m")
    assert client.calls == 1 and instant_retries == []


def test_network_errors_are_retried(instant_retries):
    import httpx
    from openai import APIConnectionError

    request = httpx.Request("POST", "https://example.invalid/v1/chat/completions")
    client = Scripted(APIConnectionError(request=request), _assistant_msg(content="back"))
    assert run_turn(user("hi"), client=client, model="m")[-1]["content"] == "back"
    assert client.calls == 2


def test_the_sdk_does_not_retry_on_its_own():
    """Two retry layers multiply: the SDK's 6 tries inside each of our 4 would blow the
    budget the lock depends on. Ours are the only ones."""
    pytest.importorskip("openai")
    client = conversation._client()
    assert client.max_retries == 0
    assert client.timeout == conversation.LLM_CALL_TIMEOUT_SECONDS


# ------------------------------ timing arithmetic ------------------------------ #

def test_the_chat_lock_outlives_the_longest_possible_turn():
    longest_turn = conversation.TURN_BUDGET_SECONDS + conversation.LLM_CALL_TIMEOUT_SECONDS
    assert state.LOCK_TTL_SECONDS >= longest_turn + 60


def test_containers_wait_for_the_longest_turn_before_being_killed():
    longest_turn = conversation.TURN_BUDGET_SECONDS + conversation.LLM_CALL_TIMEOUT_SECONDS
    dockerfile = (ROOT / "Dockerfile").read_text()
    graceful = int(re.search(r'"--timeout-graceful-shutdown",\s*"(\d+)"', dockerfile).group(1))
    grace = int(re.search(r"stop_grace_period:\s*(\d+)s", (ROOT / "compose.yaml").read_text()).group(1))
    assert longest_turn < graceful < grace       # uvicorn finishes before Docker kills it


def test_docker_health_check_asks_ready():
    assert "/ready" in (ROOT / "Dockerfile").read_text().split("HEALTHCHECK", 1)[1].split("\n")[1]


# ------------------------------- chat endpoint ---------------------------------- #

@pytest.fixture()
def client(tmp_path, monkeypatch):
    monkeypatch.setattr(db, "DB_PATH", tmp_path / "test.db")
    monkeypatch.setattr(security, "limiter", security.MessageLimiter(1000, 1000))
    with TestClient(app) as c:
        yield c


def test_a_turn_that_runs_out_of_time_gets_a_clear_message(client, monkeypatch):
    def give_up(*args, **kwargs):
        raise TurnTimeout("out of time")
    monkeypatch.setattr(chat, "run_turn", give_up)
    sid = client.post("/chat/sessions").json()["session_id"]
    r = client.post(f"/chat/{sid}/messages", json={"message": "hi"})
    assert r.status_code == 502 and "took too long" in r.json()["detail"]


def test_a_provider_that_stays_down_gets_a_clear_message(client, monkeypatch):
    monkeypatch.setattr(chat, "llm_client", lambda: Scripted(*[ApiError(503) for _ in range(10)]))
    sid = client.post("/chat/sessions").json()["session_id"]
    r = client.post(f"/chat/{sid}/messages", json={"message": "hi"})
    assert r.status_code == 502 and "not answering" in r.json()["detail"]


# ----------------------------------- /ready ------------------------------------- #

def test_ready_when_database_and_state_answer(client):
    r = client.get("/ready")
    assert r.status_code == 200
    assert r.json() == {"status": "ready", "checks": {"database": "ok", "state": "ok"}}


def test_not_ready_when_the_database_is_down(client, monkeypatch):
    def down():
        raise ConnectionError("could not connect to server at db:5432 password=hunter2")
    monkeypatch.setattr(db, "ping", down)
    r = client.get("/ready")
    assert r.status_code == 503
    assert r.json()["checks"] == {"database": "fail", "state": "ok"}
    assert "hunter2" not in r.text and "5432" not in r.text       # no connection details leak
    assert client.get("/health").status_code == 200               # liveness is unaffected


def test_not_ready_when_the_state_store_is_down(client, fresh_state, monkeypatch):
    def down():
        raise TimeoutError("redis timed out")
    monkeypatch.setattr(fresh_state, "ping", down)
    r = client.get("/ready")
    assert r.status_code == 503 and r.json()["checks"]["state"] == "fail"


def test_health_checks_work_behind_the_site_password(client, monkeypatch):
    monkeypatch.setenv("APP_PASSWORD", "s3cret")
    assert client.get("/ready").status_code == 200
    assert client.get("/health").status_code == 200
    assert client.get("/").status_code == 401


# ---------------------------------- uploads ------------------------------------- #

def test_pdf_parsing_runs_off_the_event_loop(client, monkeypatch):
    seen = []

    async def spy(func, *args):
        seen.append(func)
        return func(*args)
    monkeypatch.setattr(uploads, "run_in_threadpool", spy)
    sid = client.post("/sessions").json()["session_id"]
    pdf = make_pdf(["Gross Salary 1200000"])
    r = client.post(f"/sessions/{sid}/documents/form16", files={"file": ("f.pdf", pdf, "application/pdf")})
    assert r.status_code == 200 and seen == [uploads._parse]


def test_a_pdf_with_too_many_pages_is_refused(client, monkeypatch):
    monkeypatch.setenv("MAX_PDF_PAGES", "3")
    sid = client.post("/sessions").json()["session_id"]
    pdf = make_pdf(["Gross Salary 1200000"], pages=4)
    r = client.post(f"/sessions/{sid}/documents/form16", files={"file": ("f.pdf", pdf, "application/pdf")})
    assert r.status_code == 413 and "4 pages" in r.json()["detail"]


def test_a_password_protected_pdf_gets_a_clear_message(client):
    from pypdf import PdfWriter

    writer = PdfWriter()
    writer.add_blank_page(width=595, height=842)
    writer.encrypt("secret")
    buf = io.BytesIO()
    writer.write(buf)
    sid = client.post("/sessions").json()["session_id"]
    r = client.post(f"/sessions/{sid}/documents/form16",
                    files={"file": ("f.pdf", buf.getvalue(), "application/pdf")})
    assert r.status_code == 422 and "password" in r.json()["detail"]


def test_a_corrupt_pdf_is_refused_without_internal_details(client):
    sid = client.post("/sessions").json()["session_id"]
    r = client.post(f"/sessions/{sid}/documents/form16",
                    files={"file": ("f.pdf", b"%PDF-1.4 garbage \x00\x01", "application/pdf")})
    assert r.status_code == 422
    assert "Traceback" not in r.text and "pypdf" not in r.text


# ------------------------------- connection pools ------------------------------- #

def test_pool_sizes_come_from_settings(monkeypatch):
    monkeypatch.setenv("DB_POOL_SIZE", "3")
    monkeypatch.setenv("DB_MAX_OVERFLOW", "2")
    monkeypatch.setenv("DB_POOL_TIMEOUT", "4")
    assert db.pool_settings() == {"pool_size": 3, "max_overflow": 2, "pool_timeout": 4, "pool_recycle": 3600}


def test_two_copies_stay_well_under_postgres_connection_limit():
    s = db.pool_settings()
    assert 2 * (s["pool_size"] + s["max_overflow"]) <= 50        # PostgreSQL allows 100 by default


def test_redis_client_has_timeouts(monkeypatch):
    import redis

    seen = {}

    def fake_from_url(url, **kwargs):
        seen.update(kwargs)
        return object()
    monkeypatch.setattr(redis.Redis, "from_url", staticmethod(fake_from_url))
    state._for_url.cache_clear()
    try:
        state._for_url("redis://example.invalid:6379/9")
    finally:
        state._for_url.cache_clear()
    assert seen["socket_timeout"] and seen["socket_connect_timeout"]
