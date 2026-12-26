from __future__ import annotations

import asyncio
import hashlib
import json
import sqlite3
import threading
import time
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path

from config import CacheConfig

_TRANSPORT_KEYS = frozenset({"stream", "stream_options"})


@dataclass
class CacheEntry:
    cache_key: str
    model_id: str
    upstream_model: str
    reasoning_effort: str | None
    content: str
    reasoning_content: str
    finish_reason: str
    usage: dict | None
    created_at: str
    last_hit_at: str
    hit_count: int


def compute_cache_key(upstream_body: dict) -> str:
    """Compute a deterministic SHA-256 over the full post-injection request body."""
    normalized = {k: v for k, v in upstream_body.items() if k not in _TRANSPORT_KEYS}
    canonical = json.dumps(
        normalized,
        sort_keys=True,
        ensure_ascii=False,
        separators=(",", ":"),
    )
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def _now_str() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")


def _parse_ts(ts: str) -> datetime:
    return datetime.strptime(ts, "%Y-%m-%d %H:%M:%S").replace(tzinfo=timezone.utc)


class ResponseCache:
    """SQLite-backed exact-match cache with TTL, LRU pruning, and async singleflight."""

    def __init__(self, config: CacheConfig):
        self.config = config
        self._db_path = Path(config.db_path)
        self._lock = threading.Lock()
        self._inflight: dict[str, tuple[asyncio.Lock, int]] = {}
        self._inflight_guard = threading.Lock()
        self._last_returned: dict[tuple[str, str], float] = {}
        self._recent_guard = threading.Lock()
        if self.config.enabled:
            self.init_db()

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self._db_path, timeout=5.0)
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA synchronous=NORMAL")
        conn.execute("PRAGMA busy_timeout=5000")
        return conn

    def init_db(self) -> None:
        self._db_path.parent.mkdir(parents=True, exist_ok=True)
        with self._lock:
            with self._connect() as conn:
                conn.execute("""
                    CREATE TABLE IF NOT EXISTS responses (
                        cache_key         TEXT PRIMARY KEY,
                        model_id          TEXT NOT NULL,
                        upstream_model    TEXT NOT NULL,
                        reasoning_effort  TEXT,
                        content           TEXT NOT NULL,
                        reasoning_content TEXT NOT NULL DEFAULT '',
                        finish_reason     TEXT NOT NULL,
                        usage_json        TEXT,
                        created_at        TEXT NOT NULL,
                        last_hit_at       TEXT NOT NULL,
                        hit_count         INTEGER NOT NULL DEFAULT 0
                    )
                """)
                conn.execute(
                    "CREATE INDEX IF NOT EXISTS idx_responses_last_hit ON responses(last_hit_at)"
                )
                conn.commit()

    def get(self, cache_key: str) -> CacheEntry | None:
        if not self.config.enabled:
            return None
        now = datetime.now(timezone.utc)
        now_s = now.strftime("%Y-%m-%d %H:%M:%S")
        with self._lock:
            with self._connect() as conn:
                row = conn.execute(
                    """SELECT cache_key, model_id, upstream_model, reasoning_effort,
                              content, reasoning_content, finish_reason, usage_json,
                              created_at, last_hit_at, hit_count
                       FROM responses WHERE cache_key = ?""",
                    (cache_key,),
                ).fetchone()
                if row is None:
                    return None
                if self.config.ttl_seconds > 0:
                    created = _parse_ts(row[8])
                    if now - created > timedelta(seconds=self.config.ttl_seconds):
                        conn.execute("DELETE FROM responses WHERE cache_key = ?", (cache_key,))
                        conn.commit()
                        return None
                new_hits = int(row[10]) + 1
                conn.execute(
                    "UPDATE responses SET hit_count = ?, last_hit_at = ? WHERE cache_key = ?",
                    (new_hits, now_s, cache_key),
                )
                conn.commit()
                usage = json.loads(row[7]) if row[7] else None
                return CacheEntry(
                    cache_key=row[0],
                    model_id=row[1],
                    upstream_model=row[2],
                    reasoning_effort=row[3],
                    content=row[4],
                    reasoning_content=row[5],
                    finish_reason=row[6],
                    usage=usage,
                    created_at=row[8],
                    last_hit_at=now_s,
                    hit_count=new_hits,
                )

    def put(
        self,
        cache_key: str,
        model_id: str,
        upstream_model: str,
        reasoning_effort: str | None,
        content: str,
        reasoning_content: str,
        finish_reason: str,
        usage: dict | None = None,
    ) -> None:
        if not self.config.enabled:
            return
        if finish_reason != "stop" or not content:
            return
        now_s = _now_str()
        usage_json = json.dumps(usage, ensure_ascii=False) if usage is not None else None
        with self._lock:
            with self._connect() as conn:
                conn.execute(
                    """INSERT INTO responses
                       (cache_key, model_id, upstream_model, reasoning_effort,
                        content, reasoning_content, finish_reason, usage_json,
                        created_at, last_hit_at, hit_count)
                       VALUES (?,?,?,?,?,?,?,?,?,?,0)
                       ON CONFLICT(cache_key) DO UPDATE SET
                        model_id=excluded.model_id,
                        upstream_model=excluded.upstream_model,
                        reasoning_effort=excluded.reasoning_effort,
                        content=excluded.content,
                        reasoning_content=excluded.reasoning_content,
                        finish_reason=excluded.finish_reason,
                        usage_json=excluded.usage_json,
                        created_at=excluded.created_at,
                        last_hit_at=excluded.last_hit_at,
                        hit_count=0""",
                    (
                        cache_key,
                        model_id,
                        upstream_model,
                        reasoning_effort,
                        content,
                        reasoning_content or "",
                        finish_reason,
                        usage_json,
                        now_s,
                        now_s,
                    ),
                )
                if self.config.max_entries > 0:
                    count = conn.execute("SELECT COUNT(*) FROM responses").fetchone()[0]
                    excess = count - self.config.max_entries
                    if excess > 0:
                        conn.execute(
                            """DELETE FROM responses WHERE cache_key IN (
                                   SELECT cache_key FROM responses
                                   ORDER BY last_hit_at ASC, rowid ASC
                                   LIMIT ?
                               )""",
                            (excess,),
                        )
                conn.commit()

    def _prune_recent_locked(self, now: float, window: int) -> None:
        expired = [k for k, ts in self._last_returned.items() if now - ts > window]
        for k in expired:
            self._last_returned.pop(k, None)

    def should_force_refresh(self, client_ip: str | None, cache_key: str) -> bool:
        """Return True if the same client IP received a response for cache_key within the window."""
        window = self.config.force_refresh_window_seconds
        if not self.config.enabled or window <= 0 or not client_ip:
            return False
        now = time.monotonic()
        with self._recent_guard:
            self._prune_recent_locked(now, window)
            last = self._last_returned.get((client_ip, cache_key))
            return last is not None and (now - last) <= window

    def record_response(self, client_ip: str | None, cache_key: str) -> None:
        """Record when a response for (client_ip, cache_key) finished returning."""
        window = self.config.force_refresh_window_seconds
        if not self.config.enabled or window <= 0 or not client_ip:
            return
        now = time.monotonic()
        with self._recent_guard:
            self._prune_recent_locked(now, window)
            self._last_returned[(client_ip, cache_key)] = now

    @asynccontextmanager
    async def singleflight(self, cache_key: str):
        with self._inflight_guard:
            lock, waiters = self._inflight.get(cache_key, (asyncio.Lock(), 0))
            self._inflight[cache_key] = (lock, waiters + 1)
        try:
            async with lock:
                yield
        finally:
            with self._inflight_guard:
                current_lock, waiters = self._inflight[cache_key]
                if waiters <= 1:
                    self._inflight.pop(cache_key, None)
                else:
                    self._inflight[cache_key] = (current_lock, waiters - 1)
