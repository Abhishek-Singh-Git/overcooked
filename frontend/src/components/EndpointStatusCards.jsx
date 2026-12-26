import React from 'react';
import { CheckCircle2, AlertCircle, Clock, MinusCircle, Trash2 } from 'lucide-react';

const ENDPOINTS = [
  { path: '/find', desc: 'Discover & rank up to 10 credible sources' },
  { path: '/inspect', desc: 'Extract addressable sections, tables & charts' },
  { path: '/open', desc: 'Read full content for a selected slice_id' },
];

export default function EndpointStatusCards({ statusData, onClearCache, clearingCache, compact = false }) {
  const endpointStats = statusData?.metrics?.endpoints || {};
  const metrics = statusData?.metrics || {};

  return (
    <div className="space-y-4">
      <div className={`grid grid-cols-1 gap-3 ${compact ? 'sm:grid-cols-3' : 'md:grid-cols-3'}`}>
        {ENDPOINTS.map(({ path, desc }) => {
          const stat = endpointStats[path];
          const tested = Boolean(stat && stat.total_calls > 0);
          const ok = tested && stat.status === 'ok';
          const failed = tested && stat.status === 'error';

          return (
            <div
              key={path}
              className="rounded-2xl border border-flame-border bg-flame-card p-4 shadow-sm transition-colors"
            >
              <div className="flex items-start justify-between gap-2">
                <div>
                  <code className="rounded-md bg-flame-surface px-2 py-0.5 font-mono text-sm font-semibold text-flame-text">
                    {path}
                  </code>
                  {!compact && <p className="mt-1.5 text-xs text-flame-muted">{desc}</p>}
                </div>
                {ok ? (
                  <span className="inline-flex items-center gap-1 rounded-full bg-flame-highlight px-2.5 py-0.5 text-xs font-medium text-flame-text">
                    <CheckCircle2 className="h-3.5 w-3.5 text-flame-accent" />
                    HTTP {stat.http_status}
                  </span>
                ) : failed ? (
                  <span className="inline-flex items-center gap-1 rounded-full bg-red-50 px-2.5 py-0.5 text-xs font-medium text-red-700">
                    <AlertCircle className="h-3.5 w-3.5" />
                    Error {stat.http_status}
                  </span>
                ) : (
                  <span className="inline-flex items-center gap-1 rounded-full bg-flame-surface px-2.5 py-0.5 text-xs font-medium text-flame-muted">
                    <MinusCircle className="h-3.5 w-3.5" />
                    Not tested
                  </span>
                )}
              </div>

              <div className="mt-3 flex flex-wrap items-center gap-x-4 gap-y-1 text-xs text-flame-muted">
                <span className="inline-flex items-center gap-1">
                  <Clock className="h-3 w-3" />
                  {tested ? `${stat.latency_ms} ms` : '—'}
                </span>
                <span>Calls: {tested ? stat.total_calls : 0}</span>
              </div>

              {failed && stat.error && (
                <p className="mt-2 rounded-lg border border-red-100 bg-red-50/70 px-2.5 py-1.5 text-xs text-red-700 break-words">
                  {stat.error}
                </p>
              )}
            </div>
          );
        })}
      </div>

      {!compact && (
        <div className="rounded-2xl border border-flame-border bg-flame-card p-5 shadow-sm">
          <div className="flex flex-wrap items-center justify-between gap-3">
            <div>
              <h3 className="text-sm font-semibold text-flame-text">Provider &amp; Credit Monitoring</h3>
              <p className="text-xs text-flame-muted">
                Tavily API key:{' '}
                <strong className={statusData?.tavily_configured ? 'text-flame-accent' : 'text-red-600'}>
                  {statusData?.tavily_configured ? 'Configured in .env' : 'Missing'}
                </strong>{' '}
                · Search depth: <code>{statusData?.tavily_search_depth || '—'}</code> · Playwright:{' '}
                <span>{statusData?.playwright_available ? 'Available' : 'Not installed (HTTPX + JSON fallback active)'}</span>
              </p>
            </div>
            <button
              type="button"
              onClick={onClearCache}
              disabled={clearingCache}
              className="inline-flex items-center gap-1.5 rounded-xl border border-flame-border bg-flame-surface px-3 py-1.5 text-xs font-medium text-flame-text transition hover:bg-flame-highlight disabled:opacity-50"
            >
              <Trash2 className="h-3.5 w-3.5" />
              {clearingCache ? 'Clearing...' : 'Clear cache'}
            </button>
          </div>

          <div className="mt-4 grid grid-cols-2 gap-3 sm:grid-cols-3 lg:grid-cols-6">
            {[
              ['Tavily Calls', metrics.tavily_calls ?? 0],
              ['Est. Credits', metrics.tavily_credits_estimated ?? 0],
              ['Find Cache Hits', metrics.find_cache_hits ?? 0],
              ['Page Cache Hits', metrics.page_cache_hits ?? 0],
              ['Cached Queries', metrics.find_cache_entries ?? 0],
              ['Cached Pages', metrics.page_cache_entries ?? 0],
            ].map(([label, value]) => (
              <div key={label} className="rounded-xl border border-flame-border bg-flame-surface/60 px-3 py-2.5">
                <div className="text-[11px] font-medium text-flame-muted">{label}</div>
                <div className="mt-0.5 font-mono text-lg font-semibold text-flame-text">{value}</div>
              </div>
            ))}
          </div>
        </div>
      )}
    </div>
  );
}
