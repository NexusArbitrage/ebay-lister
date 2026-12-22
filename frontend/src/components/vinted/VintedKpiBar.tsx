/**
 * The Vinted balance strip: the four cash-basis buckets per currency (0 Dotb calls).
 *
 * `unbatched_cleared_cents` is the number to hold against the Vinted app's **Available
 * Balance** — every cleared order no withdrawal has batched yet. The bar is the instant sanity
 * check before a one-click "Record withdrawal".
 */

import type { VintedBalanceResponse } from "../../api/types";
import { formatMoney } from "../review/reviewOptions";

interface VintedKpiBarProps {
  balance: VintedBalanceResponse | null;
}

export function VintedKpiBar({ balance }: VintedKpiBarProps) {
  const rows = balance?.currencies ?? [];
  if (rows.length === 0) {
    return (
      <section
        aria-label="Vinted balance"
        className="mb-4 rounded-xl border border-slate-200 bg-white px-4 py-3 text-xs text-slate-500"
      >
        No Vinted money in the mirror yet — run Sync Vinted to pull orders and clears.
      </section>
    );
  }

  return (
    <section aria-label="Vinted balance" className="mb-4 space-y-3">
      {rows.map((row) => {
        const tiles = [
          {
            label: "In transit",
            value: formatMoney(row.pending_in_transit_cents, row.currency),
            hint: `${row.in_transit_orders} order(s) — buyer has not received it yet`,
            tone: "text-slate-700",
          },
          {
            label: "Delivered · hold",
            value: formatMoney(row.pending_delivered_hold_cents, row.currency),
            hint: `${row.delivered_hold_orders} order(s) — waiting out the clear hold`,
            tone: "text-amber-700",
          },
          {
            label: "Available (unbatched)",
            value: formatMoney(row.unbatched_cleared_cents, row.currency),
            hint: `${row.unbatched_cleared_orders} cleared order(s) with no withdrawal yet`,
            tone: "text-emerald-700",
          },
          {
            label: "Withdrawn (recorded)",
            value: formatMoney(row.withdrawn_cents, row.currency),
            hint: "Every payout row recorded in the local ledger",
            tone: "text-brand-700",
          },
        ];
        return (
          <div
            key={row.currency}
            className="rounded-xl border border-slate-200 bg-white p-3 shadow-sm"
          >
            <div className="mb-2 flex flex-wrap items-baseline justify-between gap-2">
              <span className="text-xs font-semibold uppercase tracking-wide text-slate-400">
                Vinted balance · {row.currency}
              </span>
              <span className="text-[11px] text-slate-400">
                “Available (unbatched)” is what the Vinted app shows as Available Balance
              </span>
            </div>
            <div className="grid gap-2 sm:grid-cols-2 xl:grid-cols-4">
              {tiles.map((tile) => (
                <div
                  key={tile.label}
                  className="rounded-lg border border-slate-200 px-3 py-2"
                >
                  <p className="text-[10px] font-semibold uppercase tracking-wide text-slate-400">
                    {tile.label}
                  </p>
                  <p className={`text-sm font-semibold tabular-nums ${tile.tone}`}>
                    {tile.value}
                  </p>
                  <p className="mt-0.5 text-[10px] leading-snug text-slate-400">{tile.hint}</p>
                </div>
              ))}
            </div>
          </div>
        );
      })}
    </section>
  );
}
