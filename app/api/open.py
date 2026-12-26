"""POST /open endpoint handler (agent-search/1)."""

from __future__ import annotations

import html as html_lib
import json
import re
import time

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
from app.extraction.html import clamp_utf8_content, parse_page
from app.models.contracts import (
    MAX_OPEN_BYTES,
    OpenRequest,
    OpenResponse,
    WarningItem,
    make_error,
)
from app.storage.cache import FlameCache

router = APIRouter()


@router.post("/open")
async def open_endpoint(body: OpenRequest, request: Request) -> JSONResponse:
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
        cache.record_endpoint_result("/open", ok=False, http_status=http_status, latency_ms=latency_ms, error=exc.message)
        return JSONResponse(status_code=http_status, content=make_error(exc.code, exc.message))  # type: ignore[arg-type]
    except Exception:
        latency_ms = int((time.perf_counter() - started) * 1000)
        msg = "Unexpected internal error while opening slice."
        cache.record_endpoint_result("/open", ok=False, http_status=500, latency_ms=latency_ms, error=msg)
        return JSONResponse(status_code=500, content=make_error("internal", msg))

    parsed = parse_page(
        fetched.body,
        content_type=fetched.content_type,
        headers=fetched.headers,
        status_code=fetched.status_code,
        truncated=fetched.truncated,
    )

    match = next((sl for sl in parsed.slices if sl.slice_id == body.slice_id), None)
    has_account = bool(body.account and body.account.has_any())
    is_extracted_pdf = (
        fetched.headers.get("x-extracted-from") == "application/pdf"
        or 'name="flamesearch-extracted-from" content="application/pdf"' in fetched.body[:600]
    )
    if match is None and fetched.status_code == 200 and not has_account and not is_extracted_pdf:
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
            match = next((sl for sl in parsed.slices if sl.slice_id == body.slice_id), None)
        elif has_reply_api_hint(parsed, fetched.body, target_url):
            parsed = await resolve_dynamic_page(
                body.url,
                fetched,
                parsed,
                settings=settings,
                browser_fetcher=fetch_with_browser_if_available,
                allow_browser=False,
            )
            match = next((sl for sl in parsed.slices if sl.slice_id == body.slice_id), None)

    if match is None:
        latency_ms = int((time.perf_counter() - started) * 1000)
        msg = "No such slice."
        cache.record_endpoint_result("/open", ok=False, http_status=404, latency_ms=latency_ms, error=msg)
        return JSONResponse(status_code=404, content=make_error("not_found", msg))

    warnings = list(parsed.warnings)
    pdf_warn = fetched.headers.get("x-pdf-warning")
    if not pdf_warn and is_extracted_pdf:
        m = re.search(r'<meta\s+name="flamesearch-pdf-warning"\s+content="([^"]+)"', fetched.body[:1500])
        if m:
            pdf_warn = html_lib.unescape(m.group(1))
    if pdf_warn and not any(w.code == "partial" for w in warnings):
        warnings.append(WarningItem(code="partial", detail=pdf_warn[:300]))
    content = match.content

    # Reserve generous headroom for JSON envelope & warning serialization inside 256 KiB cap.
    envelope_reserve = 2048
    max_content_bytes = MAX_OPEN_BYTES - envelope_reserve
    content, was_clamped = clamp_utf8_content(content, max_content_bytes)
    if was_clamped and not any(w.code == "partial" for w in warnings):
        warnings.append(WarningItem(code="partial", detail="Content truncated to fit 256 KiB response limit."))

    resp_obj = OpenResponse(
        slice_id=match.slice_id,
        kind=match.kind,
        content=content,
        date=parsed.date,
        warnings=warnings,
    )
    payload = resp_obj.model_dump()

    # Final safety byte-length check after JSON escaping (e.g. quotes/newlines/unicode).
    while len(json.dumps(payload, ensure_ascii=False).encode("utf-8")) > MAX_OPEN_BYTES and payload["content"]:
        shrink_to = int(len(payload["content"]) * 0.85)
        payload["content"] = payload["content"][:shrink_to].rstrip()
        if not any(w["code"] == "partial" for w in payload["warnings"]):
            payload["warnings"].append({"code": "partial", "detail": "Content truncated to fit 256 KiB response limit."})

    latency_ms = int((time.perf_counter() - started) * 1000)
    cache.record_endpoint_result("/open", ok=True, http_status=200, latency_ms=latency_ms)
    return JSONResponse(status_code=200, content=payload)
