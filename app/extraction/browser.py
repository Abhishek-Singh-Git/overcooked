"""Optional Playwright fallback, JS-shell detection, and safe JSON API recovery."""

from __future__ import annotations

import asyncio
import hashlib
import json
import re
import time
from collections import OrderedDict
from dataclasses import dataclass
from typing import Any
from urllib.parse import urljoin, urlparse

from bs4 import BeautifulSoup

import app.extraction.html as html_mod
from app.config import Settings
from app.extraction.fetch import FetchResult, fetch_same_host_json_apis, same_origin
from app.extraction.html import ExtractedSlice, ParsedPage, parse_page
from app.models.contracts import MAX_SLICE_ID_LEN, WarningItem
from app.search.normalize import UnsafeURLError, is_valid_http_url, validate_public_url

BLOCKED_RESOURCE_TYPES = {"image", "media", "font"}
MAX_BROWSER_TIMEOUT_SECONDS = 7.0
DEFAULT_BROWSER_TIMEOUT_SECONDS = 6.5
THIN_PAGE_CHAR_THRESHOLD = 300
THIN_WITH_PLACEHOLDER_THRESHOLD = 400
DOMINANT_PLACEHOLDER_THRESHOLD = 1200
HYBRID_SCRIPT_CHAR_THRESHOLD = 4000
REPLY_API_TERMS = ("repl", "comment", "post", "message", "thread", "discussion")
REPLY_CONTAINER_RE = re.compile(r"(?:replies|comments|messages|discussion)", re.IGNORECASE)
DOMINANT_JS_REQUIRED_RE = re.compile(
    r"\b("
    r"loading\.{2,}|"
    r"loading\s+(?:replies|comments|posts|messages|content|data|thread|discussion)|"
    r"fetching\s+(?:replies|comments|posts|messages|data|thread|discussion)|"
    r"enable\s+javascript|"
    r"requires\s+javascript|"
    r"javascript\s+(?:is\s+required|must\s+be\s+enabled|disabled)|"
    r"turn\s+on\s+javascript|"
    r"you\s+need\s+to\s+enable\s+javascript|"
    r"browser\s+does\s+not\s+support\s+javascript|"
    r"checking\s+your\s+browser"
    r")\b",
    re.IGNORECASE,
)

_DYNAMIC_CACHE_MAX_ENTRIES = 64
_DYNAMIC_CACHE_TTL_SECONDS = 300.0
_dynamic_cache: OrderedDict[tuple[str, str], tuple[float, ParsedPage]] = OrderedDict()

LOADING_PLACEHOLDER_RE = re.compile(
    r"\b("
    r"loading\.{2,}|"
    r"loading\s+(?:replies|comments|posts|messages|content|data|thread|discussion|results|page)|"
    r"fetching\s+(?:replies|comments|posts|messages|data|thread|discussion)|"
    r"please\s+wait\s+(?:while|for)|"
    r"enable\s+javascript|"
    r"requires\s+javascript|"
    r"javascript\s+(?:is\s+required|must\s+be\s+enabled|disabled)|"
    r"turn\s+on\s+javascript|"
    r"you\s+need\s+to\s+enable\s+javascript|"
    r"browser\s+does\s+not\s+support\s+javascript|"
    r"checking\s+your\s+browser"
    r")\b",
    re.IGNORECASE,
)

EMPTY_CONTAINER_RE = re.compile(r"(?:replies|comments|messages|posts|thread|discussion|app|root)", re.IGNORECASE)

API_ATTR_NAMES = (
    "data-api",
    "data-api-url",
    "data-url",
    "data-endpoint",
    "data-fetch",
    "data-src",
    "data-feed",
    "data-replies-url",
    "data-comments-url",
    "data-posts-url",
    "data-thread-url",
)

SCRIPT_CALL_URL_RE = re.compile(
    r"""(?:fetch|axios\.(?:get|request)|\$\.getJSON|\$\.get|open\s*\(\s*["']GET["']\s*,)\s*\(\s*["'`]([^"'`\r\n]{2,260})["'`]""",
    re.IGNORECASE,
)
SCRIPT_AJAX_URL_RE = re.compile(
    r"""\b(?:url|apiUrl|endpoint|repliesUrl|commentsUrl|dataUrl|feedUrl)\s*[:=]\s*["'`]([^"'`\r\n]{2,260})["'`]""",
    re.IGNORECASE,
)
SCRIPT_API_PATH_RE = re.compile(
    r"""["'`]((?:https?://[^"'`\s]{3,240})?/(?:api|v\d+|replies|comments|posts|messages|threads?|discussions?|feed)/[^"'`\s<>]{0,200}|[^"'`\s<>]{1,200}\.json(?:\?[^"'`\s<>]{0,120})?)["'`]""",
    re.IGNORECASE,
)

SKIP_EXT_RE = re.compile(
    r"\.(?:js|mjs|cjs|css|map|png|jpe?g|gif|webp|svg|ico|woff2?|ttf|eot|mp4|webm|mp3|pdf|zip)(?:$|\?)",
    re.IGNORECASE,
)
PRIORITY_API_TERMS = ("repl", "comment", "post", "message", "thread", "discussion", "topic", "item", "api", "feed")


@dataclass
class BrowserStatus:
    available: bool
    reason: str


def get_browser_status() -> BrowserStatus:
    try:
        import playwright  # noqa: F401
    except ImportError:
        return BrowserStatus(available=False, reason="Playwright is not installed; using HTTPX + embedded JSON extraction.")
    return BrowserStatus(available=True, reason="Playwright available for JS-rendered fallback.")


def clear_dynamic_cache() -> None:
    """Clear the in-memory cache of dynamically resolved pages."""
    _dynamic_cache.clear()


def _cache_key(url: str, raw_body: str) -> tuple[str, str]:
    digest = hashlib.sha1(raw_body.encode("utf-8", errors="ignore")).hexdigest()[:16]
    return (url.strip(), digest)


def _get_cached_dynamic(url: str, raw_body: str) -> ParsedPage | None:
    key = _cache_key(url, raw_body)
    item = _dynamic_cache.get(key)
    if item is None:
        return None
    ts, parsed = item
    if (time.monotonic() - ts) > _DYNAMIC_CACHE_TTL_SECONDS:
        _dynamic_cache.pop(key, None)
        return None
    _dynamic_cache.move_to_end(key)
    return parsed


def _set_cached_dynamic(url: str, raw_body: str, parsed: ParsedPage) -> None:
    key = _cache_key(url, raw_body)
    _dynamic_cache[key] = (time.monotonic(), parsed)
    _dynamic_cache.move_to_end(key)
    while len(_dynamic_cache) > _DYNAMIC_CACHE_MAX_ENTRIES:
        _dynamic_cache.popitem(last=False)


def _clean_candidate_api_url(raw: str, base_url: str) -> str | None:
    candidate = raw.strip()
    if not candidate or len(candidate) > 300:
        return None
    if any(ch in candidate for ch in ("{", "}", "$", " ", "\t", "\n", "\r", "\\", "<", ">")):
        return None
    if candidate.startswith(("javascript:", "mailto:", "data:", "blob:", "#")):
        return None
    if SKIP_EXT_RE.search(candidate):
        return None
    resolved = urljoin(base_url, candidate)
    if not is_valid_http_url(resolved):
        return None
    if not same_origin(base_url, resolved):
        return None
    # Skip exact self URL unless it explicitly looks like a JSON endpoint.
    parsed_res = urlparse(resolved)
    parsed_base = urlparse(base_url)
    if (parsed_res.path == parsed_base.path and parsed_res.query == parsed_base.query) and not parsed_res.path.lower().endswith(".json"):
        return None
    return resolved


def _api_priority(url: str) -> tuple[int, str]:
    low = url.lower()
    hits = sum(1 for term in PRIORITY_API_TERMS if term in low)
    if low.endswith(".json") or ".json?" in low:
        hits += 2
    return (-hits, url)


def discover_same_host_api_urls(raw_html: str, base_url: str, *, limit: int = 5) -> list[str]:
    """Discover safe same-host JSON/API endpoints referenced by HTML attributes or inline scripts."""
    if not raw_html or not is_valid_http_url(base_url):
        return []

    raw_candidates: list[str] = []

    # Reuse extractor's helper when available without failing if not yet merged.
    ext_fn = getattr(html_mod, "detect_dynamic_api_urls", None)
    if callable(ext_fn):
        try:
            ext_urls = ext_fn(raw_html, base_url)
            if isinstance(ext_urls, list):
                raw_candidates.extend(str(u) for u in ext_urls if isinstance(u, str))
        except Exception:
            pass

    if "<" in raw_html:
        try:
            soup = BeautifulSoup(raw_html, "html.parser")
            for attr in API_ATTR_NAMES:
                for el in soup.find_all(attrs={attr: True}):
                    val = el.get(attr)
                    if isinstance(val, str):
                        raw_candidates.append(val)
            for script in soup.find_all("script"):
                if script.get("src"):
                    continue
                body = script.string or script.get_text() or ""
                if not body:
                    continue
                for pat in (SCRIPT_CALL_URL_RE, SCRIPT_AJAX_URL_RE, SCRIPT_API_PATH_RE):
                    for match in pat.finditer(body):
                        raw_candidates.append(match.group(1))
        except Exception:
            pass

    deduped: list[str] = []
    seen: set[str] = set()
    for raw in raw_candidates:
        cleaned = _clean_candidate_api_url(raw, base_url)
        if cleaned and cleaned not in seen:
            seen.add(cleaned)
            deduped.append(cleaned)

    deduped.sort(key=_api_priority)
    return deduped[:limit]


def _has_loading_placeholder(parsed: ParsedPage, raw_html: str, *, check_raw_noscript: bool = True) -> bool:
    combined = " ".join(s.content for s in parsed.slices)[:4000]
    if LOADING_PLACEHOLDER_RE.search(combined):
        return True
    # Check <noscript> JS-required messaging only when extracted content is still sparse.
    if check_raw_noscript and sum(len(s.content) for s in parsed.slices) < 1200:
        if "<noscript" in raw_html.lower() and LOADING_PLACEHOLDER_RE.search(raw_html[:8000]):
            return True
    return False


def _has_empty_dynamic_container(raw_html: str) -> bool:
    low = raw_html.lower()
    if "<script" not in low:
        return False
    try:
        soup = BeautifulSoup(raw_html, "html.parser")
    except Exception:
        return False
    for el in soup.find_all(["div", "section", "ul", "ol", "main"]):
        ident = " ".join(
            [
                str(el.get("id") or ""),
                " ".join(el.get("class") or []) if isinstance(el.get("class"), list) else str(el.get("class") or ""),
            ]
        )
        if not ident or not EMPTY_CONTAINER_RE.search(ident):
            continue
        text = el.get_text(" ", strip=True)
        if not text or LOADING_PLACEHOLDER_RE.search(text):
            return True
    return False


def _has_empty_reply_container(raw_html: str) -> bool:
    if "<script" not in raw_html.lower():
        return False
    try:
        soup = BeautifulSoup(raw_html, "html.parser")
    except Exception:
        return False
    for el in soup.find_all(["div", "section", "ul", "ol"]):
        ident = " ".join(
            [
                str(el.get("id") or ""),
                " ".join(el.get("class") or []) if isinstance(el.get("class"), list) else str(el.get("class") or ""),
            ]
        )
        if not ident or not REPLY_CONTAINER_RE.search(ident):
            continue
        text = el.get_text(" ", strip=True)
        if not text or LOADING_PLACEHOLDER_RE.search(text):
            return True
    return False


def has_reply_api_hint(parsed: ParsedPage, raw_html: str, base_url: str) -> bool:
    """Return True for hybrid pages (<4000 chars) with empty reply containers AND reply/comment API URLs."""
    if any(w.code in {"login_required", "not_found"} for w in parsed.warnings):
        return False
    total_chars = sum(len(s.content) for s in parsed.slices)
    if total_chars >= HYBRID_SCRIPT_CHAR_THRESHOLD:
        return False
    if not _has_empty_reply_container(raw_html):
        return False
    api_urls = discover_same_host_api_urls(raw_html, base_url, limit=5)
    return any(any(term in u.lower() for term in REPLY_API_TERMS) for u in api_urls)


def _has_dominant_js_placeholder(parsed: ParsedPage, raw_html: str) -> bool:
    combined = " ".join(s.content for s in parsed.slices)[:1600]
    total_chars = sum(len(s.content) for s in parsed.slices)
    if total_chars < DOMINANT_PLACEHOLDER_THRESHOLD and DOMINANT_JS_REQUIRED_RE.search(combined):
        return True
    return False


def looks_like_thin_or_js_shell(parsed: ParsedPage, raw_html: str, base_url: str) -> bool:
    """Return True ONLY for genuinely thin/empty JS shells (never login/404 or normal content pages)."""
    if any(w.code in {"login_required", "not_found"} for w in parsed.warnings):
        return False

    if not parsed.slices:
        return True

    total_chars = sum(len(s.content) for s in parsed.slices)
    if total_chars < THIN_PAGE_CHAR_THRESHOLD:
        return True

    if total_chars < THIN_WITH_PLACEHOLDER_THRESHOLD:
        return _has_loading_placeholder(parsed, raw_html)

    # For >= 400-char pages, only trigger Playwright when explicit JS-required/loading text dominates.
    return _has_dominant_js_placeholder(parsed, raw_html)


def _is_unresolved_js_shell(parsed: ParsedPage, raw_html: str, *, added_json_chars: int = 0) -> bool:
    """Stricter check for whether to emit a partial warning after fallback attempts."""
    if not parsed.slices:
        return True
    if added_json_chars >= THIN_PAGE_CHAR_THRESHOLD:
        return False
    if _has_loading_placeholder(parsed, raw_html):
        return True
    total_chars = sum(len(s.content) for s in parsed.slices)
    if total_chars < THIN_PAGE_CHAR_THRESHOLD and _has_empty_dynamic_container(raw_html):
        return True
    return False


async def fetch_with_browser_if_available(
    url: str,
    *,
    timeout_seconds: float = DEFAULT_BROWSER_TIMEOUT_SECONDS,
    allow_private_hosts: bool = False,
    capture_json: bool = True,
    max_json_responses: int = 8,
    max_json_bytes: int = 512 * 1024,
    max_html_bytes: int = 2 * 1024 * 1024,
) -> FetchResult | None:
    """Render a JS page safely with Playwright when installed, capturing same-host JSON XHR responses."""
    try:
        validated_url = validate_public_url(url, allow_private_hosts=allow_private_hosts)
    except UnsafeURLError:
        return None

    try:
        from playwright.async_api import async_playwright
    except ImportError:
        return None

    budget = max(1.0, min(float(timeout_seconds), MAX_BROWSER_TIMEOUT_SECONDS))
    deadline = time.monotonic() + budget
    goto_timeout_ms = max(1000, int(budget * 700))

    async def _render() -> FetchResult | None:
        captured_json: list[tuple[str, str]] = []
        captured_seen: set[str] = set()
        captured_bytes = 0
        capture_tasks: list[asyncio.Task[None]] = []
        host_allowed_cache: dict[str, bool] = {}

        def _is_host_allowed(target_url: str, *, force_check: bool = False) -> bool:
            if allow_private_hosts:
                return is_valid_http_url(target_url)
            if not target_url.startswith(("http://", "https://")):
                return False
            host = (urlparse(target_url).hostname or "").lower()
            if not force_check and host in host_allowed_cache:
                return host_allowed_cache[host]
            try:
                validate_public_url(target_url, allow_private_hosts=False)
            except UnsafeURLError:
                if host:
                    host_allowed_cache[host] = False
                return False
            if host:
                host_allowed_cache[host] = True
            return True

        async def _capture_response(response: Any) -> None:
            nonlocal captured_bytes
            try:
                if not capture_json or len(captured_json) >= max_json_responses or captured_bytes >= max_json_bytes:
                    return
                if not (200 <= int(response.status) < 300):
                    return
                resp_url = str(response.url)
                if resp_url in captured_seen:
                    return
                if not same_origin(validated_url, resp_url):
                    return
                if not _is_host_allowed(resp_url):
                    return

                req_type = ""
                try:
                    req_type = str(response.request.resource_type or "").lower()
                except Exception:
                    pass
                ct = str(response.headers.get("content-type", "")).lower()
                low_url = resp_url.lower()
                looks_json = (
                    "json" in ct
                    or low_url.endswith(".json")
                    or ".json?" in low_url
                    or (req_type in {"xhr", "fetch"} and "/api/" in low_url)
                )
                if not looks_json:
                    return

                raw = await response.body()
                if not raw or captured_bytes + len(raw) > max_json_bytes:
                    return
                text = raw.decode("utf-8", errors="replace").strip()
                if not text or not text.startswith(("{", "[")):
                    return
                json.loads(text)
                captured_seen.add(resp_url)
                captured_bytes += len(raw)
                captured_json.append((resp_url, text))
            except Exception:
                return

        async with async_playwright() as p:
            browser = await p.chromium.launch(headless=True)
            context = None
            page = None
            try:
                context = await browser.new_context(ignore_https_errors=False)
                page = await context.new_page()

                async def _route_handler(route: Any) -> None:
                    req = route.request
                    req_url = str(req.url)
                    req_type = str(req.resource_type or "").lower()
                    if req_type in BLOCKED_RESOURCE_TYPES:
                        await route.abort()
                        return
                    if req_url.startswith(("http://", "https://")):
                        is_nav = False
                        try:
                            is_nav = bool(req.is_navigation_request())
                        except Exception:
                            pass
                        if not _is_host_allowed(req_url, force_check=is_nav):
                            await route.abort("blockedbyclient")
                            return
                        await route.continue_()
                        return
                    if req_url.startswith(("about:", "data:", "blob:")):
                        await route.continue_()
                        return
                    await route.abort("blockedbyclient")

                await page.route("**/*", _route_handler)

                if capture_json:
                    def _on_response(resp: Any) -> None:
                        if len(capture_tasks) < max_json_responses * 2:
                            capture_tasks.append(asyncio.create_task(_capture_response(resp)))

                    page.on("response", _on_response)

                resp = await page.goto(validated_url, wait_until="domcontentloaded", timeout=goto_timeout_ms)

                remaining_ms = int((deadline - time.monotonic() - 1.2) * 1000)
                if remaining_ms > 200:
                    try:
                        await page.wait_for_load_state("networkidle", timeout=min(remaining_ms, 3500))
                    except Exception:
                        pass

                # Brief settle tick if XHR hasn't landed yet or shell still shows loading text.
                remaining_after_idle = deadline - time.monotonic() - 0.8
                if remaining_after_idle > 0.25 and not captured_json:
                    try:
                        snippet = (await page.evaluate("() => (document.body && document.body.innerText || '').slice(0, 600)")) or ""
                        if not str(snippet).strip() or LOADING_PLACEHOLDER_RE.search(str(snippet)):
                            await page.wait_for_timeout(min(500, int(remaining_after_idle * 1000)))
                    except Exception:
                        pass

                if capture_tasks:
                    gather_timeout = max(0.1, min(1.0, deadline - time.monotonic() - 0.3))
                    try:
                        await asyncio.wait_for(
                            asyncio.gather(*capture_tasks, return_exceptions=True),
                            timeout=gather_timeout,
                        )
                    except Exception:
                        for task in capture_tasks:
                            if not task.done():
                                task.cancel()

                final_url = page.url or validated_url
                try:
                    final_url = validate_public_url(final_url, allow_private_hosts=allow_private_hosts)
                except UnsafeURLError:
                    return None

                html_text = await page.content()
                truncated = False
                encoded = html_text.encode("utf-8")
                if len(encoded) > max_html_bytes:
                    html_text = encoded[:max_html_bytes].decode("utf-8", errors="ignore")
                    truncated = True

                status_code = int(resp.status) if resp else 200
                return FetchResult(
                    url=url,
                    final_url=final_url,
                    status_code=status_code,
                    content_type="text/html; charset=utf-8",
                    body=html_text,
                    headers={"content-type": "text/html; charset=utf-8"},
                    truncated=truncated,
                    from_cache=False,
                    captured_json=captured_json,
                )
            finally:
                for task in capture_tasks:
                    if not task.done():
                        task.cancel()
                if page is not None:
                    try:
                        await page.close()
                    except Exception:
                        pass
                if context is not None:
                    try:
                        await context.close()
                    except Exception:
                        pass
                try:
                    await browser.close()
                except Exception:
                    pass

    try:
        return await asyncio.wait_for(_render(), timeout=budget + 0.5)
    except Exception:
        return None


def _collect_json_entries(obj: Any, depth: int = 0) -> list[str]:
    if depth > 6:
        return []
    out: list[str] = []
    if isinstance(obj, dict):
        text_val = obj.get("body") or obj.get("content") or obj.get("text") or obj.get("message") or obj.get("articleBody") or obj.get("comment")
        if isinstance(text_val, str) and len(text_val.strip()) >= 10:
            author = obj.get("author") or obj.get("user") or obj.get("username") or ""
            if isinstance(author, dict):
                author = author.get("name") or author.get("username") or ""
            date_val = obj.get("date") or obj.get("created_at") or obj.get("timestamp") or obj.get("datePublished") or ""
            title_val = obj.get("title") or obj.get("name") or ""
            header_parts = [str(p).strip() for p in (title_val, author, date_val) if p and isinstance(p, (str, int))]
            prefix = f"[{' · '.join(header_parts)}] " if header_parts else ""
            cleaned = re.sub(r"\s+", " ", text_val).strip()
            out.append(f"{prefix}{cleaned}")
        else:
            for val in obj.values():
                if isinstance(val, (dict, list)):
                    out.extend(_collect_json_entries(val, depth + 1))
    elif isinstance(obj, list):
        for item in obj[:200]:
            out.extend(_collect_json_entries(item, depth + 1))
    return out


def _find_json_date_simple(obj: Any, depth: int = 0) -> str | None:
    from app.search.normalize import normalize_date

    if depth > 5:
        return None
    if isinstance(obj, dict):
        for key in ("datePublished", "dateCreated", "dateModified", "published_at", "pubDate", "created_at", "date", "timestamp"):
            val = obj.get(key)
            if isinstance(val, str):
                parsed = normalize_date(val)
                if parsed:
                    return parsed
        for val in obj.values():
            found = _find_json_date_simple(val, depth + 1)
            if found:
                return found
    elif isinstance(obj, list):
        for item in obj[:25]:
            found = _find_json_date_simple(item, depth + 1)
            if found:
                return found
    return None


def _parse_json_payload_to_page(source_url: str, json_text: str) -> ParsedPage | None:
    try:
        data = json.loads(json_text)
    except json.JSONDecodeError:
        return None

    json_date = _find_json_date_simple(data)
    entries = _collect_json_entries(data)
    if entries:
        formatted = "\n\n".join(entries)
        parsed = parse_page(formatted, content_type="text/plain", status_code=200, truncated=False)
        parsed.date = parsed.date or json_date
        label = (urlparse(source_url).path.strip("/").split("/")[-1] or "api").replace("-", " ")[:40]
        for idx, sl in enumerate(parsed.slices, start=1):
            suffix = "" if len(parsed.slices) == 1 else f" (part {idx})"
            sl.title = f"Loaded entries ({label}){suffix}"[:140]
        return parsed

    # Fall back to raw JSON parsing when structure isn't reply/post-shaped.
    if isinstance(data, (dict, list)) and len(json_text) >= 40:
        parsed = parse_page(json_text, content_type="application/json", status_code=200, truncated=False)
        parsed.date = parsed.date or json_date
        return parsed
    return None


def _is_duplicate_of_existing(new_content: str, existing_blob_low: str) -> bool:
    if not existing_blob_low:
        return False
    lines = [re.sub(r"\s+", " ", ln).strip().lower() for ln in new_content.splitlines()]
    substantive = [ln for ln in lines if len(ln) >= 25]
    if not substantive:
        compact = re.sub(r"\s+", " ", new_content).strip().lower()
        return bool(compact) and compact in existing_blob_low
    hits = 0
    for ln in substantive:
        # Strip leading [author · date] header when matching against rendered DOM text.
        probe = re.sub(r"^\[[^\]]+\]\s*", "", ln)
        sample = probe[:80] if len(probe) >= 25 else ln[:80]
        if sample and sample in existing_blob_low:
            hits += 1
    return (hits / len(substantive)) >= 0.7


def _merge_warnings(base: list[WarningItem], extra: list[WarningItem]) -> list[WarningItem]:
    merged = list(base)
    seen = {(w.code, w.detail[:80]) for w in merged}
    for w in extra:
        key = (w.code, w.detail[:80])
        if key not in seen:
            seen.add(key)
            merged.append(w)
    return merged


def _ensure_unique_slice_id(slice_id: str, used_ids: set[str]) -> str:
    candidate = slice_id[:MAX_SLICE_ID_LEN]
    if candidate not in used_ids:
        used_ids.add(candidate)
        return candidate
    idx = 2
    while True:
        suffix = f"-api-{idx}"
        cand = candidate[: MAX_SLICE_ID_LEN - len(suffix)] + suffix
        if cand not in used_ids:
            used_ids.add(cand)
            return cand
        idx += 1


def merge_json_payloads_into_page(base_parsed: ParsedPage, json_payloads: list[tuple[str, str]]) -> ParsedPage:
    """Append non-duplicate slices parsed from captured/probed JSON payloads onto base_parsed."""
    if not json_payloads:
        return base_parsed

    slices: list[ExtractedSlice] = list(base_parsed.slices)
    warnings: list[WarningItem] = list(base_parsed.warnings)
    pub_date = base_parsed.date
    used_ids = {s.slice_id for s in slices}
    existing_low = re.sub(r"\s+", " ", " ".join(s.content for s in slices)).lower()
    seen_payloads: set[str] = set()

    for src_url, raw_json in json_payloads:
        digest = hashlib.sha1(raw_json.encode("utf-8", errors="ignore")).hexdigest()[:16]
        if digest in seen_payloads:
            continue
        seen_payloads.add(digest)

        json_parsed = _parse_json_payload_to_page(src_url, raw_json)
        if json_parsed is None or not json_parsed.slices:
            continue

        warnings = _merge_warnings(warnings, json_parsed.warnings)
        if pub_date is None and json_parsed.date is not None:
            pub_date = json_parsed.date

        for sl in json_parsed.slices:
            if _is_duplicate_of_existing(sl.content, existing_low):
                continue
            unique_id = _ensure_unique_slice_id(sl.slice_id, used_ids)
            slices.append(
                ExtractedSlice(
                    slice_id=unique_id,
                    kind=sl.kind,
                    title=sl.title,
                    content=sl.content,
                    tokens=sl.tokens,
                )
            )
            existing_low += " " + re.sub(r"\s+", " ", sl.content).lower()

    return ParsedPage(
        title=base_parsed.title,
        date=pub_date,
        slices=slices,
        warnings=warnings,
    )


async def resolve_dynamic_page(
    url: str,
    fetched: FetchResult,
    parsed: ParsedPage,
    *,
    settings: Settings,
    browser_fetcher: Any = None,
    use_cache: bool = True,
    allow_browser: bool = True,
) -> ParsedPage:
    """Enhance a thin/JS-shell HTTP 200 page via Playwright rendering and same-host JSON API probing."""
    # Never run JS rendering on login walls or not_found pages; preserve existing warnings verbatim.
    if any(w.code in {"login_required", "not_found"} for w in parsed.warnings):
        return parsed

    if use_cache:
        cached = _get_cached_dynamic(url, fetched.body)
        if cached is not None:
            return cached

    fetcher = browser_fetcher or fetch_with_browser_if_available
    initial_chars = sum(len(s.content) for s in parsed.slices)
    initial_placeholder = _has_loading_placeholder(parsed, fetched.body)

    browser_res: FetchResult | None = None
    if allow_browser:
        try:
            browser_res = await fetcher(
                url,
                timeout_seconds=DEFAULT_BROWSER_TIMEOUT_SECONDS,
                allow_private_hosts=settings.allow_private_hosts,
            )
        except Exception:
            browser_res = None

    working = parsed
    effective_html = fetched.body
    captured_json: list[tuple[str, str]] = []

    if browser_res is not None:
        captured_json.extend(getattr(browser_res, "captured_json", []) or [])
        browser_parsed = parse_page(
            browser_res.body,
            content_type=browser_res.content_type,
            headers=browser_res.headers,
            status_code=browser_res.status_code,
            truncated=browser_res.truncated,
        )
        browser_chars = sum(len(s.content) for s in browser_parsed.slices)
        if browser_parsed.slices and (
            not working.slices
            or browser_chars > initial_chars
            or (initial_placeholder and not _has_loading_placeholder(browser_parsed, browser_res.body))
        ):
            working = ParsedPage(
                title=browser_parsed.title or working.title,
                date=browser_parsed.date or working.date,
                slices=browser_parsed.slices,
                warnings=_merge_warnings(working.warnings, browser_parsed.warnings),
            )
            effective_html = browser_res.body

    # Probe discovered same-host JSON APIs when content is still thin, placeholder-like, or no XHR JSON was captured.
    api_urls = discover_same_host_api_urls(fetched.body, fetched.final_url or url, limit=4)
    if api_urls and (
        not captured_json
        or _is_unresolved_js_shell(working, effective_html)
        or sum(len(s.content) for s in working.slices) < HYBRID_SCRIPT_CHAR_THRESHOLD
    ):
        probed = await fetch_same_host_json_apis(
            fetched.final_url or url,
            api_urls,
            settings=settings,
            max_endpoints=4,
            timeout_seconds=4.0,
        )
        for api_url, api_res in probed:
            captured_json.append((api_url, api_res.body))

    before_json_chars = sum(len(s.content) for s in working.slices)
    if captured_json:
        working = merge_json_payloads_into_page(working, captured_json)
    added_json_chars = max(0, sum(len(s.content) for s in working.slices) - before_json_chars)

    if _is_unresolved_js_shell(working, effective_html, added_json_chars=added_json_chars):
        working = ParsedPage(
            title=working.title,
            date=working.date,
            slices=working.slices,
            warnings=_merge_warnings(
                working.warnings,
                [
                    WarningItem(
                        code="partial",
                        detail="Page appears to rely on client-side JavaScript; extracted content may be incomplete.",
                    )
                ],
            ),
        )

    if use_cache:
        _set_cached_dynamic(url, fetched.body, working)

    return working
