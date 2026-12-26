"""Unit tests for normalization, freshness, embedded JSON replies, and clamping."""

from __future__ import annotations

from datetime import date, timedelta

from app.extraction.html import clamp_utf8_content, parse_page
from app.search.normalize import canonicalize_url, normalize_date
from app.search.ranking import SearchCandidate, rank_and_format_results


def test_url_canonicalization_strips_tracking() -> None:
    a = canonicalize_url("https://WWW.Example.com/path/?utm_source=abc&id=7#top")
    b = canonicalize_url("https://example.com/path?id=7&fbclid=xyz")
    assert a == b


def test_date_normalization_never_invents() -> None:
    assert normalize_date("2026-12-26T09:00:00Z") == "2026-12-26"
    assert normalize_date("December 15, 2026") == "2026-12-15"
    assert normalize_date("15 Dec 2026") == "2026-12-15"
    assert normalize_date("no date here at all") is None
    assert normalize_date("") is None


def test_freshness_prefers_recent_and_drops_stale() -> None:
    recent = (date.today() - timedelta(days=5)).isoformat()
    stale = (date.today() - timedelta(days=120)).isoformat()
    cands = [
        SearchCandidate(url="https://example.org/old", title="Old article", snippet="test topic", date=stale, provider_score=0.95),
        SearchCandidate(url="https://example.org/new", title="New article", snippet="test topic", date=recent, provider_score=0.70),
    ]
    ranked = rank_and_format_results(cands, query="test topic", max_age_days=30)
    assert len(ranked) == 1
    assert ranked[0].url == "https://example.org/new"


def test_embedded_json_replies_extracted() -> None:
    html = """<html><head><title>Tidepool Forum</title></head><body>
    <div id="app">Loading...</div>
    <script id="__NEXT_DATA__" type="application/json">
    {"props":{"pageProps":{"replies":[{"author":"Sam","body":"Replace the thermal fuse to stop the pump tripping after 20 minutes."}]}}}
    </script></body></html>"""
    parsed = parse_page(html, content_type="text/html")
    assert any("thermal fuse" in s.content for s in parsed.slices)


def test_clamp_utf8_content_preserves_valid_utf8() -> None:
    raw = ("héllo wörld " * 200).strip()
    clamped, truncated = clamp_utf8_content(raw, 100)
    assert truncated is True
    assert len(clamped.encode("utf-8")) <= 100
