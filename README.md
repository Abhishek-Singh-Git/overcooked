# FLAMESEARCH

Local evidence-focused search engine built for **Hack the Flame 2.0** (`agent-search/1`).

## Features
- Verified `agent-search/1` endpoints (`POST /find`, `POST /inspect`, `POST /open`) with strict byte-size caps, no redirects, and contract-compliant error responses.
- Primary web discovery via **Tavily Search API** with role-aware query expansion and **SQLite caching** to conserve credits.
- Direct **`source.search_url`** support for benchmark test sites (never blindly substitutes Tavily) and per-host **`account`** handling (never logged or persisted).
- Deterministic trust scoring, canonical URL deduplication, freshness filtering, and factual `why` explanations (≤ 300 chars).
- Structured HTML/JSON/plain-text extraction with Markdown table preservation, chart/figure slicing, embedded JSON (`__NEXT_DATA__`) fallback, publication date extraction, SSRF protection, and `injection` / `login_required` / `not_found` / `partial` warnings.
- Light-themed React + Tailwind CSS + Lucide dashboard with live endpoint status, page inspector drawer, test console, and Tavily credit monitoring.

See [docs/endpoint-contract.md](docs/endpoint-contract.md) for the verified official contract.

## Setup

1. Install Python dependencies:
   ```bash
   pip install -r requirements.txt
   ```
2. Add your Tavily API key to `.env` (never commit `.env`):
   ```env
   TAVILY_API_KEY=your-tavily-api-key
   ```
   `.env.example` keeps only an empty placeholder.
3. Build the React dashboard:
   ```bash
   cd frontend
   npm install
   npm run build
   cd ..
   ```

## Run the Server

```bash
python server.py --port 8787
```

Open `http://127.0.0.1:8787` for the dashboard.

## Run Tests

Automated tests mock Tavily and consume **0 credits**:

```bash
pytest
```

## Official Local Smoke Check

```bash
ENGINE_CMD="python server.py --port 8787" PORT=8787 \
  QUERY="RFC 9110 proxy transformed response" \
  MODE=check bash run-benchmark.sh
```

Expected last line: `Engine smoke check passed.`

*(For practice/final runs, pass `MODE=practice` or `MODE=final` with `NAME`, `TEAM_NAME`, `EMAIL`, and `ENGINE_NAME="FLAMESEARCH"`.)*
