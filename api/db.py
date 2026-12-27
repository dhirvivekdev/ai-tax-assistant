"""
api/db.py

Storage for chat sessions and the calculation audit trail. This layer stores and
retrieves; it contains NO tax logic.

The rest of the app only calls the functions below (create_session, get_session,
save_profile, save_result, record_calculation). How they store things is private to
this file, which is why moving from SQLite to PostgreSQL changed nothing elsewhere.

Which database: DATABASE_URL, for example
    postgresql+psycopg://tax:secret@db:5432/tax      (Docker / production)
and if it is not set, a SQLite file at DB_PATH (tests, local runs, Render's free tier).

Earlier versions used raw sqlite3 to keep things small. Two needs changed that: the same
code must run on SQLite and PostgreSQL, and the tables must evolve safely on databases
that already hold data. SQLAlchemy gives the first, Alembic migrations the second.
"""

from __future__ import annotations

import hashlib
import json
import math
import os
from contextlib import contextmanager
from datetime import datetime
from decimal import Decimal
from functools import lru_cache
from importlib import metadata
from pathlib import Path
from typing import Any, Iterator

import secrets
from datetime import timedelta

from sqlalchemy import create_engine, delete, event, or_, select, text, update
from sqlalchemy.engine import Engine
from sqlalchemy.orm import Session

from .tables import Calculation, ChatSession, LlmCall, LoginSession, ToolCallRecord, User, utc_now

ROOT = Path(__file__).resolve().parent.parent

# TAX_DB_PATH lets a host put the SQLite file on a persistent disk; locally it sits in
# the repo. Only used when DATABASE_URL is not set. Read at call time (see database_url)
# so tests can point it at a temporary file.
DB_PATH = Path(os.environ.get("TAX_DB_PATH") or ROOT / "tax_assistant.db")


def database_url() -> str:
    return os.environ.get("DATABASE_URL") or f"sqlite:///{DB_PATH}"


def _json_dumps(value: Any) -> str:
    # Engine figures are Decimals; JSON has no Decimal type, so store them as strings
    # ("150800") exactly as the API returns them. Never via float.
    return json.dumps(value, default=str)


_engines: dict[str, Engine] = {}


def _int_env(name: str, default: int) -> int:
    try:
        return int(os.environ.get(name, default))
    except ValueError:
        return default


def pool_settings() -> dict[str, int]:
    """How many database connections one app copy may hold, and how long a request waits
    for one.

    The arithmetic: each copy runs sync endpoints in a pool of up to 40 threads, but
    holds at most DB_POOL_SIZE + DB_MAX_OVERFLOW connections (5 + 5). Two copies hold at
    most 20, well under PostgreSQL's default limit of 100 connections. A request that
    finds all connections busy waits DB_POOL_TIMEOUT seconds (10) and then fails, rather
    than hanging for SQLAlchemy's default 30. Connections are replaced after an hour
    (pool_recycle), so one silently dropped by the network is not reused forever.
    """
    return {"pool_size": _int_env("DB_POOL_SIZE", 5), "max_overflow": _int_env("DB_MAX_OVERFLOW", 5),
            "pool_timeout": _int_env("DB_POOL_TIMEOUT", 10), "pool_recycle": 3600}


def get_engine(url: str | None = None) -> Engine:
    """One Engine per database URL, created on first use.

    An Engine owns a POOL of open connections: opening a database connection is slow
    (network, login), so connections are kept open and lent out per request.
    """
    url = url or database_url()
    if url not in _engines:
        # SQLite is a file, not a server: it has no connection limit to protect, and
        # SQLAlchemy picks its own pool for it.
        sizing = {} if url.startswith("sqlite") else pool_settings()
        engine = create_engine(
            url,
            json_serializer=_json_dumps,
            # Check a pooled connection still works before using it; the database may
            # have restarted since it was opened.
            pool_pre_ping=True,
            **sizing,
        )
        if engine.dialect.name == "sqlite":
            # SQLite ignores foreign keys unless asked on every connection.
            event.listen(engine, "connect", lambda conn, _: conn.execute("PRAGMA foreign_keys=ON"))
        _engines[url] = engine
    return _engines[url]


@contextmanager
def _session() -> Iterator[Session]:
    """A unit of work: everything inside is saved together on success (commit) or not
    at all on error (rollback). That all-or-nothing property is a TRANSACTION."""
    with Session(get_engine()) as session, session.begin():
        yield session


def ping() -> None:
    """Raise if the database cannot answer a trivial query. Used by /ready."""
    with get_engine().connect() as conn:
        conn.execute(text("SELECT 1"))


def init_db() -> None:
    """Bring the database's tables up to date by running Alembic migrations.

    Fine for one process. With several app instances starting at once they would race,
    so in Docker a separate `migrate` step runs first and the app sets AUTO_MIGRATE=false.
    """
    if os.environ.get("AUTO_MIGRATE", "true").lower() == "false":
        return
    migrate()


def migrate(revision: str = "head") -> None:
    """Upgrade the schema to `revision` (default: the newest migration)."""
    _run_alembic("upgrade", revision)


def downgrade(revision: str = "base") -> None:
    """Undo migrations back to `revision`. "base" removes every table they created."""
    _run_alembic("downgrade", revision)


def _run_alembic(direction: str, revision: str) -> None:
    from alembic import command
    from alembic.config import Config

    cfg = Config(str(ROOT / "alembic.ini"))
    cfg.set_main_option("script_location", str(ROOT / "migrations"))
    with get_engine().begin() as connection:
        # Hand Alembic our connection instead of a URL: no password ends up in its config.
        cfg.attributes["connection"] = connection
        getattr(command, direction)(cfg, revision)


# ------------------------------- chat sessions ------------------------------- #

def _iso(value: datetime) -> str:
    return value.isoformat()


def create_session(user_id: str | None = None) -> str:
    with _session() as s:
        row = ChatSession(profile={}, user_id=user_id)
        s.add(row)
        s.flush()          # sends the INSERT now, so the generated id is known
        return row.id


def get_session(session_id: str) -> dict | None:
    with _session() as s:
        row = s.get(ChatSession, session_id)
        if row is None:
            return None
        return {
            "id": row.id,
            "user_id": row.user_id,
            "created_at": _iso(row.created_at),
            "updated_at": _iso(row.updated_at),
            "profile": _roundtrip(row.profile or {}),
            "result": _roundtrip(row.last_result) if row.last_result is not None else None,
        }


def save_profile(session_id: str, profile_dict: dict) -> None:
    with _session() as s:
        row = s.get(ChatSession, session_id)
        if row is not None:
            row.profile = profile_dict


def save_result(session_id: str, result_dict: dict) -> None:
    with _session() as s:
        row = s.get(ChatSession, session_id)
        if row is not None:
            row.last_result = result_dict


def _roundtrip(value: Any) -> Any:
    """What was stored, as plain JSON types. SQLite hands back exactly what the
    serializer wrote; this makes freshly written and re-read values look the same."""
    return json.loads(_json_dumps(value))


# ------------------------------- audit trail --------------------------------- #

@lru_cache(maxsize=1)
def rules_version() -> str:
    """The rules module's year plus a fingerprint of its source, e.g. AY2026-27@3f9c1a2b7d4e.

    The fingerprint changes whenever any rule in the file changes, so a calculation made
    before a mid-year correction can be told apart from one made after it."""
    from engine import rules_ay2026_27 as rules

    digest = hashlib.sha256(Path(rules.__file__).read_bytes()).hexdigest()[:12]
    return f"AY{rules.ASSESSMENT_YEAR}@{digest}"


@lru_cache(maxsize=1)
def app_version() -> str:
    try:
        return metadata.version("ai-tax-assistant")
    except metadata.PackageNotFoundError:
        return "dev"


def record_calculation(
    kind: str,
    inputs: dict[str, Any],
    outputs: dict[str, Any],
    *,
    source: str,
    session_id: str | None = None,
    regime: str | None = None,
) -> int:
    """Add one row to the audit trail and return its id. Rows are never changed."""
    with _session() as s:
        if session_id is not None and s.get(ChatSession, session_id) is None:
            session_id = None          # keep the record even if the session is unknown
        row = Calculation(
            kind=kind, regime=regime, source=source, session_id=session_id,
            inputs=inputs, outputs=outputs,
            rules_version=rules_version(), app_version=app_version(),
        )
        s.add(row)
        s.flush()
        return row.id


def calculations_for(session_id: str) -> list[dict[str, Any]]:
    """A session's audit trail, oldest first."""
    with _session() as s:
        rows = s.scalars(
            select(Calculation).where(Calculation.session_id == session_id).order_by(Calculation.id)
        ).all()
        return [
            {"id": r.id, "created_at": _iso(r.created_at), "kind": r.kind, "regime": r.regime,
             "source": r.source, "inputs": _roundtrip(r.inputs), "outputs": _roundtrip(r.outputs),
             "rules_version": r.rules_version, "app_version": r.app_version}
            for r in rows
        ]


# --------------------------------- accounts ---------------------------------- #

def _hash(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


def upsert_google_user(google_sub: str, email: str) -> str:
    """The user for this Google account, created on first sign-in. Returns its id."""
    with _session() as s:
        user = s.scalar(select(User).where(User.google_sub == google_sub))
        if user is None:
            user = User(google_sub=google_sub, email=email)
            s.add(user)
        else:
            user.email = email                 # it may have changed at Google
            user.last_seen_at = utc_now()
        s.flush()
        return user.id


def create_login(user_id: str, days: int) -> str:
    """Start a signed-in browser session. Returns the token for the cookie; only its
    hash is stored. 32 random bytes cannot be guessed."""
    token = secrets.token_urlsafe(32)
    with _session() as s:
        s.add(LoginSession(token_hash=_hash(token), user_id=user_id,
                           expires_at=utc_now() + timedelta(days=days)))
    return token


def user_for_token(token: str | None) -> dict[str, str] | None:
    """The signed-in user for a cookie token, or None if it is unknown or expired.

    Comparisons with the clock happen in SQL, so they work the same on SQLite (which
    hands times back without a time zone) and PostgreSQL."""
    if not token:
        return None
    now = utc_now()
    with _session() as s:
        row = s.execute(
            select(User.id, User.email).join(LoginSession, LoginSession.user_id == User.id)
            .where(LoginSession.token_hash == _hash(token), LoginSession.expires_at > now)
        ).first()
        if row is None:
            return None
        # "Last seen" at day precision: one write a day per user, not one per request.
        s.execute(update(User).where(User.id == row.id, User.last_seen_at < now - timedelta(days=1))
                  .values(last_seen_at=now))
        return {"id": row.id, "email": row.email}


def end_login(token: str | None) -> None:
    if token:
        with _session() as s:
            s.execute(delete(LoginSession).where(LoginSession.token_hash == _hash(token)))


def export_user(user_id: str) -> dict[str, Any]:
    """Everything stored about a user, for the "download my data" right."""
    with _session() as s:
        user = s.get(User, user_id)
        if user is None:
            return {}
        sessions = s.scalars(select(ChatSession).where(ChatSession.user_id == user_id)
                             .order_by(ChatSession.created_at)).all()
        ids = [row.id for row in sessions]
        logins = s.scalars(select(LoginSession).where(LoginSession.user_id == user_id)).all()
        account = {"email": user.email, "google_account_id": user.google_sub,
                   "created_at": _iso(user.created_at), "last_seen_at": _iso(user.last_seen_at),
                   "signed_in_browsers": [{"since": _iso(l.created_at), "until": _iso(l.expires_at)}
                                          for l in logins]}
        chats = [{"id": row.id, "created_at": _iso(row.created_at), "updated_at": _iso(row.updated_at),
                  "profile": _roundtrip(row.profile or {}),
                  "last_result": _roundtrip(row.last_result) if row.last_result is not None else None}
                 for row in sessions]
    for chat in chats:
        chat["calculations"] = calculations_for(chat["id"])
    return {"account": account, "sessions": chats, "session_ids": ids}


def _delete_sessions(s: Session, session_ids: list[str]) -> None:
    """Delete sessions AND their calculations and telemetry. The calculations' foreign key
    would only cut the link (SET NULL), but a person's figures are personal data too, and
    telemetry rows carry the session id (they have no foreign key at all)."""
    if session_ids:
        s.execute(delete(Calculation).where(Calculation.session_id.in_(session_ids)))
        s.execute(delete(LlmCall).where(LlmCall.session_id.in_(session_ids)))
        s.execute(delete(ToolCallRecord).where(ToolCallRecord.session_id.in_(session_ids)))
        s.execute(delete(ChatSession).where(ChatSession.id.in_(session_ids)))


def delete_user(user_id: str) -> list[str]:
    """Erase a user and everything linked to them. Returns their session ids, so the
    caller can also drop those chats from the state store."""
    with _session() as s:
        ids = list(s.scalars(select(ChatSession.id).where(ChatSession.user_id == user_id)))
        _delete_sessions(s, ids)
        s.execute(delete(LoginSession).where(LoginSession.user_id == user_id))
        s.execute(delete(User).where(User.id == user_id))
        return ids


def purge_expired(anonymous_days: int, account_days: int, telemetry_days: int = 30) -> dict[str, int]:
    """Delete what is past its retention period (see api/retention.py for the why):
    anonymous sessions and API calculations untouched for `anonymous_days`, accounts not
    used for `account_days` (with all their data), expired logins, and telemetry older
    than `telemetry_days`."""
    now = utc_now()
    anon_cutoff = now - timedelta(days=anonymous_days)
    with _session() as s:
        old_users = list(s.scalars(select(User.id).where(User.last_seen_at < now - timedelta(days=account_days))))
        old_sessions = list(s.scalars(select(ChatSession.id).where(or_(
            (ChatSession.user_id.is_(None)) & (ChatSession.updated_at < anon_cutoff),
            ChatSession.user_id.in_(old_users),
        ))))
        _delete_sessions(s, old_sessions)
        loose = s.execute(delete(Calculation).where(
            Calculation.session_id.is_(None), Calculation.created_at < anon_cutoff)).rowcount
        s.execute(delete(LoginSession).where(or_(LoginSession.expires_at < now,
                                                 LoginSession.user_id.in_(old_users))))
        s.execute(delete(User).where(User.id.in_(old_users)))
        telemetry_cutoff = now - timedelta(days=telemetry_days)
        telemetry = (s.execute(delete(LlmCall).where(LlmCall.created_at < telemetry_cutoff)).rowcount or 0) + \
            (s.execute(delete(ToolCallRecord).where(ToolCallRecord.created_at < telemetry_cutoff)).rowcount or 0)
    return {"sessions": len(old_sessions), "loose_calculations": loose or 0, "accounts": len(old_users),
            "telemetry": telemetry}


# --------------------------------- telemetry ---------------------------------- #
# Written by api/observability.py for each event from assistant/telemetry.py.

_LLM_FIELDS = {c.name for c in LlmCall.__table__.columns} - {"id", "created_at"}
_TOOL_FIELDS = {c.name for c in ToolCallRecord.__table__.columns} - {"id", "created_at"}


def record_llm_call(fields: dict[str, Any]) -> None:
    with _session() as s:
        s.add(LlmCall(**{k: v for k, v in fields.items() if k in _LLM_FIELDS}))


def record_tool_call(fields: dict[str, Any]) -> None:
    with _session() as s:
        s.add(ToolCallRecord(**{k: v for k, v in fields.items() if k in _TOOL_FIELDS}))


def _percentile(values: list[int], pct: float) -> int | None:
    """The value below which `pct` of the values fall (nearest-rank method)."""
    if not values:
        return None
    ordered = sorted(values)
    rank = max(1, math.ceil(pct / 100 * len(ordered)))      # 1-based: p95 of 20 values is the 19th
    return ordered[rank - 1]


def telemetry_summary(hours: int = 24, prices: dict | None = None) -> dict[str, Any]:
    """What the assistant did in the last `hours`: per model, the requests, failures,
    retries, latency (p50 and p95), tokens and estimated cost; per tool, runs, failures
    and latency. Percentiles are computed here rather than in SQL, so the same code works
    on SQLite and PostgreSQL; at this traffic that is a few thousand rows at most."""
    from assistant.telemetry import estimate_cost_usd

    since = utc_now() - timedelta(hours=hours)
    with _session() as s:
        calls = s.execute(select(LlmCall.model, LlmCall.purpose, LlmCall.outcome, LlmCall.latency_ms,
                                 LlmCall.prompt_tokens, LlmCall.completion_tokens)
                          .where(LlmCall.created_at >= since)).all()
        tools = s.execute(select(ToolCallRecord.tool, ToolCallRecord.ok, ToolCallRecord.latency_ms)
                          .where(ToolCallRecord.created_at >= since)).all()
    models: dict[str, dict[str, Any]] = {}
    for c in calls:
        m = models.setdefault(c.model, {"ok": 0, "retry": 0, "error": 0, "latencies": [],
                                        "prompt_tokens": 0, "completion_tokens": 0, "eval_calls": 0})
        m[c.outcome] = m.get(c.outcome, 0) + 1
        m["eval_calls"] += c.purpose == "eval"
        if c.outcome == "ok":
            m["latencies"].append(c.latency_ms)
            m["prompt_tokens"] += c.prompt_tokens or 0
            m["completion_tokens"] += c.completion_tokens or 0
    for name, m in models.items():
        lat = m.pop("latencies")
        m["p50_ms"], m["p95_ms"] = _percentile(lat, 50), _percentile(lat, 95)
        cost = estimate_cost_usd(name, m["prompt_tokens"], m["completion_tokens"], prices or {})
        m["estimated_cost_usd"] = str(cost.quantize(Decimal("0.0001"))) if cost is not None else None
    by_tool: dict[str, dict[str, Any]] = {}
    for t in tools:
        entry = by_tool.setdefault(t.tool, {"runs": 0, "failed": 0, "latencies": []})
        entry["runs"] += 1
        entry["failed"] += not t.ok
        entry["latencies"].append(t.latency_ms)
    for entry in by_tool.values():
        lat = entry.pop("latencies")
        entry["p50_ms"], entry["p95_ms"] = _percentile(lat, 50), _percentile(lat, 95)
    return {"hours": hours, "models": models, "tools": by_tool}
