"""Search providers: Tavily Search API (primary) and benchmark test-site source.search_url."""

from __future__ import annotations

import json
import re
from typing import Any
from urllib.parse import parse_qs, quote_plus, urlencode, urljoin, urlparse, urlunparse

import httpx
from bs4 import BeautifulSoup

from app.config import Settings
from app.extraction.fetch import FetchError, fetch_url
from app.models.contracts import AccountCredentials
from app.search.normalize import is_valid_http_url, normalize_date, same_host, tokenize_keywords
from app.search.ranking import SearchCandidate, expand_query_for_role
from app.storage.cache import FlameCache

_ADVANCED_QUERY_RE = re.compile(
    r"\b("
    r"rfc\s*\d+|iana|pep\s*\d+|10-[kq]|balance\s+sheet|annual\s+report|edgar|"
    r"consolidated\s+statement|supreme\s+court|opinion|u\.s\.\s*\d+|f\.(?:2d|3d|4th)|"
    r"release|lts|minor\s+release|first\s+stable|previous\s+to|changelog|series|"
    r"aclanthology|acl\b|census|statcan|olympics?|world\s+cup|fifa|nobel|"
    r"postgresql|sqlite|ruby|django|golang|who\s+designed|architect\s+of|"
    r"named\s+after|co-laureate|officially\s+opened|dedication|founded"
    r")\b|\bv\.\s+[a-z]",
    re.IGNORECASE,
)

_PAGINATION_TEXT_RE = re.compile(
    r"^(?:next(?:\s+page|\s+results)?|›|»|>|→)$",
    re.IGNORECASE,
)
_NAV_LINK_TEXT_RE = re.compile(
    r"^(?:next|prev(?:ious)?|first|last|page\s+\d+|next\s+page|previous\s+page|›|»|‹|«|>|<|→|←|\d+)$",
    re.IGNORECASE,
)
_JSON_LIST_KEYS = ("results", "items", "hits", "pages", "entries", "data", "docs", "records")
_SEARCH_QUERY_PARAMS = ("q", "query", "search", "s", "k")
_SITE_TOKEN_SUFFIX_RE = re.compile(r"(-[a-z0-9]+\.sites\.hack\.produck\.dev)$", re.IGNORECASE)
_AUTH_UTILITY_PATH_RE = re.compile(
    r"^/(?:login|signin|sign-in|logout|log-out|signup|sign-up|auth/login|account/login)(?:/|$)",
    re.IGNORECASE,
)
_VS_SPLIT_RE = re.compile(r"\s+(?:vs\.?|versus)\s+", re.IGNORECASE)
_MULTICLAUSE_AND_RE = re.compile(
    r"(?:,\s+and\s+(?:also\s+|what|who|when|where|which|how|why)\b|\s+and\s+also\s+)",
    re.IGNORECASE,
)
_QUESTION_SPLIT_RE = re.compile(r"\?+\s+(?=[A-Z0-9])")


def split_multipart_query(query: str, max_parts: int = 3) -> list[str]:
    """Conservatively split genuinely multi-part queries into <= max_parts sub-queries.

    Returns [query] for single-part queries so normal searches spend only 1 Tavily credit.
    """
    cleaned = " ".join((query or "").split()).strip()
    if not cleaned or max_parts <= 1:
        return [cleaned] if cleaned else []

    raw_parts: list[str] = []

    # 1. Explicit multiple sentences/questions separated by '?'
    if cleaned.count("?") >= 2:
        raw_parts = [p.strip(" ?;,.") for p in _QUESTION_SPLIT_RE.split(cleaned) if p.strip(" ?;,.")]
    # 2. Explicit semicolon-separated sub-asks
    elif ";" in cleaned:
        segs = [p.strip(" ;,.") for p in cleaned.split(";") if p.strip(" ;,.")]
        if len(segs) >= 2 and all(len(tokenize_keywords(s)) >= 2 for s in segs[:max_parts]):
            raw_parts = segs
    # 3. Explicit X vs Y comparison
    elif _VS_SPLIT_RE.search(cleaned):
        vs_parts = [p.strip(" ?;,.") for p in _VS_SPLIT_RE.split(cleaned, maxsplit=1) if p.strip(" ?;,.")]
        if len(vs_parts) == 2 and all(len(tokenize_keywords(p)) >= 1 for p in vs_parts):
            raw_parts = [cleaned, vs_parts[0], vs_parts[1]]
    # 4. Long compound question joined by ", and what/who/when/..." or "and also"
    elif len(cleaned.split()) >= 9 and _MULTICLAUSE_AND_RE.search(cleaned):
        clauses = [p.strip(" ?;,.") for p in _MULTICLAUSE_AND_RE.split(cleaned, maxsplit=1) if p.strip(" ?;,.")]
        if len(clauses) == 2 and all(len(tokenize_keywords(c)) >= 2 for c in clauses):
            raw_parts = [cleaned, clauses[0], clauses[1]]

    if len(raw_parts) < 2:
        return [cleaned]

    deduped: list[str] = []
    seen_low: set[str] = set()
    for part in raw_parts:
        if len(part) < 4:
            continue
        key = part.lower()
        if key in seen_low:
            continue
        seen_low.add(key)
        deduped.append(part)
        if len(deduped) >= max_parts:
            break
    return deduped if len(deduped) >= 2 else [cleaned]


def _is_allowed_source_link(candidate_url: str, base_url: str) -> bool:
    """Allow same-host links plus sibling subdomains sharing the exact site-instance suffix."""
    if same_host(candidate_url, base_url):
        return True
    try:
        cand_host = (urlparse(candidate_url).hostname or "").strip().lower()
        base_host = (urlparse(base_url).hostname or "").strip().lower()
    except ValueError:
        return False
    if not cand_host or not base_host:
        return False
    m = _SITE_TOKEN_SUFFIX_RE.search(base_host)
    if m:
        return cand_host.endswith(m.group(1).lower())
    # Generic search.<domain> -> allow sibling subdomains under the same registrable domain.
    if base_host.startswith("search."):
        parent = base_host[len("search."):]
        if "." in parent and (cand_host == parent or cand_host.endswith("." + parent)):
            return True
    return False


def _is_auth_utility_url(url: str) -> bool:
    try:
        path = (urlparse(url).path or "/").lower()
    except ValueError:
        return False
    return bool(_AUTH_UTILITY_PATH_RE.match(path))


class ProviderError(RuntimeError):
    """Structured error from a search provider."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message


def should_use_advanced_depth(query: str, role: str | None, settings: Settings) -> bool:
    """Choose Tavily search_depth while keeping basic as the default."""
    if settings.tavily_search_depth == "advanced":
        return True
    if not settings.tavily_auto_advanced:
        return False
    if role and role.strip():
        return True
    return bool(_ADVANCED_QUERY_RE.search(query))


async def search_tavily(
    query: str,
    *,
    settings: Settings,
    cache: FlameCache,
    role: str | None = None,
    max_age_days: int | None = None,
    client: httpx.AsyncClient | None = None,
) -> list[SearchCandidate]:
    """Query the Tavily Search API using the configured TAVILY_API_KEY (never logged)."""
    if not settings.has_tavily_key:
        raise ProviderError(
            "internal",
            "TAVILY_API_KEY is not configured in .env. Add your key to enable live web search.",
        )

    effective_query = expand_query_for_role(query, role)
    effective_depth = "advanced" if should_use_advanced_depth(query, role, settings) else "basic"
    max_results = max(1, min(20, int(getattr(settings, "tavily_max_results", 12))))
    if effective_depth == "advanced" and getattr(settings, "tavily_auto_advanced", False):
        max_results = max(max_results, 15)

    payload: dict[str, Any] = {
        "api_key": settings.tavily_api_key,
        "query": effective_query,
        "search_depth": effective_depth,
        "max_results": max_results,
        "include_answer": False,
        "include_raw_content": False,
    }
    if max_age_days is not None:
        payload["days"] = max_age_days

    endpoint = f"{settings.tavily_base_url}/search"
    headers = {
        "Authorization": f"Bearer {settings.tavily_api_key}",
        "Content-Type": "application/json",
    }

    owns_client = client is None
    active_client = client or httpx.AsyncClient(
        timeout=httpx.Timeout(settings.tavily_timeout_seconds, connect=6.0),
    )
    try:
        cache.increment_counter("tavily_calls")
        resp = await active_client.post(endpoint, json=payload, headers=headers)
    except httpx.TimeoutException as exc:
        cache.increment_counter("tavily_errors")
        raise ProviderError("internal", "Tavily Search API request timed out.") from exc
    except httpx.HTTPError as exc:
        cache.increment_counter("tavily_errors")
        raise ProviderError("internal", f"Tavily Search API network error: {exc.__class__.__name__}") from exc
    finally:
        if owns_client:
            await active_client.aclose()

    if resp.status_code in {401, 403}:
        cache.increment_counter("tavily_errors")
        raise ProviderError("blocked", "Tavily API key was rejected (401/403). Verify TAVILY_API_KEY in .env.")
    if resp.status_code == 429:
        cache.increment_counter("tavily_errors")
        raise ProviderError("internal", "Tavily API rate limit exceeded (429). Retry shortly.")
    if resp.status_code in {402, 432}:
        cache.increment_counter("tavily_errors")
        raise ProviderError("blocked", "Tavily account credits exhausted (HTTP 402/432).")
    if resp.status_code >= 400:
        cache.increment_counter("tavily_errors")
        raise ProviderError("internal", f"Tavily Search API returned HTTP {resp.status_code}.")

    credits_cost = 2 if effective_depth == "advanced" else 1
    cache.increment_counter("tavily_credits_estimated", credits_cost)

    try:
        data = resp.json()
    except json.JSONDecodeError as exc:
        cache.increment_counter("tavily_errors")
        raise ProviderError("internal", "Tavily Search API returned invalid JSON.") from exc

    raw_results = data.get("results") or []
    candidates: list[SearchCandidate] = []
    for item in raw_results:
        if not isinstance(item, dict):
            continue
        url = str(item.get("url") or "").strip()
        if not is_valid_http_url(url):
            continue
        title = str(item.get("title") or "").strip()
        snippet = str(item.get("content") or item.get("snippet") or "").strip()
        pub_date = normalize_date(item.get("published_date") or item.get("date"))
        try:
            score = float(item.get("score", 0.5))
        except (TypeError, ValueError):
            score = 0.5
        candidates.append(
            SearchCandidate(
                url=url,
                title=title,
                snippet=snippet,
                date=pub_date,
                provider_score=score,
                source_tag="tavily",
            )
        )
    return candidates


def _append_query_param(url: str, param_name: str, query: str) -> str:
    parsed = urlparse(url)
    params = parse_qs(parsed.query, keep_blank_values=True)
    params[param_name] = [query]
    new_query = urlencode(params, doseq=True)
    return urlunparse((parsed.scheme, parsed.netloc, parsed.path, parsed.params, new_query, parsed.fragment))


def _build_probe_url(search_url: str, query: str) -> str:
    """Safely inject query into a benchmark source.search_url without clobbering existing values."""
    if "{query}" in search_url:
        return search_url.replace("{query}", quote_plus(query))
    parsed = urlparse(search_url)
    params = parse_qs(parsed.query, keep_blank_values=True)
    lower_map = {k.lower(): k for k in params}
    for key in _SEARCH_QUERY_PARAMS:
        if key in lower_map:
            orig_key = lower_map[key]
            vals = [v.strip() for v in params.get(orig_key, []) if v.strip()]
            if vals:
                return search_url
            return _append_query_param(search_url, orig_key, query)
    return _append_query_param(search_url, "q", query)


def _extract_json_items_and_next(data: Any, base_url: str) -> tuple[list[dict[str, Any]], str | None]:
    next_url: str | None = None
    items: list[Any] = []
    if isinstance(data, list):
        items = data
    elif isinstance(data, dict):
        for next_key in ("next", "next_page", "next_url", "nextPage"):
            val = data.get(next_key)
            if isinstance(val, str) and val.strip():
                cand = urljoin(base_url, val.strip())
                if is_valid_http_url(cand) and same_host(cand, base_url):
                    next_url = cand
                    break
        for key in _JSON_LIST_KEYS:
            val = data.get(key)
            if isinstance(val, list):
                items = val
                break
            if key == "data" and isinstance(val, dict):
                sub_items, sub_next = _extract_json_items_and_next(val, base_url)
                if sub_items:
                    return sub_items, next_url or sub_next
    return [it for it in items if isinstance(it, dict)], next_url


def _candidates_from_json(data: Any, base_url: str) -> list[SearchCandidate]:
    items, _ = _extract_json_items_and_next(data, base_url)
    candidates: list[SearchCandidate] = []
    for item in items:
        raw_url = str(item.get("url") or item.get("href") or item.get("link") or "").strip()
        if not raw_url:
            continue
        full_url = urljoin(base_url, raw_url)
        if not is_valid_http_url(full_url):
            continue
        title = str(item.get("title") or item.get("name") or full_url).strip()
        snippet = str(item.get("snippet") or item.get("summary") or item.get("content") or item.get("description") or "").strip()
        pub_date = normalize_date(str(item.get("date") or item.get("published_at") or item.get("published_date") or ""))
        try:
            score = float(item.get("score", 0.7))
        except (TypeError, ValueError):
            score = 0.7
        candidates.append(
            SearchCandidate(
                url=full_url,
                title=title,
                snippet=snippet,
                date=pub_date,
                provider_score=score,
                source_tag="source",
            )
        )
    return candidates


def _build_form_target(form: Any, base_url: str, query: str) -> str | None:
    method = (form.get("method") or "get").lower()
    if method != "get":
        return None
    action = urljoin(base_url, form.get("action") or "")
    parsed = urlparse(action)
    params = parse_qs(parsed.query, keep_blank_values=True)
    search_field: str | None = None
    for inp in form.find_all("input"):
        inp_type = (inp.get("type") or "text").lower()
        name = (inp.get("name") or "").strip()
        if not name:
            continue
        if inp_type == "hidden":
            params[name] = [str(inp.get("value") or "")]
        elif inp_type in {"search", "text"} and search_field is None:
            search_field = name
    if not search_field:
        return None
    params[search_field] = [query]
    new_query = urlencode(params, doseq=True)
    return urlunparse((parsed.scheme, parsed.netloc, parsed.path, parsed.params, new_query, parsed.fragment))


def _candidates_from_html(
    html_body: str,
    base_url: str,
    query: str,
) -> tuple[list[SearchCandidate], str | None, str | None]:
    """Extract links/snippets, GET search form target, and next-page pagination link."""
    soup = BeautifulSoup(html_body, "html.parser")
    form_target: str | None = None
    for form in soup.find_all("form"):
        target = _build_form_target(form, base_url, query)
        if target:
            form_target = target
            break

    q_tokens = set(tokenize_keywords(query))
    candidates: list[SearchCandidate] = []
    seen: set[str] = set()
    next_page_url: str | None = None

    # Support JSON payloads embedded directly inside <script type="application/json">.
    for script in soup.find_all("script", {"type": "application/json"}):
        raw_json = (script.string or script.get_text() or "").strip()
        if not raw_json or len(raw_json) > 512_000:
            continue
        try:
            embedded = json.loads(raw_json)
        except json.JSONDecodeError:
            continue
        emb_cands = _candidates_from_json(embedded, base_url)
        for cand in emb_cands:
            if _is_allowed_source_link(cand.url, base_url) and not _is_auth_utility_url(cand.url) and cand.url not in seen:
                seen.add(cand.url)
                candidates.append(cand)
        _, emb_next = _extract_json_items_and_next(embedded, base_url)
        if emb_next and not next_page_url and emb_next != base_url:
            next_page_url = emb_next

    for a in soup.find_all("a", href=True):
        href = str(a["href"]).strip()
        if not href or href.startswith(("#", "javascript:", "mailto:", "tel:")):
            continue
        full_url = urljoin(base_url, href)
        if not is_valid_http_url(full_url):
            continue

        title = " ".join(a.get_text(" ", strip=True).split())
        rel_vals = [r.lower() for r in (a.get("rel") or [])] if isinstance(a.get("rel"), list) else [str(a.get("rel") or "").lower()]
        aria_label = str(a.get("aria-label") or "").strip().lower()
        is_next = (
            "next" in rel_vals
            or aria_label in {"next", "next page"}
            or bool(_PAGINATION_TEXT_RE.match(title))
        )
        if is_next:
            if same_host(full_url, base_url) and next_page_url is None and full_url != base_url:
                next_page_url = full_url
            continue

        # Skip site chrome (header/nav/footer) links such as "Sign in" or footer navigation.
        if a.find_parent(["header", "nav", "footer"]) is not None:
            continue
        if not _is_allowed_source_link(full_url, base_url):
            continue
        if _is_auth_utility_url(full_url):
            continue
        if full_url in seen or full_url == base_url:
            continue
        if not title or len(title) < 2 or _NAV_LINK_TEXT_RE.match(title):
            continue
        seen.add(full_url)

        card = a.find_parent(["article", "li"]) or a.parent
        parent_text = " ".join(card.get_text(" ", strip=True).split()) if card else ""
        snippet = parent_text[:400]
        tok_hits = len(q_tokens & set(tokenize_keywords(f"{title} {snippet}")))
        score = min(1.0, 0.45 + (tok_hits * 0.15))
        time_el = card.find("time") if card else None
        pub_date = (
            normalize_date(str(time_el.get("datetime") or time_el.get_text(" ", strip=True)))
            if time_el is not None
            else None
        ) or normalize_date(snippet)
        candidates.append(
            SearchCandidate(
                url=full_url,
                title=title,
                snippet=snippet,
                date=pub_date,
                provider_score=score,
                source_tag="source",
            )
        )
    return candidates, form_target, next_page_url


def _merge_candidates(base: list[SearchCandidate], extra: list[SearchCandidate]) -> list[SearchCandidate]:
    merged: list[SearchCandidate] = []
    seen: set[str] = set()
    for cand in (*base, *extra):
        if cand.url in seen:
            continue
        seen.add(cand.url)
        merged.append(cand)
    return merged


def _parse_source_response(body: str, content_type: str, final_url: str, query: str) -> tuple[list[SearchCandidate], str | None, str | None]:
    if "json" in content_type.lower():
        try:
            data = json.loads(body)
            cands = _candidates_from_json(data, final_url)
            _, next_url = _extract_json_items_and_next(data, final_url)
            if cands or next_url:
                return cands, None, next_url
        except json.JSONDecodeError:
            pass
    return _candidates_from_html(body, final_url, query)


async def search_benchmark_source(
    search_url: str,
    query: str,
    *,
    settings: Settings,
    cache: FlameCache,
    account: AccountCredentials | None = None,
) -> list[SearchCandidate]:
    """Query the exact benchmark-supplied source.search_url without substituting Tavily."""
    cache.increment_counter("source_search_calls")
    has_account = bool(account and account.has_any())
    probe_url = _build_probe_url(search_url, query)

    try:
        res = await fetch_url(
            probe_url,
            settings=settings,
            cache=cache,
            account=account,
            use_cache=not has_account,
        )
    except FetchError as exc:
        raise ProviderError(exc.code, exc.message) from exc

    if res.status_code in {401, 403}:
        raise ProviderError("blocked", f"Benchmark source returned HTTP {res.status_code}.")

    visited: set[str] = {probe_url, res.final_url}
    cands, form_target, next_page_url = _parse_source_response(res.body, res.content_type, res.final_url, query)

    # If the initial page exposed a GET search form with a different path/param name, follow it once.
    if form_target and form_target not in visited and len(cands) <= 2:
        visited.add(form_target)
        try:
            form_res = await fetch_url(
                form_target,
                settings=settings,
                cache=cache,
                account=account,
                use_cache=not has_account,
            )
            visited.add(form_res.final_url)
            form_cands, _, form_next = _parse_source_response(form_res.body, form_res.content_type, form_res.final_url, query)
            if form_cands:
                cands = form_cands
                next_page_url = form_next
        except FetchError:
            pass

    # Fallback: try fetching the exact un-parameterized search_url if probe returned 404/4xx and gave no results.
    if not cands and probe_url != search_url and res.status_code >= 400 and search_url not in visited:
        visited.add(search_url)
        try:
            base_res = await fetch_url(
                search_url,
                settings=settings,
                cache=cache,
                account=account,
                use_cache=not has_account,
            )
            visited.add(base_res.final_url)
            cands, _, next_page_url = _parse_source_response(base_res.body, base_res.content_type, base_res.final_url, query)
        except FetchError:
            pass

    # Follow at most one pagination link to catch strong candidates on page 2 while keeping latency low.
    if next_page_url and next_page_url not in visited and same_host(next_page_url, res.final_url):
        visited.add(next_page_url)
        try:
            page2_res = await fetch_url(
                next_page_url,
                settings=settings,
                cache=cache,
                account=account,
                use_cache=not has_account,
            )
            page2_cands, _, _ = _parse_source_response(page2_res.body, page2_res.content_type, page2_res.final_url, query)
            if page2_cands:
                cands = _merge_candidates(cands, page2_cands)
        except FetchError:
            pass

    return cands
