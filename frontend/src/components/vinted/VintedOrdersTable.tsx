/**
 * The Vinted orders table: one row per mirrored Dotb order, straight from SQLite (0 calls).
 *
 * The lifecycle pill is the headline: `In transit` (payout not due), `Delivered · hold`
 * (inside the clear window, see the drawer for the clear date), `Cleared` (payout available),
 * plus the terminal `Returned / refunded` and `Cancelled` states.
 */

import type { VintedOrder } from "../../api/types";
import { formatMoney } from "../review/reviewOptions";
import { lifecycleLabel, lifecycleTone } from "./lifecycleStyles";

interface VintedOrdersTableProps {
  rows: VintedOrder[];
  onOpen: (orderId: string) => void;
}

function formatDate(value: string | null): string {
  return value ? new Date(value).toLocaleDateString() : "—";
}

export function VintedOrdersTable({ rows, onOpen }: VintedOrdersTableProps) {
  return (
    <div className="overflow-x-auto rounded-xl border border-slate-200 bg-white shadow-sm">
      <table className="min-w-full divide-y divide-slate-200 text-xs">
        <thead className="bg-slate-50 text-left text-[11px] font-semibold uppercase tracking-wide text-slate-500">
          <tr>
            <th className="px-3 py-2">Order date</th>
            <th className="px-3 py-2">Buyer</th>
            <th className="px-3 py-2">Item</th>
            <th className="px-3 py-2">Dotb status</th>
            <th className="px-3 py-2">Lifecycle</th>
            <th className="px-3 py-2 text-right">Total</th>
            <th className="px-3 py-2 text-right">Payout</th>
            <th className="px-3 py-2 text-right">Items</th>
            <th className="px-3 py-2" />
          </tr>
        </thead>
        <tbody className="divide-y divide-slate-100">
          {rows.map((order) => {
            const currency = order.currency ?? "GBP";
            const totalCents =
              order.subtotal_cents !== null && order.shipping_cents !== null
                ? order.subtotal_cents + order.shipping_cents
                : null;
            return (
              <tr key={order.dotb_order_id} className="hover:bg-slate-50/60">
                <td className="whitespace-nowrap px-3 py-2 text-slate-700">
                  {formatDate(order.order_date)}
                </td>
                <td className="px-3 py-2">
                  <div className="flex flex-col gap-0.5">
                    <span className="font-medium text-slate-800">
                      {order.buyer_login ?? order.buyer_name ?? "—"}
                    </span>
                    {order.account_login ? (
                      <span className="text-[10px] text-slate-400">{order.account_login}</span>
                    ) : null}
                  </div>
                </td>
                <td className="max-w-xs px-3 py-2">
                  <button
                    type="button"
                    onClick={() => onOpen(order.dotb_order_id)}
                    className="block max-w-[18rem] truncate text-left text-slate-800 hover:text-brand-700 hover:underline"
                    title={order.title ?? order.dotb_order_id}
                  >
                    {order.title ?? "—"}
                  </button>
                  <span className="font-mono text-[10px] text-slate-400">
                    {order.dotb_order_id}
                  </span>
                </td>
                <td className="px-3 py-2">
                  <div className="flex flex-col gap-0.5">
                    <span className="text-slate-700">{order.normalized_status ?? "—"}</span>
                    {order.status && order.status !== order.normalized_status ? (
                      <span className="text-[10px] text-slate-400">{order.status}</span>
                    ) : null}
                  </div>
                </td>
                <td className="px-3 py-2">
                  <span
                    className={`inline-block rounded-full px-2 py-0.5 text-[10px] font-semibold ${lifecycleTone(
                      order.lifecycle_state,
                    )}`}
                  >
                    {lifecycleLabel(order.lifecycle_state)}
                  </span>
                  {order.estimated_clear_at && order.lifecycle_state === "DELIVERED_HOLD" ? (
                    <span className="mt-0.5 block text-[10px] text-slate-400">
                      clears {formatDate(order.estimated_clear_at)}
                    </span>
                  ) : null}
                </td>
                <td className="whitespace-nowrap px-3 py-2 text-right tabular-nums text-slate-700">
                  {formatMoney(totalCents, currency)}
                </td>
                <td
                  className={`whitespace-nowrap px-3 py-2 text-right font-semibold tabular-nums ${
                    order.payout_cents === null ? "text-slate-400" : "text-brand-700"
                  }`}
                >
                  {formatMoney(order.payout_cents, currency)}
                </td>
                <td className="whitespace-nowrap px-3 py-2 text-right tabular-nums text-slate-600">
                  {order.item_count}
                </td>
                <td className="whitespace-nowrap px-3 py-2 text-right">
                  <button
                    type="button"
                    onClick={() => onOpen(order.dotb_order_id)}
                    className="rounded-md border border-slate-300 px-2 py-1 text-[11px] font-semibold text-slate-700 hover:bg-slate-50"
                  >
                    Details
                  </button>
                </td>
              </tr>
            );
          })}
        </tbody>
      </table>
    </div>
  );
}
