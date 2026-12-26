import React from 'react';
import { Flame, Search, Activity, Terminal, Info, RefreshCw } from 'lucide-react';

const NAV_ITEMS = [
  { id: 'search', label: 'Search', icon: Search },
  { id: 'status', label: 'Endpoints', icon: Activity },
  { id: 'console', label: 'Test Console', icon: Terminal },
  { id: 'about', label: 'About', icon: Info },
];

export default function Navbar({ activeTab, onTabChange, serverOnline, onRefreshStatus, refreshing }) {
  return (
    <header className="sticky top-0 z-30 border-b border-flame-border bg-flame-card/90 backdrop-blur-md">
      <div className="mx-auto flex max-w-6xl flex-wrap items-center justify-between gap-3 px-4 py-3 sm:px-6">
        <button
          type="button"
          onClick={() => onTabChange('search')}
          className="flex items-center gap-2.5 text-left focus:outline-none"
        >
          <span className="flex h-9 w-9 items-center justify-center rounded-xl bg-flame-accent text-white shadow-sm">
            <Flame className="h-5 w-5" />
          </span>
          <span className="text-lg font-bold tracking-tight text-flame-text">
            FLAME<span className="text-flame-accent">SEARCH</span>
          </span>
        </button>

        <nav className="order-3 flex w-full items-center gap-1 overflow-x-auto pb-0.5 sm:order-2 sm:w-auto sm:pb-0">
          {NAV_ITEMS.map(({ id, label, icon: Icon }) => {
            const active = activeTab === id;
            return (
              <button
                key={id}
                type="button"
                onClick={() => onTabChange(id)}
                className={`flex shrink-0 items-center gap-1.5 rounded-lg px-3 py-1.5 text-sm font-medium transition-colors ${
                  active
                    ? 'bg-flame-highlight text-flame-text'
                    : 'text-flame-muted hover:bg-flame-surface hover:text-flame-text'
                }`}
              >
                <Icon className="h-4 w-4" />
                <span>{label}</span>
              </button>
            );
          })}
        </nav>

        <div className="order-2 flex items-center gap-2 sm:order-3">
          <div
            className={`inline-flex items-center gap-1.5 rounded-full border px-3 py-1 text-xs font-medium ${
              serverOnline === true
                ? 'border-flame-accent/30 bg-flame-highlight/70 text-flame-text'
                : serverOnline === false
                  ? 'border-red-200 bg-red-50 text-red-700'
                  : 'border-flame-border bg-flame-surface text-flame-muted'
            }`}
          >
            <span
              className={`h-2 w-2 rounded-full ${
                serverOnline === true
                  ? 'bg-flame-accent'
                  : serverOnline === false
                    ? 'bg-red-500'
                    : 'bg-flame-muted'
              }`}
            />
            {serverOnline === true ? 'Engine online' : serverOnline === false ? 'Engine offline' : 'Checking...'}
          </div>
          <button
            type="button"
            onClick={onRefreshStatus}
            disabled={refreshing}
            title="Refresh live backend status"
            className="inline-flex h-8 w-8 items-center justify-center rounded-lg border border-flame-border bg-flame-card text-flame-muted transition hover:bg-flame-surface hover:text-flame-text disabled:opacity-50"
          >
            <RefreshCw className={`h-3.5 w-3.5 ${refreshing ? 'animate-spin' : ''}`} />
          </button>
        </div>
      </div>
    </header>
  );
}
