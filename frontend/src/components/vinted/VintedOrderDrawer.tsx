/**
 * The Vinted order drawer: one order, its items and its events, all from the local mirror.
 *
 * Opening it costs **0 Dotb calls** — there is no button here that spends one (Phase 1A is
 * read-only; the Sync button on the page is the only route that reads Dotb).
 */

import { useEffect, useState } from "react";
import type { ReactNode } from "react";

import { ApiError } from "../../api/client";
import { vintedApi } from "../../api/endpoints";
import type { VintedOrderDetail, VintedOrderItem } from "../../api/types";
import { formatMoney } from "../review/reviewOptions";
import { lifecycleHint, lifecycleLabel, lifecycleTone } from "./lifecycleStyles";

interface VintedOrderDrawerProps {
  orderId: string | null;
  onClose: () => void;
}

function errorMessage(error: unknown): string {
  if (error instanceof ApiError) return error.message;
  return error instanceof Error ? error.message : "Request failed";
}

function formatDateTime(value: string | null): string {
  return value ? new Date(value).toLocaleString() : "—";
}

function Line({
  label,
  value,
  tone = "text-slate-800",
  hint,
}: {
  label: string;
  value: string;
  tone?: string;
  hint?: string;
}) {
  return (
    <div className="flex items-baseline justify-between gap-4 border-b border-slate-100 py-1.5 last:border-b-0">
      <span className="text-xs text-slate-600">
        {label}
        {hint ? <span className="mt-0.5 block text-[11px] text-slate-400">{hint}</span> : null}
      </span>
      <span className={`whitespace-nowrap text-xs font-semibold tabular-nums ${tone}`}>
        {value}
      </span>
    </div>
  );
}

function Section({ title, children }: { title: string; children: ReactNode }) {
  return (
    <section className="rounded-lg border border-slate-200 p-3">
      <h4 className="mb-1 text-[11px] font-semibold uppercase tracking-wide text-slate-500">
        {title}
      </h4>
      {children}
    </section>
  );
}

function ItemRow({ item, currency }: { item: VintedOrderItem; currency: string }) {
  return (
    <div className="flex items-start gap-3 border-b border-slate-100 py-2 last:border-b-0">
      {item.thumbnail_url ? (
        <img
          src={item.thumbnail_url}
          alt={item.title ?? "Vinted item"}
          className="h-12 w-12 shrink-0 rounded border border-slate-200 object-cover"
          loading="lazy"
        />
      ) : (
        <div className="grid h-12 w-12 shrink-0 place-items-center rounded border border-dashed border-slate-200 text-[10px] text-slate-400">
          no img
        </div>
      )}
      <div className="min-w-0 flex-1">
        <div className="truncate text-xs font-medium text-slate-800" title={item.title ?? ""}>
          {item.title ?? "—"}
        </div>
        <div className="mt-0.5 flex flex-wrap items-center gap-x-3 gap-y-0.5 text-[11px] text-slate-500">
          <span className="font-mono">{item.sku ?? "no SKU"}</span>
          {item.product_id !== null ? (
            <span className="rounded-full bg-emerald-50 px-1.5 py-0.5 text-[10px] font-semibold text-emerald-700">
              product #{item.product_id}
            </span>
          ) : (
            <span className="rounded-full bg-slate-100 px-1.5 py-0.5 text-[10px] font-semibold text-slate-500">
              not linked
            </span>
          )}
          {item.location ? <span>loc {item.location}</span> : null}
          {item.vinted_id !== null ? <span>vinted #{item.vinted_id}</span> : null}
        </div>
      </div>
      <div className="shrink-0 text-right text-[11px] tabular-nums text-slate-600">
        <div className="font-semibold text-slate-800">
          {formatMoney(item.selling_price_cents, item.currency ?? currency)}
        </div>
        {item.purchase_price_cents !== null ? (
          <div className="text-slate-400">
            cost {formatMoney(item.purchase_price_cents, item.currency ?? currency)}
          </div>
        ) : null}
      </div>
    </div>
  );
}

export function VintedOrderDrawer({ orderId, onClose }: VintedOrderDrawerProps) {
  const [detail, setDetail] = useState<VintedOrderDetail | null>(null);
  const [loading, setLoading] = useState(false);
  const [error, setError] = useState<string | null>(null);

  useEffect(() => {
    setError(null);
    if (orderId === null) {
      setDetail(null);
      return;
    }
    let active = true;
    setDetail(null);
    setLoading(true);
    vintedApi
      .order(orderId)
      .then((next) => {
        if (active) setDetail(next);
      })
      .catch((failure: unknown) => {
        if (active) setError(errorMessage(failure));
      })
      .finally(() => {
        if (active) setLoading(false);
      });
    return () => {
      active = false;
    };
  }, [orderId]);

  if (orderId === null) return null;

  const order = detail?.order;
  const currency = order?.currency ?? "GBP";

  return (
    <div
      className="fixed inset-0 z-50 flex justify-end bg-slate-900/40"
      role="dialog"
      aria-modal="true"
      aria-labelledby="vinted-order-drawer-title"
    >
      <div className="flex h-full w-full max-w-3xl flex-col overflow-y-auto bg-white p-5 shadow-xl">
        <div className="flex items-start justify-between gap-3">
          <div>
            <h3 id="vinted-order-drawer-title" className="text-base font-semibold text-slate-900">
              Vinted order
            </h3>
            <p className="mt-0.5 font-mono text-[11px] text-slate-500">{orderId}</p>
          </div>
          <button
            type="button"
            onClick={onClose}
            className="rounded-lg border border-slate-300 bg-white px-3 py-1.5 text-xs font-semibold text-slate-700 hover:bg-slate-50"
          >
            Close
          </button>
        </div>

        {error ? (
          <p className="mt-3 rounded-lg bg-rose-50 px-3 py-2 text-xs text-rose-700">{error}</p>
        ) : null}

        {loading && !detail ? (
          <p className="mt-4 text-xs text-slate-500">Loading the order…</p>
        ) : null}

        {order ? (
          <div className="mt-4 flex flex-col gap-3">
            <div className="flex flex-wrap items-center gap-2">
              <span
                className={`rounded-full px-2 py-0.5 text-[11px] font-semibold ${lifecycleTone(
                  order.lifecycle_state,
                )}`}
              >
                {lifecycleLabel(order.lifecycle_state)}
              </span>
              <span className="text-[11px] text-slate-500">
                {lifecycleHint(order.lifecycle_state)}
              </span>
            </div>
            <p className="text-sm font-medium text-slate-900">{order.title ?? "—"}</p>
            <p className="text-[11px] text-slate-500">
              Dotb status <span className="font-semibold">{order.normalized_status ?? "—"}</span>
              {order.status ? ` (Vinted: ${order.status})` : ""}
              {order.transaction_user_status
                ? ` · user status ${order.transaction_user_status}`
                : ""}
              {order.account_login ? ` · account ${order.account_login}` : ""}
            </p>

            <div className="grid gap-3 lg:grid-cols-2">
              <Section title="Money">
                <Line
                  label="Subtotal"
                  value={formatMoney(order.subtotal_cents, currency)}
                  hint={
                    order.subtotal_vat_cents !== null
                      ? `incl. VAT ${formatMoney(order.subtotal_vat_cents, currency)}`
                      : undefined
                  }
                />
                <Line label="Shipping" value={formatMoney(order.shipping_cents, currency)} />
                <Line
                  label="Service fee"
                  value={formatMoney(order.service_fee_cents, currency)}
                />
                <Line label="VAT rate" value={order.vat_rate ? `${order.vat_rate}%` : "—"} />
                <Line
                  label="Payout"
                  value={formatMoney(order.payout_cents, currency)}
                  tone={
                    order.payout_cents !== null && order.payout_cents < 0
                      ? "text-rose-700"
                      : "text-brand-700"
                  }
                />
                <Line
                  label="Gross profit (Dotb)"
                  value={formatMoney(order.gross_profit_cents, currency)}
                />
                <Line
                  label="Total cost (Dotb)"
                  value={formatMoney(order.total_cost_cents, currency)}
                />
              </Section>

              <Section title="Lifecycle">
                <Line label="Ordered" value={formatDateTime(order.order_date)} />
                <Line label="Status updated" value={formatDateTime(order.status_updated_at)} />
                <Line label="Delivered" value={formatDateTime(order.delivered_at)} />
                <Line
                  label="Estimated clear"
                  value={formatDateTime(order.estimated_clear_at)}
                  hint="DELIVERED_HOLD clears on this date"
                />
                <Line label="Cleared" value={formatDateTime(order.cleared_at)} />
                <Line label="Refunded" value={formatDateTime(order.refunded_at)} />
                <Line label="Cancelled" value={formatDateTime(order.cancelled_at)} />
                <Line label="Last synced" value={formatDateTime(order.last_synced_at)} />
              </Section>
            </div>

            <div className="grid gap-3 lg:grid-cols-2">
              <Section title="Buyer & shipping">
                <Line
                  label="Buyer"
                  value={order.buyer_login ?? order.buyer_name ?? "—"}
                  hint={order.buyer_name && order.buyer_login ? order.buyer_name : undefined}
                />
                <Line label="Ship to" value={order.ship_name ?? "—"} />
                <Line
                  label="Address"
                  value={
                    [
                      order.ship_line1,
                      order.ship_line2,
                      order.ship_city,
                      order.ship_postal_code,
                      order.ship_country_code,
                    ]
                      .filter(Boolean)
                      .join(", ") || "—"
                  }
                />
                <Line label="Carrier" value={order.carrier_name ?? "—"} />
                <Line label="Tracking" value={order.tracking_code ?? "—"} />
                {order.note ? <Line label="Note" value={order.note} /> : null}
              </Section>

              <Section title="Events">
                {detail.events.length === 0 ? (
                  <p className="text-[11px] text-slate-500">
                    No events stored for this order yet. A sync stores the order-flow timeline.
                  </p>
                ) : (
                  <ul className="flex flex-col gap-1.5">
                    {detail.events.map((event) => (
                      <li key={event.event_id} className="text-[11px] text-slate-600">
                        <span className="font-semibold text-slate-800">{event.event_type}</span>
                        <span className="ml-1 text-slate-400">
                          {formatDateTime(event.created_at ?? event.received_at)}
                        </span>
                        <span className="ml-1 rounded-full bg-slate-100 px-1.5 py-0.5 text-[10px] font-semibold text-slate-500">
                          {event.status}
                        </span>
                      </li>
                    ))}
                  </ul>
                )}
              </Section>
            </div>

            <Section title={`Items (${detail.items.length})`}>
              {detail.items.length === 0 ? (
                <p className="text-[11px] text-slate-500">No items were included in this order.</p>
              ) : (
                detail.items.map((item) => (
                  <ItemRow key={item.dotb_order_item_id} item={item} currency={currency} />
                ))
              )}
            </Section>
          </div>
        ) : null}
      </div>
    </div>
  );
}
