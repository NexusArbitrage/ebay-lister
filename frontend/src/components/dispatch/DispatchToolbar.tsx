/**
 * The dispatch queue's toolbar — channel filter, the stage tabs and the local actions.
 *
 * Everything here is a local control: filtering by channel or stage only re-reads
 * `GET /dispatch`, `Refresh Vinted` re-derives the Vinted rows from the mirror (0 Dotb calls —
 * the mirror sync lives on the Vinted page), `Dispatch all packed` stamps every boxed parcel in
 * one tap (idempotent, 0 calls, and it reports anything that went out with no label) and
 * `Print` hands the page to the browser's print dialog so the shelf walk can go on paper.
 *
 * The stage tabs replace the old "Show picked (last 7 days)" checkbox: the queue's default is
 * every parcel that has **not** been dispatched yet, so ticking *Picked* keeps the row on screen
 * with its next action instead of hiding it for a week.
 */

import type { DispatchChannel, DispatchQueue, DispatchStageFilter } from "../../api/types";

interface DispatchToolbarProps {
  channel: DispatchChannel | "ALL";
  onChannelChange: (channel: DispatchChannel | "ALL") => void;
  stage: DispatchStageFilter;
  onStageChange: (stage: DispatchStageFilter) => void;
  queue: DispatchQueue;
  loading: boolean;
  refreshing: boolean;
  bulkBusy: boolean;
  onRefreshVinted: () => void;
  onDispatchPacked: () => void;
  onReload: () => void;
  onPrint: () => void;
}

const CHANNELS: { id: DispatchChannel | "ALL"; label: string }[] = [
  { id: "ALL", label: "All channels" },
  { id: "EBAY", label: "eBay" },
  { id: "VINTED", label: "Vinted" },
];

const STAGES: { id: DispatchStageFilter; label: string; hint: string }[] = [
  {
    id: "ACTIVE",
    label: "Active",
    hint: "Every parcel that has not been dispatched yet — to pick, picked or packed, in bin order",
  },
  { id: "OPEN", label: "To pick", hint: "Nothing pulled off the shelf yet" },
  { id: "PICKED", label: "Picked", hint: "Pulled, waiting to be boxed" },
  { id: "PACKED", label: "Packed", hint: "Boxed, waiting to leave" },
  { id: "DISPATCHED", label: "Dispatched", hint: "Already sent — the history" },
  { id: "ALL", label: "All", hint: "Every row, dispatched or not" },
];

export function DispatchToolbar({
  channel,
  onChannelChange,
  stage,
  onStageChange,
  queue,
  loading,
  refreshing,
  bulkBusy,
  onRefreshVinted,
  onDispatchPacked,
  onReload,
  onPrint,
}: DispatchToolbarProps) {
  const ebay = queue.by_channel.EBAY ?? 0;
  const vinted = queue.by_channel.VINTED ?? 0;
  const labelsReady = Math.max(0, queue.total - queue.labels_pending);
  // Nothing here belongs on paper: the filters, the bulk actions and the print button are all
  // screen controls. Hiding the whole strip also drops its bottom margin, so the sheet starts
  // at the print-only heading with no gap above the table.
  return (
    <section className="mb-4 flex flex-wrap items-center justify-between gap-3" data-print="hide">
      <div className="flex flex-wrap items-center gap-2">
        <div
          className="flex flex-wrap items-center gap-1 rounded-lg border border-slate-200 bg-white p-1"
          role="group"
          aria-label="Channel filter"
        >
          {CHANNELS.map((item) => (
            <button
              key={item.id}
              type="button"
              onClick={() => onChannelChange(item.id)}
              aria-pressed={channel === item.id}
              className={`rounded-md px-2 py-1 text-xs font-medium ${
                channel === item.id
                  ? "bg-brand-600 text-white"
                  : "text-slate-600 hover:bg-slate-100"
              }`}
            >
              {item.label}
            </button>
          ))}
        </div>

        <div
          className="flex flex-wrap items-center gap-1 rounded-lg border border-slate-200 bg-white p-1"
          role="group"
          aria-label="Stage filter"
        >
          {STAGES.map((item) => (
            <button
              key={item.id}
              type="button"
              onClick={() => onStageChange(item.id)}
              aria-pressed={stage === item.id}
              title={item.hint}
              className={`rounded-md px-2 py-1 text-xs font-medium ${
                stage === item.id
                  ? "bg-slate-800 text-white"
                  : "text-slate-600 hover:bg-slate-100"
              }`}
            >
              {item.label}
            </button>
          ))}
        </div>
      </div>

      <div className="flex flex-wrap items-center gap-2">
        <p className="text-[11px] text-slate-400" data-print="hide">
          {queue.open_total} open · {queue.orders} parcel(s) · {queue.units} unit(s) to pull
          {queue.short > 0 ? (
            <span className="font-semibold text-rose-600"> · {queue.short} short</span>
          ) : null}
          {` · ${labelsReady} label ready · ${queue.labels_pending} no label`}
          {ebay + vinted > 0 ? ` · ${ebay} eBay + ${vinted} Vinted` : null}
        </p>
        <button
          type="button"
          onClick={onDispatchPacked}
          disabled={bulkBusy || loading || queue.packed === 0}
          title={
            queue.packed === 0
              ? "Nothing is packed yet — pack a parcel first"
              : "Stamp every packed parcel as dispatched in one tap (local, idempotent, 0 calls)"
          }
          data-print="hide"
          className="rounded-lg border border-emerald-300 bg-white px-3 py-1.5 text-sm font-medium text-emerald-800 hover:bg-emerald-50 disabled:opacity-50"
        >
          {bulkBusy ? "Dispatching…" : `Dispatch all packed (${queue.packed})`}
        </button>
        <button
          type="button"
          onClick={onRefreshVinted}
          disabled={refreshing || loading}
          title="Re-derive the Vinted pick rows from the local mirror — 0 Dotb calls (run Sync Vinted to fetch new orders)"
          data-print="hide"
          className="rounded-lg border border-slate-300 bg-white px-3 py-1.5 text-sm font-medium text-slate-700 hover:bg-slate-50 disabled:opacity-50"
        >
          {refreshing ? "Refreshing…" : "Refresh Vinted"}
        </button>
        <button
          type="button"
          onClick={onReload}
          disabled={loading || refreshing}
          data-print="hide"
          className="rounded-lg border border-slate-300 bg-white px-3 py-1.5 text-sm font-medium text-slate-700 hover:bg-slate-50 disabled:opacity-50"
        >
          Refresh
        </button>
        <button
          type="button"
          onClick={onPrint}
          title="Print this pick list for the shelf walk"
          data-print="hide"
          className="rounded-lg border border-slate-300 bg-white px-3 py-1.5 text-sm font-medium text-slate-700 hover:bg-slate-50"
        >
          Print
        </button>
      </div>
    </section>
  );
}
