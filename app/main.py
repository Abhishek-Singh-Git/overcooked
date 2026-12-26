"""FastAPI application factory and server wiring for FLAMESEARCH."""

from __future__ import annotations

from pathlib import Path
from typing import Any
import json
import os
import time

from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse
from fastapi.staticfiles import StaticFiles

from app.api.find import router as find_router
from app.api.inspect import router as inspect_router
from app.api.open import router as open_router
from app.config import PROJECT_ROOT, Settings, load_settings
from app.extraction.browser import get_browser_status
from app.models.contracts import CONTRACT_VERSION, make_error
from app.storage.cache import FlameCache

FRONTEND_DIST = PROJECT_ROOT / "frontend" / "dist"


def create_app(settings: Settings | None = None, *, tavily_client: Any = None) -> FastAPI:
    cfg = settings or load_settings()
    cache = FlameCache(cfg.cache_db_path)

    app = FastAPI(
        title="FLAMESEARCH",
        description="Hack the Flame 2.0 evidence search engine implementing agent-search/1",
        version="1.0.0",
        redirect_slashes=False,
    )
    app.state.settings = cfg
    app.state.cache = cache
    app.state.tavily_client = tavily_client

    app.add_middleware(
        CORSMiddleware,
        allow_origins=["http://127.0.0.1:5173", "http://localhost:5173", "http://127.0.0.1:8787", "http://localhost:8787"],
        allow_methods=["GET", "POST"],
        allow_headers=["Content-Type"],
    )

    @app.exception_handler(RequestValidationError)
    async def validation_error_handler(_: Request, exc: RequestValidationError) -> JSONResponse:
        msgs = []
        for err in exc.errors():
            loc = ".".join(str(p) for p in err.get("loc", []) if p != "body")
            msg = err.get("msg", "Invalid field")
            msgs.append(f"{loc}: {msg}" if loc else msg)
        summary = "; ".join(msgs)[:450] or "Invalid request payload."
        return JSONResponse(status_code=400, content=make_error("unsupported", summary))

    @app.exception_handler(Exception)
    async def unhandled_exception_handler(_: Request, __: Exception) -> JSONResponse:
        return JSONResponse(status_code=500, content=make_error("internal", "Internal server error."))

    # Required agent-search/1 endpoints (no redirects)
    trace_path = os.getenv("FLAMESEARCH_TRACE_PATH", "").strip()
    if trace_path:
        @app.middleware("http")
        async def trace_middleware(request: Request, call_next: Any) -> Any:
            if request.url.path not in {"/find", "/inspect", "/open"}:
                return await call_next(request)
            t0 = time.perf_counter()
            raw_req = await request.body()
            safe_req: dict[str, Any] = {}
            try:
                parsed_req = json.loads(raw_req.decode("utf-8", errors="replace"))
                if isinstance(parsed_req, dict):
                    # Strictly omit account credentials — record boolean only.
                    for k in ("query", "role", "freshness", "url", "slice_id"):
                        if k in parsed_req:
                            safe_req[k] = parsed_req[k]
                    if "source" in parsed_req and isinstance(parsed_req["source"], dict):
                        safe_req["source_search_url"] = parsed_req["source"].get("search_url")
                    safe_req["has_account"] = bool(parsed_req.get("account"))
            except json.JSONDecodeError:
                pass
            response = await call_next(request)
            ms = int((time.perf_counter() - t0) * 1000)
            body_bytes = getattr(response, "body", b"") or b""
            safe_resp: dict[str, Any] = {"bytes": len(body_bytes)}
            try:
                parsed_resp = json.loads(body_bytes.decode("utf-8", errors="replace"))
                if isinstance(parsed_resp, dict):
                    if "error" in parsed_resp:
                        safe_resp["error"] = parsed_resp["error"]
                    elif request.url.path == "/find":
                        safe_resp["results"] = [
                            {"url": r.get("url"), "date": r.get("date"), "trust": r.get("trust")}
                            for r in (parsed_resp.get("results") or [])[:5]
                        ]
                    elif request.url.path == "/inspect":
                        safe_resp["warnings"] = parsed_resp.get("warnings")
                        safe_resp["outline_len"] = len(parsed_resp.get("outline") or [])
                        safe_resp["top4"] = [
                            {"id": s.get("slice_id"), "k": s.get("kind"), "tok": s.get("tokens"), "t": (s.get("title") or "")[:60]}
                            for s in (parsed_resp.get("outline") or [])[:4]
                        ]
                    elif request.url.path == "/open":
                        safe_resp["warnings"] = parsed_resp.get("warnings")
                        safe_resp["kind"] = parsed_resp.get("kind")
                        safe_resp["date"] = parsed_resp.get("date")
                        content = parsed_resp.get("content") or ""
                        safe_resp["content_len"] = len(content)
                        safe_resp["content_head"] = content[:200]
            except json.JSONDecodeError:
                pass
            rec = {
                "path": request.url.path,
                "status": response.status_code,
                "ms": ms,
                "req": safe_req,
                "resp": safe_resp,
            }
            try:
                Path(trace_path).parent.mkdir(parents=True, exist_ok=True)
                with open(trace_path, "a", encoding="utf-8") as tf:
                    tf.write(json.dumps(rec, ensure_ascii=False) + "\n")
            except OSError:
                pass
            return response

    app.include_router(find_router)
    app.include_router(inspect_router)
    app.include_router(open_router)

    @app.get("/health")
    async def health() -> dict[str, Any]:
        return {
            "status": "online",
            "engine": "FLAMESEARCH",
            "contract": CONTRACT_VERSION,
        }

    @app.get("/api/status")
    async def api_status() -> dict[str, Any]:
        browser = get_browser_status()
        metrics = cache.get_metrics()
        return {
            "status": "online",
            "engine": "FLAMESEARCH",
            "contract": CONTRACT_VERSION,
            "tavily_configured": cfg.has_tavily_key,
            "tavily_search_depth": cfg.tavily_search_depth,
            "playwright_available": browser.available,
            "playwright_note": browser.reason,
            "cache_ttl_seconds": cfg.find_cache_ttl_seconds,
            "fresh_cache_ttl_seconds": cfg.fresh_find_cache_ttl_seconds,
            "metrics": metrics,
        }

    @app.post("/api/cache/clear")
    async def clear_cache() -> dict[str, str]:
        cache.clear_all()
        return {"status": "cleared"}

    assets_dir = FRONTEND_DIST / "assets"
    if assets_dir.is_dir():
        app.mount("/assets", StaticFiles(directory=str(assets_dir)), name="assets")

    @app.get("/", response_model=None)
    async def serve_dashboard() -> Any:
        index_file = FRONTEND_DIST / "index.html"
        if index_file.is_file():
            return FileResponse(str(index_file))
        return HTMLResponse(
            """<!doctype html>
<html lang="en"><head><meta charset="utf-8"><title>FLAMESEARCH</title>
<style>body{font-family:system-ui,sans-serif;background:#F7F8F3;color:#202820;display:grid;place-items:center;min-height:100vh;margin:0}
.card{background:#fff;border:1px solid #E3E9DF;border-radius:16px;padding:32px;max-width:520px;box-shadow:0 4px 20px rgba(32,40,32,.05)}
h1{margin:0 0 8px;font-size:24px}p{color:#667166;line-height:1.5}code{background:#F0F4EA;padding:2px 6px;border-radius:6px}</style></head>
<body><div class="card"><h1>FLAMESEARCH Engine Online</h1>
<p>Backend endpoints <code>POST /find</code>, <code>POST /inspect</code>, and <code>POST /open</code> are active for contract <code>agent-search/1</code>.</p>
<p>Build the React dashboard with <code>cd frontend &amp;&amp; npm install &amp;&amp; npm run build</code> to view the full UI here.</p></div></body></html>"""
        )

    return app


app = create_app()
