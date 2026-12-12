"""
api/db.py

SQLite session storage. Persists a user's collected inputs (the TaxProfile, stored
as JSON) and the most recent computed result per session, so a chat can be resumed.

Deliberately plain `sqlite3` — no ORM. Raw sqlite3 keeps the dependency surface small and the persistence obvious. This
layer stores and retrieves; it contains NO tax logic.
"""

from __future__ import annotations

import json
import os
import sqlite3
import uuid
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Iterator

# TAX_DB_PATH lets a host put the file on a persistent disk; locally it sits in the repo.
DB_PATH = Path(os.environ.get("TAX_DB_PATH") or Path(__file__).resolve().parent.parent / "tax_assistant.db")

_SCHEMA = """
CREATE TABLE IF NOT EXISTS sessions (
    id            TEXT PRIMARY KEY,
    created_at    TEXT NOT NULL,
    updated_at    TEXT NOT NULL,
    profile_json  TEXT NOT NULL DEFAULT '{}',
    result_json   TEXT
);
"""


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _resolve(db_path: Path | None) -> Path:
    """Resolve the module-level DB_PATH at CALL time, not at definition time, so it
    can be monkeypatched (e.g. tests point it at a temp file) and overridden per call."""
    return db_path if db_path is not None else DB_PATH


@contextmanager
def _connect(db_path: Path | None = None) -> Iterator[sqlite3.Connection]:
    conn = sqlite3.connect(_resolve(db_path))
    conn.row_factory = sqlite3.Row
    try:
        yield conn
        conn.commit()
    finally:
        conn.close()


def init_db(db_path: Path | None = None) -> None:
    with _connect(db_path) as conn:
        conn.executescript(_SCHEMA)


def create_session(db_path: Path | None = None) -> str:
    session_id = str(uuid.uuid4())
    ts = _now()
    with _connect(db_path) as conn:
        conn.execute(
            "INSERT INTO sessions (id, created_at, updated_at, profile_json) VALUES (?, ?, ?, '{}')",
            (session_id, ts, ts),
        )
    return session_id


def get_session(session_id: str, db_path: Path | None = None) -> dict | None:
    with _connect(db_path) as conn:
        row = conn.execute("SELECT * FROM sessions WHERE id = ?", (session_id,)).fetchone()
    if row is None:
        return None
    return {
        "id": row["id"],
        "created_at": row["created_at"],
        "updated_at": row["updated_at"],
        "profile": json.loads(row["profile_json"]),
        "result": json.loads(row["result_json"]) if row["result_json"] else None,
    }


def save_profile(session_id: str, profile_dict: dict, db_path: Path | None = None) -> None:
    with _connect(db_path) as conn:
        conn.execute(
            "UPDATE sessions SET profile_json = ?, updated_at = ? WHERE id = ?",
            (json.dumps(profile_dict, default=str), _now(), session_id),
        )


def save_result(session_id: str, result_dict: dict, db_path: Path | None = None) -> None:
    with _connect(db_path) as conn:
        conn.execute(
            "UPDATE sessions SET result_json = ?, updated_at = ? WHERE id = ?",
            (json.dumps(result_dict, default=str), _now(), session_id),
        )
