"""
core/shared_store.py

SQLite-backed shared state between the worker process (core/worker.py,
which owns the real Playwright browser connection) and the Streamlit UI
(ui/app.py, which only ever reads from here - it never touches Playwright
directly).

Why this exists: Playwright's sync API running inside Streamlit's own
process (as a background thread) was unreliable in practice - the
underlying browser connection needs to run as its own genuinely separate
OS process. That process needs some way to hand its live state (connection
status, current candles, latest signal, discovered pairs, account mode)
to the UI without the UI ever importing Playwright itself. SQLite is the
simplest mechanism for that on a single local machine: one small file,
safe for one writer (the worker) and one reader (Streamlit) to share
without any extra server or service.

Schema: a single key-value table. Every piece of shared state is stored
as a JSON-encoded blob under a string key - this keeps the schema
trivial to extend (add a new key, no migrations) at the cost of not
being queryable by SQL itself. That tradeoff is fine here: the only
consumer is our own Python code, which always knows exactly which keys
it's reading.
"""

import json
import sqlite3
import threading
import time
from pathlib import Path
from typing import Any, Optional

from config import settings

DB_PATH = settings.DATA_DIR / "shared_state.db"

# A single lock per-process is enough here: the worker process and the
# Streamlit process are different OS processes with their own Python
# interpreters, so this lock only protects against concurrent access
# WITHIN one process (e.g. multiple threads in the worker writing at
# once). SQLite itself handles the cross-process safety via file locking.
_lock = threading.Lock()


def _connect() -> sqlite3.Connection:
    # timeout=10: if the other process is mid-write, wait up to 10s
    # rather than failing immediately - this is the standard SQLite
    # cross-process contention handling and is more than enough headroom
    # for how infrequently either side actually writes.
    conn = sqlite3.connect(str(DB_PATH), timeout=10)
    conn.execute(
        "CREATE TABLE IF NOT EXISTS shared_state ("
        "key TEXT PRIMARY KEY, "
        "value TEXT NOT NULL, "
        "updated_at REAL NOT NULL"
        ")"
    )
    return conn


def set_value(key: str, value: Any):
    """Stores any JSON-serializable value under key, overwriting any existing value."""
    with _lock:
        conn = _connect()
        try:
            conn.execute(
                "INSERT INTO shared_state (key, value, updated_at) VALUES (?, ?, ?) "
                "ON CONFLICT(key) DO UPDATE SET value = excluded.value, updated_at = excluded.updated_at",
                (key, json.dumps(value), time.time()),
            )
            conn.commit()
        finally:
            conn.close()


def get_value(key: str, default: Any = None) -> Any:
    """Returns the stored value for key, or default if it doesn't exist yet."""
    with _lock:
        conn = _connect()
        try:
            row = conn.execute(
                "SELECT value FROM shared_state WHERE key = ?", (key,)
            ).fetchone()
        finally:
            conn.close()
    if row is None:
        return default
    try:
        return json.loads(row[0])
    except json.JSONDecodeError:
        return default


def get_updated_at(key: str) -> Optional[float]:
    """Returns the unix timestamp of when key was last written, or None."""
    with _lock:
        conn = _connect()
        try:
            row = conn.execute(
                "SELECT updated_at FROM shared_state WHERE key = ?", (key,)
            ).fetchone()
        finally:
            conn.close()
    return row[0] if row else None


def clear_all():
    """Wipes all shared state - used when restarting the worker fresh."""
    with _lock:
        conn = _connect()
        try:
            conn.execute("DELETE FROM shared_state")
            conn.commit()
        finally:
            conn.close()
