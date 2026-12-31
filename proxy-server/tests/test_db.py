"""Tests for SQLite usage logging and schema migration."""
from __future__ import annotations

import sqlite3

import db


def test_init_migrates_legacy_schema(tmp_path, monkeypatch):
    db_file = tmp_path / "usage.db"
    with sqlite3.connect(db_file) as conn:
        conn.execute("""
            CREATE TABLE requests (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                ts TEXT NOT NULL,
                tenant TEXT NOT NULL,
                key_hint TEXT NOT NULL,
                model TEXT,
                stream INTEGER,
                input_chars INTEGER,
                output_chars INTEGER,
                elapsed_ms INTEGER,
                status INTEGER
            )
        """)
        conn.execute(
            "INSERT INTO requests (ts, tenant, key_hint, model, stream, input_chars, output_chars, elapsed_ms, status) "
            "VALUES ('2026-01-01 00:00:00', 'legacy', '...12345678', 'old-model', 0, 10, 5, 100, 200)"
        )
        conn.commit()

    monkeypatch.setattr(db, "DB_PATH", db_file)
    db.init_db()
    db.log_request(
        key_name="paratranz-main",
        key="sk-secret-abcdef12",
        model="qwen4-max",
        stream=True,
        input_chars=20,
        output_chars=12,
        elapsed_ms=350,
        status=200,
        cache_hit=True,
        reasoning_effort="low",
        prompt_tokens=100,
        completion_tokens=20,
    )

    with sqlite3.connect(db_file) as conn:
        assert conn.execute("SELECT draft_result FROM requests").fetchall() == [(None,), (None,)]
        rows = conn.execute(
            "SELECT tenant, key_name, key_hint, model, cache_hit, reasoning_effort, prompt_tokens, completion_tokens FROM requests ORDER BY id"
        ).fetchall()
    assert len(rows) == 2
    assert rows[0][0] == "legacy"
    assert rows[1] == ("paratranz-main", "paratranz-main", "...abcdef12", "qwen4-max", 1, "low", 100, 20)
