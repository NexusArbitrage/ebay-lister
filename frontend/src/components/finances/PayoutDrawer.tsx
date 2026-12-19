/**
 * The payout breakdown drawer: one payout, fully explained, from the local mirror.
 *
 * Opening it costs **0 eBay calls** — the breakdown, the reconciliation proof and every
 * transaction (with fee lines) are already in SQLite. The only button that spends a call is
 * "Refresh payout" (exactly 1, `getPayout`) and it says so before and after; the stored raw
 * transaction payloads are then re-parsed locally, which costs nothing.
 */

import { useCallback, useEffect, useState } from "react";
import type { ReactNode } from "react";

import { ApiError } from "../../api/client";
import { financesApi } from "../../api/endpoints";
import type { FinancesPayoutDetail } from "../../api/types";
import { formatMoney } from "../review/reviewOptions";

interface PayoutDrawerProps {
  payoutId: string | null;
  onClose: () => void;
  /** Called after a 1-call refresh so the parent table/summary reloads (0 calls). */
  onRefreshed?: () => void;
}

function errorMessage(error: unknown): string {
  if (error instanceof ApiError) return error.message;
  return error instanceof Error ? error.message : "Request failed";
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

export function PayoutDrawer({ payoutId, onClose, onRefreshed }: PayoutDrawerProps) {
  const [detail, setDetail] = useState<FinancesPayoutDetail | null>(null);
  const [loading, setLoading] = useState(false);
  const [refreshing, setRefreshing] = useState(false);
  const [message, setMessage] = useState<{ tone: "ok" | "error"; text: string } | null>(null);

  const load = useCallback(async (id: string, refresh: boolean) => {
    const next = await financesApi.payout(id, { refresh });
    return next;
  }, []);

  useEffect(() => {
    setMessage(null);
    if (payoutId === null) {
      setDetail(null);
      return;
    }
    let active = true;
    setDetail(null);
    setLoading(true);
    load(payoutId, false)
      .then((next) => {
        if (active) setDetail(next);
      })
      .catch((error: unknown) => {
        if (active) setMessage({ tone: "error", text: errorMessage(error) });
      })
      .finally(() => {
        if (active) setLoading(false);
      });
    return () => {
      active = false;
    };
  }, [payoutId, load]);

  const refreshPayout = async () => {
    if (!payoutId) return;
    setRefreshing(true);
    setMessage(null);
    try {
      const next = await load(payoutId, true);
      setDetail(next);
      setMessage({
        tone: "ok",
        text: `Payout refreshed from eBay in ${next.ebay_calls} call — bank metadata updated, stored transaction rows re-parsed locally.`,
      });
      onRefreshed?.();
    } catch (error) {
      setMessage({ tone: "error", text: errorMessage(error) });
    } finally {
      setRefreshing(false);
    }
  };

  if (payoutId === null) return null;

  const b = detail?.breakdown;
  const currency = b?.currency ?? detail?.payout.currency ?? "GBP";

  return (
    <div
      className="fixed inset-0 z-50 flex justify-end bg-slate-900/40"
      role="dialog"
      aria-modal="true"
      aria-labelledby="payout-drawer-title"
    >
      <div className="flex h-full w-full max-w-3xl flex-col overflow-y-auto bg-white p-5 shadow-xl">
        <div className="flex items-start justify-between gap-3">
          <div>
            <h3 id="payout-drawer-title" className="text-base font-semibold text-slate-900">
              Payout breakdown
            </h3>
            <p className="mt-0.5 font-mono text-[11px] text-slate-500">{payoutId}</p>
          </div>
          <div className="flex items-center gap-2">
            <a
              href={financesApi.exportCsvUrl(payoutId)}
              className="rounded-lg border border-slate-300 bg-white px-3 py-1.5 text-xs font-semibold text-slate-700 hover:bg-slate-50"
            >
              Download CSV
            </a>
            <button
              type="button"
              onClick={() => void refreshPayout()}
              disabled={refreshing}
              className="rounded-lg border border-slate-300 bg-white px-3 py-1.5 text-xs font-semibold text-slate-700 hover:bg-slate-50 disabled:opacity-50"
            >
              {refreshing ? "Refreshing…" : "Refresh payout (1 call)"}
            </button>
            <button
              type="button"
              onClick={onClose}
              className="rounded-lg border border-slate-300 bg-white px-3 py-1.5 text-xs font-semibold text-slate-700 hover:bg-slate-50"
            >
              Close
            </button>
          </div>
        </div>

        {message ? (
          <p
            className={`mt-3 rounded-lg px-3 py-2 text-xs ${
              message.tone === "ok"
                ? "bg-emerald-50 text-emerald-700"
                : "bg-rose-50 text-rose-700"
            }`}
          >
            {message.text}
          </p>
        ) : null}

        {loading && !detail ? (
          <p className="mt-4 text-sm text-slate-500">Loading the payout… (0 eBay calls)</p>
        ) : null}

        {detail && b ? (
          <div className="mt-4 grid gap-3">
            <div className="flex flex-wrap items-center gap-3 text-xs text-slate-600">
              <span className="rounded-full bg-slate-100 px-2 py-0.5 font-semibold text-slate-700">
                {detail.payout.payout_status}
              </span>
              <span>
                Paid {detail.payout.payout_date
                  ? new Date(detail.payout.payout_date).toLocaleString()
                  : "—"}
              </span>
              <span>
                {formatMoney(detail.payout.amount_cents, currency)} to the bank
              </span>
              {detail.payout.bank_reference ? (
                <span className="font-mono">ref {detail.payout.bank_reference}</span>
              ) : null}
              {detail.payout.instrument_type ? (
                <span>
                  {detail.payout.instrument_type}
                  {detail.payout.instrument_last4 ? ` ••${detail.payout.instrument_last4}` : ""}
                </span>
              ) : null}
            </div>

            {b.warnings.length > 0 ? (
              <ul className="space-y-1 rounded-lg border border-amber-200 bg-amber-50 px-3 py-2 text-xs text-amber-800">
                {b.warnings.map((warning) => (
                  <li key={warning}>{warning}</li>
                ))}
              </ul>
            ) : null}

            <div className="grid gap-3 md:grid-cols-2">
              <Section title="Movements">
                <Line
                  label="Gross sales"
                  value={formatMoney(b.gross_sales_cents, currency)}
                  hint="buyer-paid, before eBay fees"
                />
                <Line
                  label="Refunds"
                  value={formatMoney(b.refunds_cents, currency)}
                  tone="text-rose-700"
                />
                <Line
                  label="eBay fees"
                  value={formatMoney(-b.total_fees_cents, currency)}
                  hint="selling fees + Promoted Listings (see Fees)"
                />
                <Line
                  label="Shipping labels (eBay)"
                  value={formatMoney(b.shipping_labels_cents, currency)}
                  hint="already deducted inside the payout"
                />
                <Line
                  label="Other charges"
                  value={formatMoney(b.other_charges_cents, currency)}
                />
                <Line
                  label="Transactions total"
                  value={formatMoney(b.transaction_total_cents, currency)}
                />
                <Line
                  label="Payout amount"
                  value={formatMoney(b.payout_amount_cents, currency)}
                />
                <Line
                  label={b.reconciled ? "Reconciled" : "Difference"}
                  value={
                    b.reconciled
                      ? "exact match"
                      : formatMoney(b.difference_cents, currency)
                  }
                  tone={b.reconciled ? "text-emerald-700" : "text-rose-700"}
                />
              </Section>

              <Section title="Fees (as eBay reported them)">
                <Line
                  label="Selling fees"
                  value={formatMoney(b.selling_fees_cents, currency)}
                />
                <Line label="Promoted Listings" value={formatMoney(b.ad_fees_cents, currency)} />
                <Line label="Other fees" value={formatMoney(b.other_fees_cents, currency)} />
                <Line
                  label="Total fees"
                  value={formatMoney(b.total_fees_cents, currency)}
                  tone="text-amber-700"
                />
                <Line
                  label="eBay-collected tax"
                  value={formatMoney(b.ebay_collected_tax_cents, currency)}
                  hint="remitted by eBay — not your output VAT"
                />
              </Section>

              <Section title="Profit & VAT">
                <Line
                  label="Net payout after shipping"
                  value={formatMoney(b.net_payout_after_shipping_cents, currency)}
                />
                <Line
                  label="Matched COGS"
                  value={formatMoney(b.matched_cogs_cents, currency)}
                  hint={`${b.cogs_matched_orders} order(s) matched`}
                />
                <Line
                  label="Realized net profit"
                  value={
                    b.realized_net_profit_cents === null
                      ? "—"
                      : formatMoney(b.realized_net_profit_cents, currency)
                  }
                  tone={
                    b.realized_net_profit_cents === null
                      ? "text-slate-400"
                      : "text-brand-700"
                  }
                  hint={
                    b.profit_cogs_complete
                      ? "net payout − VAT − COGS"
                      : "set a cost on every sale order to see profit"
                  }
                />
                <Line label="VAT scheme" value={b.vat_scheme} />
                <Line
                  label="Seller output VAT"
                  value={formatMoney(b.seller_output_vat_cents, currency)}
                  hint="computed from the accounting.uk_vat card"
                />
                <Line
                  label="VAT inside eBay fees"
                  value={formatMoney(b.fee_input_vat_cents, currency)}
                  hint="informational"
                />
              </Section>

              <Section title="Transactions">
                <div className="max-h-72 overflow-y-auto">
                  <table className="min-w-full text-[11px]">
                    <thead className="text-left text-slate-400">
                      <tr>
                        <th className="py-1 pr-2">Type</th>
                        <th className="py-1 pr-2">Order</th>
                        <th className="py-1 pr-2 text-right">Amount</th>
                        <th className="py-1">Fees</th>
                      </tr>
                    </thead>
                    <tbody className="divide-y divide-slate-100">
                      {detail.transactions.map((tx) => {
                        const feeTotal = tx.fees.reduce(
                          (sum, fee) => sum + fee.amount_cents,
                          0,
                        );
                        return (
                          <tr key={tx.transaction_id}>
                            <td className="py-1 pr-2 font-medium text-slate-700">
                              {tx.transaction_type}
                            </td>
                            <td className="py-1 pr-2 font-mono text-slate-500">
                              {tx.order_id ?? "—"}
                            </td>
                            <td
                              className={`whitespace-nowrap py-1 pr-2 text-right tabular-nums ${
                                tx.amount_cents < 0 ? "text-rose-700" : "text-slate-800"
                              }`}
                            >
                              {formatMoney(tx.amount_cents, tx.currency)}
                            </td>
                            <td
                              className="py-1 text-slate-500"
                              title={
                                tx.fees.length === 0
                                  ? undefined
                                  : tx.fees
                                      .map(
                                        (fee) =>
                                          `${fee.fee_type} ${formatMoney(fee.amount_cents, fee.currency)}`,
                                      )
                                      .join(" · ")
                              }
                            >
                              {tx.fees.length === 0
                                ? "—"
                                : formatMoney(feeTotal, tx.currency)}
                            </td>
                          </tr>
                        );
                      })}
                    </tbody>
                  </table>
                </div>
              </Section>
            </div>
          </div>
        ) : null}
      </div>
    </div>
  );
}
