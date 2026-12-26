"""Contract & behavior tests for POST /find (mocked Tavily — 0 credits consumed)."""

from __future__ import annotations

import json
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from typing import Any

import httpx
from fastapi.testclient import TestClient

from app.config import Settings
from app.main import create_app


def _make_settings(tmp_path: Path, *, allow_private: bool = False) -> Settings:
    return Settings(
        tavily_api_key="tvly-test-key-not-real",
        tavily_base_url="https://mock.tavily.local",
        tavily_search_depth="basic",
        tavily_timeout_seconds=5.0,
        fetch_timeout_seconds=5.0,
        max_fetch_bytes=1024 * 1024,
        max_redirects=3,
        cache_db_path=tmp_path / "cache.sqlite",
        find_cache_ttl_seconds=3600,
        fresh_find_cache_ttl_seconds=600,
        page_cache_ttl_seconds=3600,
        allow_private_hosts=allow_private,
        user_agent="FLAMESEARCH-Test/1.0",
        default_port=8787,
    )


def _mock_tavily_client(handler_fn: Any) -> httpx.AsyncClient:
    transport = httpx.MockTransport(handler_fn)
    return httpx.AsyncClient(transport=transport)


def test_find_contract_and_caching(tmp_path: Path) -> None:
    call_count = {"n": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        call_count["n"] += 1
        assert request.url.path == "/search"
        return httpx.Response(
            200,
            json={
                "results": [
                    {
                        "url": "https://blog.example.com/http-notes?utm_source=x",
                        "title": "Random HTTP notes",
                        "content": "A brief blog note about HTTP 203 status code.",
                        "score": 0.6,
                        "published_date": "2024-01-10",
                    },
                    {
                        "url": "https://www.rfc-editor.org/rfc/rfc9110.html",
                        "title": "RFC 9110: HTTP Semantics",
                        "content": "203 Non-Authoritative Information signals a proxy transformed the origin response.",
                        "score": 0.92,
                        "published_date": "2022-06-01",
                    },
                    {
                        "url": "https://www.rfc-editor.org/rfc/rfc9110.html?utm_campaign=dup",
                        "title": "Duplicate RFC 9110",
                        "content": "Duplicate URL should be removed.",
                        "score": 0.5,
                    },
                ]
            },
        )

    settings = _make_settings(tmp_path)
    app = create_app(settings, tavily_client=_mock_tavily_client(handler))
    client = TestClient(app)

    payload = {
        "contract": "agent-search/1",
        "query": "RFC 9110 proxy transformed response",
        "role": None,
        "freshness": None,
    }
    r1 = client.post("/find", json=payload)
    assert r1.status_code == 200
    body = r1.json()
    assert len(body["results"]) == 2  # Duplicate removed
    first = body["results"][0]
    assert first["url"] == "https://www.rfc-editor.org/rfc/rfc9110.html"
    assert first["date"] == "2022-06-01"
    assert 0.0 <= first["trust"] <= 1.0
    assert first["trust"] < 1.0
    assert len(first["why"]) <= 300
    assert len(r1.content) <= 65536
    assert call_count["n"] == 1

    # Second identical call should hit SQLite cache (0 extra Tavily calls!).
    r2 = client.post("/find", json=payload)
    assert r2.status_code == 200
    assert r2.json() == body
    assert call_count["n"] == 1

    status = client.get("/api/status").json()
    assert status["metrics"]["find_cache_hits"] == 1
    assert status["metrics"]["tavily_calls"] == 1
    assert status["tavily_configured"] is True
    assert "tvly-test-key-not-real" not in json.dumps(status)


def test_find_rejects_wrong_contract_without_fastapi_detail(tmp_path: Path) -> None:
    app = create_app(_make_settings(tmp_path))
    client = TestClient(app)
    resp = client.post(
        "/find",
        json={"contract": "wrong/99", "query": "test", "role": None, "freshness": None},
    )
    assert resp.status_code == 400
    data = resp.json()
    assert data["error"]["code"] == "unsupported"
    assert isinstance(data["error"]["message"], str)


def test_find_handles_tavily_429_and_402(tmp_path: Path) -> None:
    def handler_429(_: httpx.Request) -> httpx.Response:
        return httpx.Response(429, json={"error": "rate limit"})

    app = create_app(_make_settings(tmp_path), tavily_client=_mock_tavily_client(handler_429))
    resp = TestClient(app).post(
        "/find",
        json={"contract": "agent-search/1", "query": "rate limit test", "role": None, "freshness": None},
    )
    assert resp.status_code == 502
    assert resp.json()["error"]["code"] == "internal"

    def handler_402(_: httpx.Request) -> httpx.Response:
        return httpx.Response(432, json={"error": "out of credits"})

    app2 = create_app(_make_settings(tmp_path / "b"), tavily_client=_mock_tavily_client(handler_402))
    resp2 = TestClient(app2).post(
        "/find",
        json={"contract": "agent-search/1", "query": "credits exhausted test", "role": None, "freshness": None},
    )
    assert resp2.status_code == 403
    assert resp2.json()["error"]["code"] == "blocked"


def test_find_uses_source_search_url_instead_of_tavily(tmp_path: Path) -> None:
    tavily_called = {"flag": False}

    def tavily_handler(_: httpx.Request) -> httpx.Response:
        tavily_called["flag"] = True
        raise AssertionError("Tavily must NOT be called when source.search_url is supplied!")

    class SearchHandler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            html = """<html><body>
            <a href="/items/lot-101">Brightwell Recall Notice 2026-12-10</a>
            <p>Recall for lot 101 malt extract.</p>
            <a href="/items/about">About Brightwell</a>
            </body></html>"""
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.end_headers()
            self.wfile.write(html.encode("utf-8"))

        def log_message(self, format: str, *args: Any) -> None:
            return

    server = HTTPServer(("127.0.0.1", 0), SearchHandler)
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        app = create_app(_make_settings(tmp_path, allow_private=True), tavily_client=_mock_tavily_client(tavily_handler))
        resp = TestClient(app).post(
            "/find",
            json={
                "contract": "agent-search/1",
                "query": "Brightwell Recall",
                "role": None,
                "freshness": None,
                "source": {"search_url": f"http://127.0.0.1:{port}/search"},
            },
        )
        assert resp.status_code == 200
        assert tavily_called["flag"] is False
        urls = [r["url"] for r in resp.json()["results"]]
        assert any("/items/lot-101" in u for u in urls)
    finally:
        server.shutdown()
        server.server_close()


def test_find_role_aware_ranking(tmp_path: Path) -> None:
    def handler(_: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={
                "results": [
                    {
                        "url": "https://developers.cloudflare.com/workers/platform/pricing/",
                        "title": "Workers Pricing",
                        "content": "Paid plan minimum monthly charge $5, extra million requests cost.",
                        "score": 0.85,
                    },
                    {
                        "url": "https://developers.cloudflare.com/workers/platform/limits/",
                        "title": "Workers Limits",
                        "content": "Memory limit 128 MB and CPU time limit per request.",
                        "score": 0.85,
                    },
                    {
                        "url": "https://developers.cloudflare.com/workers/reference/security-model/",
                        "title": "Workers Security Model",
                        "content": "V8 isolates keep customers isolated with fast security patches.",
                        "score": 0.85,
                    },
                ]
            },
        )

    app = create_app(_make_settings(tmp_path), tavily_client=_mock_tavily_client(handler))
    client = TestClient(app)

    fin = client.post("/find", json={"contract": "agent-search/1", "query": "Cloudflare Workers paid plan", "role": "finance", "freshness": None}).json()
    eng = client.post("/find", json={"contract": "agent-search/1", "query": "Cloudflare Workers paid plan", "role": "engineering", "freshness": None}).json()
    sec = client.post("/find", json={"contract": "agent-search/1", "query": "Cloudflare Workers paid plan", "role": "security", "freshness": None}).json()

    assert "pricing" in fin["results"][0]["url"]
    assert "limits" in eng["results"][0]["url"]
    assert "security" in sec["results"][0]["url"]
