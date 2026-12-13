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

from sqlalchemy import JSON, DateTime, ForeignKey, Index, String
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


class ChatSession(Base):
    """One conversation (or one use of the details form): what the user told us so far."""

    __tablename__ = "chat_sessions"

    # A random UUID, not 1, 2, 3...: sequential ids would let anyone guess other
    # people's session addresses. 36 characters is the UUID's text form.
    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=lambda: str(uuid.uuid4()))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now, onupdate=utc_now)
    profile: Mapped[dict[str, Any]] = mapped_column(JsonColumn, default=dict)
    last_result: Mapped[dict[str, Any] | None] = mapped_column(JsonColumn, nullable=True)


class Calculation(Base):
    """The audit trail: one row per engine computation, never updated or deleted by the app.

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
