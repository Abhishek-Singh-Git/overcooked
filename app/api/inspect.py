"""POST /inspect endpoint handler (agent-search/1)."""

from __future__ import annotations

import html as html_lib
import json
import re
import time
from typing import Any

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse

from app.config import Settings
from app.extraction.browser import (
    fetch_with_browser_if_available,
    has_reply_api_hint,
    looks_like_thin_or_js_shell,
    resolve_dynamic_page,
)
from app.extraction.fetch import FetchError, fetch_url
from app.extraction.html import API_OUTLINE_LIMIT, parse_page, rank_slices_for_query
from app.models.contracts import (
    MAX_INSPECT_BYTES,
    InspectRequest,
    InspectResponse,
    OutlineSlice,
    WarningItem,
    make_error,
)
from app.storage.cache import FlameCache

router = APIRouter()


def _enforce_inspect_byte_limit(outline: list[dict[str, Any]], warnings: list[dict[str, Any]]) -> dict[str, Any]:
    items = list(outline)
    warns = list(warnings)
    while True:
        candidate = {"outline": items, "warnings": warns}
        if len(json.dumps(candidate, ensure_ascii=False).encode("utf-8")) <= MAX_INSPECT_BYTES:
            return candidate
        if items:
            items.pop()
            if not any(w.get("code") == "partial" for w in warns):
                warns.append({"code": "partial", "detail": "Outline trimmed to fit 64 KiB response limit."})
        else:
            return {"outline": [], "warnings": warns[:3]}


@router.post("/inspect")
async def inspect_endpoint(body: InspectRequest, request: Request) -> JSONResponse:
    started = time.perf_counter()
    settings: Settings = request.app.state.settings
    cache: FlameCache = request.app.state.cache

    try:
        fetched = await fetch_url(
            body.url,
            settings=settings,
            cache=cache,
            account=body.account,
        )
    except FetchError as exc:
        latency_ms = int((time.perf_counter() - started) * 1000)
        http_status = 403 if exc.code == "blocked" else 404 if exc.code == "not_found" else 502
        cache.record_endpoint_result("/inspect", ok=False, http_status=http_status, latency_ms=latency_ms, error=exc.message)
        return JSONResponse(status_code=http_status, content=make_error(exc.code, exc.message))  # type: ignore[arg-type]
    except Exception:
        latency_ms = int((time.perf_counter() - started) * 1000)
        msg = "Unexpected internal error while inspecting URL."
        cache.record_endpoint_result("/inspect", ok=False, http_status=500, latency_ms=latency_ms, error=msg)
        return JSONResponse(status_code=500, content=make_error("internal", msg))

    parsed = parse_page(
        fetched.body,
        content_type=fetched.content_type,
        headers=fetched.headers,
        status_code=fetched.status_code,
        truncated=fetched.truncated,
    )

    # Optional JS rendering (thin JS shells only) or fast HTTPX reply-API probe for hybrid pages without account auth.
    has_account = bool(body.account and body.account.has_any())
    is_extracted_pdf = (
        fetched.headers.get("x-extracted-from") == "application/pdf"
        or 'name="flamesearch-extracted-from" content="application/pdf"' in fetched.body[:600]
    )
    if fetched.status_code == 200 and not has_account and not is_extracted_pdf:
        target_url = fetched.final_url or body.url
        if looks_like_thin_or_js_shell(parsed, fetched.body, target_url):
            parsed = await resolve_dynamic_page(
                body.url,
                fetched,
                parsed,
                settings=settings,
                browser_fetcher=fetch_with_browser_if_available,
                allow_browser=True,
            )
        elif has_reply_api_hint(parsed, fetched.body, target_url):
            parsed = await resolve_dynamic_page(
                body.url,
                fetched,
                parsed,
                settings=settings,
                browser_fetcher=fetch_with_browser_if_available,
                allow_browser=False,
            )

    ordered = rank_slices_for_query(parsed.slices, body.query, limit=API_OUTLINE_LIMIT)
    outline = [
        OutlineSlice(
            slice_id=sl.slice_id,
            kind=sl.kind,
            title=sl.title[:90],
            tokens=max(0, sl.tokens),
        )
        for sl in ordered
    ]

    warnings = list(parsed.warnings)
    pdf_warn = fetched.headers.get("x-pdf-warning")
    if not pdf_warn and is_extracted_pdf:
        m = re.search(r'<meta\s+name="flamesearch-pdf-warning"\s+content="([^"]+)"', fetched.body[:1500])
        if m:
            pdf_warn = html_lib.unescape(m.group(1))
    if pdf_warn and not any(w.code == "partial" for w in warnings):
        warnings.append(WarningItem(code="partial", detail=pdf_warn[:300]))
    if not outline and not warnings:
        warnings.append(WarningItem(code="other", detail="No readable sections, tables, or charts were extracted from this page."))

    resp_obj = InspectResponse(outline=outline, warnings=warnings)
    dumped = resp_obj.model_dump()
    payload = _enforce_inspect_byte_limit(dumped["outline"], dumped["warnings"])

    latency_ms = int((time.perf_counter() - started) * 1000)
    cache.record_endpoint_result("/inspect", ok=True, http_status=200, latency_ms=latency_ms)
    return JSONResponse(status_code=200, content=payload)
