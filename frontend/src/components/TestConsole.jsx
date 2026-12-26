import React, { useState } from 'react';
import { Send, Copy, Check, AlertCircle } from 'lucide-react';

const TEMPLATES = {
  '/find': JSON.stringify(
    {
      contract: 'agent-search/1',
      query: 'RFC 9110 proxy transformed response',
      role: null,
      freshness: null,
    },
    null,
    2,
  ),
  '/inspect': JSON.stringify(
    {
      contract: 'agent-search/1',
      url: 'https://www.rfc-editor.org/rfc/rfc9110.html',
      query: 'proxy transformed response',
    },
    null,
    2,
  ),
  '/open': JSON.stringify(
    {
      contract: 'agent-search/1',
      url: 'https://www.rfc-editor.org/rfc/rfc9110.html',
      slice_id: 'replace-with-slice-id-from-inspect',
    },
    null,
    2,
  ),
};

export default function TestConsole({ onAfterCall }) {
  const [endpoint, setEndpoint] = useState('/find');
  const [requestText, setRequestText] = useState(TEMPLATES['/find']);
  const [responseText, setResponseText] = useState('');
  const [meta, setMeta] = useState(null);
  const [error, setError] = useState('');
  const [loading, setLoading] = useState(false);
  const [copied, setCopied] = useState('');

  function selectEndpoint(next) {
    setEndpoint(next);
    setRequestText(TEMPLATES[next]);
    setResponseText('');
    setMeta(null);
    setError('');
  }

  async function handleSend() {
    setError('');
    let parsed;
    try {
      parsed = JSON.parse(requestText);
    } catch (err) {
      setError(`Invalid JSON: ${err.message}`);
      return;
    }

    setLoading(true);
    const started = performance.now();
    try {
      const res = await fetch(endpoint, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify(parsed),
      });
      const text = await res.text();
      const ms = Math.round(performance.now() - started);
      let pretty = text;
      try {
        pretty = JSON.stringify(JSON.parse(text), null, 2);
      } catch {
        // leave raw
      }
      setResponseText(pretty);
      setMeta({ status: res.status, ok: res.ok, ms, bytes: new Blob([text]).size });
      if (onAfterCall) onAfterCall();
    } catch (err) {
      setError(`Request failed: ${err.message}`);
    } finally {
      setLoading(false);
    }
  }

  async function copyText(label, value) {
    try {
      await navigator.clipboard.writeText(value);
      setCopied(label);
      setTimeout(() => setCopied(''), 1500);
    } catch {
      // ignore clipboard failures
    }
  }

  return (
    <div className="space-y-4">
      <div className="rounded-2xl border border-flame-border bg-flame-card p-5 shadow-sm">
        <div className="flex flex-wrap items-center justify-between gap-3">
          <div className="flex flex-wrap items-center gap-2">
            {['/find', '/inspect', '/open'].map((ep) => (
              <button
                key={ep}
                type="button"
                onClick={() => selectEndpoint(ep)}
                className={`rounded-xl px-3.5 py-1.5 font-mono text-sm font-medium transition ${
                  endpoint === ep
                    ? 'bg-flame-accent text-white shadow-sm'
                    : 'border border-flame-border bg-flame-surface text-flame-text hover:bg-flame-highlight'
                }`}
              >
                POST {ep}
              </button>
            ))}
          </div>

          <button
            type="button"
            onClick={handleSend}
            disabled={loading}
            className="inline-flex items-center gap-2 rounded-xl bg-flame-accent px-4 py-2 text-sm font-medium text-white shadow-sm transition hover:bg-flame-accentHover disabled:opacity-60"
          >
            <Send className="h-4 w-4" />
            {loading ? 'Sending...' : 'Send request'}
          </button>
        </div>

        {error && (
          <div className="mt-3 flex items-start gap-2 rounded-xl border border-red-200 bg-red-50 px-3 py-2 text-sm text-red-700">
            <AlertCircle className="mt-0.5 h-4 w-4 shrink-0" />
            <span>{error}</span>
          </div>
        )}

        <div className="mt-4 grid grid-cols-1 gap-4 lg:grid-cols-2">
          <div>
            <div className="mb-1.5 flex items-center justify-between">
              <label className="text-xs font-semibold uppercase tracking-wide text-flame-muted">Request JSON</label>
              <button
                type="button"
                onClick={() => copyText('req', requestText)}
                className="inline-flex items-center gap-1 rounded-md px-2 py-0.5 text-xs text-flame-muted hover:bg-flame-surface hover:text-flame-text"
              >
                {copied === 'req' ? <Check className="h-3.5 w-3.5 text-flame-accent" /> : <Copy className="h-3.5 w-3.5" />}
                {copied === 'req' ? 'Copied' : 'Copy'}
              </button>
            </div>
            <textarea
              value={requestText}
              onChange={(e) => setRequestText(e.target.value)}
              spellCheck={false}
              rows={14}
              className="w-full rounded-xl border border-flame-border bg-flame-surface/60 p-3 font-mono text-xs leading-relaxed text-flame-text focus:border-flame-accent focus:bg-flame-card focus:outline-none"
            />
          </div>

          <div>
            <div className="mb-1.5 flex items-center justify-between">
              <div className="flex items-center gap-2">
                <span className="text-xs font-semibold uppercase tracking-wide text-flame-muted">Response JSON</span>
                {meta && (
                  <span
                    className={`rounded-full px-2 py-0.5 font-mono text-[11px] font-medium ${
                      meta.ok ? 'bg-flame-highlight text-flame-text' : 'bg-red-50 text-red-700'
                    }`}
                  >
                    HTTP {meta.status} · {meta.ms} ms · {(meta.bytes / 1024).toFixed(1)} KiB
                  </span>
                )}
              </div>
              {responseText && (
                <button
                  type="button"
                  onClick={() => copyText('res', responseText)}
                  className="inline-flex items-center gap-1 rounded-md px-2 py-0.5 text-xs text-flame-muted hover:bg-flame-surface hover:text-flame-text"
                >
                  {copied === 'res' ? <Check className="h-3.5 w-3.5 text-flame-accent" /> : <Copy className="h-3.5 w-3.5" />}
                  {copied === 'res' ? 'Copied' : 'Copy'}
                </button>
              )}
            </div>
            <pre className="h-[292px] overflow-auto rounded-xl border border-flame-border bg-flame-surface/60 p-3 font-mono text-xs leading-relaxed text-flame-text whitespace-pre-wrap break-words">
              {responseText || '// Click "Send request" to view the live response.'}
            </pre>
          </div>
        </div>
      </div>
    </div>
  );
}
