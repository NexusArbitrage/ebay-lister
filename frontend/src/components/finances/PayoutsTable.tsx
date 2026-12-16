/**
 * The payouts table: one row per eBay payout, straight from the local mirror (0 eBay calls).
 *
 * Reconciled / unreconciled is the headline: a payout is reconciled only when its transactions
 * sum exactly to the banked amount. Profit shows `—` (never `£0.00`) until every sale order
 * has a known COGS, with a badge naming how many orders still need one.
 */

import { financesApi } from "../../api/endpoints";
import type { FinancesPayoutRow } from "../../api/types";
import { formatMoney } from "../review/reviewOptions";

interface PayoutsTableProps {
  rows: FinancesPayoutRow[];
  onOpen: (payoutId: string) => void;
}

function formatDate(value: string | null): string {
  return value ? new Date(value).toLocaleDateString() : "—";
}

const STATUS_TONES: Record<string, string> = {
  SUCCEEDED: "bg-emerald-50 text-emerald-700",
  INITIATED: "bg-amber-50 text-amber-700",
  RETRYABLE_FAILED: "bg-rose-50 text-rose-700",
  TERMINAL_FAILED: "bg-rose-50 text-rose-700",
  REVERSED: "bg-slate-100 text-slate-600",
};

export function PayoutsTable({ rows, onOpen }: PayoutsTableProps) {
  return (
    <div className="overflow-x-auto rounded-xl border border-slate-200 bg-white shadow-sm">
      <table className="min-w-full divide-y divide-slate-200 text-xs">
        <thead className="bg-slate-50 text-left text-[11px] font-semibold uppercase tracking-wide text-slate-500">
          <tr>
            <th className="px-3 py-2">Payout date</th>
            <th className="px-3 py-2">Payout</th>
            <th className="px-3 py-2 text-right">Net payout</th>
            <th className="px-3 py-2 text-right">Gross sales</th>
            <th className="px-3 py-2 text-right">eBay fees</th>
            <th className="px-3 py-2 text-right">Refunds</th>
            <th className="px-3 py-2 text-right">Labels</th>
            <th className="px-3 py-2 text-right">Profit</th>
            <th className="px-3 py-2">Checks</th>
            <th className="px-3 py-2" />
          </tr>
        </thead>
        <tbody className="divide-y divide-slate-100">
          {rows.map(({ payout, breakdown: b }) => {
            const tone = STATUS_TONES[payout.payout_status] ?? "bg-slate-100 text-slate-600";
            return (
              <tr key={payout.payout_id} className="hover:bg-slate-50/60">
                <td className="whitespace-nowrap px-3 py-2 text-slate-700">
                  {formatDate(payout.payout_date)}
                </td>
                <td className="px-3 py-2">
                  <div className="flex flex-col gap-0.5">
                    <button
                      type="button"
                      onClick={() => onOpen(payout.payout_id)}
                      className="text-left font-mono text-[11px] text-brand-700 hover:underline"
                    >
                      {payout.payout_id}
                    </button>
                    <span
                      className={`w-fit rounded-full px-1.5 py-0.5 text-[10px] font-semibold ${tone}`}
                    >
                      {payout.payout_status}
                    </span>
                  </div>
                </td>
                <td className="whitespace-nowrap px-3 py-2 text-right font-semibold tabular-nums text-slate-900">
                  {formatMoney(b.payout_amount_cents, b.currency)}
                </td>
                <td className="whitespace-nowrap px-3 py-2 text-right tabular-nums text-slate-700">
                  {formatMoney(b.gross_sales_cents, b.currency)}
                </td>
                <td className="whitespace-nowrap px-3 py-2 text-right tabular-nums text-amber-700">
                  {formatMoney(b.total_fees_cents, b.currency)}
                </td>
                <td className="whitespace-nowrap px-3 py-2 text-right tabular-nums text-rose-700">
                  {formatMoney(b.refunds_cents, b.currency)}
                </td>
                <td className="whitespace-nowrap px-3 py-2 text-right tabular-nums text-slate-600">
                  {formatMoney(b.shipping_labels_cents, b.currency)}
                </td>
                <td
                  className={`whitespace-nowrap px-3 py-2 text-right font-semibold tabular-nums ${
                    b.realized_net_profit_cents === null
                      ? "text-slate-400"
                      : "text-brand-700"
                  }`}
                >
                  {b.realized_net_profit_cents === null
                    ? "—"
                    : formatMoney(b.realized_net_profit_cents, b.currency)}
                </td>
                <td className="px-3 py-2">
                  <div className="flex flex-wrap gap-1">
                    <span
                      className={`rounded-full px-1.5 py-0.5 text-[10px] font-semibold ${
                        b.reconciled
                          ? "bg-emerald-50 text-emerald-700"
                          : "bg-rose-50 text-rose-700"
                      }`}
                      title={
                        b.reconciled
                          ? "Transactions sum exactly to the payout amount"
                          : `Transactions vs payout differs by ${formatMoney(
                              b.difference_cents,
                              b.currency,
                            )}`
                      }
                    >
                      {b.reconciled ? "reconciled" : "unreconciled"}
                    </span>
                    {b.missing_cogs_orders.length > 0 ? (
                      <span className="rounded-full bg-amber-50 px-1.5 py-0.5 text-[10px] font-semibold text-amber-700">
                        {b.missing_cogs_orders.length} missing COGS
                      </span>
                    ) : null}
                    {b.currency_mismatch ? (
                      <span className="rounded-full bg-amber-50 px-1.5 py-0.5 text-[10px] font-semibold text-amber-700">
                        mixed currency
                      </span>
                    ) : null}
                  </div>
                </td>
                <td className="whitespace-nowrap px-3 py-2 text-right">
                  <div className="flex items-center justify-end gap-2">
                    <button
                      type="button"
                      onClick={() => onOpen(payout.payout_id)}
                      className="rounded-md border border-slate-300 px-2 py-1 text-[11px] font-semibold text-slate-700 hover:bg-slate-50"
                    >
                      Breakdown
                    </button>
                    <a
                      href={financesApi.exportCsvUrl(payout.payout_id)}
                      className="text-[11px] font-semibold text-brand-700 hover:underline"
                    >
                      CSV
                    </a>
                  </div>
                </td>
              </tr>
            );
          })}
        </tbody>
      </table>
    </div>
  );
}
