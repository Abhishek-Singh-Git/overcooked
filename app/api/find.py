"""POST /find endpoint handler (agent-search/1)."""

from __future__ import annotations

import asyncio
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
from app.search.normalize import canonicalize_url
from app.search.providers import ProviderError, search_benchmark_source, search_tavily, split_multipart_query
from app.search.ranking import SearchCandidate, rank_and_format_results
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


def _merge_search_candidates(batches: list[list[SearchCandidate]]) -> list[SearchCandidate]:
    merged: dict[str, SearchCandidate] = {}
    for batch in batches:
        for cand in batch:
            key = canonicalize_url(cand.url)
            existing = merged.get(key)
            if existing is None:
                merged[key] = cand
            else:
                best_score = max(float(existing.provider_score or 0.0), float(cand.provider_score or 0.0))
                best_snip = cand.snippet if len(cand.snippet or "") > len(existing.snippet or "") else existing.snippet
                best_date = existing.date or cand.date
                best_title = existing.title if len(existing.title or "") >= len(cand.title or "") else cand.title
                merged[key] = SearchCandidate(
                    url=existing.url if existing.url.startswith("https://") else cand.url,
                    title=best_title,
                    snippet=best_snip,
                    date=best_date,
                    provider_score=best_score,
                    source_tag=existing.source_tag,
                )
    return list(merged.values())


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
            sub_queries = split_multipart_query(body.query, max_parts=3)
            if len(sub_queries) == 1:
                candidates = await search_tavily(
                    body.query,
                    settings=settings,
                    cache=cache,
                    role=body.role,
                    max_age_days=max_age_days,
                    client=getattr(request.app.state, "tavily_client", None),
                )
            else:
                tavily_client = getattr(request.app.state, "tavily_client", None)
                sub_results = await asyncio.gather(
                    *(
                        search_tavily(
                            sq,
                            settings=settings,
                            cache=cache,
                            role=body.role,
                            max_age_days=max_age_days,
                            client=tavily_client,
                        )
                        for sq in sub_queries
                    ),
                    return_exceptions=True,
                )
                good_batches: list[list[SearchCandidate]] = []
                first_provider_err: ProviderError | None = None
                for res in sub_results:
                    if isinstance(res, list):
                        good_batches.append(res)
                    elif isinstance(res, ProviderError) and first_provider_err is None:
                        first_provider_err = res
                if not good_batches and first_provider_err is not None:
                    raise first_provider_err
                candidates = _merge_search_candidates(good_batches)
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
