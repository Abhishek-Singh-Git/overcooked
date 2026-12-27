"""Safe HTTPX webpage fetcher with SSRF guards, size caps, redirects, and optional test-site auth."""

from __future__ import annotations

import html as html_lib
import io
import json
import logging
import re
import time
from dataclasses import dataclass, field
from urllib.parse import unquote, urljoin, urlparse

import httpx
from bs4 import BeautifulSoup

from app.config import Settings
from app.models.contracts import AccountCredentials
from app.search.normalize import UnsafeURLError, same_host, unwrap_viewer_url, validate_public_url
from app.storage.cache import FlameCache


@dataclass
class FetchResult:
    url: str
    final_url: str
    status_code: int
    content_type: str
    body: str
    headers: dict[str, str]
    truncated: bool = False
    from_cache: bool = False
    captured_json: list[tuple[str, str]] = field(default_factory=list)


class FetchError(RuntimeError):
    """Structured fetch failure carrying a contract error code."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message


def _parse_cookie_header(raw_cookie: str) -> dict[str, str]:
    cookies: dict[str, str] = {}
    for part in raw_cookie.split(";"):
        piece = part.strip()
        if "=" in piece:
            k, v = piece.split("=", 1)
            k = k.strip()
            if k and k.lower() not in COOKIE_RESERVED_ATTRS:
                cookies[k] = v.strip()
    return cookies


def _decode_bytes(raw: bytes, content_type: str) -> str:
    charset = "utf-8"
    lower_ct = content_type.lower()
    if "charset=" in lower_ct:
        charset = lower_ct.split("charset=", 1)[1].split(";", 1)[0].strip().strip('"').strip("'")
    try:
        return raw.decode(charset, errors="replace")
    except LookupError:
        return raw.decode("utf-8", errors="replace")


# Quiet noisy pypdf stderr warnings (e.g. truncated/malformed PDF streams).
logging.getLogger("pypdf").setLevel(logging.ERROR)

SEC_GOV_USER_AGENT = "FlameSearch/1.0 (https://hack.produck.dev/flame/benchmark)"
DESCRIPTIVE_UA_DOMAINS = ("sec.gov", "wikipedia.org", "wikimedia.org", "wikidata.org")
CACHEABLE_STATUS_CODES = {200, 404, 410}
MAX_PDF_BYTE_CAP = 12 * 1024 * 1024
COOKIE_RESERVED_ATTRS = {"path", "domain", "expires", "max-age", "samesite", "secure", "httponly"}
_BLOCKED_NOTICE_RE = re.compile(r"undeclared\s+automated\s+tool", re.IGNORECASE)
BROWSER_USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/131.0.0.0 Safari/537.36"
)
MAX_PDF_PAGES = 120
MAX_PDF_EXTRACTED_CHARS = 1_500_000
MAX_PDF_SECONDS = 8.0
_CONTROL_CHARS_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")
_SOFT_LOGIN_WALL_RE = re.compile(
    r"(?:sign\s+in\s+to\s+continue|log\s+in\s+to\s+continue|"
    r"sign\s+in\s+to\s+view|log\s+in\s+to\s+view|"
    r"please\s+sign\s+in|please\s+log\s+in|"
    r"\b0\s+replies\s+shown\b|class\s*=\s*[\"'][^\"']*\bwall\b[^\"']*[\"'])",
    re.IGNORECASE,
)
_LOGIN_LINK_RE = re.compile(r"""href\s*=\s*["']([^"']*/(?:login|signin)(?:\?[^"']*)?)["']""", re.IGNORECASE)


def _requires_descriptive_ua(host: str) -> bool:
    return any(host == d or host.endswith(f".{d}") for d in DESCRIPTIVE_UA_DOMAINS)


def build_request_headers(url: str, *, accept: str | None = None, is_html: bool = True) -> dict[str, str]:
    """Return descriptive UA for sec.gov/Wikimedia and standard desktop browser UA for general public hosts."""
    host = (urlparse(url).hostname or "").lower()
    use_descriptive = _requires_descriptive_ua(host)
    headers: dict[str, str] = {
        "User-Agent": SEC_GOV_USER_AGENT if use_descriptive else BROWSER_USER_AGENT,
        "Accept": accept or (
            "text/html,application/xhtml+xml,application/xml;q=0.9,image/avif,image/webp,*/*;q=0.8"
            if is_html
            else "application/json,text/plain;q=0.5,*/*;q=0.1"
        ),
        "Accept-Language": "en-US,en;q=0.9",
    }
    if is_html and not use_descriptive:
        headers["Upgrade-Insecure-Requests"] = "1"
    return headers


def _is_pdf_response(raw: bytes, content_type: str, url: str) -> bool:
    lower_ct = content_type.lower()
    if "application/pdf" in lower_ct or "text/pdf" in lower_ct or "/pdf" in lower_ct:
        return True
    head = raw.lstrip()[:5]
    if head == b"%PDF-":
        return True
    path_low = (urlparse(url).path or "").lower()
    if path_low.endswith(".pdf") and b"\x00" in raw[:1024]:
        return True
    return False


def _clean_pdf_text(text: str) -> str:
    cleaned = _CONTROL_CHARS_RE.sub(" ", text or "")
    cleaned = cleaned.replace("\r\n", "\n").replace("\r", "\n")
    cleaned = re.sub(r"[ \t]+", " ", cleaned)
    cleaned = re.sub(r" *\n *", "\n", cleaned)
    cleaned = re.sub(r"\n{3,}", "\n\n", cleaned)
    return cleaned.strip()


def _extract_pdf_to_html(
    raw: bytes,
    url: str,
    *,
    truncated: bool = False,
    max_pages: int = MAX_PDF_PAGES,
    max_chars: int = MAX_PDF_EXTRACTED_CHARS,
    max_seconds: float = MAX_PDF_SECONDS,
) -> tuple[str, dict[str, str]]:
    """Extract PDF bytes page-by-page into clean semantic HTML without crashing or leaking binary data."""
    fallback_title = unquote((urlparse(url).path or "").rstrip("/").split("/")[-1]) or "PDF Document"
    fallback_title = _clean_pdf_text(fallback_title)[:180] or "PDF Document"
    extra_headers: dict[str, str] = {"x-extracted-from": "application/pdf"}
    warning_msgs: list[str] = []

    if truncated:
        warning_msgs.append("PDF exceeded max fetch size and was truncated before extraction.")

    try:
        from pypdf import PdfReader
        logging.getLogger("pypdf").setLevel(logging.ERROR)
    except ImportError:
        extra_headers["x-pdf-warning"] = "PDF parser unavailable; unable to extract text from PDF."
        html_out = (
            f"<!doctype html><html><head><title>{html_lib.escape(fallback_title)}</title></head>"
            "<body><section><h2>PDF Notice</h2>"
            "<p>PDF text extraction is unavailable in this runtime environment.</p>"
            "</section></body></html>"
        )
        return html_out, extra_headers

    sections: list[str] = []
    title = fallback_title
    total_chars = 0
    extracted_pages = 0
    deadline = time.monotonic() + max_seconds

    try:
        reader = PdfReader(io.BytesIO(raw), strict=False)
        if getattr(reader, "is_encrypted", False):
            try:
                decrypted = reader.decrypt("")
            except Exception:
                decrypted = 0
            if not decrypted:
                warn_msg = "PDF is encrypted and could not be extracted."
                extra_headers["x-pdf-warning"] = warn_msg
                html_out = (
                    '<!doctype html><html><head><meta charset="utf-8">'
                    '<meta name="flamesearch-extracted-from" content="application/pdf">'
                    f'<meta name="flamesearch-pdf-warning" content="{html_lib.escape(warn_msg, quote=True)}">'
                    f"<title>{html_lib.escape(title)}</title></head>"
                    "<body><section><h2>PDF Notice</h2>"
                    "<p>This PDF document is encrypted and its text cannot be extracted automatically.</p>"
                    "</section></body></html>"
                )
                return html_out, extra_headers

        meta = getattr(reader, "metadata", None)
        meta_title = getattr(meta, "title", None) if meta is not None else None
        if isinstance(meta_title, str):
            cleaned_meta = _clean_pdf_text(meta_title)[:180]
            if cleaned_meta:
                title = cleaned_meta

        num_pages = len(reader.pages)
        extra_headers["x-pdf-pages"] = str(num_pages)
        limit_pages = min(num_pages, max_pages)

        for idx in range(limit_pages):
            if time.monotonic() >= deadline or total_chars >= max_chars:
                warning_msgs.append(f"PDF extraction stopped at page {idx} of {num_pages} to respect time/size limits.")
                break
            try:
                page_text = reader.pages[idx].extract_text() or ""
            except Exception:
                continue
            cleaned = _clean_pdf_text(page_text)
            if not cleaned:
                continue
            remaining = max_chars - total_chars
            if len(cleaned) > remaining:
                cleaned = cleaned[:remaining].rstrip()
                warning_msgs.append("PDF extracted text truncated to size limit.")
            total_chars += len(cleaned)
            extracted_pages += 1
            paragraphs = [
                f"<p>{html_lib.escape(p).replace(chr(10), '<br/>')}</p>"
                for p in cleaned.split("\n\n")
                if p.strip()
            ]
            if paragraphs:
                sections.append(f"<section><h2>Page {idx + 1}</h2>{''.join(paragraphs)}</section>")

        if num_pages > max_pages:
            warning_msgs.append(f"PDF has {num_pages} pages; extracted the first {max_pages} pages.")
    except Exception:
        warning_msgs.append("PDF could not be parsed cleanly; extracted text may be incomplete.")

    if not sections:
        warning_msgs.append("No extractable text found in PDF (it may be scanned, image-only, or corrupt).")
        sections.append(
            "<section><h2>PDF Notice</h2>"
            "<p>No selectable text could be extracted from this PDF document.</p>"
            "</section>"
        )

    if warning_msgs:
        extra_headers["x-pdf-warning"] = " ".join(dict.fromkeys(warning_msgs))[:300]

    extra_headers["x-pdf-extracted-pages"] = str(extracted_pages)
    meta_tags = ['<meta name="flamesearch-extracted-from" content="application/pdf">']
    if extra_headers.get("x-pdf-warning"):
        meta_tags.append(
            f'<meta name="flamesearch-pdf-warning" content="{html_lib.escape(extra_headers["x-pdf-warning"], quote=True)}">'
        )
    html_out = (
        f'<!doctype html><html><head><meta charset="utf-8">{"".join(meta_tags)}'
        f"<title>{html_lib.escape(title)}</title></head>"
        f"<body>{''.join(sections)}</body></html>"
    )
    return html_out, extra_headers


def _looks_like_login_page(status_code: int, body: str) -> bool:
    if status_code in {401, 403}:
        return True
    low = body.lower()
    if ('type="password"' in low or "type='password'" in low) and any(
        phrase in low for phrase in ("log in", "login", "sign in", "password")
    ):
        return True
    if _SOFT_LOGIN_WALL_RE.search(body):
        return True
    if _LOGIN_LINK_RE.search(body):
        visible_text = re.sub(r"<[^>]+>", " ", body)
        visible_text = re.sub(r"\s+", " ", visible_text).strip()
        if len(visible_text) < 2000:
            return True
    return False


async def _stream_get(
    client: httpx.AsyncClient,
    url: str,
    *,
    settings: Settings,
    headers: dict[str, str] | None = None,
    require_same_host_of: str | None = None,
) -> FetchResult:
    current = validate_public_url(url, allow_private_hosts=settings.allow_private_hosts)
    if require_same_host_of and not same_origin(require_same_host_of, current):
        raise FetchError("blocked", "Cross-origin request blocked during same-host fetch.")
    for _ in range(settings.max_redirects + 1):
        try:
            async with client.stream("GET", current, headers=headers, follow_redirects=False) as resp:
                if resp.status_code in {301, 302, 303, 307, 308}:
                    location = resp.headers.get("location")
                    if not location:
                        raise FetchError("internal", "Redirect response missing Location header.")
                    next_url = urljoin(current, location)
                    current = validate_public_url(next_url, allow_private_hosts=settings.allow_private_hosts)
                    if require_same_host_of and not same_origin(require_same_host_of, current):
                        raise FetchError("blocked", "Cross-origin redirect blocked during same-host fetch.")
                    continue

                if require_same_host_of and not same_origin(require_same_host_of, str(resp.url)):
                    raise FetchError("blocked", "Cross-origin response blocked during same-host fetch.")

                ct = resp.headers.get("content-type", "text/html")
                final_url = str(resp.url)
                ct_low = ct.lower()
                is_pdf_hint = (
                    "application/pdf" in ct_low
                    or "text/pdf" in ct_low
                    or "/pdf" in ct_low
                    or (urlparse(final_url).path or "").lower().endswith(".pdf")
                )
                pdf_byte_limit = min(settings.max_fetch_bytes * 2, MAX_PDF_BYTE_CAP)
                byte_limit = pdf_byte_limit if is_pdf_hint else settings.max_fetch_bytes

                chunks: list[bytes] = []
                total = 0
                truncated = False
                checked_magic = is_pdf_hint
                async for chunk in resp.aiter_bytes():
                    if not checked_magic and chunk:
                        head_sample = (chunks[0] if chunks else b"") + chunk
                        if len(head_sample) >= 5:
                            checked_magic = True
                            if head_sample.lstrip()[:5] == b"%PDF-":
                                byte_limit = pdf_byte_limit
                    remaining = byte_limit - total
                    if remaining <= 0:
                        truncated = True
                        break
                    if len(chunk) > remaining:
                        chunks.append(chunk[:remaining])
                        total += remaining
                        truncated = True
                        break
                    chunks.append(chunk)
                    total += len(chunk)

                resp_headers = {k.lower(): v for k, v in resp.headers.items()}
                raw_bytes = b"".join(chunks)
                if _is_pdf_response(raw_bytes, ct, final_url):
                    body, pdf_headers = _extract_pdf_to_html(raw_bytes, final_url, truncated=truncated)
                    resp_headers.update(pdf_headers)
                    ct = "text/html; charset=utf-8"
                    resp_headers["content-type"] = ct
                else:
                    body = _decode_bytes(raw_bytes, ct)
                return FetchResult(
                    url=url,
                    final_url=final_url,
                    status_code=resp.status_code,
                    content_type=ct,
                    body=body,
                    headers=resp_headers,
                    truncated=truncated,
                    from_cache=False,
                )
        except UnsafeURLError as exc:
            raise FetchError("blocked", str(exc)) from exc
        except httpx.TimeoutException as exc:
            raise FetchError("internal", "Timed out fetching the target page.") from exc
        except httpx.HTTPError as exc:
            raise FetchError("not_found", f"Unable to fetch URL: {exc.__class__.__name__}") from exc

    raise FetchError("internal", "Exceeded maximum redirect limit while fetching page.")


def _discover_same_origin_login_url(wall_html: str, target_url: str) -> str:
    if not wall_html:
        return ""
    match = _LOGIN_LINK_RE.search(wall_html)
    if not match:
        return ""
    resolved = urljoin(target_url, match.group(1).strip())
    return resolved if same_origin(target_url, resolved) else ""


async def _attempt_account_login(
    client: httpx.AsyncClient,
    target_url: str,
    account: AccountCredentials,
    settings: Settings,
    *,
    wall_html: str = "",
) -> None:
    """Authenticate strictly against the matching benchmark test-site login_url. Never log credentials."""
    username = (account.username or "").strip()
    password = account.password or ""
    if not username or not password:
        return
    raw_login = (account.login_url or "").strip()
    if raw_login:
        login_url = urljoin(target_url, raw_login)
    else:
        login_url = _discover_same_origin_login_url(wall_html, target_url)
    if not login_url:
        return
    if not same_origin(login_url, target_url):
        return
    try:
        validated_login = validate_public_url(login_url, allow_private_hosts=settings.allow_private_hosts)
    except UnsafeURLError:
        return

    # Fetch login form first to pick up CSRF tokens, next redirect fields, and exact input field names.
    form_data: dict[str, str] = {}
    post_url = validated_login
    referer_url = validated_login
    try:
        page = await _stream_get(client, validated_login, settings=settings, require_same_host_of=target_url)
        referer_url = page.final_url or validated_login
        if page.status_code < 400 and "html" in page.content_type.lower():
            soup = BeautifulSoup(page.body, "html.parser")
            form = None
            for candidate in soup.find_all("form"):
                if candidate.find("input", {"type": re.compile("^password$", re.IGNORECASE)}):
                    form = candidate
                    break
            if form:
                action = form.get("action")
                if action:
                    candidate_post = urljoin(referer_url, str(action))
                    if not same_origin(target_url, candidate_post):
                        return
                    post_url = validate_public_url(
                        candidate_post,
                        allow_private_hosts=settings.allow_private_hosts,
                    )
                user_set = False
                pass_set = False
                for inp in form.find_all("input"):
                    name = inp.get("name")
                    if not name:
                        continue
                    itype = (inp.get("type") or "text").lower()
                    if itype == "password" and not pass_set:
                        form_data[name] = password
                        pass_set = True
                    elif itype in {"text", "email"} and not user_set:
                        form_data[name] = username
                        user_set = True
                    elif itype == "hidden":
                        form_data[name] = str(inp.get("value", ""))
                if not user_set:
                    form_data.setdefault("username", username)
                if not pass_set:
                    form_data.setdefault("password", password)
    except (FetchError, UnsafeURLError):
        return

    if not form_data:
        form_data = {"username": username, "password": password}

    parsed_ref = urlparse(referer_url)
    post_headers = {"Referer": referer_url}
    if parsed_ref.scheme and parsed_ref.netloc:
        post_headers["Origin"] = f"{parsed_ref.scheme}://{parsed_ref.netloc}"

    try:
        post_resp = await client.post(
            post_url,
            data=form_data,
            headers=post_headers,
            follow_redirects=False,
        )
        # Follow same-origin redirect handshakes (301/302/303/307/308) so session cookies settle cleanly.
        redirect_url = str(post_resp.url)
        cur_resp = post_resp
        for _ in range(settings.max_redirects):
            if cur_resp.status_code not in {301, 302, 303, 307, 308}:
                break
            loc = cur_resp.headers.get("location")
            if not loc:
                break
            next_url = urljoin(redirect_url, loc)
            if not same_origin(target_url, next_url):
                break
            try:
                validated_next = validate_public_url(next_url, allow_private_hosts=settings.allow_private_hosts)
            except UnsafeURLError:
                break
            cur_resp = await client.get(validated_next, follow_redirects=False)
            redirect_url = str(cur_resp.url)
    except httpx.HTTPError:
        return


def _effective_port(parsed_url: object) -> int | None:
    port = getattr(parsed_url, "port", None)
    if port is not None:
        return int(port)
    scheme = (getattr(parsed_url, "scheme", "") or "").lower()
    if scheme == "https":
        return 443
    if scheme == "http":
        return 80
    return None


def same_origin(url_a: str, url_b: str) -> bool:
    """Strict scheme + hostname + effective port match (prevents cross-port/downgrade probing)."""
    try:
        a = urlparse(url_a)
        b = urlparse(url_b)
        return (
            a.scheme.lower() in {"http", "https"}
            and a.scheme.lower() == b.scheme.lower()
            and (a.hostname or "").lower() == (b.hostname or "").lower()
            and _effective_port(a) == _effective_port(b)
        )
    except ValueError:
        return False


def _extract_next_json_url(data: object, current_url: str, base_url: str) -> str | None:
    if not isinstance(data, dict):
        return None
    for key in ("next", "next_url", "nextPage", "next_page_url", "nextLink"):
        val = data.get(key)
        if isinstance(val, str) and val.strip():
            resolved = urljoin(current_url, val.strip())
            if resolved != current_url and same_origin(base_url, resolved):
                return resolved
    meta = data.get("pagination") or data.get("meta") or data.get("links")
    if isinstance(meta, dict):
        for key in ("next", "next_url", "nextPage"):
            val = meta.get(key)
            if isinstance(val, str) and val.strip():
                resolved = urljoin(current_url, val.strip())
                if resolved != current_url and same_origin(base_url, resolved):
                    return resolved
    return None


async def fetch_same_host_json_apis(
    base_url: str,
    api_urls: list[str],
    *,
    settings: Settings,
    account: AccountCredentials | None = None,
    max_endpoints: int = 4,
    timeout_seconds: float = 4.0,
) -> list[tuple[str, FetchResult]]:
    """Safely probe discovered same-host JSON API endpoints within strict SSRF/size/time bounds."""
    if not api_urls or max_endpoints <= 0:
        return []
    try:
        validated_base = validate_public_url(base_url, allow_private_hosts=settings.allow_private_hosts)
    except UnsafeURLError:
        return []

    deadline = time.monotonic() + max(0.5, min(timeout_seconds, 6.0))
    headers = build_request_headers(validated_base, is_html=False)

    has_account = bool(account and account.has_any())
    cookies = httpx.Cookies()
    if has_account and account and account.cookie:
        target_host = urlparse(validated_base).hostname or ""
        for k, v in _parse_cookie_header(account.cookie).items():
            cookies.set(k, v, domain=target_host)

    queue: list[str] = []
    seen: set[str] = {validated_base}
    for raw in api_urls:
        resolved = urljoin(validated_base, raw.strip())
        if resolved in seen:
            continue
        if not same_origin(validated_base, resolved):
            continue
        seen.add(resolved)
        queue.append(resolved)

    results: list[tuple[str, FetchResult]] = []
    per_req_timeout = min(3.0, max(1.0, timeout_seconds), settings.fetch_timeout_seconds)
    timeout = httpx.Timeout(per_req_timeout, connect=min(2.5, per_req_timeout))

    async with httpx.AsyncClient(timeout=timeout, cookies=cookies, headers=headers, verify=True) as client:
        attempts = 0
        while queue and attempts < max_endpoints and time.monotonic() < deadline:
            candidate = queue.pop(0)
            attempts += 1
            try:
                validated_cand = validate_public_url(candidate, allow_private_hosts=settings.allow_private_hosts)
                if not same_origin(validated_base, validated_cand):
                    continue
                res = await _stream_get(
                    client,
                    validated_cand,
                    settings=settings,
                    require_same_host_of=validated_base,
                )
            except (FetchError, UnsafeURLError):
                continue

            if not (200 <= res.status_code < 300):
                continue
            stripped = res.body.lstrip()
            if not stripped:
                continue
            ct_low = res.content_type.lower()
            if "json" not in ct_low and not stripped.startswith(("{", "[")):
                continue
            try:
                parsed_json = json.loads(res.body)
            except json.JSONDecodeError:
                continue
            results.append((res.final_url or validated_cand, res))

            if len(results) + len(queue) < max_endpoints:
                next_url = _extract_next_json_url(parsed_json, res.final_url or validated_cand, validated_base)
                if next_url and next_url not in seen:
                    seen.add(next_url)
                    queue.append(next_url)

    return results


async def fetch_url(
    url: str,
    *,
    settings: Settings,
    cache: FlameCache | None = None,
    account: AccountCredentials | None = None,
    use_cache: bool = True,
    accept: str | None = None,
) -> FetchResult:
    """Fetch a URL safely, using cache only when unauthenticated."""
    target = unwrap_viewer_url(url)
    try:
        validated = validate_public_url(target, allow_private_hosts=settings.allow_private_hosts)
    except UnsafeURLError as exc:
        raise FetchError("blocked", str(exc)) from exc

    has_account = bool(account and account.has_any())
    if use_cache and cache and not has_account:
        cached = cache.get_page(validated, settings.page_cache_ttl_seconds)
        if cached is not None:
            # Skip stale pre-upgrade raw binary PDF entries cached before PDF extraction existed.
            if "pdf" not in cached.content_type.lower() and cached.body.lstrip()[:5] != "%PDF-":
                try:
                    hdrs = json.loads(cached.headers_json)
                except json.JSONDecodeError:
                    hdrs = {}
                return FetchResult(
                    url=cached.url,
                    final_url=cached.final_url,
                    status_code=cached.status_code,
                    content_type=cached.content_type,
                    body=cached.body,
                    headers=hdrs,
                    truncated=False,
                    from_cache=True,
                )

    headers = build_request_headers(validated, accept=accept, is_html=True)

    cookies = httpx.Cookies()
    if has_account and account and account.cookie:
        # Scope supplied cookies strictly to the target host.
        target_host = urlparse(validated).hostname or ""
        for k, v in _parse_cookie_header(account.cookie).items():
            cookies.set(k, v, domain=target_host)

    timeout = httpx.Timeout(settings.fetch_timeout_seconds, connect=min(6.0, settings.fetch_timeout_seconds))
    async with httpx.AsyncClient(timeout=timeout, cookies=cookies, headers=headers, verify=True) as client:
        result = await _stream_get(client, validated, settings=settings)

        if (
            has_account
            and account
            and (account.login_url or (account.username and account.password))
            and _looks_like_login_page(result.status_code, result.body)
        ):
            await _attempt_account_login(client, validated, account, settings, wall_html=result.body)
            result = await _stream_get(client, validated, settings=settings)

    is_blocked_notice = bool(_BLOCKED_NOTICE_RE.search(result.body[:4000]))
    if (
        use_cache
        and cache
        and not has_account
        and result.status_code in CACHEABLE_STATUS_CODES
        and not result.truncated
        and not is_blocked_notice
    ):
        cache.set_page(
            validated,
            result.final_url,
            result.status_code,
            result.content_type,
            result.body,
            result.headers,
        )

    return result
