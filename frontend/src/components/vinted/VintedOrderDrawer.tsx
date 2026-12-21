/**
 * The Vinted order drawer: one order, its items, its events and its invoices.
 *
 * Opening it costs **0 Dotb calls** — and so does everything inside it. Phase 1B adds the
 * local invoicing ledger: "Issue invoice", "Issue credit note", the PDF links and the
 * per-item VAT treatment override all write SQLite only (the Sync button on the page is
 * still the only route that reads Dotb, and nothing is ever written back to Vinted).
 */

import { useEffect, useState } from "react";
import type { ReactNode } from "react";

import { ApiError } from "../../api/client";
import { vintedApi } from "../../api/endpoints";
import type {
  VintedOrderDetail,
  VintedOrderItem,
  VintedVatTreatment,
} from "../../api/types";
import { formatMoney } from "../review/reviewOptions";
import { lifecycleHint, lifecycleLabel, lifecycleTone } from "./lifecycleStyles";

interface VintedOrderDrawerProps {
  orderId: string | null;
  onClose: () => void;
}

/** What the generate endpoint's machine skip reasons mean, in words. */
const SKIP_REASON_LABELS: Record<string, string> = {
  already_invoiced: "this order already has an invoice",
  not_ready: "the order is not delivered or cleared yet",
  refunded: "the order is returned or cancelled",
  payout_missing: "Dotb carries no payout for the order",
  no_items: "the order has no items (issue it with include_unlinked)",
  vat_review: "an item is unlinked with no VAT treatment — set one below",
  unknown_order: "the order is not in the mirror",
};

/** The three choices of the per-item VAT override ("" = inherit). */
const VAT_OPTIONS: { value: VintedVatTreatment | ""; label: string }[] = [
  { value: "", label: "Inherit" },
  { value: "STANDARD", label: "Standard 20%" },
  { value: "ZERO", label: "Zero-rated 0%" },
];

function vatTreatmentLabel(value: string | null): string {
  if (value === "ZERO") return "Zero-rated";
  if (value === "STANDARD") return "Standard";
  return "—";
}

function errorMessage(error: unknown): string {
  if (error instanceof ApiError) return error.message;
  return error instanceof Error ? error.message : "Request failed";
}

function formatDateTime(value: string | null): string {
  return value ? new Date(value).toLocaleString() : "—";
}

/**
 * UK VAT Cash Accounting: the tax point is the payment (or refund) date, not the print date.
 * Until Phase 2 records the settlement the drawer and the PDF print this wording instead.
 */
const TAX_POINT_ROWS = {
  invoice: { fallback: "On receipt of payment (UK VAT Cash Accounting)", label: "Invoice date" },
  creditNote: {
    fallback: "On refund / adjustment (UK VAT Cash Accounting)",
    label: "Credit note date",
  },
} as const;

function taxPointText(value: string | null, fallback: string): string {
  return value ? formatDateTime(value) : fallback;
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

function ItemRow({
  item,
  currency,
  locked,
  busy,
  onVatChange,
}: {
  item: VintedOrderItem;
  currency: string;
  locked: boolean;
  busy: boolean;
  onVatChange: (treatment: VintedVatTreatment | null) => void;
}) {
  const resolved = item.resolved_vat_treatment;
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
        <div className="mt-1 flex flex-wrap items-center gap-2 text-[11px] text-slate-500">
          <label className="flex items-center gap-1">
            <span>VAT</span>
            <select
              value={item.vat_treatment_override ?? ""}
              disabled={locked || busy}
              title={
                locked
                  ? "Locked: the order's invoice already snapshots this line"
                  : "Per-order VAT treatment override (local only, 0 Dotb calls)"
              }
              onChange={(event) =>
                onVatChange(
                  event.target.value === "" ? null : (event.target.value as VintedVatTreatment),
                )
              }
              className="rounded border border-slate-300 bg-white px-1 py-0.5 text-[11px] text-slate-700 disabled:bg-slate-100 disabled:text-slate-400"
            >
              {VAT_OPTIONS.map((option) => (
                <option key={option.value} value={option.value}>
                  {option.label}
                </option>
              ))}
            </select>
          </label>
          <span
            className={`rounded-full px-1.5 py-0.5 text-[10px] font-semibold ${
              resolved === "ZERO"
                ? "bg-emerald-50 text-emerald-700"
                : "bg-slate-100 text-slate-600"
            }`}
            title="What an invoice would print for this line right now"
          >
            {vatTreatmentLabel(resolved)}
          </span>
          {locked ? <span className="text-slate-400">locked (invoiced)</span> : null}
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

function InvoiceSection({
  detail,
  busy,
  message,
  onIssue,
  onCredit,
}: {
  detail: VintedOrderDetail;
  busy: boolean;
  message: { tone: "ok" | "error"; text: string } | null;
  onIssue: () => void;
  onCredit: () => void;
}) {
  const invoice = detail.invoice;
  const creditNote = detail.credit_note;
  const linkClass =
    "rounded-md border border-slate-300 bg-white px-2 py-1 text-[11px] font-semibold text-slate-700 hover:bg-slate-50";
  const primaryClass =
    "rounded-md bg-brand-600 px-2.5 py-1 text-[11px] font-semibold text-white hover:bg-brand-700 disabled:opacity-50";
  return (
    <Section title="Invoice (local ledger, 0 Dotb calls)">
      {detail.vat_review_hold ? (
        <p className="mb-2 rounded-lg bg-amber-50 px-2 py-1 text-[11px] text-amber-800">
          Held for VAT review: an unlinked item has no override and no zero-rated catalog
          match. Pick a treatment below, then issue the invoice.
        </p>
      ) : null}
      {invoice ? (
        <div className="flex flex-col gap-1.5">
          <Line label="Invoice" value={invoice.invoice_number} />
          <Line label={TAX_POINT_ROWS.invoice.label} value={formatDateTime(invoice.issued_at)} />
          <Line
            label="VAT rate"
            value={invoice.vat_rate ? `${invoice.vat_rate}${invoice.vat_rate === "MIXED" ? "" : "%"}` : "—"}
          />
          <Line
            label="Net · VAT · gross"
            value={`${formatMoney(invoice.net_cents, invoice.currency)} · ${formatMoney(
              invoice.vat_cents,
              invoice.currency,
            )} · ${formatMoney(invoice.gross_cents, invoice.currency)}`}
          />
          <Line
            label="Tax point"
            value={taxPointText(invoice.tax_point_date, TAX_POINT_ROWS.invoice.fallback)}
          />
          <div className="mt-1 flex flex-wrap items-center gap-2">
            <a
              href={vintedApi.invoicePdfUrl(invoice.invoice_number)}
              target="_blank"
              rel="noreferrer"
              className={linkClass}
            >
              Open invoice PDF
            </a>
            {creditNote ? null : (
              <button type="button" onClick={onCredit} disabled={busy} className={linkClass}>
                {busy ? "Working…" : "Issue credit note"}
              </button>
            )}
          </div>
          {creditNote ? (
            <div className="mt-1 rounded-lg border border-slate-200 p-2">
              <Line label="Credit note" value={creditNote.invoice_number} />
              <Line
                label={TAX_POINT_ROWS.creditNote.label}
                value={formatDateTime(creditNote.issued_at)}
              />
              <Line
                label="Tax point"
                value={taxPointText(
                  creditNote.tax_point_date,
                  TAX_POINT_ROWS.creditNote.fallback,
                )}
              />
              <Line
                label="Credited gross"
                value={formatMoney(creditNote.gross_cents, creditNote.currency)}
                tone="text-rose-700"
              />
              <div className="mt-1">
                <a
                  href={vintedApi.invoicePdfUrl(creditNote.invoice_number)}
                  target="_blank"
                  rel="noreferrer"
                  className={linkClass}
                >
                  Open credit note PDF
                </a>
              </div>
            </div>
          ) : null}
        </div>
      ) : (
        <div className="flex flex-col gap-2">
          <p className="text-[11px] text-slate-500">
            No invoice has been issued for this order yet. Issuing writes the local ledger
            only — nothing is sent to Vinted or Dotb.
          </p>
          <div>
            <button type="button" onClick={onIssue} disabled={busy} className={primaryClass}>
              {busy ? "Working…" : "Issue invoice"}
            </button>
          </div>
        </div>
      )}
      {message ? (
        <p
          className={`mt-2 rounded-lg px-2 py-1 text-[11px] ${
            message.tone === "ok"
              ? "bg-emerald-50 text-emerald-700"
              : "bg-amber-50 text-amber-800"
          }`}
        >
          {message.text}
        </p>
      ) : null}
    </Section>
  );
}

export function VintedOrderDrawer({ orderId, onClose }: VintedOrderDrawerProps) {
  const [detail, setDetail] = useState<VintedOrderDetail | null>(null);
  const [loading, setLoading] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);
  const [actionMessage, setActionMessage] = useState<{ tone: "ok" | "error"; text: string } | null>(
    null,
  );
  const [reloadToken, setReloadToken] = useState(0);

  // A different order starts clean; a reload of the same one keeps what is on screen.
  useEffect(() => {
    setDetail(null);
    setActionMessage(null);
    setError(null);
  }, [orderId]);

  useEffect(() => {
    if (orderId === null) return;
    let active = true;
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
  }, [orderId, reloadToken]);

  if (orderId === null) return null;

  const order = detail?.order;
  const currency = order?.currency ?? "GBP";
  const reload = () => setReloadToken((token) => token + 1);

  const issueInvoice = async () => {
    setBusy(true);
    setActionMessage(null);
    try {
      const outcome = await vintedApi.generateInvoices({ dotb_order_ids: [orderId] });
      if (outcome.issued.length > 0) {
        setActionMessage({ tone: "ok", text: `Issued ${outcome.issued[0].invoice_number}.` });
      } else if (outcome.credit_notes.length > 0) {
        setActionMessage({
          tone: "ok",
          text: `Issued credit note ${outcome.credit_notes[0].invoice_number}.`,
        });
      } else {
        const reason = outcome.skipped[0]?.reason ?? "unknown_order";
        setActionMessage({
          tone: "error",
          text: `Not issued: ${SKIP_REASON_LABELS[reason] ?? reason}.`,
        });
      }
      reload();
    } catch (failure) {
      setActionMessage({ tone: "error", text: errorMessage(failure) });
    } finally {
      setBusy(false);
    }
  };

  const issueCreditNote = async () => {
    const invoiceNumber = detail?.invoice?.invoice_number;
    if (!invoiceNumber) return;
    setBusy(true);
    setActionMessage(null);
    try {
      const creditNote = await vintedApi.creditInvoice(invoiceNumber);
      setActionMessage({ tone: "ok", text: `Issued credit note ${creditNote.invoice_number}.` });
      reload();
    } catch (failure) {
      setActionMessage({ tone: "error", text: errorMessage(failure) });
    } finally {
      setBusy(false);
    }
  };

  const changeVat = async (itemId: string, treatment: VintedVatTreatment | null) => {
    setBusy(true);
    setActionMessage(null);
    try {
      const updated = await vintedApi.setItemVatTreatment(orderId, itemId, treatment);
      const resolved = updated.resolved_vat_treatment === "ZERO" ? "zero-rated" : "standard";
      setActionMessage({
        tone: "ok",
        text: `VAT treatment for ${updated.sku ?? updated.title ?? "item"} is now ${resolved}.`,
      });
      reload();
    } catch (failure) {
      setActionMessage({ tone: "error", text: errorMessage(failure) });
    } finally {
      setBusy(false);
    }
  };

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

            <InvoiceSection
              detail={detail}
              busy={busy}
              message={actionMessage}
              onIssue={() => void issueInvoice()}
              onCredit={() => void issueCreditNote()}
            />

            <Section title={`Items (${detail.items.length})`}>
              {detail.items.length === 0 ? (
                <p className="text-[11px] text-slate-500">No items were included in this order.</p>
              ) : (
                detail.items.map((item) => (
                  <ItemRow
                    key={item.dotb_order_item_id}
                    item={item}
                    currency={currency}
                    locked={detail.invoice !== null}
                    busy={busy}
                    onVatChange={(treatment) =>
                      void changeVat(item.dotb_order_item_id, treatment)
                    }
                  />
                ))
              )}
            </Section>
          </div>
        ) : null}
      </div>
    </div>
  );
}
