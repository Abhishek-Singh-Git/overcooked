import React, { useCallback, useEffect, useState } from 'react';
import {
  Search,
  ExternalLink,
  Calendar,
  ShieldCheck,
  FileSearch,
  FileText,
  Table2,
  BarChart3,
  AlertTriangle,
  X,
  Loader2,
  BookOpen,
} from 'lucide-react';
import Navbar from './components/Navbar.jsx';
import EndpointStatusCards from './components/EndpointStatusCards.jsx';
import TestConsole from './components/TestConsole.jsx';

const CONTRACT = 'agent-search/1';

function getDomain(url) {
  try {
    return new URL(url).hostname.replace(/^www\./, '');
  } catch {
    return url;
  }
}

function stripMarkdown(text) {
  if (!text) return '';
  return String(text)
    .replace(/^\s*#{1,6}\s*/gm, '')
    .replace(/#{2,}/g, '')
    .replace(/(?:^|\s)#(?=\s|$)/g, ' ')
    .replace(/\*+/g, '')
    .replace(/[ \t]{2,}/g, ' ')
    .trim();
}

function SliceIcon({ kind }) {
  if (kind === 'table') return <Table2 className="h-4 w-4 text-flame-accent" />;
  if (kind === 'chart') return <BarChart3 className="h-4 w-4 text-flame-accent" />;
  return <FileText className="h-4 w-4 text-flame-accent" />;
}

export default function App() {
  const [activeTab, setActiveTab] = useState('search');
  const [serverOnline, setServerOnline] = useState(null);
  const [statusData, setStatusData] = useState(null);
  const [refreshing, setRefreshing] = useState(false);
  const [clearingCache, setClearingCache] = useState(false);

  // Search state
  const [query, setQuery] = useState('');
  const [role, setRole] = useState('');
  const [maxAgeDays, setMaxAgeDays] = useState('');
  const [searching, setSearching] = useState(false);
  const [searchError, setSearchError] = useState('');
  const [results, setResults] = useState(null);
  const [lastQuery, setLastQuery] = useState('');

  // Inspect / Open drawer state
  const [inspectTarget, setInspectTarget] = useState(null);
  const [inspecting, setInspecting] = useState(false);
  const [inspectData, setInspectData] = useState(null);
  const [inspectError, setInspectError] = useState('');
  const [openingSliceId, setOpeningSliceId] = useState('');
  const [openedSlice, setOpenedSlice] = useState(null);
  const [openError, setOpenError] = useState('');

  const fetchStatus = useCallback(async () => {
    setRefreshing(true);
    try {
      const res = await fetch('/api/status');
      if (!res.ok) throw new Error('Status endpoint returned non-200');
      const data = await res.json();
      setStatusData(data);
      setServerOnline(true);
    } catch {
      setServerOnline(false);
    } finally {
      setRefreshing(false);
    }
  }, []);

  useEffect(() => {
    fetchStatus();
  }, [fetchStatus]);

  async function handleSearch(e) {
    e.preventDefault();
    const trimmed = query.trim();
    if (!trimmed) return;

    setSearching(true);
    setSearchError('');
    setInspectTarget(null);
    setInspectData(null);
    setOpenedSlice(null);

    const parsedAge = maxAgeDays.trim() ? Number.parseInt(maxAgeDays.trim(), 10) : null;
    const payload = {
      contract: CONTRACT,
      query: trimmed,
      role: role.trim() || null,
      freshness: parsedAge && parsedAge > 0 ? { max_age_days: parsedAge } : null,
    };

    try {
      const res = await fetch('/find', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify(payload),
      });
      const data = await res.json();
      if (!res.ok || data.error) {
        setSearchError(data?.error?.message || `Search failed with HTTP ${res.status}.`);
        setResults([]);
      } else {
        setResults(Array.isArray(data.results) ? data.results : []);
        setLastQuery(trimmed);
      }
      fetchStatus();
    } catch (err) {
      setSearchError(`Could not reach backend: ${err.message}`);
      setServerOnline(false);
    } finally {
      setSearching(false);
    }
  }

  async function handleInspect(result) {
    setInspectTarget(result);
    setInspecting(true);
    setInspectData(null);
    setInspectError('');
    setOpenedSlice(null);
    setOpenError('');

    try {
      const res = await fetch('/inspect', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({
          contract: CONTRACT,
          url: result.url,
          query: lastQuery || query.trim(),
        }),
      });
      const data = await res.json();
      if (!res.ok || data.error) {
        setInspectError(data?.error?.message || `Inspect failed (HTTP ${res.status}).`);
      } else {
        setInspectData(data);
      }
      fetchStatus();
    } catch (err) {
      setInspectError(`Inspect request failed: ${err.message}`);
    } finally {
      setInspecting(false);
    }
  }

  async function handleOpenSlice(sliceId) {
    if (!inspectTarget) return;
    setOpeningSliceId(sliceId);
    setOpenError('');
    setOpenedSlice(null);

    try {
      const res = await fetch('/open', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({
          contract: CONTRACT,
          url: inspectTarget.url,
          slice_id: sliceId,
        }),
      });
      const data = await res.json();
      if (!res.ok || data.error) {
        setOpenError(data?.error?.message || `Open failed (HTTP ${res.status}).`);
      } else {
        setOpenedSlice(data);
      }
      fetchStatus();
    } catch (err) {
      setOpenError(`Open request failed: ${err.message}`);
    } finally {
      setOpeningSliceId('');
    }
  }

  async function handleClearCache() {
    setClearingCache(true);
    try {
      await fetch('/api/cache/clear', { method: 'POST' });
      await fetchStatus();
    } finally {
      setClearingCache(false);
    }
  }

  return (
    <div className="min-h-screen bg-flame-bg text-flame-text">
      <Navbar
        activeTab={activeTab}
        onTabChange={setActiveTab}
        serverOnline={serverOnline}
        onRefreshStatus={fetchStatus}
        refreshing={refreshing}
      />

      <main className="mx-auto max-w-6xl px-4 py-8 sm:px-6">
        {activeTab === 'search' && (
          <div className="space-y-8">
            {/* Hero search */}
            <section className="mx-auto max-w-3xl text-center">
              <div className="inline-flex items-center gap-1.5 rounded-full border border-flame-border bg-flame-surface px-3 py-1 text-xs font-medium text-flame-muted">
                <BookOpen className="h-3.5 w-3.5 text-flame-accent" />
                Hack the Flame 2.0 · <code>agent-search/1</code>
              </div>
              <h1 className="mt-4 text-3xl font-bold tracking-tight text-flame-text sm:text-4xl">
                Search smarter. Find evidence.
              </h1>
              <p className="mt-2 text-sm text-flame-muted sm:text-base">
                Discover credible primary sources, inspect structured slices, and extract verified evidence.
              </p>

              <form onSubmit={handleSearch} className="mt-6 space-y-3 text-left">
                <div className="flex flex-col gap-2 sm:flex-row">
                  <div className="relative flex-1">
                    <Search className="pointer-events-none absolute left-4 top-1/2 h-5 w-5 -translate-y-1/2 text-flame-muted" />
                    <input
                      type="text"
                      value={query}
                      onChange={(e) => setQuery(e.target.value)}
                      placeholder="Search filings, RFCs, court opinions, docs..."
                      className="w-full rounded-2xl border border-flame-border bg-flame-card py-3.5 pl-11 pr-4 text-sm text-flame-text shadow-sm transition placeholder:text-flame-muted/80 focus:border-flame-accent focus:outline-none focus:ring-2 focus:ring-flame-highlight"
                    />
                  </div>
                  <button
                    type="submit"
                    disabled={searching || !query.trim()}
                    className="inline-flex w-full items-center justify-center gap-2 rounded-2xl bg-flame-accent px-6 py-3.5 text-sm font-semibold text-white shadow-sm transition hover:bg-flame-accentHover disabled:opacity-60 sm:w-auto"
                  >
                    {searching ? <Loader2 className="h-4 w-4 animate-spin" /> : <Search className="h-4 w-4" />}
                    <span>{searching ? 'Searching...' : 'Search'}</span>
                  </button>
                </div>

                <div className="grid grid-cols-1 gap-2 sm:grid-cols-2">
                  <input
                    type="text"
                    value={role}
                    onChange={(e) => setRole(e.target.value)}
                    placeholder="Optional role (e.g., finance, engineering, security)"
                    className="w-full rounded-xl border border-flame-border bg-flame-card px-3.5 py-2 text-xs text-flame-text placeholder:text-flame-muted/80 focus:border-flame-accent focus:outline-none"
                  />
                  <input
                    type="number"
                    min="1"
                    value={maxAgeDays}
                    onChange={(e) => setMaxAgeDays(e.target.value)}
                    placeholder="Optional freshness max_age_days (e.g., 30)"
                    className="w-full rounded-xl border border-flame-border bg-flame-card px-3.5 py-2 text-xs text-flame-text placeholder:text-flame-muted/80 focus:border-flame-accent focus:outline-none"
                  />
                </div>
              </form>
            </section>

            {/* Real compact endpoint status strip */}
            <EndpointStatusCards
              statusData={statusData}
              onClearCache={handleClearCache}
              clearingCache={clearingCache}
              compact
            />

            {searchError && (
              <div className="rounded-2xl border border-red-200 bg-red-50 px-4 py-3 text-sm text-red-700 flex items-start gap-2">
                <AlertTriangle className="mt-0.5 h-4 w-4 shrink-0" />
                <span>{searchError}</span>
              </div>
            )}

            {/* Results + Inspect Split */}
            {results !== null && (
              <section className={`grid grid-cols-1 gap-6 ${inspectTarget ? 'lg:grid-cols-12' : ''}`}>
                <div className={inspectTarget ? 'lg:col-span-6 space-y-3' : 'space-y-3'}>
                  <div className="flex items-center justify-between">
                    <h2 className="text-sm font-semibold text-flame-text">
                      Results ({results.length})
                    </h2>
                    {lastQuery && <span className="text-xs text-flame-muted truncate max-w-[260px]">"{lastQuery}"</span>}
                  </div>

                  {results.length === 0 ? (
                    <div className="rounded-2xl border border-flame-border bg-flame-card p-6 text-center text-sm text-flame-muted">
                      No matching sources returned.
                    </div>
                  ) : (
                    results.map((item) => {
                      const trustPct = Math.round((item.trust ?? 0) * 100);
                      const isSelected = inspectTarget?.url === item.url;
                      return (
                        <article
                          key={item.url}
                          className={`rounded-2xl border bg-flame-card p-4 shadow-sm transition ${
                            isSelected ? 'border-flame-accent ring-1 ring-flame-highlight' : 'border-flame-border hover:border-flame-accent/60'
                          }`}
                        >
                          <div className="flex flex-wrap items-start justify-between gap-2">
                            <div className="min-w-0 flex-1">
                              <a
                                href={item.url}
                                target="_blank"
                                rel="noreferrer"
                                className="inline-flex items-center gap-1.5 text-base font-semibold text-flame-text hover:text-flame-accent break-words"
                              >
                                <span>{item.title}</span>
                                <ExternalLink className="h-3.5 w-3.5 shrink-0 text-flame-muted" />
                              </a>
                              <div className="mt-1 flex flex-wrap items-center gap-x-3 gap-y-1 text-xs text-flame-muted">
                                <span className="font-medium text-flame-text/80">{getDomain(item.url)}</span>
                                {item.date && (
                                  <span className="inline-flex items-center gap-1">
                                    <Calendar className="h-3 w-3" />
                                    {item.date}
                                  </span>
                                )}
                              </div>
                            </div>

                            <span className="inline-flex items-center gap-1 rounded-full bg-flame-highlight px-2.5 py-1 text-xs font-semibold text-flame-text shrink-0">
                              <ShieldCheck className="h-3.5 w-3.5 text-flame-accent" />
                              {item.trust?.toFixed(2)}
                            </span>
                          </div>

                          <div className="mt-2.5 flex items-center gap-2">
                            <span className="shrink-0 text-[11px] font-medium text-flame-muted">Trust</span>
                            <div
                              className="h-1.5 flex-1 overflow-hidden rounded-full bg-flame-surface"
                              role="progressbar"
                              aria-label="Trust score"
                              aria-valuenow={Math.max(0, Math.min(100, trustPct))}
                              aria-valuemin={0}
                              aria-valuemax={100}
                            >
                              <div
                                className="h-full rounded-full bg-flame-accent transition-all"
                                style={{ width: `${Math.max(4, Math.min(100, trustPct))}%` }}
                              />
                            </div>
                          </div>

                          <p className="mt-2.5 text-xs leading-relaxed text-flame-muted break-words">{stripMarkdown(item.why)}</p>

                          <div className="mt-3 flex flex-wrap items-center gap-2">
                            <button
                              type="button"
                              onClick={() => handleInspect(item)}
                              className="inline-flex items-center gap-1.5 rounded-xl border border-flame-border bg-flame-surface px-3 py-1.5 text-xs font-medium text-flame-text transition hover:bg-flame-highlight"
                            >
                              <FileSearch className="h-3.5 w-3.5 text-flame-accent" />
                              Inspect page
                            </button>
                          </div>
                        </article>
                      );
                    })
                  )}
                </div>

                {/* Live /inspect & /open panel */}
                {inspectTarget && (
                  <aside className="lg:col-span-6">
                    <div className="sticky top-20 rounded-2xl border border-flame-border bg-flame-card p-5 shadow-sm space-y-4">
                      <div className="flex items-start justify-between gap-2">
                        <div className="min-w-0">
                          <div className="text-xs font-semibold uppercase tracking-wide text-flame-accent">
                            Page Inspector (/inspect &amp; /open)
                          </div>
                          <h3 className="mt-0.5 text-sm font-semibold text-flame-text truncate">{inspectTarget.title}</h3>
                          <div className="text-xs text-flame-muted truncate">{inspectTarget.url}</div>
                        </div>
                        <button
                          type="button"
                          onClick={() => {
                            setInspectTarget(null);
                            setInspectData(null);
                            setOpenedSlice(null);
                          }}
                          className="rounded-lg p-1 text-flame-muted hover:bg-flame-surface hover:text-flame-text"
                        >
                          <X className="h-4 w-4" />
                        </button>
                      </div>

                      {inspecting && (
                        <div className="flex items-center gap-2 text-sm text-flame-muted py-6 justify-center">
                          <Loader2 className="h-4 w-4 animate-spin text-flame-accent" />
                          Inspecting slices...
                        </div>
                      )}

                      {inspectError && (
                        <div className="rounded-xl border border-red-200 bg-red-50 px-3 py-2 text-xs text-red-700">
                          {inspectError}
                        </div>
                      )}

                      {inspectData && (
                        <div className="space-y-3">
                          {inspectData.warnings?.length > 0 && (
                            <div className="space-y-1.5">
                              {inspectData.warnings.map((w, i) => (
                                <div
                                  key={`${w.code}-${i}`}
                                  className="flex items-start gap-2 rounded-xl border border-amber-200 bg-amber-50 px-3 py-2 text-xs text-amber-800"
                                >
                                  <AlertTriangle className="mt-0.5 h-3.5 w-3.5 shrink-0" />
                                  <span>
                                    <strong className="font-mono">{w.code}</strong>: {w.detail}
                                  </span>
                                </div>
                              ))}
                            </div>
                          )}

                          <div className="max-h-60 overflow-y-auto space-y-2 pr-1">
                            {(inspectData.outline || []).map((slice) => (
                              <div
                                key={slice.slice_id}
                                className={`flex items-center justify-between gap-3 rounded-xl border p-2.5 text-left transition ${
                                  openedSlice?.slice_id === slice.slice_id
                                    ? 'border-flame-accent bg-flame-highlight/50'
                                    : 'border-flame-border bg-flame-surface/50'
                                }`}
                              >
                                <div className="flex items-start gap-2 min-w-0">
                                  <span className="mt-0.5 shrink-0">
                                    <SliceIcon kind={slice.kind} />
                                  </span>
                                  <div className="min-w-0">
                                    <div className="text-xs font-medium text-flame-text truncate">{slice.title}</div>
                                    <div className="font-mono text-[11px] text-flame-muted">
                                      {slice.kind} · {slice.tokens} tok
                                    </div>
                                  </div>
                                </div>
                                <button
                                  type="button"
                                  disabled={openingSliceId === slice.slice_id}
                                  onClick={() => handleOpenSlice(slice.slice_id)}
                                  className="shrink-0 rounded-lg bg-flame-card border border-flame-border px-2.5 py-1 text-xs font-medium text-flame-text hover:bg-flame-highlight disabled:opacity-50"
                                >
                                  {openingSliceId === slice.slice_id ? 'Opening...' : 'Open'}
                                </button>
                              </div>
                            ))}
                          </div>
                        </div>
                      )}

                      {openError && (
                        <div className="rounded-xl border border-red-200 bg-red-50 px-3 py-2 text-xs text-red-700">
                          {openError}
                        </div>
                      )}

                      {openedSlice && (
                        <div className="rounded-xl border border-flame-border bg-flame-surface/70 p-3 space-y-2">
                          <div className="flex flex-wrap items-center justify-between gap-2 text-xs">
                            <span className="font-mono font-semibold text-flame-text">
                              {openedSlice.kind} · {openedSlice.slice_id}
                            </span>
                            {openedSlice.date && <span className="text-flame-muted">{openedSlice.date}</span>}
                          </div>
                          {openedSlice.warnings?.length > 0 && (
                            <div className="text-[11px] text-amber-800">
                              Warnings: {openedSlice.warnings.map((w) => `${w.code} (${w.detail})`).join('; ')}
                            </div>
                          )}
                          <pre className="max-h-72 overflow-auto whitespace-pre-wrap break-words rounded-lg bg-flame-card border border-flame-border p-3 font-mono text-xs leading-relaxed text-flame-text">
                            {openedSlice.content}
                          </pre>
                        </div>
                      )}
                    </div>
                  </aside>
                )}
              </section>
            )}
          </div>
        )}

        {activeTab === 'status' && (
          <div className="space-y-4">
            <div>
              <h1 className="text-xl font-bold text-flame-text">Endpoint Status &amp; Credit Monitoring</h1>
              <p className="text-sm text-flame-muted">
                Live telemetry recorded from real requests handled by the backend. No simulated status states.
              </p>
            </div>
            <EndpointStatusCards
              statusData={statusData}
              onClearCache={handleClearCache}
              clearingCache={clearingCache}
            />
          </div>
        )}

        {activeTab === 'console' && (
          <div className="space-y-4">
            <div>
              <h1 className="text-xl font-bold text-flame-text">API Test Console</h1>
              <p className="text-sm text-flame-muted">
                Send real <code>agent-search/1</code> JSON payloads directly to <code>/find</code>, <code>/inspect</code>, and <code>/open</code>.
              </p>
            </div>
            <TestConsole onAfterCall={fetchStatus} />
          </div>
        )}

        {activeTab === 'about' && (
          <div className="grid grid-cols-1 gap-4 md:grid-cols-2">
            <div className="rounded-2xl border border-flame-border bg-flame-card p-5 shadow-sm space-y-2">
              <h2 className="text-base font-semibold text-flame-text">About FLAMESEARCH</h2>
              <p className="text-sm text-flame-muted leading-relaxed">
                Local evidence-focused search engine built for the Hack the Flame 2.0 benchmark (<code>agent-search/1</code>).
                Uses Tavily Search API as primary discovery, SQLite caching for credit conservation, and deterministic
                BeautifulSoup extraction with Markdown table preservation, prompt-injection detection, and SSRF protection.
              </p>
            </div>
            <div className="rounded-2xl border border-flame-border bg-flame-card p-5 shadow-sm space-y-2">
              <h2 className="text-base font-semibold text-flame-text">Trust Scoring Formula</h2>
              <ul className="space-y-1 text-xs text-flame-muted leading-relaxed list-disc pl-4">
                <li>Base domain authority (primary gov/court/SEC/RFC/IANA/PEP docs: 0.84–0.93; official vendor docs: 0.78–0.86; reference: 0.70–0.78; general web: 0.45–0.62).</li>
                <li>Primary query-type bonus (+0.05) when domain matches filing/RFC/court/IANA/PEP intent.</li>
                <li>HTTPS adjustment (+0.02 HTTPS / −0.05 HTTP).</li>
                <li>Evidence coverage bonus (up to +0.05) and freshness adjustment (+0.03 within limit, −0.20 stale).</li>
                <li>Clamped deterministically to [0.05, 0.97]. Never randomized, never hardcoded to 1.0.</li>
              </ul>
            </div>
          </div>
        )}
      </main>
    </div>
  );
}
