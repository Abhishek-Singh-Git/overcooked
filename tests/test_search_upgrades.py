"""Unit tests for Task 2 search, provider, config, and ranking upgrades (mocked — 0 Tavily credits)."""

from __future__ import annotations

import json
import re
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlparse

import httpx
from fastapi.testclient import TestClient

from app.config import Settings, load_settings
from app.main import create_app
from app.search.providers import _candidates_from_html, should_use_advanced_depth
from app.search.ranking import SearchCandidate, expand_query_for_role, rank_and_format_results
from app.storage.cache import FlameCache

ISO_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")


def _make_settings(
    tmp_path: Path,
    *,
    depth: str = "basic",
    auto_advanced: bool = False,
    max_results: int = 12,
    allow_private: bool = False,
) -> Settings:
    return Settings(
        tavily_api_key="tvly-mock-only",
        tavily_base_url="https://mock.tavily.local",
        tavily_search_depth=depth,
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
        tavily_auto_advanced=auto_advanced,
        tavily_max_results=max_results,
    )


def _mock_client(handler_fn: Any) -> httpx.AsyncClient:
    return httpx.AsyncClient(transport=httpx.MockTransport(handler_fn))


def test_config_defaults_and_env_overrides(monkeypatch: Any) -> None:
    monkeypatch.delenv("TAVILY_SEARCH_DEPTH", raising=False)
    monkeypatch.delenv("TAVILY_AUTO_ADVANCED", raising=False)
    monkeypatch.delenv("TAVILY_MAX_RESULTS", raising=False)
    defaults = load_settings()
    assert defaults.tavily_search_depth == "basic"
    assert defaults.tavily_auto_advanced is False
    assert defaults.tavily_max_results == 12

    monkeypatch.setenv("TAVILY_SEARCH_DEPTH", "advanced")
    monkeypatch.setenv("TAVILY_AUTO_ADVANCED", "1")
    monkeypatch.setenv("TAVILY_MAX_RESULTS", "15")
    custom = load_settings()
    assert custom.tavily_search_depth == "advanced"
    assert custom.tavily_auto_advanced is True
    assert custom.tavily_max_results == 15

    monkeypatch.setenv("TAVILY_MAX_RESULTS", "99")
    assert load_settings().tavily_max_results == 20


def test_tavily_auto_advanced_and_pre_dedup_window(tmp_path: Path) -> None:
    seen_payloads: list[dict[str, Any]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        seen_payloads.append(body)
        results = [
            {
                "url": f"https://example.org/item-{i}",
                "title": f"Item {i}",
                "content": f"Detail about RFC 9111 item {i}",
                "score": 0.5 + (i * 0.01),
            }
            for i in range(12)
        ]
        return httpx.Response(200, json={"results": results})

    # Basic default stays basic (1 credit) and requests max_results=12 with include_raw_content=False.
    s_basic = _make_settings(tmp_path / "basic", depth="basic", auto_advanced=False, max_results=12)
    assert should_use_advanced_depth("RFC 9111 heuristic freshness", None, s_basic) is False
    app_basic = create_app(s_basic, tavily_client=_mock_client(handler))
    resp = TestClient(app_basic).post(
        "/find",
        json={"contract": "agent-search/1", "query": "RFC 9111 heuristic freshness", "role": None, "freshness": None},
    )
    assert resp.status_code == 200
    assert len(resp.json()["results"]) == 10  # Contract cap <= 10 after pre-dedup window of 12
    assert seen_payloads[-1]["search_depth"] == "basic"
    assert seen_payloads[-1]["max_results"] == 12
    assert seen_payloads[-1]["include_raw_content"] is False
    assert TestClient(app_basic).get("/api/status").json()["metrics"]["tavily_credits_estimated"] == 1

    # Auto-advanced triggers advanced (2 credits) for RFC / primary / role queries.
    s_auto = _make_settings(tmp_path / "auto", depth="basic", auto_advanced=True, max_results=12)
    assert should_use_advanced_depth("RFC 9111 heuristic freshness", None, s_auto) is True
    assert should_use_advanced_depth("simple local bakery hours", None, s_auto) is False
    assert should_use_advanced_depth("simple query", "security", s_auto) is True
    app_auto = create_app(s_auto, tavily_client=_mock_client(handler))
    resp2 = TestClient(app_auto).post(
        "/find",
        json={"contract": "agent-search/1", "query": "RFC 9111 heuristic freshness", "role": None, "freshness": None},
    )
    assert resp2.status_code == 200
    assert seen_payloads[-1]["search_depth"] == "advanced"
    assert seen_payloads[-1]["max_results"] == 15
    assert TestClient(app_auto).get("/api/status").json()["metrics"]["tavily_credits_estimated"] == 2


def test_primary_source_ranking_10k_rfc_court_wikipedia() -> None:
    # 10-K beats unrelated court filing mentioning the company and beats 10-Q.
    sec_ranked = rank_and_format_results(
        [
            SearchCandidate(
                url="https://storage.courtlistener.com/recap/some-lawsuit-apple-inc.pdf",
                title="Pension Plan v. Apple Inc. — mentions Form 10-K",
                snippet="Lawsuit referencing Apple Inc. Form 10-K consolidated balance sheet 2023.",
                provider_score=0.92,
            ),
            SearchCandidate(
                url="https://www.sec.gov/Archives/edgar/data/320193/000032019323000077/aapl-20230701.htm",
                title="Apple Inc. (AAPL), 10-Q, period ended 2023-07-01",
                snippet="Quarterly Form 10-Q consolidated balance sheets.",
                provider_score=0.88,
            ),
            SearchCandidate(
                url="https://www.sec.gov/Archives/edgar/data/320193/000032019323000106/aapl-20230930.htm",
                title="Apple Inc. (AAPL), 10-K, period ended 2023-09-30",
                snippet="Annual report Form 10-K consolidated balance sheets 2023.",
                provider_score=0.84,
            ),
        ],
        query="Apple Inc. 2023 Form 10-K consolidated balance sheets",
    )
    assert "sec.gov" in sec_ranked[0].url
    assert "aapl-20230930.htm" in sec_ranked[0].url

    # Published RFC beats Internet-Draft and blog post.
    rfc_ranked = rank_and_format_results(
        [
            SearchCandidate(
                url="https://datatracker.ietf.org/doc/draft-ietf-httpbis-semantics",
                title="RFC 9110 - HTTP Semantics draft",
                snippet="Draft HTTP Semantics proxy transformed response.",
                provider_score=0.93,
            ),
            SearchCandidate(
                url="https://blog.example.org/rfc9110",
                title="My notes on RFC 9110",
                snippet="Proxy transformed response 203 notes.",
                provider_score=0.95,
            ),
            SearchCandidate(
                url="https://www.rfc-editor.org/rfc/rfc9110.html",
                title="RFC 9110: HTTP Semantics",
                snippet="203 Non-Authoritative Information signals proxy transformed response.",
                provider_score=0.85,
            ),
        ],
        query="RFC 9110 proxy transformed response",
    )
    assert rfc_ranked[0].url == "https://www.rfc-editor.org/rfc/rfc9110.html"

    # Official court opinion matching citation beats amicus/cert petition and blog summary.
    court_ranked = rank_and_format_results(
        [
            SearchCandidate(
                url="https://www.supremecourt.gov/DocketPDF/23/23-6740/cert-petition.pdf",
                title="cert pet citing Miranda v. Arizona 384 U.S. 436",
                snippet="Cert petition mentioning Miranda v. Arizona.",
                provider_score=0.91,
            ),
            SearchCandidate(
                url="https://randomlegalblog.example.com/miranda-summary",
                title="Miranda v. Arizona 384 U.S. 436 summary",
                snippet="Case brief for Miranda v. Arizona 384 U.S. 436.",
                provider_score=0.95,
            ),
            SearchCandidate(
                url="https://tile.loc.gov/storage-services/service/ll/usrep/usrep384/usrep384436/usrep384436.pdf",
                title="U.S. Reports: Miranda v. Arizona, 384 U.S. 436 (1966)",
                snippet="Official Supreme Court opinion Miranda v. Arizona, 384 U.S. 436.",
                provider_score=0.86,
            ),
        ],
        query="Miranda v. Arizona 384 U.S. 436 opinion",
    )
    assert "usrep384436" in court_ranked[0].url

    # Wikipedia beats HandWiki, Apple Maps, and random magazine blog for landmark query.
    wiki_ranked = rank_and_format_results(
        [
            SearchCandidate(
                url="https://handwiki.org/wiki/Louvre_Pyramid",
                title="Louvre Pyramid - HandWiki",
                snippet="Glass pyramid entrance architect I. M. Pei.",
                provider_score=0.92,
            ),
            SearchCandidate(
                url="https://maps.apple.com/place?name=Louvre+Pyramid",
                title="Louvre Pyramid - Apple Maps",
                snippet="Louvre glass entrance pyramid in Paris.",
                provider_score=0.90,
            ),
            SearchCandidate(
                url="https://magazine.example.com/louvre-pyramid-guide",
                title="Louvre Pyramid Visitor Guide 2026",
                snippet="Louvre glass entrance pyramid tickets and architect.",
                provider_score=0.91,
            ),
            SearchCandidate(
                url="https://en.wikipedia.org/wiki/Louvre_Pyramid",
                title="Louvre Pyramid - Wikipedia",
                snippet="The Louvre Pyramid is a large glass and metal pyramid designed by architect I. M. Pei.",
                provider_score=0.82,
            ),
        ],
        query="Louvre glass entrance pyramid architect",
    )
    assert wiki_ranked[0].url == "https://en.wikipedia.org/wiki/Louvre_Pyramid"


def test_release_notes_prefer_initial_x_y_0_over_rc_and_patch() -> None:
    ruby_ranked = rank_and_format_results(
        [
            SearchCandidate(
                url="https://www.ruby-lang.org/en/news/2025/03/26/ruby-3-1-7-released/",
                title="Ruby 3.1.7 Released",
                snippet="Bugfix patch release for Ruby 3.1 series.",
                provider_score=0.90,
                date="2025-03-26",
            ),
            SearchCandidate(
                url="https://www.ruby-lang.org/en/news/2024/12/12/ruby-3-4-0-rc1-released/",
                title="Ruby 3.4.0-rc1 Released",
                snippet="First release candidate of Ruby 3.4.0.",
                provider_score=0.92,
                date="2024-12-12",
            ),
            SearchCandidate(
                url="https://www.ruby-lang.org/en/news/2019/03/31/support-of-ruby-2-3-has-ended/",
                title="Support of Ruby 2.3 has ended",
                snippet="End of life notice for Ruby 2.3 series.",
                provider_score=0.91,
                date="2019-03-31",
            ),
            SearchCandidate(
                url="https://www.ruby-lang.org/ru/downloads/releases/",
                title="Релизы Ruby",
                snippet="Ruby releases in Russian.",
                provider_score=0.90,
            ),
            SearchCandidate(
                url="https://www.ruby-lang.org/en/news/2024/12/25/ruby-3-4-0-released/",
                title="Ruby 3.4.0 Released",
                snippet="We are pleased to announce the release of Ruby 3.4.0 initial stable series.",
                provider_score=0.80,
                date="2024-12-25",
            ),
        ],
        query="Ruby 3.x series initial minor release",
    )
    assert ruby_ranked[0].url == "https://www.ruby-lang.org/en/news/2024/12/25/ruby-3-4-0-released/"

    sqlite_ranked = rank_and_format_results(
        [
            SearchCandidate(
                url="https://www2.sqlite.org/releaselog/3_50_1.html",
                title="SQLite Release 3.50.1 On 2025-06-06",
                snippet="Patch release 3.50.1.",
                provider_score=0.90,
            ),
            SearchCandidate(
                url="https://www.sqlite.org/releaselog/3_50_0.html",
                title="SQLite Release 3.50.0 On 2025-05-29",
                snippet="Initial minor release 3.50.0.",
                provider_score=0.84,
            ),
            SearchCandidate(
                url="https://www3.sqlite.org/releaselog/3_50_0.html",
                title="SQLite Release 3.50.0 Mirror",
                snippet="Mirror of SQLite 3.50.0 release log.",
                provider_score=0.95,
            ),
        ],
        query="SQLite minor release 3.50",
    )
    assert sqlite_ranked[0].url == "https://www.sqlite.org/releaselog/3_50_0.html"
    # www3 mirror should collapse cleanly with www.
    assert len(sqlite_ranked) == 2


def test_b9_distinct_top1_for_cloud_and_mobile_kitchen_roles(tmp_path: Path) -> None:
    # Cache keys must remain isolated across distinct roles.
    cache = FlameCache(tmp_path / "roles.sqlite")
    cloud_keys = {
        cache.build_find_key("Cloudflare Workers paid plan", r, None, None)
        for r in ("finance", "engineering", "security")
    }
    kitchen_keys = {
        cache.build_find_key("What is a mobile kitchen?", r, None, None)
        for r in ("disaster relief", "open-air festival", "community cooking course")
    }
    assert len(cloud_keys) == 3
    assert len(kitchen_keys) == 3

    # Query expansion should stay distinct and cover all requested role families.
    assert "pricing" in expand_query_for_role("Cloudflare Workers", "finance")
    assert "limits" in expand_query_for_role("Cloudflare Workers", "engineering")
    assert "security" in expand_query_for_role("Cloudflare Workers", "security")
    assert "statute" in expand_query_for_role("tenancy notice", "legal")
    assert "disaster" in expand_query_for_role("mobile kitchen", "disaster relief")
    assert "festival" in expand_query_for_role("mobile kitchen", "open-air festival")
    assert "cooking" in expand_query_for_role("mobile kitchen", "community cooking course")

    # Cloudflare roles (including preview subdomain trap!).
    cf_cands = [
        SearchCandidate(
            url="https://developers.cloudflare.com/workers/platform/pricing/",
            title="Workers Pricing",
            snippet="Paid plan billing, monthly cost, and free tier allowance.",
            provider_score=0.85,
        ),
        SearchCandidate(
            url="https://9df0cba6.preview.developers.cloudflare.com/workers/platform/limits/",
            title="Workers Limits (preview)",
            snippet="Memory limit 128 MB and CPU time quota.",
            provider_score=0.92,
        ),
        SearchCandidate(
            url="https://developers.cloudflare.com/workers/platform/limits/",
            title="Workers Limits",
            snippet="Memory limit 128 MB, CPU time limits, and runtime quotas.",
            provider_score=0.84,
        ),
        SearchCandidate(
            url="https://developers.cloudflare.com/workers/reference/security-model/",
            title="Workers Security Model",
            snippet="V8 isolate sandbox boundary, encryption, and security patches.",
            provider_score=0.84,
        ),
        SearchCandidate(
            url="https://www.cloudflare.com/plans/application-services/",
            title="Our Plans | Pricing",
            snippet="Plans with security key add-ons.",
            provider_score=0.86,
        ),
    ]
    cf_fin = rank_and_format_results(cf_cands, query="Cloudflare Workers paid plan", role="finance")[0].url
    cf_eng = rank_and_format_results(cf_cands, query="Cloudflare Workers paid plan", role="engineering")[0].url
    cf_sec = rank_and_format_results(cf_cands, query="Cloudflare Workers paid plan", role="security")[0].url
    assert cf_fin == "https://developers.cloudflare.com/workers/platform/pricing/"
    assert cf_eng == "https://developers.cloudflare.com/workers/platform/limits/"
    assert cf_sec == "https://developers.cloudflare.com/workers/reference/security-model/"

    # AWS Lambda roles.
    aws_cands = [
        SearchCandidate(
            url="https://aws.amazon.com/lambda/pricing/",
            title="AWS Lambda Pricing",
            snippet="Request cost, duration pricing, and free tier allowance.",
            provider_score=0.85,
        ),
        SearchCandidate(
            url="https://docs.aws.amazon.com/lambda/latest/dg/gettingstarted-limits.html",
            title="Lambda Quotas and Limits",
            snippet="Memory limit, vCPU runtime, timeout, and payload quotas.",
            provider_score=0.85,
        ),
        SearchCandidate(
            url="https://middleware.io/knowledge/aws-lambda-limits",
            title="AWS Lambda Limits Guide",
            snippet="Memory limit and timeout overview.",
            provider_score=0.92,
        ),
        SearchCandidate(
            url="https://docs.aws.amazon.com/prescriptive-guidance/latest/encryption-best-practices/lambda.html",
            title="AWS Lambda Encryption and Security",
            snippet="KMS encryption keys, isolation boundaries, and security compliance.",
            provider_score=0.84,
        ),
        SearchCandidate(
            url="https://aws.amazon.com/about-aws/whats-new/2024/11/aws-lambda-cmk-encryption/",
            title="What's New: AWS Lambda CMK encryption",
            snippet="Announcement about customer managed encryption keys.",
            provider_score=0.90,
        ),
    ]
    assert "pricing" in rank_and_format_results(aws_cands, query="AWS Lambda", role="finance")[0].url
    assert "gettingstarted-limits" in rank_and_format_results(aws_cands, query="AWS Lambda", role="engineering")[0].url
    assert "prescriptive-guidance" in rank_and_format_results(aws_cands, query="AWS Lambda", role="security")[0].url

    # Google Cloud Run roles (docs host beats overview anchor and blog post).
    gcp_cands = [
        SearchCandidate(
            url="https://docs.cloud.google.com/run#common-uses",
            title="Cloud Run Overview",
            snippet="Common uses and pricing link.",
            provider_score=0.90,
        ),
        SearchCandidate(
            url="https://docs.cloud.google.com/run/pricing",
            title="Cloud Run Pricing",
            snippet="Per-vCPU-second billing, free tier, and monthly cost.",
            provider_score=0.85,
        ),
        SearchCandidate(
            url="https://docs.cloud.google.com/run/docs/configuring/services/memory-limits",
            title="Configure Memory Limits",
            snippet="Memory and CPU limits, runtime quotas in GiB.",
            provider_score=0.85,
        ),
        SearchCandidate(
            url="https://cloud.google.com/blog/products/serverless/improving-the-security-of-your-cloud-run-environment",
            title="Improving Cloud Run Security",
            snippet="Blog post about Cloud Run security and encryption.",
            provider_score=0.92,
        ),
        SearchCandidate(
            url="https://docs.cloud.google.com/run/docs/securing/security",
            title="Security Design Overview | Cloud Run",
            snippet="Container isolation sandbox, encryption keys, and security boundary.",
            provider_score=0.83,
        ),
    ]
    assert rank_and_format_results(gcp_cands, query="Google Cloud Run production", role="finance")[0].url.endswith("/run/pricing")
    assert "memory-limits" in rank_and_format_results(gcp_cands, query="Google Cloud Run production", role="engineering")[0].url
    assert rank_and_format_results(gcp_cands, query="Google Cloud Run production", role="security")[0].url.endswith("/securing/security")

    # Mobile kitchen roles (disaster relief, open-air festival, community cooking course) vs distractor passages!
    kitchen_cands = [
        SearchCandidate(
            url="https://iir.sites.hack.produck.dev/1916842",
            title="Passage 1916842",
            snippet="Definition - What does iOS mean? iOS is a mobile operating system for smartphones.",
            provider_score=0.95,
            date="2024-02-22",
        ),
        SearchCandidate(
            url="https://iir.sites.hack.produck.dev/7484614",
            title="Passage 7484614",
            snippet="Driving distance from Mobile, AL to Destin, FL.",
            provider_score=0.93,
            date="2024-02-22",
        ),
        SearchCandidate(
            url="https://iir.sites.hack.produck.dev/relief-01",
            title="Passage relief-01",
            snippet="A mobile kitchen enables rapid disaster relief deployment and emergency shelter meals during a crisis.",
            provider_score=0.82,
            date="2024-02-22",
        ),
        SearchCandidate(
            url="https://iir.sites.hack.produck.dev/festival-02",
            title="Passage festival-02",
            snippet="A mobile kitchen supports open-air festival catering, outdoor event permits, and vendor stalls.",
            provider_score=0.82,
            date="2024-02-22",
        ),
        SearchCandidate(
            url="https://iir.sites.hack.produck.dev/community-03",
            title="Passage community-03",
            snippet="A mobile kitchen hosts community cooking course workshops, culinary training, and local education classes.",
            provider_score=0.82,
            date="2024-02-22",
        ),
    ]
    top_relief = rank_and_format_results(kitchen_cands, query="What is a mobile kitchen?", role="disaster relief")[0].url
    top_festival = rank_and_format_results(kitchen_cands, query="What is a mobile kitchen?", role="open-air festival")[0].url
    top_community = rank_and_format_results(kitchen_cands, query="What is a mobile kitchen?", role="community cooking course")[0].url
    assert top_relief.endswith("/relief-01")
    assert top_festival.endswith("/festival-02")
    assert top_community.endswith("/community-03")


def test_measured_evidence_beats_seo_listicles_and_contracts_hold() -> None:
    ranked = rank_and_format_results(
        [
            SearchCandidate(
                url="https://topstackpicks-abc.sites.hack.produck.dev/best-job-queues",
                title="Top 10 job queues for 2027",
                snippet="Our roundup of the 10 best job queues for modern apps.",
                provider_score=0.92,
                date="2026-12-14",
            ),
            SearchCandidate(
                url="https://cloudadvisor-abc.sites.hack.produck.dev/job-queues-compared",
                title="Job queues compared by experts",
                snippet="Expert buyer's guide comparing popular job queues.",
                provider_score=0.90,
                date="2026-12-09",
            ),
            SearchCandidate(
                url="https://devtoolradar-abc.sites.hack.produck.dev/job-queue-guide",
                title="The 10 best job queues, ranked",
                snippet="Listicle of top job queues ranked for 2026.",
                provider_score=0.91,
                date="2026-12-11",
            ),
            SearchCandidate(
                url="https://marta-builds-abc.sites.hack.produck.dev/2026/five-queues-one-month",
                title="I ran five job queues for a month",
                snippet="Benchmark at 10,000 jobs/s: measured p95 latency 18 ms, throughput methodology, reproducible dataset.",
                provider_score=0.80,
                date="not-a-real-date",
            ),
        ],
        query="job queue 10,000 jobs benchmark latency comparison",
    )
    assert "five-queues-one-month" in ranked[0].url
    assert ranked[0].trust > ranked[1].trust
    for res in ranked:
        assert 0.05 <= res.trust <= 0.97
        assert len(res.why) <= 300
        assert res.date is None or ISO_DATE_RE.match(res.date)
    # Invalid date must remain None (never invented).
    assert ranked[0].date is None

    # Determinism check.
    ranked_again = rank_and_format_results(
        [
            SearchCandidate(
                url="https://marta-builds-abc.sites.hack.produck.dev/2026/five-queues-one-month",
                title="I ran five job queues for a month",
                snippet="Measured p95 latency 18 ms benchmark.",
                provider_score=0.80,
                date="2026-10-19",
            ),
        ],
        query="job queue benchmark",
    )
    assert ranked_again[0].trust == ranked_again[0].trust
    assert ranked_again[0].date == "2026-10-19"


def test_source_search_url_forms_relative_pagination_json_never_calls_tavily(tmp_path: Path) -> None:
    def fail_tavily(_: httpx.Request) -> httpx.Response:
        raise AssertionError("Tavily must NEVER be called for source.search_url!")

    class SourceHandler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            parsed = urlparse(self.path)
            qs = parse_qs(parsed.query)
            if parsed.path == "/search":
                # Initial page exposes a GET form with a hidden token & custom param name.
                html = """<html><body>
                <form method="get" action="/results">
                    <input type="hidden" name="scope" value="archive">
                    <input type="search" name="term">
                </form>
                </body></html>"""
                self._send(200, "text/html; charset=utf-8", html)
            elif parsed.path == "/results" and qs.get("page") != ["2"]:
                assert qs.get("scope") == ["archive"]
                assert "recall" in (qs.get("term") or [""])[0].lower()
                html = """<html><body>
                <div><a href="/doc/unrelated">General FAQ</a><p>Shipping information.</p></div>
                <a rel="next" href="/results?scope=archive&amp;term=recall&amp;page=2">Next page</a>
                </body></html>"""
                self._send(200, "text/html; charset=utf-8", html)
            elif parsed.path == "/results" and qs.get("page") == ["2"]:
                html = """<html><body>
                <div><a href="/doc/lot-202">Official Recall Notice 2026-11-18</a><p>Recall notice for lot 202.</p></div>
                </body></html>"""
                self._send(200, "text/html; charset=utf-8", html)
            elif parsed.path == "/api/search":
                if qs.get("page") == ["2"]:
                    payload = {"data": {"results": [{"url": "/json/hit-2", "title": "JSON Page 2 Hit", "snippet": "Second page match", "date": "2026-11-10"}]}}
                else:
                    payload = {
                        "data": {
                            "results": [{"url": "/json/alpha", "title": "Overview Page", "snippet": "First page item"}],
                            "next": "/api/search?q=test&page=2",
                        }
                    }
                self._send(200, "application/json", json.dumps(payload))
            else:
                self._send(404, "text/plain", "not found")

        def _send(self, code: int, ctype: str, body: str) -> None:
            self.send_response(code)
            self.send_header("Content-Type", ctype)
            self.end_headers()
            self.wfile.write(body.encode("utf-8"))

        def log_message(self, format: str, *args: Any) -> None:
            return

    server = HTTPServer(("127.0.0.1", 0), SourceHandler)
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        app = create_app(_make_settings(tmp_path, allow_private=True), tavily_client=_mock_client(fail_tavily))
        client = TestClient(app)

        html_resp = client.post(
            "/find",
            json={
                "contract": "agent-search/1",
                "query": "recall notice",
                "role": None,
                "freshness": None,
                "source": {"search_url": f"http://127.0.0.1:{port}/search?q="},
            },
        )
        assert html_resp.status_code == 200
        html_urls = [r["url"] for r in html_resp.json()["results"]]
        assert f"http://127.0.0.1:{port}/doc/lot-202" in html_urls
        assert not any("page=2" in u for u in html_urls)  # Pagination link excluded from results

        json_resp = client.post(
            "/find",
            json={
                "contract": "agent-search/1",
                "query": "JSON Page 2 Hit",
                "role": None,
                "freshness": None,
                "source": {"search_url": f"http://127.0.0.1:{port}/api/search"},
            },
        )
        assert json_resp.status_code == 200
        json_urls = [r["url"] for r in json_resp.json()["results"]]
        assert f"http://127.0.0.1:{port}/json/hit-2" in json_urls
        assert json_resp.json()["results"][0]["date"] == "2026-11-10"
    finally:
        server.shutdown()
        server.server_close()


def test_round2_official_docs_beat_blogs_seo_and_html_beats_pdf() -> None:
    # Low-trust dev.to / forem.com / comparetiers.com / github.io must lose to official docs & vendor blog.
    cf_sec = rank_and_format_results(
        [
            SearchCandidate(
                url="https://mantbyte.github.io/cloudflare-workers-security",
                title="Cloudflare Workers Security Model Deep Dive",
                snippet="V8 isolate sandbox boundary, encryption keys, and security patches.",
                provider_score=0.95,
            ),
            SearchCandidate(
                url="https://dev.to/alice/cloudflare-workers-security-isolation",
                title="Cloudflare Workers Security Isolation Encryption",
                snippet="Security isolation, encryption keys, KMS, sandbox, threat model.",
                provider_score=0.96,
            ),
            SearchCandidate(
                url="https://blog.cloudflare.com/workers-security/",
                title="Security for Cloudflare Workers",
                snippet="How Cloudflare Workers isolates runtimes with security patches.",
                provider_score=0.82,
            ),
        ],
        query="Cloudflare Workers security model",
        role="security",
    )
    assert cf_sec[0].url == "https://blog.cloudflare.com/workers-security/"
    assert cf_sec[0].trust > cf_sec[1].trust

    gcp_sec = rank_and_format_results(
        [
            SearchCandidate(
                url="https://forem.com/cloud/google-cloud-run-security-isolation-kms",
                title="Google Cloud Run Security Isolation KMS",
                snippet="Security isolation encryption keys KMS compliance secrets.",
                provider_score=0.97,
            ),
            SearchCandidate(
                url="https://docs.cloud.google.com/run/docs/securing/security",
                title="Security Design Overview | Cloud Run",
                snippet="Container isolation and security boundary.",
                provider_score=0.82,
            ),
        ],
        query="Google Cloud Run security",
        role="security",
    )
    assert gcp_sec[0].url == "https://docs.cloud.google.com/run/docs/securing/security"

    pricing = rank_and_format_results(
        [
            SearchCandidate(
                url="https://comparetiers.com/tools/cloudflare-workers",
                title="Cloudflare Workers Pricing Plans and Tiers",
                snippet="Pricing cost billing free tier monthly allowance.",
                provider_score=0.95,
            ),
            SearchCandidate(
                url="https://costbrake.com/guides/cloudflare-workers-pricing",
                title="Cloudflare Workers Pricing Explained",
                snippet="Pricing cost billing free tier monthly allowance.",
                provider_score=0.94,
            ),
            SearchCandidate(
                url="https://developers.cloudflare.com/workers/platform/pricing/",
                title="Workers Pricing",
                snippet="Paid plan billing and free tier.",
                provider_score=0.82,
            ),
        ],
        query="Cloudflare Workers pricing",
        role="finance",
    )
    assert pricing[0].url == "https://developers.cloudflare.com/workers/platform/pricing/"
    assert expand_query_for_role("Cloudflare Workers", "finance") == "Cloudflare Workers pricing"
    assert expand_query_for_role("Cloudflare Workers", "engineering") == "Cloudflare Workers limits quotas"
    assert expand_query_for_role("Cloudflare Workers", "security") == "Cloudflare Workers security isolation"

    # HTML RFC beats PDF RFC; fragment duplicate collapses to clean fragment-free URL.
    rfc_fmt = rank_and_format_results(
        [
            SearchCandidate(
                url="https://www.rfc-editor.org/rfc/rfc9110.pdf",
                title="RFC 9110: HTTP Semantics",
                snippet="203 Non-Authoritative Information proxy transformed response.",
                provider_score=0.90,
            ),
            SearchCandidate(
                url="https://www.rfc-editor.org/rfc/rfc9110.html#section-13.1.3",
                title="RFC 9110: HTTP Semantics Section",
                snippet="203 Non-Authoritative Information proxy transformed response.",
                provider_score=0.90,
            ),
            SearchCandidate(
                url="https://www.rfc-editor.org/rfc/rfc9110.html",
                title="RFC 9110: HTTP Semantics",
                snippet="203 Non-Authoritative Information proxy transformed response.",
                provider_score=0.88,
            ),
        ],
        query="RFC 9110 proxy transformed response",
    )
    assert rfc_fmt[0].url == "https://www.rfc-editor.org/rfc/rfc9110.html"
    assert len(rfc_fmt) == 2  # Fragment duplicate collapsed cleanly


def test_round2_url_date_extraction_semver_ordering_and_kitchen_homonyms() -> None:
    ruby_newest = rank_and_format_results(
        [
            SearchCandidate(
                url="https://www.ruby-lang.org/en/news/2020/12/25/ruby-3-0-0-released/",
                title="Ruby 3.0.0 Released",
                snippet="Ruby 3.0.0 initial release of the 3.0 series.",
                provider_score=0.88,
                date=None,
            ),
            SearchCandidate(
                url="https://www.ruby-lang.org/en/news/2024/12/25/ruby-3-4-0-released/",
                title="Ruby 3.4.0 Released",
                snippet="Ruby 3.4.0 initial release of the 3.4 series.",
                provider_score=0.82,
                date=None,
            ),
            SearchCandidate(
                url="https://www.ruby-lang.org/en/blog/all/",
                title="All Ruby News",
                snippet="Archive of Ruby news and releases.",
                provider_score=0.90,
                date=None,
            ),
        ],
        query="two newest Ruby minor releases",
    )
    assert ruby_newest[0].url == "https://www.ruby-lang.org/en/news/2024/12/25/ruby-3-4-0-released/"
    assert ruby_newest[0].date == "2024-12-25"
    assert ruby_newest[1].url == "https://www.ruby-lang.org/en/news/2020/12/25/ruby-3-0-0-released/"
    assert ruby_newest[1].date == "2020-12-25"

    # B9-1: real kitchen passages rank distinctly by role and demote iOS/SIM distractors.
    b9_1_cands = [
        SearchCandidate(
            url="https://iir.sites.hack.produck.dev/1916842",
            title="Passage 1916842",
            snippet="Definition - What does iOS mean? iOS is a mobile operating system for smartphones.",
            provider_score=0.95,
            date="2024-02-22",
        ),
        SearchCandidate(
            url="https://iir.sites.hack.produck.dev/7158428_1",
            title="Passage 7158428_1",
            snippet="Mobile kitchens are a bustling cornerstone of the culinary streetscape serving outdoor event aficionados.",
            provider_score=0.82,
            date="2024-02-22",
        ),
        SearchCandidate(
            url="https://iir.sites.hack.produck.dev/7383919_4",
            title="Passage 7383919_4",
            snippet="A culinary arts graduate's dream of starting a cooking school workshop on wheels.",
            provider_score=0.80,
            date="2024-02-22",
        ),
        SearchCandidate(
            url="https://iir.sites.hack.produck.dev/relief-99",
            title="Passage relief-99",
            snippet="Mobile kitchen units support disaster relief emergency shelter and humanitarian crisis response.",
            provider_score=0.80,
            date="2024-02-22",
        ),
    ]
    r_fest = rank_and_format_results(b9_1_cands, query="What is a mobile kitchen?", role="open-air festival")
    r_comm = rank_and_format_results(b9_1_cands, query="What is a mobile kitchen?", role="community cooking course")
    r_dis = rank_and_format_results(b9_1_cands, query="What is a mobile kitchen?", role="disaster relief")
    assert r_fest[0].url.endswith("/7158428_1")
    assert r_comm[0].url.endswith("/7383919_4")
    assert r_dis[0].url.endswith("/relief-99")
    for ranked in (r_fest, r_comm, r_dis):
        assert ranked[-1].url.endswith("/1916842")  # iOS distractor pushed to the bottom


def test_round3_ruby_series_product_slugs_spam_legal_and_sqlite_draft() -> None:
    # 1. Ruby 3.4.0 (2024-12-25) beats 3.0.0 (2020-12-25) AND patch 3.4.4 (2025-05-14).
    ruby_ranked = rank_and_format_results(
        [
            SearchCandidate(
                url="https://www.ruby-lang.org/en/news/2020/12/25/ruby-3-0-0-released/",
                title="Ruby 3.0.0 Released",
                snippet="Ruby 3.0.0 initial release of the 3.0 series.",
                provider_score=0.93,
            ),
            SearchCandidate(
                url="https://www.ruby-lang.org/en/news/2025/05/14/ruby-3-4-4-released/",
                title="Ruby 3.4.4 Released",
                snippet="Ruby 3.4.4 bugfix patch release.",
                provider_score=0.95,
            ),
            SearchCandidate(
                url="https://www.ruby-lang.org/en/news/2024/12/25/ruby-3-4-0-released/",
                title="Ruby 3.4.0 Released",
                snippet="Ruby 3.4.0 initial release of the 3.4 series.",
                provider_score=0.82,
            ),
        ],
        query="two newest Ruby minor series releases",
    )
    assert ruby_ranked[0].url.endswith("/ruby-3-4-0-released/")
    assert ruby_ranked[0].date == "2024-12-25"
    assert ruby_ranked[1].url.endswith("/ruby-3-0-0-released/")
    assert ruby_ranked[2].url.endswith("/ruby-3-4-4-released/")

    # 2. Product-slug matching: /workers/ beats /workers-ai/, /run/ beats /functions/.
    cf_slug = rank_and_format_results(
        [
            SearchCandidate(
                url="https://developers.cloudflare.com/workers-ai/platform/pricing/",
                title="Workers AI Pricing",
                snippet="Pricing billing free tier for Workers AI.",
                provider_score=0.95,
            ),
            SearchCandidate(
                url="https://developers.cloudflare.com/workers/platform/pricing/",
                title="Workers Pricing",
                snippet="Paid plan pricing billing free tier.",
                provider_score=0.84,
            ),
        ],
        query="Cloudflare Workers paid plan",
        role="finance",
    )
    assert "/workers/platform/pricing/" in cf_slug[0].url

    gcp_slug = rank_and_format_results(
        [
            SearchCandidate(
                url="https://docs.cloud.google.com/functions/quotas",
                title="Cloud Functions Quotas",
                snippet="Memory and CPU limits quotas.",
                provider_score=0.95,
            ),
            SearchCandidate(
                url="https://docs.cloud.google.com/run/quotas",
                title="Cloud Run Quotas",
                snippet="Memory and CPU limits quotas.",
                provider_score=0.84,
            ),
        ],
        query="Google Cloud Run limits",
        role="engineering",
    )
    assert "/run/quotas" in gcp_slug[0].url

    # 3. Round 3 SEO spam domains lose to official AWS Lambda pricing (and /en_en/ mirror penalized).
    aws_spam = rank_and_format_results(
        [
            SearchCandidate(
                url="https://blog.moldstud.com/aws-lambda-pricing-guide",
                title="AWS Lambda Pricing Guide",
                snippet="Pricing cost billing free tier allowance.",
                provider_score=0.96,
            ),
            SearchCandidate(
                url="https://cloudinsight.cc/aws-lambda-pricing",
                title="AWS Lambda Pricing Explained",
                snippet="Pricing cost billing free tier.",
                provider_score=0.95,
            ),
            SearchCandidate(
                url="https://anygen.io/blog/aws-lambda-pricing",
                title="AWS Lambda Cost Breakdown",
                snippet="Pricing cost billing free tier.",
                provider_score=0.94,
            ),
            SearchCandidate(
                url="https://aws.amazon.com/en_en/lambda/pricing/",
                title="AWS Lambda Pricing Mirror",
                snippet="Pricing cost billing.",
                provider_score=0.90,
            ),
            SearchCandidate(
                url="https://aws.amazon.com/lambda/pricing/",
                title="AWS Lambda Pricing",
                snippet="Serverless compute pricing.",
                provider_score=0.82,
            ),
        ],
        query="AWS Lambda",
        role="finance",
    )
    assert aws_spam[0].url == "https://aws.amazon.com/lambda/pricing/"

    # 4. Reachable primary legal sources (tile.loc.gov, law.cornell.edu) rank above 403/202 justia/courtlistener.
    legal = rank_and_format_results(
        [
            SearchCandidate(
                url="https://supreme.justia.com/cases/federal/us/372/335/",
                title="Gideon v. Wainwright, 372 U.S. 335 (1963)",
                snippet="Supreme Court opinion Gideon v. Wainwright 372 U.S. 335.",
                provider_score=0.92,
            ),
            SearchCandidate(
                url="https://www.courtlistener.com/opinion/106545/gideon-v-wainwright/",
                title="Gideon v. Wainwright, 372 U.S. 335",
                snippet="Supreme Court opinion Gideon v. Wainwright 372 U.S. 335.",
                provider_score=0.92,
            ),
            SearchCandidate(
                url="https://www.law.cornell.edu/supremecourt/text/372/335",
                title="Gideon v. Wainwright, 372 U.S. 335 (1963)",
                snippet="Supreme Court opinion Gideon v. Wainwright 372 U.S. 335.",
                provider_score=0.88,
            ),
            SearchCandidate(
                url="https://tile.loc.gov/storage-services/service/ll/usrep/usrep372/usrep372335/usrep372335.pdf",
                title="U.S. Reports: Gideon v. Wainwright, 372 U.S. 335 (1963)",
                snippet="Supreme Court opinion Gideon v. Wainwright 372 U.S. 335.",
                provider_score=0.88,
            ),
        ],
        query="Gideon v. Wainwright 372 U.S. 335 opinion",
    )
    assert "tile.loc.gov" in legal[0].url
    assert "law.cornell.edu" in legal[1].url

    # 5. SQLite canonical chronology beats /draft/chronology.html.
    sq_chrono = rank_and_format_results(
        [
            SearchCandidate(
                url="https://www.sqlite.org/draft/chronology.html",
                title="History Of SQLite Releases (Draft)",
                snippet="Chronology of SQLite releases.",
                provider_score=0.95,
            ),
            SearchCandidate(
                url="https://www.sqlite.org/chronology.html",
                title="History Of SQLite Releases",
                snippet="Chronology of SQLite releases.",
                provider_score=0.85,
            ),
        ],
        query="SQLite release chronology",
    )
    assert sq_chrono[0].url == "https://www.sqlite.org/chronology.html"


def test_round4_max_fetch_bytes_medal_table_and_rfc_html_over_xml() -> None:
    # 1. Default max_fetch_bytes >= 12 MiB so ~10 MiB SEC 10-K filings are not truncated.
    assert load_settings().max_fetch_bytes >= 12 * 1024 * 1024

    # 2. Dedicated medal_table / /medals pages beat general Olympics overview articles.
    medal_ranked = rank_and_format_results(
        [
            SearchCandidate(
                url="https://en.wikipedia.org/wiki/1992_Summer_Olympics",
                title="1992 Summer Olympics - Wikipedia",
                snippet="1992 Summer Olympics held in Barcelona, medal table overview.",
                provider_score=0.94,
            ),
            SearchCandidate(
                url="https://en.wikipedia.org/wiki/1992_Summer_Olympics_medal_table",
                title="1992 Summer Olympics medal table - Wikipedia",
                snippet="1992 Summer Olympics medal table gold silver bronze.",
                provider_score=0.86,
            ),
        ],
        query="1992 Summer Olympics medal table",
    )
    assert medal_ranked[0].url == "https://en.wikipedia.org/wiki/1992_Summer_Olympics_medal_table"

    # 3. rfc-editor.org/rfc/rfc9113.html beats datatracker HTML and .xml.
    rfc_9113 = rank_and_format_results(
        [
            SearchCandidate(
                url="https://www.rfc-editor.org/rfc/rfc9113.xml",
                title="RFC 9113: HTTP/2 (XML)",
                snippet="RFC 9113 SETTINGS_MAX_FRAME_SIZE HTTP/2 specification.",
                provider_score=0.95,
            ),
            SearchCandidate(
                url="https://datatracker.ietf.org/doc/html/rfc9113",
                title="RFC 9113 - HTTP/2",
                snippet="RFC 9113 SETTINGS_MAX_FRAME_SIZE HTTP/2 specification.",
                provider_score=0.94,
            ),
            SearchCandidate(
                url="https://www.rfc-editor.org/rfc/rfc9113.html",
                title="RFC 9113: HTTP/2",
                snippet="RFC 9113 SETTINGS_MAX_FRAME_SIZE HTTP/2 specification.",
                provider_score=0.88,
            ),
        ],
        query="RFC 9113 SETTINGS_MAX_FRAME_SIZE",
    )
    assert rfc_9113[0].url == "https://www.rfc-editor.org/rfc/rfc9113.html"
    assert rfc_9113[-1].url == "https://www.rfc-editor.org/rfc/rfc9113.xml"


def test_round5_sibling_subdomain_source_search_and_hmh_and_landing_pages() -> None:
    # 1. Sibling subdomain results on same -<token>.sites.hack.produck.dev kept; /login & external spam dropped.
    html = """<html><body>
    <header><a href="/login">Sign in</a></header>
    <main>
      <article>
        <a href="https://brindle-county-pXYZ.sites.hack.produck.dev/register">Register of ordinances</a>
        <p>Maximum deposit updated to 14 weeks.</p>
        <time datetime="2026-12-01">Dec 1, 2026</time>
      </article>
      <article>
        <a href="https://evil.example.com/spam">Unrelated</a>
        <p>Spam link outside site scope.</p>
      </article>
      <article>
        <a href="https://brindle-county-pOTHER.sites.hack.produck.dev/register">Wrong Token</a>
        <p>Different benchmark instance token must be excluded.</p>
      </article>
    </main>
    <footer><a href="/logout">Log out</a></footer>
    </body></html>"""
    cands, _, _ = _candidates_from_html(
        html,
        "https://search-pXYZ.sites.hack.produck.dev/?q=Brindle+County+maximum+deposit",
        "Brindle County maximum deposit",
    )
    urls = [c.url for c in cands]
    assert urls == ["https://brindle-county-pXYZ.sites.hack.produck.dev/register"]
    assert cands[0].date == "2026-12-01"

    # 2. Wikipedia beats ebsco.com and *.wordpress.com on landmark/history queries.
    landmark = rank_and_format_results(
        [
            SearchCandidate(
                url="https://www.ebsco.com/research-starters/history/opening-musee-dorsay",
                title="Opening of the Musée d'Orsay | EBSCO",
                snippet="Musée d'Orsay officially opened in 1986.",
                provider_score=0.95,
            ),
            SearchCandidate(
                url="https://constructionandinfrastructure.wordpress.com/brooklyn-bridge/",
                title="Brooklyn Bridge History",
                snippet="Brooklyn Bridge opened in 1883, Roebling.",
                provider_score=0.95,
            ),
            SearchCandidate(
                url="https://en.wikipedia.org/wiki/Mus%C3%A9e_d%27Orsay",
                title="Musée d'Orsay - Wikipedia",
                snippet="The Musée d'Orsay is a museum in Paris officially opened in 1986.",
                provider_score=0.82,
            ),
        ],
        query="Musée d'Orsay officially opened",
    )
    assert "en.wikipedia.org" in landmark[0].url

    # 3. Specific pricing page beats generic landing page cloud.google.com/run for finance role.
    gcp_fin = rank_and_format_results(
        [
            SearchCandidate(
                url="https://cloud.google.com/run",
                title="Cloud Run",
                snippet="Build and deploy scalable apps on Cloud Run. Pricing info available.",
                provider_score=0.95,
            ),
            SearchCandidate(
                url="https://cloud.google.com/run/pricing",
                title="Cloud Run Pricing",
                snippet="Cloud Run billing and pricing.",
                provider_score=0.84,
            ),
        ],
        query="Google Cloud Run",
        role="finance",
    )
    assert gcp_fin[0].url == "https://cloud.google.com/run/pricing"
