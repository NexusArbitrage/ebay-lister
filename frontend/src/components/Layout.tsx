import { Outlet } from "react-router-dom";

import { SideNav } from "./SideNav";
import { StatusPill } from "./StatusPill";

export function Layout() {
  return (
    <div className="flex min-h-full flex-col bg-slate-50">
      <header className="flex flex-wrap items-center justify-between gap-3 border-b border-slate-200 bg-white px-4 py-3 sm:px-6">
        <div className="flex items-center gap-3">
          <span className="grid h-9 w-9 place-items-center rounded-lg bg-brand-600 text-sm font-bold text-white">
            eL
          </span>
          <div>
            <p className="text-sm font-semibold leading-tight text-slate-900">eBay Lister</p>
            <p className="text-xs text-slate-500">Label-first photo → review → publish workflow</p>
          </div>
        </div>
        <StatusPill />
      </header>

      <div className="flex flex-1 flex-col lg:flex-row">
        <SideNav />
        <main className="flex-1 px-4 py-6 sm:px-6 lg:px-8">
          <div className="mx-auto w-full max-w-6xl">
            <Outlet />
          </div>
        </main>
      </div>

      <footer className="border-t border-slate-200 bg-white px-4 py-3 text-xs text-slate-400 sm:px-6">
        Phase 1 · Module 5 — the full pipeline is live: QR labels → ingestion → AI drafts →
        review → R2 hosting → chunked eBay publishing. Webhooks and the listings dashboard
        arrive in Phase 2.
      </footer>
    </div>
  );
}
