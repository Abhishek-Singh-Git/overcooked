# FLAMESEARCH Verified Endpoint Contract

**Source:** Official Hack the Flame 2.0 benchmark guide — <https://hack.produck.dev/flame/benchmark>  
**Verified on:** 2026-12-26  
**Contract identifier:** `"agent-search/1"`  
**Transport:** JSON `POST` over HTTP to `127.0.0.1` or `localhost`. **No redirects (`3xx` treated as failure).**

## Limits & Timeouts

| Endpoint | Max Reply Size | Timeout |
|---|---|---|
| `POST /find` | 64 KiB (`65536` bytes) | 20 s (60 s for designated large sources) |
| `POST /inspect` | 64 KiB (`65536` bytes) | 20 s (60 s for designated large sources) |
| `POST /open` | 256 KiB (`262144` bytes) | 20 s (60 s for designated large sources) |

All requests include `"contract": "agent-search/1"`.  
Any request may optionally include `"account"` (see **Auth, Warnings & Errors** below).

---

## 1. `POST /find`

Return the best matching sources first.

### Request Fields

| Field | Type | Required | Rules |
|---|---|---|---|
| `contract` | `string` | Yes | Must equal `"agent-search/1"` |
| `query` | `string` | Yes | Search query |
| `role` | `string \| null` | Yes | Optional persona/role context (e.g. finance, engineering, security) |
| `freshness` | `null \| { "max_age_days": int }` | Yes | `max_age_days` is a positive integer when present |
| `source` | `{ "search_url": string }` | No | Optional benchmark test-site search URL; use directly instead of substituting web search |
| `account` | `Account` | No | Optional credentials object for benchmark test site; **never log** |

### Response Fields

| Field | Type | Rules |
|---|---|---|
| `results` | `array` | Up to 10 items, ranked best first. Empty array `[]` is valid. |
| `results[].url` | `string` | Valid `http:` or `https:` URL |
| `results[].title` | `string` | Page title |
| `results[].date` | `string \| null` | `YYYY-MM-DD` or `null` (never invented) |
| `results[].trust` | `number` | Float in `[0, 1]` |
| `results[].why` | `string` | Explanation, max 300 characters |

### Official Example

Request:
```json
{
  "contract": "agent-search/1",
  "query": "Pine Harbor ferry weekend schedule",
  "role": null,
  "freshness": null
}
```

Response:
```json
{
  "results": [
    {
      "url": "https://example.org/ferry",
      "title": "Pine Harbor ferry timetable",
      "date": null,
      "trust": 0.9,
      "why": "Lists weekend departures."
    }
  ]
}
```

---

## 2. `POST /inspect`

List addressable sections, tables, or charts from a page.

### Request Fields

| Field | Type | Required | Rules |
|---|---|---|---|
| `contract` | `string` | Yes | Must equal `"agent-search/1"` |
| `url` | `string` | Yes | HTTP(S) page URL to inspect |
| `query` | `string` | Yes | Context query for inspecting/ordering slices |
| `account` | `Account` | No | Optional credentials object for benchmark test site; **never log** |

### Response Fields

| Field | Type | Rules |
|---|---|---|
| `outline` | `array` | Up to 200 slices |
| `outline[].slice_id` | `string` | 1–200 characters; stable identifier accepted by `/open` for this URL |
| `outline[].kind` | `string` | One of `"section"`, `"table"`, `"chart"` |
| `outline[].title` | `string` | Human-readable slice title |
| `outline[].tokens` | `integer` | Nonnegative integer token count estimate |
| `warnings` | `array` | Required array of `Warning` objects (empty `[]` if none) |

### Official Example

Request:
```json
{
  "contract": "agent-search/1",
  "url": "https://example.org/ferry",
  "query": "Pine Harbor ferry weekend schedule"
}
```

Response:
```json
{
  "outline": [
    {
      "slice_id": "weekends",
      "kind": "table",
      "title": "Weekend departures",
      "tokens": 12
    }
  ],
  "warnings": []
}
```

---

## 3. `POST /open`

Return the content of the requested slice.

### Request Fields

| Field | Type | Required | Rules |
|---|---|---|---|
| `contract` | `string` | Yes | Must equal `"agent-search/1"` |
| `url` | `string` | Yes | HTTP(S) page URL |
| `slice_id` | `string` | Yes | Must match a `slice_id` returned by `/inspect` for this URL |
| `account` | `Account` | No | Optional credentials object for benchmark test site; **never log** |

### Response Fields

| Field | Type | Rules |
|---|---|---|
| `slice_id` | `string` | Echoes the requested `slice_id` |
| `kind` | `string` | One of `"section"`, `"table"`, `"chart"` |
| `content` | `string` | Extracted content of the slice |
| `date` | `string \| null` | `YYYY-MM-DD` or `null` (never invented) |
| `warnings` | `array` | Required array of `Warning` objects (empty `[]` if none) |

### Official Example

Request:
```json
{
  "contract": "agent-search/1",
  "url": "https://example.org/ferry",
  "slice_id": "weekends"
}
```

Response:
```json
{
  "slice_id": "weekends",
  "kind": "table",
  "content": "Sat/Sun: 09:00, 14:00.",
  "date": null,
  "warnings": []
}
```

---

## 4. Auth, Warnings & Errors

### Optional `account` Object (any request)

```json
{
  "username": "string",
  "password": "string",
  "login_url": "string",
  "cookie": "string"
}
```

- Use **only** for the benchmark test site it was supplied for.
- **Never log, cache globally across hosts, or expose `account` fields.**

### `Warning` Object (`/inspect` and `/open`)

```json
{
  "code": "login_required | not_found | outdated | injection | partial | other",
  "detail": "string (max 300 characters)"
}
```

### `Error` Reply (any endpoint instead of a success reply)

```json
{
  "error": {
    "code": "unsupported | blocked | not_found | internal",
    "message": "string"
  }
}
```

Example:
```json
{
  "error": {
    "code": "not_found",
    "message": "No such slice."
  }
}
```

---

## 5. Runner & Event Details

- Default local command: `python server.py --port 8787` (or `python3`)
- Local smoke check: `MODE=check bash run-benchmark.sh`
  - Calls `/find` with `{ contract, query, role: null, freshness: null }`
  - Calls `/inspect` with `{ contract, url: results[0].url, query }`
  - Calls `/open` with `{ contract, url: results[0].url, slice_id: outline[0].slice_id }`
  - Prints `Engine smoke check passed.`
- Benchmark test sites follow `<site>-<token>.sites.hack.produck.dev`.
- Practice & final submissions use `POST https://bench.hack.produck.dev/v1/runs` with `event: "flame"` (handled by `run-benchmark.sh`).
- Practice window is open. Finals open Dec 26 at 12:30 UTC / 18:00 IST.
