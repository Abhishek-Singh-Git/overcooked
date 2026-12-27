"""URL validation, SSRF protection, canonicalization, and date normalization."""

from __future__ import annotations

import ipaddress
import re
import socket
from datetime import date, datetime, timezone
from email.utils import parsedate_to_datetime
from urllib.parse import parse_qsl, unquote, urlencode, urlparse, urlunparse

TRACKING_PARAMS = {
    "utm_source",
    "utm_medium",
    "utm_campaign",
    "utm_term",
    "utm_content",
    "utm_id",
    "fbclid",
    "gclid",
    "ref",
    "ref_src",
    "mc_cid",
    "mc_eid",
    "igshid",
}

ISO_DATE_RE = re.compile(r"(?<!\d)(19\d{2}|20\d{2})-(\d{1,2})-(\d{1,2})(?!\d)")
SLASH_DATE_RE = re.compile(r"(?<!\d)(19\d{2}|20\d{2})/(\d{1,2})/(\d{1,2})(?!\d)")
MONTH_NAME_DATE_RE = re.compile(
    r"\b(Jan(?:uary)?|Feb(?:ruary)?|Mar(?:ch)?|Apr(?:il)?|May|Jun(?:e)?|"
    r"Jul(?:y)?|Aug(?:ust)?|Sep(?:t(?:ember)?)?|Oct(?:ober)?|Nov(?:ember)?|"
    r"Dec(?:ember)?)\s+(\d{1,2}),?\s+(19\d{2}|20\d{2})\b",
    re.IGNORECASE,
)
DAY_MONTH_YEAR_RE = re.compile(
    r"\b(\d{1,2})\s+(Jan(?:uary)?|Feb(?:ruary)?|Mar(?:ch)?|Apr(?:il)?|May|Jun(?:e)?|"
    r"Jul(?:y)?|Aug(?:ust)?|Sep(?:t(?:ember)?)?|Oct(?:ober)?|Nov(?:ember)?|"
    r"Dec(?:ember)?)\s+(19\d{2}|20\d{2})\b",
    re.IGNORECASE,
)

MONTH_MAP = {
    "jan": 1,
    "feb": 2,
    "mar": 3,
    "apr": 4,
    "may": 5,
    "jun": 6,
    "jul": 7,
    "aug": 8,
    "sep": 9,
    "oct": 10,
    "nov": 11,
    "dec": 12,
}

TOKEN_RE = re.compile(r"[a-z0-9]{2,}")

STOP_WORDS = {
    "the",
    "and",
    "for",
    "that",
    "with",
    "from",
    "this",
    "what",
    "when",
    "where",
    "which",
    "who",
    "how",
    "are",
    "was",
    "were",
    "been",
    "have",
    "has",
    "had",
    "not",
    "but",
    "you",
    "your",
    "into",
    "than",
    "then",
    "its",
    "does",
    "did",
    "about",
    "give",
    "use",
    "per",
    "both",
    "only",
    "more",
    "most",
    "can",
    "may",
    "will",
}


class UnsafeURLError(ValueError):
    """Raised when a URL fails scheme or SSRF checks."""


def is_valid_http_url(url: str) -> bool:
    try:
        parsed = urlparse(url.strip())
    except ValueError:
        return False
    return parsed.scheme in {"http", "https"} and bool(parsed.netloc) and bool(parsed.hostname)


def _is_blocked_ip(ip_obj: ipaddress.IPv4Address | ipaddress.IPv6Address) -> bool:
    return (
        ip_obj.is_private
        or ip_obj.is_loopback
        or ip_obj.is_link_local
        or ip_obj.is_multicast
        or ip_obj.is_reserved
        or ip_obj.is_unspecified
    )


def validate_public_url(url: str, *, allow_private_hosts: bool = False) -> str:
    """Validate that a URL is HTTP(S) and does not resolve to private/internal networks."""
    cleaned = url.strip()
    if not is_valid_http_url(cleaned):
        raise UnsafeURLError("URL must be a valid http:// or https:// address.")

    parsed = urlparse(cleaned)
    host = (parsed.hostname or "").strip().lower()
    if not host:
        raise UnsafeURLError("URL is missing a hostname.")

    if not allow_private_hosts:
        if host in {"localhost", "metadata.google.internal"} or host.endswith(".localhost") or host.endswith(".local"):
            raise UnsafeURLError(f"Access to internal host '{host}' is blocked.")
        try:
            direct_ip = ipaddress.ip_address(host)
        except ValueError:
            direct_ip = None
        if direct_ip is not None and _is_blocked_ip(direct_ip):
            raise UnsafeURLError("Access to private or loopback IP addresses is blocked.")

        if direct_ip is None:
            try:
                infos = socket.getaddrinfo(host, parsed.port or (443 if parsed.scheme == "https" else 80), type=socket.SOCK_STREAM)
            except socket.gaierror:
                # Let httpx handle DNS failure cleanly as not_found/network error if host doesn't resolve.
                return cleaned
            for info in infos:
                addr = info[4][0]
                try:
                    resolved = ipaddress.ip_address(addr)
                except ValueError:
                    continue
                if _is_blocked_ip(resolved):
                    raise UnsafeURLError(f"Host '{host}' resolves to a blocked private/internal address.")
    return cleaned


def unwrap_viewer_url(url: str) -> str:
    """Unwrap SEC EDGAR Inline XBRL JS viewer URLs (/ix?doc=/Archives/...) to the direct HTML filing."""
    raw = (url or "").strip()
    if not raw or "ix" not in raw.lower():
        return raw
    try:
        parsed = urlparse(raw)
        host = (parsed.hostname or "").lower()
        path = (parsed.path or "").lower()
        if not (host == "sec.gov" or host.endswith(".sec.gov")):
            return raw
        if path not in {"/ix", "/ix.html"}:
            return raw
        params = dict(parse_qsl(parsed.query, keep_blank_values=False))
        doc_path = unquote(params.get("doc") or "").strip()
        if doc_path.startswith("/Archives/"):
            return urlunparse(("https", parsed.netloc or "www.sec.gov", doc_path, "", "", ""))
        if doc_path.startswith(("http://", "https://")):
            doc_parsed = urlparse(doc_path)
            doc_host = (doc_parsed.hostname or "").lower()
            if doc_host == "sec.gov" or doc_host.endswith(".sec.gov"):
                return doc_path
    except ValueError:
        return raw
    return raw


def canonicalize_url(url: str) -> str:
    """Normalize a URL for deduplication while preserving meaningful query params."""
    parsed = urlparse(url.strip())
    scheme = parsed.scheme.lower()
    hostname = (parsed.hostname or "").lower()
    if hostname.startswith("www."):
        hostname = hostname[4:]
    port = parsed.port
    default_port = (scheme == "http" and port == 80) or (scheme == "https" and port == 443)
    netloc = hostname if (port is None or default_port) else f"{hostname}:{port}"

    path = re.sub(r"/{2,}", "/", parsed.path or "/")
    if len(path) > 1 and path.endswith("/"):
        path = path[:-1]

    filtered_params = [
        (k, v)
        for k, v in parse_qsl(parsed.query, keep_blank_values=True)
        if k.lower() not in TRACKING_PARAMS
    ]
    filtered_params.sort()
    query = urlencode(filtered_params)
    return urlunparse((scheme, netloc, path, "", query, ""))


def extract_domain(url: str) -> str:
    try:
        host = (urlparse(url).hostname or "").lower()
    except ValueError:
        return ""
    return host[4:] if host.startswith("www.") else host


def _safe_iso_date(year: int, month: int, day: int) -> str | None:
    try:
        dt = date(year, month, day)
    except ValueError:
        return None
    if dt.year < 1970 or dt.year > 2100:
        return None
    return dt.isoformat()


def normalize_date(raw: str | None) -> str | None:
    """Parse a real date string into YYYY-MM-DD, or return None. Never invent dates."""
    if not raw:
        return None
    text = raw.strip()
    if not text:
        return None

    m = ISO_DATE_RE.search(text)
    if m:
        return _safe_iso_date(int(m.group(1)), int(m.group(2)), int(m.group(3)))

    m = SLASH_DATE_RE.search(text)
    if m:
        return _safe_iso_date(int(m.group(1)), int(m.group(2)), int(m.group(3)))

    m = MONTH_NAME_DATE_RE.search(text)
    if m:
        month = MONTH_MAP.get(m.group(1)[:3].lower())
        if month:
            return _safe_iso_date(int(m.group(3)), month, int(m.group(2)))

    m = DAY_MONTH_YEAR_RE.search(text)
    if m:
        month = MONTH_MAP.get(m.group(2)[:3].lower())
        if month:
            return _safe_iso_date(int(m.group(3)), month, int(m.group(1)))

    try:
        dt = parsedate_to_datetime(text)
        return _safe_iso_date(dt.year, dt.month, dt.day)
    except (TypeError, ValueError, IndexError):
        return None


def days_old(iso_date: str | None, *, today: date | None = None) -> int | None:
    if not iso_date:
        return None
    try:
        parsed = date.fromisoformat(iso_date)
    except ValueError:
        return None
    ref = today or datetime.now(timezone.utc).date()
    return (ref - parsed).days


def tokenize_keywords(text: str, *, include_stop_words: bool = False) -> list[str]:
    tokens = TOKEN_RE.findall(text.lower())
    if include_stop_words:
        return tokens
    return [t for t in tokens if t not in STOP_WORDS]


def same_host(url_a: str, url_b: str) -> bool:
    try:
        return (urlparse(url_a).hostname or "").lower() == (urlparse(url_b).hostname or "").lower()
    except ValueError:
        return False
