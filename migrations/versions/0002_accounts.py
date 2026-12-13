"""Accounts: users, their logins, and an owner for each chat session

Revision ID: 0002
Revises: 0001
Created: 2026-12-13

Adds two tables and one column. Existing chat sessions get an empty owner (they were all
made by people who were not signed in), so nothing has to be filled in for old rows.
"""

from alembic import op
import sqlalchemy as sa

revision = "0002"
down_revision = "0001"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "users",
        sa.Column("id", sa.String(36), primary_key=True),
        sa.Column("google_sub", sa.String(255), nullable=False, unique=True),
        sa.Column("email", sa.String(320), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("last_seen_at", sa.DateTime(timezone=True), nullable=False),
    )
    op.create_table(
        "login_sessions",
        sa.Column("token_hash", sa.String(64), primary_key=True),
        sa.Column("user_id", sa.String(36), sa.ForeignKey("users.id", ondelete="CASCADE"), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
    )
    op.create_index("ix_login_sessions_user_id", "login_sessions", ["user_id"])
    # batch_alter_table: SQLite cannot add a foreign key to an existing table, so Alembic
    # rebuilds the table there; on Postgres it is a plain ALTER TABLE.
    with op.batch_alter_table("chat_sessions") as batch:
        batch.add_column(sa.Column("user_id", sa.String(36), nullable=True))
        batch.create_foreign_key("fk_chat_sessions_user_id", "users", ["user_id"], ["id"], ondelete="CASCADE")
        batch.create_index("ix_chat_sessions_user_id", ["user_id"])


def downgrade() -> None:
    with op.batch_alter_table("chat_sessions") as batch:
        batch.drop_index("ix_chat_sessions_user_id")
        batch.drop_constraint("fk_chat_sessions_user_id", type_="foreignkey")
        batch.drop_column("user_id")
    op.drop_index("ix_login_sessions_user_id", table_name="login_sessions")
    op.drop_table("login_sessions")
    op.drop_table("users")
