"""Application configuration loaded from environment and .env."""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path

from dotenv import load_dotenv

PROJECT_ROOT = Path(__file__).resolve().parent.parent
load_dotenv(PROJECT_ROOT / ".env", override=False)


def _int_env(name: str, default: int, minimum: int = 1) -> int:
    raw = os.getenv(name, "").strip()
    if not raw:
        return default
    try:
        value = int(raw)
    except ValueError:
        return default
    return max(minimum, value)


def _bool_env(name: str, default: bool = False) -> bool:
    raw = os.getenv(name, "").strip().lower()
    if not raw:
        return default
    return raw in {"1", "true", "yes", "on"}


@dataclass(frozen=True)
class Settings:
    tavily_api_key: str
    tavily_base_url: str
    tavily_search_depth: str
    tavily_timeout_seconds: float
    fetch_timeout_seconds: float
    max_fetch_bytes: int
    max_redirects: int
    cache_db_path: Path
    find_cache_ttl_seconds: int
    fresh_find_cache_ttl_seconds: int
    page_cache_ttl_seconds: int
    allow_private_hosts: bool
    user_agent: str
    default_port: int
    tavily_auto_advanced: bool = False
    tavily_max_results: int = 12

    @property
    def has_tavily_key(self) -> bool:
        return bool(self.tavily_api_key)


def load_settings() -> Settings:
    depth = os.getenv("TAVILY_SEARCH_DEPTH", "basic").strip().lower()
    if depth not in {"basic", "advanced"}:
        depth = "basic"

    cache_raw = os.getenv("FLAMESEARCH_CACHE_DB", "").strip()
    cache_path = Path(cache_raw) if cache_raw else PROJECT_ROOT / ".flamesearch_cache.sqlite"
    tavily_max_results = min(20, _int_env("TAVILY_MAX_RESULTS", 12, minimum=1))

    return Settings(
        tavily_api_key=os.getenv("TAVILY_API_KEY", "").strip(),
        tavily_base_url=os.getenv("TAVILY_BASE_URL", "https://api.tavily.com").rstrip("/"),
        tavily_search_depth=depth,
        tavily_timeout_seconds=float(_int_env("TAVILY_TIMEOUT_SECONDS", 14, minimum=1)),
        fetch_timeout_seconds=float(_int_env("FLAMESEARCH_FETCH_TIMEOUT_SECONDS", 14, minimum=1)),
        max_fetch_bytes=_int_env("FLAMESEARCH_MAX_FETCH_BYTES", 12 * 1024 * 1024, minimum=65536),
        max_redirects=_int_env("FLAMESEARCH_MAX_REDIRECTS", 5, minimum=0),
        cache_db_path=cache_path,
        find_cache_ttl_seconds=_int_env("FLAMESEARCH_FIND_CACHE_TTL", 60 * 60 * 24, minimum=0),
        fresh_find_cache_ttl_seconds=_int_env("FLAMESEARCH_FRESH_CACHE_TTL", 60 * 30, minimum=0),
        page_cache_ttl_seconds=_int_env("FLAMESEARCH_PAGE_CACHE_TTL", 60 * 60 * 6, minimum=0),
        allow_private_hosts=_bool_env("FLAMESEARCH_ALLOW_PRIVATE_HOSTS", False),
        user_agent=os.getenv(
            "FLAMESEARCH_USER_AGENT",
            "FLAMESEARCH/1.0 (+https://hack.produck.dev/flame/benchmark)",
        ),
        default_port=_int_env("PORT", 8787, minimum=1),
        tavily_auto_advanced=_bool_env("TAVILY_AUTO_ADVANCED", False),
        tavily_max_results=tavily_max_results,
    )
