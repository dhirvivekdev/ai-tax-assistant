"""Initial schema: chat sessions and the calculation audit trail

Revision ID: 0001
Revises:
Created: 2026-12-13

Every migration has an id (`revision`) and names the one before it (`down_revision`),
so Alembic knows the order. A database records which one it is on in a small table
called alembic_version; `alembic upgrade head` applies everything after that.

upgrade() moves the database forward; downgrade() undoes exactly that. Never edit a
migration that has already run somewhere: write a new one instead.
"""

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

revision = "0001"
down_revision = None
branch_labels = None
depends_on = None

# JSONB on Postgres, plain JSON (text) on SQLite: the same choice as api/tables.py.
JSON = sa.JSON().with_variant(postgresql.JSONB(), "postgresql")


def upgrade() -> None:
    op.create_table(
        "chat_sessions",
        sa.Column("id", sa.String(36), primary_key=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("profile", JSON, nullable=False),
        sa.Column("last_result", JSON, nullable=True),
    )
    op.create_table(
        "calculations",
        sa.Column("id", sa.Integer, primary_key=True, autoincrement=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("session_id", sa.String(36),
                  sa.ForeignKey("chat_sessions.id", ondelete="SET NULL"), nullable=True),
        sa.Column("kind", sa.String(40), nullable=False),
        sa.Column("regime", sa.String(8), nullable=True),
        sa.Column("source", sa.String(16), nullable=False),
        sa.Column("inputs", JSON, nullable=False),
        sa.Column("outputs", JSON, nullable=False),
        sa.Column("rules_version", sa.String(64), nullable=False),
        sa.Column("app_version", sa.String(32), nullable=False),
    )
    op.create_index("ix_calculations_session_id", "calculations", ["session_id"])


def downgrade() -> None:
    op.drop_index("ix_calculations_session_id", table_name="calculations")
    op.drop_table("calculations")
    op.drop_table("chat_sessions")
