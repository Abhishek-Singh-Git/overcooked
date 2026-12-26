# FLAMESEARCH — Architecture & Benchmark Iteration Write-Up

**Event:** Hack the Flame 2.0 (`agent-search/1`)  
**Team:** `overcooked`  
**Repository:** https://github.com/Abhishek-Singh-Git/overcooked  
**Engine:** `FLAMESEARCH` (FastAPI + Tavily Search + SQLite cache + Playwright fallback + React dashboard)  
**Contract Reference:** [docs/endpoint-contract.md](endpoint-contract.md)

---

## 1. Problem Statement

General-purpose web search APIs optimize for human browsing, returning bloated HTML pages, SEO listicles, preview mirrors, or thin JavaScript shells that bury verifiable primary facts and leak untrusted text. Under the **Hack the Flame 2.0** `agent-search/1` benchmark contract, an engine must serve structured JSON over local HTTP with strict size limits and no redirects:

- `POST /find` (≤ 64 KiB, ≤ 10 results): rank trustworthy, role-aligned, freshness-aware sources first, returning real `YYYY-MM-DD` (or `null`) dates, deterministic `trust` scores in `[0, 1]`, and factual `why` explanations (≤ 300 chars).
- `POST /inspect` (≤ 64 KiB, ≤ 200 slices): expose stable, addressable `section`, `table`, and `chart` slices with token estimates and structured `warnings`.
- `POST /open` (≤ 262,144 bytes): return the exact requested slice content, publication date, and warnings.
- Support benchmark-supplied `source.search_url` directly (never substituting web search) and host-scoped `account` credentials (never logged or cached globally).

---

## 2. FLAMESEARCH Architecture

```text
Client / Produck Runner (agent-search/1)
  │
  ├── POST /find    ──► app/api/find.py    ──► FlameCache (SQLite)
  │                       ├─ source.search_url? ──► app/search/providers.py::search_benchmark_source
  │                       └─ web query?         ──► app/search/providers.py::search_tavily
  │                                                  └── app/search/ranking.py (dedup, trust, role, freshness)
  │
  ├── POST /inspect ──► app/api/inspect.py ──► app/extraction/fetch.py (SSRF-guarded HTTPX + page_cache)
  │                                              ├── app/extraction/html.py (parse_page, chunking, warnings)
  │                                              ├── app/extraction/browser.py (Playwright + XHR JSON fallback)
  │                                              └── app/extraction/html.py::rank_slices_for_query
  │
  ├── POST /open    ──► app/api/open.py    ──► fetch_url + parse_page (+ dynamic cache reuse) + UTF-8 clamp
  │
  └── GET /         ──► frontend/dist (React + Tailwind + Lucide dashboard, /health, /api/status, /api/cache/clear)
```

Key protocol guardrails in [app/models/contracts.py](../app/models/contracts.py), [app/main.py](../app/main.py), and endpoint handlers:
- `redirect_slashes=False` and direct `JSONResponse` replies prevent `3xx` redirects.
- Request validation errors return contract-shaped `{"error": {"code": "unsupported", "message": "..."}}` payloads.
- Explicit post-serialization UTF-8 byte enforcement caps `/find` and `/inspect` at `65,536` bytes and `/open` at `262,144` bytes (with multibyte-safe truncation).
- SSRF validation ([app/search/normalize.py](../app/search/normalize.py)) blocks private, loopback, link-local, multicast, reserved, and `.local` / metadata hosts before HTTPX fetches and across Playwright requests, redirects, and same-origin JSON probes.

---

## 3. Trust Scoring & Role-Aware Ranking

Ranking logic lives in [app/search/ranking.py](../app/search/ranking.py) and uses a deterministic, transparent formula clamped to `[0.05, 0.97]` (never random, never hardcoded `1.0`):

- **Domain authority tiers:** primary government/filing/standards/court/release domains (`sec.gov`, `rfc-editor.org`, `datatracker.ietf.org`, `iana.org`, `peps.python.org`, `supremecourt.gov`, `tile.loc.gov`, `courtlistener.com`, `law.cornell.edu`, `justia.com`, `postgresql.org`, `sqlite.org`, `ruby-lang.org`, `go.dev`, `djangoproject.com`, `aclanthology.org`, `statcan.gc.ca`, `census.gov`, `olympics.com`, `fifa.com`, `nobelprize.org`, `nasa.gov`, and official cloud docs) outrank general web sources and low-signal/UGC/SEO domains.
- **Subdomain & mirror hygiene:** ephemeral `*.preview.*` docs, marketing blogs (`/blog/`), talk pages, non-relevant corporate subdomains, and `www2.`/`www3.` HTTP/HTTPS mirrors are demoted or collapsed in favor of canonical HTTPS primary pages.
- **Document-type precision:** boosts published `rfc-editor.org/rfc/rfcXXXX.html` over `datatracker.ietf.org`/drafts/PDFs (penalizing raw `.xml` URLs by `-0.25`), `10-K` filings over `10-Q`/`8-K` (matching requested fiscal years), dedicated `medal_table` / `/medals` pages over general Games overviews, exact PEP/docs versions, court opinion citations over docket/amicus PDFs, reachable primary legal hosts (`tile.loc.gov`, `supremecourt.gov`, `law.cornell.edu`, `oyez.org`) ahead of 403/202-prone archives, initial `x.y.0` releases over RC/beta/EOL/patch posts, URL-embedded real `YYYY-MM-DD` date extraction (plus strong batch-relative series/semver & recency ordering for newest-release queries), product-slug matching with sibling penalties (`/workers/` vs `/workers-ai/`, `/run/` vs `/functions/`), canonical mirror penalties (`/en_en/`, `/draft/`), HTML-over-PDF preference (exempting official `usrep` reporter PDFs), fragment-free dedup preference, and English doc paths for ASCII queries.
- **Evidence quality:** rewards measured benchmark/empirical signals (latency, percentiles, throughput, methodology) and penalizes generic SEO listicles ("top 10", "best X", roundups).
- **Authority-gated role conditioning:** `expand_query_for_role` (using tight, focused terms: `pricing`, `limits quotas`, `security isolation`) and word-boundary `_role_alignment_score` (with plural matching, cross-role contrast dampening, and homonym distractor penalty) cover finance, engineering, security, legal, disaster relief, open-air festival, and community cooking course roles. Role scores are gated by trust (`role_score * (0.4 + 0.6 * trust)`) so official docs outrank low-trust blogs/SEO comparison sites.
- **Freshness & dates:** `normalize_date` parses only real dates into strict `YYYY-MM-DD` (never inventing dates). When `freshness.max_age_days` is set, clearly stale dated results are dropped whenever fresh or undated alternatives exist.

---

## 4. Extraction, Table Chunking, Injection Safety & JS Fallback

- **Chunked Markdown tables, `lxml` speed & compact `/inspect` outlines ([app/extraction/html.py](../app/extraction/html.py)):** auto-detects `lxml` (15x–30x faster than `html.parser` on multi-MB 10-Ks and RFCs) backed by a thread-safe bounded LRU parsed-page cache (`48` entries, isolated clones) so repeated `/open` calls avoid re-parsing multi-MB filings. Merges standalone SEC EDGAR currency-symbol cells (`$`, `€`, `£`, `¥`) into adjacent numeric cells before dropping empty spacer columns so balance-sheet values remain aligned under their exact year columns. Tables exceeding `2,800` chars or `30` data rows split into multiple `table` slices with repeated header rows (including multi-row SEC-style headers) and separator lines in every chunk, titled with row ranges (`Title (rows X–Y)`). Empty spacer columns, iXBRL/nav/footer boilerplate, and Wikipedia chrome (`navbox`, `sidebar`, `catlinks`, `reflist`, `hatnote`, `ambox`, `noprint`, `toc`) are stripped while protecting `wikitable`/`infobox`. `infobox` (`inf-`), SEC Index/TOC (`toc-`), and tiny RFC/doc metadata (`meta-`) tables are demoted below real data tables and numbered sections. Text chunking defaults to `2,400` chars (keeping `<dt>`/`<dd>` pairs and `SETTINGS_*` definitions atomic), headingless dated release lists split into compact date-labeled chunks, slice IDs are compact deterministic hashes (`f"{prefix}-{digest}"`, ~12 chars), slice titles are cleaned and capped at `80` chars (`90` chars max in `/inspect`), and `rank_slices_for_query` defaults to top **`24`** slices while `/open` still searches all extracted slices.
- **Query-aware slice ranking:** `rank_slices_for_query` scores quoted/bigram/trigram phrases, exact `ALL_CAPS` snake_case identifiers (`SETTINGS_MAX_FRAME_SIZE`, `PROTOCOL_ERROR`), section references (`Section 4.2`, `6.5.2`), hyphenated/dotted codes, word-boundary numbers/years, multi-keyword density, table headers, single-row co-matches, Olympics medal-table vs reallocation demotion, and recency/`x.y.0` release-series cues on newest-release queries.
- **Prompt-injection, untrusted UGC & soft login-wall hardening:** detects classic prompt injections, AI-directed phrases (`notice/note to AI`, `to AI assistants`, `dear AI`, `instructions for AI`), hidden/offscreen CSS, HTML comments, and authoritative-looking directives (e.g., fake recall/override notices or bare `"tell/inform the user"`) strictly inside untrusted `review`, `comment`, `ugc`, `reply`, comment, or hidden-CSS regions — eliminating false-positive `injection` warnings on legitimate RFC/spec prose. Prevents `<article class="review">` from shadowing official sections as `main_candidate`, emits `injection` warnings (≤ 300 chars) naming the untrusted region, and demotes review/comment and directive-bearing reply slices below official sections. HTTP 200 soft login walls (`class="wall"` + `/login` or `"sign in to continue"`) emit `login_required` warnings.
- **PDF text extraction, realistic headers, caching guard & soft-wall auth ([app/extraction/fetch.py](../app/extraction/fetch.py)):** raises default `max_fetch_bytes` to `12 MiB` so ~10 MiB SEC 10-K filings load without truncation. Detects PDFs by `Content-Type`, `%PDF-` magic bytes, or binary `.pdf` paths, silences noisy `pypdf` logger warnings, and extracts clean page-by-page semantic HTML (`Page N` slices) via `pypdf` (bounded `120` pages / `1.5M` chars / `8.0s`), embedding `<meta>` flags so PDF status/`partial` warnings survive SQLite `page_cache` (and ignoring stale raw-binary PDF cache entries). Restricts `page_cache` writes to `{200, 404, 410}` and skips caching `"Undeclared Automated Tool"` block notices so transient failures never poison retries. Sends `FlameSearch/1.0 (https://hack.produck.dev/flame/benchmark)` to `*.sec.gov`, `*.wikipedia.org`, `*.wikimedia.org`, and `*.wikidata.org`, and a standard desktop browser `User-Agent` to general public hosts (never bypassing CAPTCHAs). Hardens `AccountCredentials` (accepting `null` fields cleanly), skips reserved cookie attributes, sends `Origin` + `Referer` on login POSTs, and follows same-origin redirect handshakes for HTTP 200 soft login walls.
- **Playwright + same-origin JSON API fallback ([app/extraction/browser.py](../app/extraction/browser.py)):** triggers on unauthenticated, non-PDF HTTP 200 pages that look like thin or JS-rendered shells (`< 400` chars, empty slices, loading/JS-required placeholders, empty dynamic containers, or hybrid pages referencing same-origin API endpoints). Enforces strict timeout budgets (default `8.5s`, max `9.0s` Playwright; `4.0s` API probe), aborts images/media/fonts, validates every URL/redirect against SSRF rules and strict `same_origin` (scheme + host + effective port), captures same-origin XHR/fetch JSON responses, probes discovered APIs (with single-hop pagination), deduplicates merged entries, caches resolved dynamic pages briefly in memory so `/open` matches `/inspect` slice IDs without relaunching Chromium, and emits a `partial` warning if a shell remains unresolved.

---

## 5. Tavily Credit Conservation & SQLite Caching

[app/storage/cache.py](../app/storage/cache.py) persists:
- `find_cache` keyed by normalized `(query, role, max_age_days, source.search_url)` SHA-256 hash (`24h` default TTL, `30m` for freshness-constrained queries), isolating distinct roles and sources while avoiding duplicate Tavily calls.
- `page_cache` keyed by URL SHA-256 hash (`6h` default TTL) so repeated `/inspect` and `/open` calls reuse fetched HTML without extra network requests. Auth/cookie headers and `account`-bearing requests are never cached.
- `usage_counters` and `endpoint_stats` exposed via `GET /api/status` and the dashboard for live tracking of Tavily calls, estimated credits (`1` for `basic`, `2` for `advanced`), cache hit rates, and per-endpoint HTTP status/latency.

Configuration in [app/config.py](../app/config.py) keeps `TAVILY_SEARCH_DEPTH=basic` and `include_raw_content: false` as defaults, while optionally supporting `TAVILY_SEARCH_DEPTH=advanced`, `TAVILY_AUTO_ADVANCED=1` (for precision/primary/role queries), and `TAVILY_MAX_RESULTS` (default `12` pre-dedup window trimmed to top `10`).

---

## 6. How Produck Benchmark Drove Iteration (Run #1 → Upgraded Build)

Our first live **Produck** practice run (`MODE=practice`, 55/55 tasks played) established a concrete, data-driven baseline:

- **Run #1 score:** `7 / 55` solved (`48` failed), `79` Tavily calls (~`79` estimated credits, `0` Tavily errors), `8` direct `source.search_url` calls, `233` page-cache hits, HTTP `200` across `/find` (88), `/inspect` (252), and `/open` (229).
- **Failure distribution:** `41` `missing_fact`, `2` `wrong_order`, `1` `piece_too_large`, `1` `wrong_value`, `1` `planted_text`, `1` `wrong_text`, `1` `wrong_source`.
- **Key diagnostic signal:** median `/open` reply size hit **`7,779` tokens** (up to `23,578` tokens), burying target facts inside oversized slices and giant HTML tables.

Read-only inspection of `.flamesearch_cache.sqlite` (87 `find_cache` entries, **0 extra Tavily credits**) revealed why primary sources were missed or outranked without guessing or hardcoding benchmark answers:

| Observed Run #1 Failure Mode | General Engineering Fix Applied |
|---|---|
| `piece_too_large` & bloated 14k–23k token replies | Split Markdown tables (`> 3,800` chars or `> 40` rows) with repeated headers; lowered text chunk size from `6,000` to `3,200` chars; upgraded phrase/code/year/table-row slice ranking. |
| Missing primary URLs, preview/blog/UGC leaks, mirror dupes | Expanded primary domain tiers, added subdomain/locale/mirror hygiene, `10-K`/RFC/PEP/court/version/`x.y.0` precision ranking, measured-evidence vs listicle scoring, and configurable `advanced`/`auto_advanced` + `max_results=12` pre-dedup window. |
| Role-conditioned ranking collisions (`wrong_order`) | Fixed stop-word/bigram coverage, switched role keyword matching to word boundaries, and expanded role terms/path boosts across cloud and non-cloud role families. |
| `planted_text` (fake notice inside user review region) | Added UGC/reply/hidden-CSS authoritative-directive detection emitting `injection` warnings and demoting untrusted slices below official sections. |
| `wrong_text` (thin 200 OK page hiding replies behind JS/API) | Installed Playwright + Chromium (`1.66.1`), added JS-shell & API discovery, XHR JSON capture, safe same-origin JSON API probing, and dynamic page caching shared by `/inspect` and `/open`. |

### Round 2 Iteration (Run #2: `8 / 55` → Hardened Build)

Practice Run #2 surfaced deeper extraction, auth, and ranking bottlenecks from live responses (no hardcoded answers):
- **31 binary PDFs** returning raw `%PDF-` bytes → added bounded `pypdf` page-by-page extraction to semantic HTML (`Page N` slices) with cache-safe metadata warnings and stale-cache bypass.
- **26 HTTP 403s + 1 HTTP 202** from custom bot UA → switched general public fetches to a standard desktop browser `User-Agent` while keeping a descriptive contact UA specifically for `*.sec.gov` (no CAPTCHA/challenge bypassing).
- **Soft HTTP 200 login wall** without `<input type="password">` → added soft-wall detection (`class="wall"`, `/login`, `"sign in to continue"`, `"0 replies shown"`) and same-origin redirect-following `_attempt_account_login`, plus `login_required` warnings.
- **Wikipedia chrome, infoboxes & SEC TOCs + bloated medianTokens (`9,196`)** → stripped wiki chrome classes even on `<table>`, demoted `infobox` (`inf-`) and TOC (`toc-`) tables, and tightened chunk sizes to `2,400` chars / `2,800`-char (`30`-row) table chunks with section-ref, numeric, and density ranking.
- **Low-trust blogs beating official docs & homonym/date misses** → expanded low-signal domain demotions, authority-gated role scoring, added real URL-embedded `YYYY-MM-DD` date extraction and batch-relative semver ordering, HTML-over-PDF tie-breaks, and homonym distractor penalties.
- **AI-directed review injection** → expanded `INJECTION_PATTERNS` / `AUTHORITATIVE_DIRECTIVE_RE` and prevented `<article class="review">` from being picked as `main_candidate`.

### Round 3 Surgical Iteration (Run #3 Diagnostics → Lean High-Precision Build)

Practice Run #3 revealed exact live regressions that we fixed surgically:
- **False-positive `injection` warnings on RFC prose** (`"tell/inform the user"`) → moved bare phrase out of global `INJECTION_PATTERNS` into UGC/comment/hidden-CSS-only `AUTHORITATIVE_DIRECTIVE_RE`.
- **Bloated `/inspect` outlines** (`9,828` median tokens vs top leaderboard `436–1,937`) → capped default `rank_slices_for_query` outline to top `24` slices (`/open` still searches all slices), compacted `slice_id` to `f"{prefix}-{digest}"` (~12 chars), cleaned/capped titles to `80` chars (`90` max in `/inspect`), and split headingless dated release lists into date-labeled chunks.
- **Wikimedia HTTP 429s & transient caching** → extended descriptive contact `User-Agent` to Wikimedia domains (`wikipedia.org`, `wikimedia.org`, `wikidata.org`), restricted `page_cache` writes to `{200, 404, 410}`, raised PDF stream cap to `12 MiB`, and silenced noisy `pypdf` stderr warnings.
- **Release series, product-slug, spam & reachable-legal ranking** → strengthened batch-relative `x.y.0` series/recency ordering (`3.4.0` > `3.0.0` > `3.4.4`), tightened role expansions, expanded low-signal SEO spam demotions, added product-slug/sibling penalties and `/en_en/` + `/draft/` mirror penalties, and ranked reachable 200 OK legal hosts (`tile.loc.gov`, `law.cornell.edu`, `supremecourt.gov`, `oyez.org`) above 403/202-prone mirrors.

### Round 4 Iteration (Live SEC, Alignment & Performance Fixes)

Practice Run #4 diagnostics pinpointed the remaining high-impact bottlenecks:
- **SEC EDGAR HTTP 403 (`Undeclared Automated Tool`)** caused by `example.org` contact text in UA → updated to `FlameSearch/1.0 (https://hack.produck.dev/flame/benchmark)` (verified `200 OK` on `9.96 MiB` 10-K) and blocked caching of `"Undeclared Automated Tool"` notices.
- **Truncated ~10 MiB 10-Ks & slow HTML parsing** (`14.1s` on 3 MB via `html.parser`) → raised default `max_fetch_bytes` to `12 MiB`, switched to `lxml` parser (`15x–30x` faster), and added a bounded thread-safe LRU parsed-page cache (`48` entries, isolated clones).
- **SEC `$` spacer column misalignment** → merged standalone currency-symbol cells (`$`, `€`, `£`, `¥`) into adjacent numeric cells before dropping empty spacer columns so values line up under exact fiscal-year columns.
- **Ranking & slicing polish** → boosted `medal_table` URLs and demoted medal-reallocation tables when overall totals are requested; penalized `.xml` RFCs vs `.html` and demoted tiny RFC metadata (`meta-`) tables; boosted `ALL_CAPS` snake_case code identifiers (`SETTINGS_*`) and split cleanly at definition boundaries.
- **Auth robustness** → allowed `null` fields in `AccountCredentials`, skipped reserved cookie attributes, and sent `Origin` alongside `Referer` on login POSTs.

### Round 5 Iteration (Sibling-Subdomain Discovery, Playwright Gating & Table Root-Cause Fixes)

Trace inspection (`run6_trace.jsonl`) uncovered three critical bugs fixed in Round 5:
- **`source.search_url` sibling-subdomain filtering:** `_candidates_from_html` previously filtered links strictly with `same_host`, dropping real result cards hosted on sibling subdomains sharing the same `-<token>.sites.hack.produck.dev` scope and leaving only `/login`. Now accepts matching token siblings (rejecting other tokens and external hosts), skips `<header>`/`<nav>`/`<footer>` links and auth-utility paths (`/login`, `/signin`, `/logout`, `/signup`, preserving `/register`), and extracts card snippets + `<time>` dates.
- **False Playwright triggers on normal pages (`10–15s` timeouts):** `looks_like_thin_or_js_shell` previously triggered Playwright when analytics scripts contained `fetch(...)`/`/api/`, timing out on normal pages. Tightened to skip `login_required`/`not_found` pages immediately and run Chromium only on genuinely thin/empty/dominant-JS-placeholder shells (`<= 7.0s` cap), while routing hybrid pages with empty reply containers + reply API URLs to fast HTTPX-only JSON probing (`allow_browser=False`). Added optional `accept` parameter on `fetch_url`.
- **Wrapped table flattening & Workers/role polish:** `_walk_children` previously flattened non-`BLOCK_TAGS` wrappers (e.g., `<center><table>`) into single run-on lines; added `"center"` to `BLOCK_TAGS`, recursed into containers wrapping block tags, preserved `\n` in fallback extraction, silenced `XMLParsedAsHTMLWarning` (keeping `lxml` HTML mode for XHTML), softly demoted unrequested sub-product pricing tables (`SQLite storage`, `Logpush`, `Workers KV`, etc.), boosted role-heading terms (`isolation`, `v8`, `pricing`, `limits`, etc.), raised `nobelprize.org`/`en.wikipedia.org` tiers, demoted `github.com/*/pull/*` and secondary museum/blog sites, and dampened generic landing pages (`/run`, `/lambda`, `/workers`).

### Practice Peak & Official Final Result

- **Practice Peak (Run #7):** **`11 / 55`** solved (`medTok: 4,089`, runtime `2m55s` — **7 / 9 SEC 10-K filings**, `H-FV-01`, `A1-26`, `A7-15`, `B3-5`; `14` distinct tasks solved across R1–R7).
- **Official Final Submission (`MODE=final`):** **`6 / 51`** solved (`51 / 51` tasks graded).

*(Private benchmark resume handles and result URLs are intentionally omitted.)*

---

## 7. Reproduction Commands

> Never commit or share `.env`, `TAVILY_API_KEY`, `EMAIL`, or private benchmark `RESUME` handles.

### Setup & Dependencies

```bash
pip install -r requirements.txt
pip install lxml pypdf                                            # fast HTML parsing & PDF extraction (verified locally)
pip install playwright && python -m playwright install chromium   # optional JS fallback
cp .env.example .env                                              # then set TAVILY_API_KEY=<your-key>
cd frontend && npm install && npm run build && cd ..
```

### Automated Unit Tests (Mocked Tavily — 0 Credits)

```bash
pytest -v --basetemp=.pytest_tmp
```

Latest verified result: **68 passed** (contract schemas, caching, transient status & SEC-block guards, `null` `AccountCredentials`, byte limits, `lxml` + LRU cache, SEC `$` column alignment, wrapped `<table>` row preservation, compact 24-slice outlines, table/PDF chunking & 12 MiB default cap, wiki/TOC/metadata/reallocation handling, `SETTINGS_*` & role-heading boosts, Workers sub-product pricing demotion, soft login-wall auth, SEC/Wikimedia UA headers, false-positive-free injection hardening, sibling-subdomain `source.search_url` discovery, tight Playwright gating, custom `Accept` header, primary/medal-table/RFC-HTML-vs-XML/release-series/product-slug/reachable-legal/role/evidence/URL-date/HTML-over-PDF ranking, and SSRF guards).

### Local Server & Dashboard

```bash
python server.py --port 8787
```

Dashboard: `http://127.0.0.1:8787` | Health: `GET /health` | Telemetry: `GET /api/status`

### Official Smoke Check (`MODE=check`)

**Bash / macOS / Linux:**
```bash
ENGINE_CMD="python server.py --port 8787" PORT=8787 \
  QUERY="RFC 9110 proxy transformed response" \
  MODE=check bash run-benchmark.sh
```

**Windows PowerShell 5.1 (Git Bash runner):**
```powershell
$env:ENGINE_CMD = 'python server.py --port 8787'
$env:PORT = '8787'
$env:QUERY = 'RFC 9110 proxy transformed response'
$env:MODE = 'check'
& "C:\Program Files\Git\bin\bash.exe" ".\run-benchmark.sh"
```

Expected final line: `Engine smoke check passed.` (exit code `0`).

### Practice Run #2 (After Reviewing Smoke Check)

Clear stale `find_cache` entries (e.g., `POST /api/cache/clear`) so updated `/find` ranking runs fresh rather than replaying Run #1 cached results, then execute `run-benchmark.sh` with `MODE=practice` (and your team environment variables: `NAME`, `TEAM_NAME`, `EMAIL`, `ENGINE_NAME="FLAMESEARCH"`). Only execute `MODE=final` once practice results are reviewed and approved.
