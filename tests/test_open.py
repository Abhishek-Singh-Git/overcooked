"""Contract tests for POST /open."""

from __future__ import annotations

import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from typing import Any

from fastapi.testclient import TestClient

from app.config import Settings
from app.main import create_app


def _make_settings(tmp_path: Path) -> Settings:
    return Settings(
        tavily_api_key="",
        tavily_base_url="https://api.tavily.com",
        tavily_search_depth="basic",
        tavily_timeout_seconds=5.0,
        fetch_timeout_seconds=5.0,
        max_fetch_bytes=1024 * 1024,
        max_redirects=3,
        cache_db_path=tmp_path / "cache.sqlite",
        find_cache_ttl_seconds=3600,
        fresh_find_cache_ttl_seconds=600,
        page_cache_ttl_seconds=3600,
        allow_private_hosts=True,
        user_agent="FLAMESEARCH-Test/1.0",
        default_port=8787,
    )


def test_open_returns_exact_slice_and_not_found_for_invalid_id(tmp_path: Path) -> None:
    html = """<!doctype html>
    <html>
      <head>
        <title>Balance Sheet Test</title>
        <meta name="date" content="2023-09-30">
      </head>
      <body>
        <h2>Consolidated Balance Sheets</h2>
        <table>
          <caption>Assets (in millions)</caption>
          <tr><th>Line Item</th><th>2023</th></tr>
          <tr><td>Property, plant and equipment, net</td><td>43,715</td></tr>
        </table>
      </body>
    </html>"""

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.end_headers()
            self.wfile.write(html.encode("utf-8"))

        def log_message(self, format: str, *args: Any) -> None:
            return

    server = HTTPServer(("127.0.0.1", 0), Handler)
    port = server.server_address[1]
    url = f"http://127.0.0.1:{port}/10k"
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        client = TestClient(create_app(_make_settings(tmp_path)))
        insp = client.post("/inspect", json={"contract": "agent-search/1", "url": url, "query": "property plant equipment"})
        assert insp.status_code == 200
        table_slice = next(s for s in insp.json()["outline"] if s["kind"] == "table")

        opened = client.post("/open", json={"contract": "agent-search/1", "url": url, "slice_id": table_slice["slice_id"]})
        assert opened.status_code == 200
        assert len(opened.content) <= 262144
        data = opened.json()
        assert data["slice_id"] == table_slice["slice_id"]
        assert data["kind"] == "table"
        assert "43,715" in data["content"]
        assert data["date"] == "2023-09-30"
        assert isinstance(data["warnings"], list)

        missing = client.post("/open", json={"contract": "agent-search/1", "url": url, "slice_id": "nonexistent-id-xyz"})
        assert missing.status_code == 404
        assert missing.json()["error"]["code"] == "not_found"
    finally:
        server.shutdown()
        server.server_close()
