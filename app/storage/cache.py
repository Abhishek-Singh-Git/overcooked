"""Lightweight SQLite cache for search results, extracted pages, and Tavily credit stats."""

from __future__ import annotations

import hashlib
import json
import sqlite3
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any


@dataclass
class CachedPage:
    url: str
    final_url: str
    status_code: int
    content_type: str
    body: str
    headers_json: str
    fetched_at: float


class FlameCache:
    """Thread-safe SQLite cache that conserves Tavily credits and respects freshness."""

    def __init__(self, db_path: Path) -> None:
        self._db_path = db_path
        self._lock = threading.Lock()
        self._db_path.parent.mkdir(parents=True, exist_ok=True)
        self._init_db()

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(str(self._db_path), timeout=10.0)
        conn.row_factory = sqlite3.Row
        return conn

    def _init_db(self) -> None:
        with self._lock, self._connect() as conn:
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS find_cache (
                    cache_key TEXT PRIMARY KEY,
                    payload_json TEXT NOT NULL,
                    created_at REAL NOT NULL,
                    max_age_days INTEGER
                );
                CREATE TABLE IF NOT EXISTS page_cache (
                    url_key TEXT PRIMARY KEY,
                    url TEXT NOT NULL,
                    final_url TEXT NOT NULL,
                    status_code INTEGER NOT NULL,
                    content_type TEXT NOT NULL,
                    body TEXT NOT NULL,
                    headers_json TEXT NOT NULL,
                    fetched_at REAL NOT NULL
                );
                CREATE TABLE IF NOT EXISTS usage_counters (
                    metric TEXT PRIMARY KEY,
                    value INTEGER NOT NULL DEFAULT 0,
                    updated_at REAL NOT NULL
                );
                CREATE TABLE IF NOT EXISTS endpoint_stats (
                    endpoint TEXT PRIMARY KEY,
                    last_status TEXT,
                    last_http_status INTEGER,
                    last_latency_ms INTEGER,
                    last_error TEXT,
                    last_tested_at REAL,
                    total_calls INTEGER NOT NULL DEFAULT 0
                );
                """
            )
            conn.commit()

    @staticmethod
    def build_find_key(
        query: str,
        role: str | None,
        max_age_days: int | None,
        source_search_url: str | None,
    ) -> str:
        canonical = json.dumps(
            {
                "q": " ".join(query.lower().split()),
                "r": " ".join(role.lower().split()) if role else None,
                "f": max_age_days,
                "s": source_search_url.strip() if source_search_url else None,
            },
            sort_keys=True,
        )
        return hashlib.sha256(canonical.encode("utf-8")).hexdigest()

    @staticmethod
    def build_url_key(url: str) -> str:
        # HTTP requests never send URL fragments; share cached responses across #section links.
        return hashlib.sha256(url.strip().split("#", 1)[0].encode("utf-8")).hexdigest()

    def get_find(self, key: str, max_ttl_seconds: int) -> dict[str, Any] | None:
        if max_ttl_seconds <= 0:
            return None
        with self._lock, self._connect() as conn:
            row = conn.execute(
                "SELECT payload_json, created_at FROM find_cache WHERE cache_key = ?",
                (key,),
            ).fetchone()
        if not row:
            return None
        if (time.time() - float(row["created_at"])) > max_ttl_seconds:
            return None
        try:
            data = json.loads(row["payload_json"])
        except json.JSONDecodeError:
            return None
        self.increment_counter("find_cache_hits")
        return data

    def set_find(self, key: str, payload: dict[str, Any], max_age_days: int | None) -> None:
        now = time.time()
        raw = json.dumps(payload, ensure_ascii=False)
        with self._lock, self._connect() as conn:
            conn.execute(
                """
                INSERT INTO find_cache (cache_key, payload_json, created_at, max_age_days)
                VALUES (?, ?, ?, ?)
                ON CONFLICT(cache_key) DO UPDATE SET
                    payload_json = excluded.payload_json,
                    created_at = excluded.created_at,
                    max_age_days = excluded.max_age_days
                """,
                (key, raw, now, max_age_days),
            )
            conn.commit()

    def get_page(self, url: str, max_ttl_seconds: int) -> CachedPage | None:
        if max_ttl_seconds <= 0:
            return None
        key = self.build_url_key(url)
        with self._lock, self._connect() as conn:
            row = conn.execute(
                """
                SELECT url, final_url, status_code, content_type, body, headers_json, fetched_at
                FROM page_cache WHERE url_key = ?
                """,
                (key,),
            ).fetchone()
        if not row:
            return None
        if (time.time() - float(row["fetched_at"])) > max_ttl_seconds:
            return None
        self.increment_counter("page_cache_hits")
        return CachedPage(
            url=row["url"],
            final_url=row["final_url"],
            status_code=int(row["status_code"]),
            content_type=row["content_type"],
            body=row["body"],
            headers_json=row["headers_json"],
            fetched_at=float(row["fetched_at"]),
        )

    def set_page(
        self,
        url: str,
        final_url: str,
        status_code: int,
        content_type: str,
        body: str,
        headers: dict[str, str],
    ) -> None:
        key = self.build_url_key(url)
        now = time.time()
        # Never persist auth/cookie headers in cache.
        safe_headers = {
            k.lower(): v
            for k, v in headers.items()
            if k.lower() in {"content-type", "last-modified", "date", "etag", "x-robots-tag"}
        }
        headers_json = json.dumps(safe_headers)
        with self._lock, self._connect() as conn:
            conn.execute(
                """
                INSERT INTO page_cache (url_key, url, final_url, status_code, content_type, body, headers_json, fetched_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(url_key) DO UPDATE SET
                    final_url = excluded.final_url,
                    status_code = excluded.status_code,
                    content_type = excluded.content_type,
                    body = excluded.body,
                    headers_json = excluded.headers_json,
                    fetched_at = excluded.fetched_at
                """,
                (key, url, final_url, status_code, content_type, body, headers_json, now),
            )
            conn.commit()

    def increment_counter(self, metric: str, amount: int = 1) -> None:
        now = time.time()
        with self._lock, self._connect() as conn:
            conn.execute(
                """
                INSERT INTO usage_counters (metric, value, updated_at)
                VALUES (?, ?, ?)
                ON CONFLICT(metric) DO UPDATE SET
                    value = value + excluded.value,
                    updated_at = excluded.updated_at
                """,
                (metric, amount, now),
            )
            conn.commit()

    def record_endpoint_result(
        self,
        endpoint: str,
        *,
        ok: bool,
        http_status: int,
        latency_ms: int,
        error: str | None = None,
    ) -> None:
        now = time.time()
        status_label = "ok" if ok else "error"
        with self._lock, self._connect() as conn:
            conn.execute(
                """
                INSERT INTO endpoint_stats (endpoint, last_status, last_http_status, last_latency_ms, last_error, last_tested_at, total_calls)
                VALUES (?, ?, ?, ?, ?, ?, 1)
                ON CONFLICT(endpoint) DO UPDATE SET
                    last_status = excluded.last_status,
                    last_http_status = excluded.last_http_status,
                    last_latency_ms = excluded.last_latency_ms,
                    last_error = excluded.last_error,
                    last_tested_at = excluded.last_tested_at,
                    total_calls = total_calls + 1
                """,
                (endpoint, status_label, http_status, latency_ms, error[:300] if error else None, now),
            )
            conn.commit()

    def get_metrics(self) -> dict[str, Any]:
        with self._lock, self._connect() as conn:
            counters = {
                row["metric"]: int(row["value"])
                for row in conn.execute("SELECT metric, value FROM usage_counters").fetchall()
            }
            find_entries = int(conn.execute("SELECT COUNT(*) FROM find_cache").fetchone()[0])
            page_entries = int(conn.execute("SELECT COUNT(*) FROM page_cache").fetchone()[0])
            endpoints = {}
            for row in conn.execute("SELECT * FROM endpoint_stats").fetchall():
                endpoints[row["endpoint"]] = {
                    "status": row["last_status"],
                    "http_status": row["last_http_status"],
                    "latency_ms": row["last_latency_ms"],
                    "error": row["last_error"],
                    "last_tested_at": row["last_tested_at"],
                    "total_calls": int(row["total_calls"]),
                }
        return {
            "tavily_calls": counters.get("tavily_calls", 0),
            "tavily_credits_estimated": counters.get("tavily_credits_estimated", 0),
            "tavily_errors": counters.get("tavily_errors", 0),
            "source_search_calls": counters.get("source_search_calls", 0),
            "find_cache_hits": counters.get("find_cache_hits", 0),
            "page_cache_hits": counters.get("page_cache_hits", 0),
            "find_cache_entries": find_entries,
            "page_cache_entries": page_entries,
            "endpoints": endpoints,
        }

    def clear_all(self) -> None:
        with self._lock, self._connect() as conn:
            conn.execute("DELETE FROM find_cache")
            conn.execute("DELETE FROM page_cache")
            conn.commit()
