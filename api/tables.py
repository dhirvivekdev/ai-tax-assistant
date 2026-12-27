"""
api/tables.py

The database tables, written as Python classes with SQLAlchemy (an "ORM": Object
Relational Mapper). Each class is a table; each `Mapped[...]` attribute is a column.
SQLAlchemy turns these into the right SQL for whichever database it is connected to:
SQLite in tests and on Render, PostgreSQL in Docker and production.

Changing a class here does NOT change an existing database. That is Alembic's job: every
change to these classes needs a matching migration in migrations/versions/.
"""

from __future__ import annotations

import uuid
from datetime import datetime, timezone
from typing import Any

from sqlalchemy import JSON, Boolean, DateTime, ForeignKey, Index, Integer, String
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column

# JSON columns: Postgres has a binary JSON type (JSONB) that can be indexed and queried
# efficiently; SQLite stores JSON as text. One type that becomes the right one for each.
JsonColumn = JSON().with_variant(JSONB(), "postgresql")


def utc_now() -> datetime:
    """Timestamps are always stored in UTC; convert to IST only for display."""
    return datetime.now(timezone.utc)


class Base(DeclarativeBase):
    """The parent of every table class. Base.metadata is the list of all tables."""


def new_id() -> str:
    return str(uuid.uuid4())


class User(Base):
    """A person who signed in with Google. Only what sign-in needs is kept (data
    minimisation, a DPDP principle): Google's id for the account and the email to show.
    No name, no photo."""

    __tablename__ = "users"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=new_id)
    # "sub" (subject): Google's permanent id for the account. An email can change hands
    # or be renamed; sub never does, so it is what identifies a returning user.
    google_sub: Mapped[str] = mapped_column(String(255), unique=True)
    email: Mapped[str] = mapped_column(String(320))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now)
    # Updated at most once a day; accounts unused for ACCOUNT_RETENTION_DAYS are deleted.
    last_seen_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now)


class LoginSession(Base):
    """One signed-in browser. The browser holds a random token in a cookie; only a
    SHA-256 hash of it is stored here, so a leaked copy of this table cannot be used to
    sign in as anyone (the same idea as storing password hashes, not passwords)."""

    __tablename__ = "login_sessions"

    token_hash: Mapped[str] = mapped_column(String(64), primary_key=True)
    # ON DELETE CASCADE: deleting a user deletes their logins with them.
    user_id: Mapped[str] = mapped_column(String(36), ForeignKey("users.id", ondelete="CASCADE"))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now)
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))

    __table_args__ = (Index("ix_login_sessions_user_id", "user_id"),)


class ChatSession(Base):
    """One conversation (or one use of the details form): what the user told us so far."""

    __tablename__ = "chat_sessions"

    # A random UUID, not 1, 2, 3...: sequential ids would let anyone guess other
    # people's session addresses. 36 characters is the UUID's text form.
    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=new_id)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now, onupdate=utc_now)
    profile: Mapped[dict[str, Any]] = mapped_column(JsonColumn, default=dict)
    last_result: Mapped[dict[str, Any] | None] = mapped_column(JsonColumn, nullable=True)
    # Whose it is: empty for someone not signed in. A session with an owner can only be
    # opened by that owner.
    user_id: Mapped[str | None] = mapped_column(
        String(36), ForeignKey("users.id", ondelete="CASCADE"), nullable=True
    )

    __table_args__ = (Index("ix_chat_sessions_user_id", "user_id"),)


class Calculation(Base):
    """The audit trail: one row per engine computation. Never updated; deleted only when
    its data is due to go (api/retention.py) or its owner asks for erasure.

    It answers "how was this number produced?" months later: the exact inputs, the exact
    outputs, which calculation, which rules (with a fingerprint of the rules file, so a
    mid-year correction is visible), which app version, and through which door it came.
    """

    __tablename__ = "calculations"

    # A plain counting number is fine here: rows are never looked up from outside.
    id: Mapped[int] = mapped_column(primary_key=True, autoincrement=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now)
    # Which conversation it belonged to, if any. ON DELETE SET NULL: deleting a session
    # (for example when a user asks for their data to be erased) keeps the anonymous
    # calculation but cuts the link to the person.
    session_id: Mapped[str | None] = mapped_column(
        String(36), ForeignKey("chat_sessions.id", ondelete="SET NULL"), nullable=True
    )
    kind: Mapped[str] = mapped_column(String(40))            # compare_regimes, calculate_tax, ...
    regime: Mapped[str | None] = mapped_column(String(8), nullable=True)
    source: Mapped[str] = mapped_column(String(16))          # chat, form or api
    inputs: Mapped[dict[str, Any]] = mapped_column(JsonColumn)
    outputs: Mapped[dict[str, Any]] = mapped_column(JsonColumn)
    rules_version: Mapped[str] = mapped_column(String(64))   # e.g. AY2026-27@3f9c1a2b7d4e
    app_version: Mapped[str] = mapped_column(String(32))

    # An index is like a book's index: it lets the database find "all calculations of
    # this session" without reading every row.
    __table_args__ = (Index("ix_calculations_session_id", "session_id"),)


# ------------------------------- telemetry ---------------------------------- #
# Operational records: how the system behaved, never what anyone said. Numbers and names
# only (see assistant/telemetry.py). Kept TELEMETRY_RETENTION_DAYS (30), and deleted with
# their session when a user erases their data.
#
# session_id has no foreign key on purpose: these rows are written on every model call,
# and must never fail (or slow a turn) because of the sessions table. Erasure deletes them
# explicitly instead (db._delete_sessions).

class LlmCall(Base):
    """One attempt at one model request."""

    __tablename__ = "llm_calls"

    id: Mapped[int] = mapped_column(primary_key=True, autoincrement=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now)
    request_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    session_id: Mapped[str | None] = mapped_column(String(36), nullable=True)
    purpose: Mapped[str] = mapped_column(String(16))            # chat or eval
    model: Mapped[str] = mapped_column(String(80))
    attempt: Mapped[int] = mapped_column(Integer)
    outcome: Mapped[str] = mapped_column(String(16))            # ok, retry or error
    status_code: Mapped[int | None] = mapped_column(Integer, nullable=True)
    error_type: Mapped[str | None] = mapped_column(String(80), nullable=True)
    latency_ms: Mapped[int] = mapped_column(Integer)
    prompt_tokens: Mapped[int | None] = mapped_column(Integer, nullable=True)
    completion_tokens: Mapped[int | None] = mapped_column(Integer, nullable=True)
    total_tokens: Mapped[int | None] = mapped_column(Integer, nullable=True)

    __table_args__ = (Index("ix_llm_calls_created_at", "created_at"),
                      Index("ix_llm_calls_session_id", "session_id"))


class ToolCallRecord(Base):
    """One run of one engine tool requested by the model."""

    __tablename__ = "tool_calls"

    id: Mapped[int] = mapped_column(primary_key=True, autoincrement=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now)
    request_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    session_id: Mapped[str | None] = mapped_column(String(36), nullable=True)
    purpose: Mapped[str] = mapped_column(String(16))
    tool: Mapped[str] = mapped_column(String(40))
    latency_ms: Mapped[int] = mapped_column(Integer)
    ok: Mapped[bool] = mapped_column(Boolean)
    error_type: Mapped[str | None] = mapped_column(String(80), nullable=True)

    __table_args__ = (Index("ix_tool_calls_created_at", "created_at"),
                      Index("ix_tool_calls_session_id", "session_id"))
