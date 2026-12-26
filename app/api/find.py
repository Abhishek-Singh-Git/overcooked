"""POST /find endpoint handler (agent-search/1)."""

from __future__ import annotations

import json
import time
from typing import Any

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse

from app.config import Settings
from app.models.contracts import (
    MAX_FIND_BYTES,
    FindRequest,
    FindResponse,
    make_error,
)
from app.search.providers import ProviderError, search_benchmark_source, search_tavily
from app.search.ranking import rank_and_format_results
from app.storage.cache import FlameCache

router = APIRouter()


def _enforce_find_byte_limit(payload: dict[str, Any]) -> dict[str, Any]:
    results = list(payload.get("results", []))
    while results:
        encoded = json.dumps({"results": results}, ensure_ascii=False).encode("utf-8")
        if len(encoded) <= MAX_FIND_BYTES:
            return {"results": results}
        results.pop()
    return {"results": []}


@router.post("/find")
async def find_endpoint(body: FindRequest, request: Request) -> JSONResponse:
    started = time.perf_counter()
    settings: Settings = request.app.state.settings
    cache: FlameCache = request.app.state.cache

    max_age_days = body.freshness.max_age_days if body.freshness else None
    source_url = body.source.search_url.strip() if (body.source and body.source.search_url) else None
    has_account = bool(body.account and body.account.has_any())

    cache_key = cache.build_find_key(body.query, body.role, max_age_days, source_url)
    ttl = settings.fresh_find_cache_ttl_seconds if max_age_days is not None else settings.find_cache_ttl_seconds

    if not has_account:
        cached = cache.get_find(cache_key, ttl)
        if cached is not None:
            safe_cached = _enforce_find_byte_limit(cached)
            latency_ms = int((time.perf_counter() - started) * 1000)
            cache.record_endpoint_result("/find", ok=True, http_status=200, latency_ms=latency_ms)
            return JSONResponse(status_code=200, content=safe_cached)

    try:
        if source_url:
            candidates = await search_benchmark_source(
                source_url,
                body.query,
                settings=settings,
                cache=cache,
                account=body.account,
            )
        else:
            candidates = await search_tavily(
                body.query,
                settings=settings,
                cache=cache,
                role=body.role,
                max_age_days=max_age_days,
                client=getattr(request.app.state, "tavily_client", None),
            )
    except ProviderError as exc:
        latency_ms = int((time.perf_counter() - started) * 1000)
        http_status = 403 if exc.code == "blocked" else 404 if exc.code == "not_found" else 502
        cache.record_endpoint_result("/find", ok=False, http_status=http_status, latency_ms=latency_ms, error=exc.message)
        return JSONResponse(status_code=http_status, content=make_error(exc.code, exc.message))  # type: ignore[arg-type]
    except Exception:
        latency_ms = int((time.perf_counter() - started) * 1000)
        msg = "Unexpected internal error while executing search."
        cache.record_endpoint_result("/find", ok=False, http_status=500, latency_ms=latency_ms, error=msg)
        return JSONResponse(status_code=500, content=make_error("internal", msg))

    ranked = rank_and_format_results(
        candidates,
        query=body.query,
        role=body.role,
        max_age_days=max_age_days,
    )
    response_obj = FindResponse(results=ranked)
    payload = _enforce_find_byte_limit(response_obj.model_dump())

    if not has_account and payload["results"]:
        cache.set_find(cache_key, payload, max_age_days)

    latency_ms = int((time.perf_counter() - started) * 1000)
    cache.record_endpoint_result("/find", ok=True, http_status=200, latency_ms=latency_ms)
    return JSONResponse(status_code=200, content=payload)
