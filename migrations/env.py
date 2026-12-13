"""
migrations/env.py

Alembic runs this file for every migration command. Its job: connect to the right
database and tell Alembic what the tables should look like (api.tables.Base.metadata),
which `alembic revision --autogenerate` compares against the real database.
"""

from logging.config import fileConfig

from alembic import context

from api.db import get_engine
from api.tables import Base

config = context.config
if config.config_file_name is not None and config.attributes.get("connection") is None:
    fileConfig(config.config_file_name)      # log to the console when run from the CLI

target_metadata = Base.metadata


def run_migrations(connection) -> None:
    context.configure(
        connection=connection,
        target_metadata=target_metadata,
        # SQLite can't change most of a table in place (ALTER TABLE is limited). "Batch"
        # mode copies the table, changes the copy and swaps it in. Postgres doesn't need it.
        render_as_batch=connection.dialect.name == "sqlite",
        compare_type=True,
    )
    with context.begin_transaction():
        context.run_migrations()


connection = config.attributes.get("connection")
if connection is not None:
    # Called from the app (api.db.migrate), which already holds a connection.
    run_migrations(connection)
else:
    # Called from the command line: connect using DATABASE_URL or the SQLite file.
    with get_engine().connect() as conn:
        run_migrations(conn)
        conn.commit()
