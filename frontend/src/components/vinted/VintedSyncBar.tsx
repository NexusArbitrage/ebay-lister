/**
 * The Vinted status strip: is Dotb configured, what the last sync did, and the Sync button.
 *
 * Everything here is a local read (0 Dotb calls) except the button, which triggers
 * `POST /vinted/sync` and reports exactly how many Dotb calls the run spent. The invoicing
 * counters are local too (Phase 1B): issuing an invoice never touches Dotb. The write gates
 * stay shown read-only on purpose: nothing writes back to Vinted.
 */

import type {
  VintedSellingAccountListResponse,
  VintedSyncStatusResponse,
} from "../../api/types";
import { LIFECYCLE_LABELS, LIFECYCLE_ORDER, LIFECYCLE_TONES } from "./lifecycleStyles";
import { SellingAccountPill } from "./SellingAccountLock";

interface VintedSyncBarProps {
  status: VintedSyncStatusResponse | null;
  /** `GET /vinted/selling-account` as the page fetched it — rendered as one gate pill. */
  sellingAccount: VintedSellingAccountListResponse | null;
  syncing: boolean;
  onSync: () => void;
}

function formatMoment(value: string | null): string {
  return value ? new Date(value).toLocaleString() : "never";
}

export function VintedSyncBar({ status, sellingAccount, syncing, onSync }: VintedSyncBarProps) {
  if (status === null) {
    return (
      <div className="mb-4 rounded-xl border border-slate-200 bg-white px-4 py-3 text-xs text-slate-500">
        Loading the Vinted status…
      </div>
    );
  }

  const run = status.last_run;

  return (
    <section className="mb-4 rounded-xl border border-slate-200 bg-white p-4 shadow-sm">
      <div className="flex flex-wrap items-start justify-between gap-3">
        <div className="flex flex-col gap-1">
          <div className="flex flex-wrap items-center gap-2 text-xs">
            <span
              className={`rounded-full px-2 py-0.5 text-[11px] font-semibold ${
                status.configured
                  ? "bg-emerald-50 text-emerald-700"
                  : "bg-amber-50 text-amber-800"
              }`}
            >
              {status.configured ? "Dotb connected" : "DOTB_API_TOKEN blank"}
            </span>
            <span className="rounded-full bg-slate-100 px-2 py-0.5 text-[11px] font-semibold text-slate-600">
              read-only
            </span>
            <span
              className={`rounded-full px-2 py-0.5 text-[11px] font-semibold ${
                status.webhook_configured
                  ? "bg-slate-100 text-slate-600"
                  : "bg-slate-50 text-slate-400"
              }`}
              title="POST /vinted/webhooks/dotb verifies Standard Webhooks and stores each event once"
            >
              {status.webhook_configured ? "webhook secret set" : "webhook dormant"}
            </span>
            {status.events_pending > 0 ? (
              <span className="rounded-full bg-sky-50 px-2 py-0.5 text-[11px] font-semibold text-sky-700">
                {status.events_pending} pending event(s)
              </span>
            ) : null}
            <span
              className={`rounded-full px-2 py-0.5 text-[11px] font-semibold ${
                status.invoicing_enabled
                  ? "bg-emerald-50 text-emerald-700"
                  : "bg-slate-100 text-slate-500"
              }`}
              title="accounting.vinted_invoicing → enabled (local invoices only, 0 Dotb calls)"
            >
              {status.invoicing_enabled ? "invoicing on" : "invoicing off"}
            </span>
            <SellingAccountPill state={sellingAccount} />
          </div>
          <p className="text-[11px] text-slate-500">
            {status.base_url}
            {status.scopes.length > 0 ? ` · scopes: ${status.scopes.join(", ")}` : ""}
          </p>
          {!status.configured ? (
            <p className="text-[11px] text-amber-700">
              Add DOTB_API_TOKEN to backend/.env and restart the API to read Vinted orders.
            </p>
          ) : null}
        </div>

        <div className="flex items-center gap-2">
          <button
            type="button"
            onClick={onSync}
            disabled={syncing || !status.configured}
            title={
              status.configured
                ? "Read accounts, orders and events from Dotb (counts the Dotb calls it spends)"
                : "Set DOTB_API_TOKEN first"
            }
            className="rounded-lg bg-brand-600 px-4 py-1.5 text-sm font-semibold text-white hover:bg-brand-700 disabled:opacity-50"
          >
            {syncing ? "Syncing…" : "Sync Vinted"}
          </button>
        </div>
      </div>

      <div className="mt-3 grid gap-2 text-[11px] text-slate-600 sm:grid-cols-2 lg:grid-cols-5">
        <div className="rounded-lg border border-slate-200 px-3 py-2">
          <div className="text-[10px] font-semibold uppercase tracking-wide text-slate-400">
            Accounts
          </div>
          <div className="text-sm font-semibold text-slate-900">{status.accounts}</div>
        </div>
        <div className="rounded-lg border border-slate-200 px-3 py-2">
          <div className="text-[10px] font-semibold uppercase tracking-wide text-slate-400">
            Orders mirrored
          </div>
          <div className="text-sm font-semibold text-slate-900">{status.orders}</div>
        </div>
        <div className="rounded-lg border border-slate-200 px-3 py-2">
          <div className="text-[10px] font-semibold uppercase tracking-wide text-slate-400">
            Events
          </div>
          <div className="text-sm font-semibold text-slate-900">
            {status.events}
            <span className="ml-1 text-[10px] font-normal text-slate-500">
              ({status.events_pending} pending)
            </span>
          </div>
        </div>
        <div className="rounded-lg border border-slate-200 px-3 py-2">
          <div className="text-[10px] font-semibold uppercase tracking-wide text-slate-400">
            Invoices
          </div>
          <div className="text-sm font-semibold text-slate-900">
            {status.invoices}
            <span className="ml-1 text-[10px] font-normal text-slate-500">
              ({status.credit_notes} credit note(s))
            </span>
          </div>
        </div>
        <div className="rounded-lg border border-slate-200 px-3 py-2">
          <div className="text-[10px] font-semibold uppercase tracking-wide text-slate-400">
            Last sync
          </div>
          <div className="text-sm font-semibold text-slate-900">
            {run ? formatMoment(run.finished_at ?? run.started_at) : "never"}
          </div>
          {run ? (
            <div className="text-[10px] text-slate-500">
              {run.status} · {run.orders_fetched} order(s) · {run.dotb_calls} Dotb call(s)
              {run.invoices_issued > 0 ? ` · ${run.invoices_issued} invoice(s)` : ""}
              {run.credit_notes_issued > 0
                ? ` · ${run.credit_notes_issued} credit note(s)`
                : ""}
            </div>
          ) : null}
        </div>
      </div>

      <div className="mt-3 flex flex-wrap items-center gap-1.5">
        {LIFECYCLE_ORDER.map((state) => (
          <span
            key={state}
            className={`rounded-full px-2 py-0.5 text-[10px] font-semibold ${LIFECYCLE_TONES[state]}`}
            title={LIFECYCLE_LABELS[state]}
          >
            {LIFECYCLE_LABELS[state]} · {status.by_lifecycle[state] ?? 0}
          </span>
        ))}
      </div>

      {run && run.errors.length > 0 ? (
        <p className="mt-3 rounded-lg bg-amber-50 px-3 py-2 text-[11px] text-amber-800">
          Last sync reported: {run.errors.join(" ")}
        </p>
      ) : null}
    </section>
  );
}
