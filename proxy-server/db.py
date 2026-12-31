from __future__ import annotations

import sqlite3
import threading
from datetime import datetime, timezone
from pathlib import Path

DB_PATH = Path("data/usage.db")
_lock = threading.Lock()

_MIGRATION_COLUMNS = (
    ("key_name", "TEXT"),
    ("cache_hit", "INTEGER NOT NULL DEFAULT 0"),
    ("reasoning_effort", "TEXT"),
    ("prompt_tokens", "INTEGER"),
    ("completion_tokens", "INTEGER"),
    ("draft_result", "TEXT"),
)


def init_db() -> None:
    DB_PATH.parent.mkdir(parents=True, exist_ok=True)
    with _lock:
        with sqlite3.connect(DB_PATH, timeout=5.0) as conn:
            conn.execute("""
                CREATE TABLE IF NOT EXISTS requests (
                    id                INTEGER PRIMARY KEY AUTOINCREMENT,
                    ts                TEXT    NOT NULL,
                    tenant            TEXT    NOT NULL,
                    key_hint          TEXT    NOT NULL,
                    model             TEXT,
                    stream            INTEGER,
                    input_chars       INTEGER,
                    output_chars      INTEGER,
                    elapsed_ms        INTEGER,
                    status            INTEGER,
                    key_name          TEXT,
                    cache_hit         INTEGER NOT NULL DEFAULT 0,
                    reasoning_effort  TEXT,
                    prompt_tokens     INTEGER,
                    completion_tokens INTEGER,
                    draft_result      TEXT
                )
            """)
            existing = {
                row[1] for row in conn.execute("PRAGMA table_info(requests)").fetchall()
            }
            for col_name, col_def in _MIGRATION_COLUMNS:
                if col_name not in existing:
                    conn.execute(f"ALTER TABLE requests ADD COLUMN {col_name} {col_def}")
            conn.commit()


def log_request(
    key_name: str,
    key: str,
    model: str,
    stream: bool,
    input_chars: int,
    output_chars: int | None,
    elapsed_ms: int,
    status: int,
    cache_hit: bool = False,
    reasoning_effort: str | None = None,
    prompt_tokens: int | None = None,
    completion_tokens: int | None = None,
    draft_result: str | None = None,
) -> None:
    key_hint = "..." + key[-8:] if len(key) >= 8 else "..." + key
    ts = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")
    with _lock:
        with sqlite3.connect(DB_PATH, timeout=5.0) as conn:
            conn.execute(
                """INSERT INTO requests
                   (ts, tenant, key_hint, model, stream, input_chars, output_chars,
                    elapsed_ms, status, key_name, cache_hit, reasoning_effort,
                    prompt_tokens, completion_tokens, draft_result)
                   VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                (
                    ts,
                    key_name,
                    key_hint,
                    model,
                    int(stream),
                    input_chars,
                    output_chars,
                    elapsed_ms,
                    status,
                    key_name,
                    int(cache_hit),
                    reasoning_effort,
                    prompt_tokens,
                    completion_tokens,
                    draft_result,
                ),
            )
            conn.commit()
