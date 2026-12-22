/**
 * The dispatch queue's toolbar — channel filter, the show-picked toggle and the two local actions.
 *
 * Everything here is a local control: filtering and the toggle only re-read `GET /dispatch`,
 * `Refresh Vinted` re-derives the Vinted rows from the mirror (0 Dotb calls — the mirror sync
 * lives on the Vinted page), and `Print` hands the page to the browser's print dialog so the
 * shelf walk can go on paper.
 */

import type { DispatchChannel, DispatchQueue } from "../../api/types";

interface DispatchToolbarProps {
  channel: DispatchChannel | "ALL";
  onChannelChange: (channel: DispatchChannel | "ALL") => void;
  includePicked: boolean;
  onIncludePickedChange: (includePicked: boolean) => void;
  queue: DispatchQueue;
  loading: boolean;
  refreshing: boolean;
  onRefreshVinted: () => void;
  onReload: () => void;
  onPrint: () => void;
}

const CHANNELS: { id: DispatchChannel | "ALL"; label: string }[] = [
  { id: "ALL", label: "All channels" },
  { id: "EBAY", label: "eBay" },
  { id: "VINTED", label: "Vinted" },
];

export function DispatchToolbar({
  channel,
  onChannelChange,
  includePicked,
  onIncludePickedChange,
  queue,
  loading,
  refreshing,
  onRefreshVinted,
  onReload,
  onPrint,
}: DispatchToolbarProps) {
  const ebay = queue.by_channel.EBAY ?? 0;
  const vinted = queue.by_channel.VINTED ?? 0;
  return (
    <section className="mb-4 flex flex-wrap items-center justify-between gap-3">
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

        <label className="flex items-center gap-2 rounded-lg border border-slate-200 bg-white px-3 py-1.5 text-xs font-medium text-slate-700">
          <input
            type="checkbox"
            checked={includePicked}
            onChange={(event) => onIncludePickedChange(event.target.checked)}
            className="h-3.5 w-3.5 rounded border-slate-300 text-brand-600"
          />
          Show picked
          <span className="font-normal text-slate-400">(last 7 days)</span>
        </label>
      </div>

      <div className="flex flex-wrap items-center gap-2">
        <p className="text-[11px] text-slate-400" data-print="hide">
          {queue.open_total} open · {queue.orders} parcel(s) · {queue.units} unit(s) to pull
          {queue.short > 0 ? (
            <span className="font-semibold text-rose-600"> · {queue.short} short</span>
          ) : null}
          {ebay + vinted > 0 ? ` · ${ebay} eBay + ${vinted} Vinted` : null}
        </p>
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
