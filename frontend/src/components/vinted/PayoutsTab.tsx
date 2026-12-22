/**
 * Vinted → Payouts: the cash-basis withdrawal ledger (Phase 2A, 0 Dotb calls).
 *
 * Two ways in, both owner-confirmed:
 *
 * 1. **Record withdrawal** — the one-click flow: pre-fills today and the unbatched cleared
 *    total, previews the match, then writes the payout and stamps the tax points.
 * 2. **Import bank CSV** — preview the statement (nothing written), review the Vinted lines
 *    the parser flagged, then import the selection. Re-importing the same file changes nothing.
 */

import { useEffect, useState } from "react";

import { ApiError } from "../../api/client";
import { vintedApi } from "../../api/endpoints";
import type { VintedPayout } from "../../api/types";
import { EmptyState } from "../EmptyState";
import { formatMoney } from "../review/reviewOptions";
import { ImportBankCsvDialog } from "./ImportBankCsvDialog";
import { RecordWithdrawalDialog } from "./RecordWithdrawalDialog";

const PAGE_SIZE = 50;

function errorMessage(error: unknown): string {
  if (error instanceof ApiError) return error.message;
  return error instanceof Error ? error.message : "Request failed";
}

function formatDay(value: string | null): string {
  return value ? value.slice(0, 10) : "—";
}

interface PayoutsTabProps {
  onChanged: () => void;
}

export function PayoutsTab({ onChanged }: PayoutsTabProps) {
  const [rows, setRows] = useState<VintedPayout[]>([]);
  const [total, setTotal] = useState(0);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState<string | null>(null);
  const [message, setMessage] = useState<{ tone: "ok" | "error"; text: string } | null>(null);
  const [reloadToken, setReloadToken] = useState(0);
  const [openId, setOpenId] = useState<number | null>(null);
  const [detail, setDetail] = useState<VintedPayout | null>(null);
  const [recordOpen, setRecordOpen] = useState(false);
  const [importOpen, setImportOpen] = useState(false);

  useEffect(() => {
    const controller = new AbortController();
    let active = true;
    setLoading(true);
    vintedApi
      .payouts({ limit: PAGE_SIZE, signal: controller.signal })
      .then((page) => {
        if (!active) return;
        setRows(page.items);
        setTotal(page.total);
        setError(null);
      })
      .catch((failure: unknown) => {
        if (!active) return;
        if (failure instanceof DOMException && failure.name === "AbortError") return;
        setError(errorMessage(failure));
      })
      .finally(() => {
        if (active) setLoading(false);
      });
    return () => {
      active = false;
      controller.abort();
    };
  }, [reloadToken]);

  useEffect(() => {
    if (openId === null) {
      setDetail(null);
      return;
    }
    const controller = new AbortController();
    let active = true;
    vintedApi
      .payout(openId, controller.signal)
      .then((payout) => {
        if (active) setDetail(payout);
      })
      .catch((failure: unknown) => {
        if (!active) return;
        if (failure instanceof DOMException && failure.name === "AbortError") return;
        setError(errorMessage(failure));
      });
    return () => {
      active = false;
      controller.abort();
    };
  }, [openId, reloadToken]);

  const reload = () => {
    setReloadToken((token) => token + 1);
    onChanged();
  };

  const onRecorded = (payout: VintedPayout) => {
    setRecordOpen(false);
    setMessage({
      tone: "ok",
      text:
        `Recorded withdrawal #${payout.id} of ` +
        `${formatMoney(payout.amount_cents, payout.currency)} on ` +
        `${formatDay(payout.payout_date)} — ${payout.orders.length} order(s), ` +
        (payout.reconciled
          ? "reconciled."
          : `difference ${formatMoney(payout.difference_cents, payout.currency)}.`),
    });
    reload();
  };

  return (
    <div>
      <div className="mb-3 flex flex-wrap items-center gap-2">
        <button
          type="button"
          onClick={() => setRecordOpen(true)}
          title="Batch the cleared orders into a withdrawal — 0 Dotb calls"
          className="rounded-lg bg-brand-600 px-4 py-1.5 text-sm font-semibold text-white hover:bg-brand-700"
        >
          Record withdrawal
        </button>
        <button
          type="button"
          onClick={() => {
            setMessage(null);
            setImportOpen(true);
          }}
          title="Preview a bank statement CSV against the cleared orders — 0 Dotb calls"
          className="rounded-lg border border-slate-300 bg-white px-3 py-1.5 text-sm font-medium text-slate-700 hover:bg-slate-50"
        >
          Import bank CSV
        </button>
        <button
          type="button"
          onClick={() => setReloadToken((token) => token + 1)}
          disabled={loading}
          className="rounded-lg border border-slate-300 bg-white px-3 py-1.5 text-xs font-medium text-slate-600 hover:bg-slate-50 disabled:opacity-50"
        >
          Refresh
        </button>
        <span className="text-[11px] text-slate-500">
          {total} withdrawal(s) · cash-basis tax points are stamped by each payout
        </span>
      </div>

      {message ? (
        <p
          className={`mb-3 rounded-lg px-3 py-2 text-xs ${
            message.tone === "ok"
              ? "bg-emerald-50 text-emerald-700"
              : "bg-amber-50 text-amber-800"
          }`}
        >
          {message.text}
        </p>
      ) : null}
      {error ? (
        <p className="mb-3 rounded-lg border border-rose-200 bg-rose-50 px-3 py-2 text-xs text-rose-700">
          {error}
        </p>
      ) : null}

      {rows.length === 0 ? (
        <EmptyState
          title={loading ? "Loading withdrawals…" : "No Vinted withdrawals recorded yet"}
          description="Record the withdrawal Vinted paid out to your bank — by hand in one click, or by importing the bank statement CSV. Nothing here talks to Vinted."
          points={[
            "Each payout batches the cleared orders it matches and stamps their withdrawn_at",
            "The invoice tax point becomes the payout date (UK VAT Cash Accounting)",
            "PROMO_FEE, BUMP, WARDROBE_SPOTLIGHT, BALANCE_SPEND and OTHER lines explain the difference",
          ]}
        />
      ) : null}

      {rows.length > 0 ? (
        <div className="overflow-x-auto rounded-xl border border-slate-200 bg-white">
          <table className="min-w-full text-left text-xs">
            <thead className="bg-slate-50 text-[11px] uppercase tracking-wide text-slate-500">
              <tr>
                <th className="px-3 py-2">Date</th>
                <th className="px-3 py-2">Amount</th>
                <th className="px-3 py-2">Source</th>
                <th className="px-3 py-2">Reference</th>
                <th className="px-3 py-2 text-right">Orders</th>
                <th className="px-3 py-2 text-right">Adjustments</th>
                <th className="px-3 py-2 text-right">Difference</th>
                <th className="px-3 py-2">Status</th>
                <th className="px-3 py-2" />
              </tr>
            </thead>
            <tbody className="divide-y divide-slate-100">
              {rows.map((row) => (
                <tr key={row.id} className={openId === row.id ? "bg-brand-50/40" : undefined}>
                  <td className="px-3 py-2 tabular-nums text-slate-700">
                    {formatDay(row.payout_date)}
                  </td>
                  <td className="px-3 py-2 font-semibold tabular-nums text-slate-900">
                    {formatMoney(row.amount_cents, row.currency)}
                  </td>
                  <td className="px-3 py-2 text-slate-600">{row.source}</td>
                  <td className="max-w-[16rem] truncate px-3 py-2 text-slate-500">
                    {row.bank_reference ?? row.description ?? "—"}
                  </td>
                  <td className="px-3 py-2 text-right tabular-nums text-slate-700">
                    {row.orders.length}
                  </td>
                  <td className="px-3 py-2 text-right tabular-nums text-slate-700">
                    {formatMoney(row.adjustments_cents, row.currency)}
                  </td>
                  <td
                    className={`px-3 py-2 text-right tabular-nums ${
                      row.difference_cents === 0 ? "text-slate-400" : "text-amber-700"
                    }`}
                  >
                    {formatMoney(row.difference_cents, row.currency)}
                  </td>
                  <td className="px-3 py-2">
                    <span
                      className={`rounded-full px-2 py-0.5 text-[10px] font-semibold ${
                        row.reconciled
                          ? "bg-emerald-50 text-emerald-700"
                          : "bg-amber-50 text-amber-800"
                      }`}
                    >
                      {row.reconciled ? "reconciled" : "unreconciled"}
                    </span>
                  </td>
                  <td className="px-3 py-2 text-right">
                    <div className="flex justify-end gap-2">
                      <button
                        type="button"
                        onClick={() => setOpenId(openId === row.id ? null : row.id)}
                        className="text-xs font-medium text-brand-700 hover:underline"
                      >
                        {openId === row.id ? "Hide" : "Open"}
                      </button>
                      <a
                        href={vintedApi.payoutCsvUrl(row.id)}
                        className="text-xs font-medium text-slate-600 hover:underline"
                        title="Download the payout CSV with its RECONCILIATION trailer"
                      >
                        CSV
                      </a>
                    </div>
                  </td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      ) : null}

      {openId !== null && detail !== null && detail.id === openId ? (
        <section className="mt-3 rounded-xl border border-slate-200 bg-white p-4 text-xs shadow-sm">
          <div className="mb-2 flex flex-wrap items-baseline justify-between gap-2">
            <h3 className="text-sm font-semibold text-slate-900">
              Withdrawal #{detail.id} · {formatMoney(detail.amount_cents, detail.currency)} ·{" "}
              {formatDay(detail.payout_date)}
            </h3>
            <span className="text-[11px] text-slate-400">
              orders {formatMoney(detail.allocated_orders_cents, detail.currency)} · adjustments{" "}
              {formatMoney(detail.adjustments_cents, detail.currency)} · difference{" "}
              {formatMoney(detail.difference_cents, detail.currency)}
            </span>
          </div>
          <table className="min-w-full text-left text-[11px]">
            <thead className="text-[10px] uppercase tracking-wide text-slate-400">
              <tr>
                <th className="py-1 pr-3">Order</th>
                <th className="py-1 pr-3">Cleared</th>
                <th className="py-1 pr-3">Withdrawn</th>
                <th className="py-1 pr-3 text-right">Payout</th>
                <th className="py-1 pr-3">Invoice</th>
                <th className="py-1 pr-3">Tax point</th>
              </tr>
            </thead>
            <tbody className="divide-y divide-slate-100">
              {detail.orders.map((order) => (
                <tr key={order.dotb_order_id}>
                  <td className="py-1 pr-3 font-mono text-slate-600">{order.dotb_order_id}</td>
                  <td className="py-1 pr-3 tabular-nums text-slate-500">
                    {formatDay(order.cleared_at)}
                  </td>
                  <td className="py-1 pr-3 tabular-nums text-slate-500">
                    {formatDay(order.withdrawn_at)}
                  </td>
                  <td className="py-1 pr-3 text-right tabular-nums text-slate-800">
                    {formatMoney(order.payout_cents, order.currency ?? detail.currency)}
                  </td>
                  <td className="py-1 pr-3 text-slate-600">{order.invoice_number ?? "—"}</td>
                  <td className="py-1 pr-3 text-slate-600">
                    {order.tax_point_date
                      ? `${formatDay(order.tax_point_date)} (${order.tax_point_source ?? "?"})`
                      : "pending"}
                  </td>
                </tr>
              ))}
            </tbody>
          </table>
          {detail.adjustments.length > 0 ? (
            <div className="mt-3">
              <p className="mb-1 text-[10px] font-semibold uppercase tracking-wide text-slate-400">
                Adjustments
              </p>
              <ul className="space-y-0.5 text-[11px] text-slate-600">
                {detail.adjustments.map((adjustment, index) => (
                  <li key={`${adjustment.adjustment_type}-${index}`} className="flex gap-2">
                    <span className="font-semibold text-slate-700">
                      {adjustment.adjustment_type}
                    </span>
                    <span className="tabular-nums">
                      {formatMoney(adjustment.amount_cents, detail.currency)}
                    </span>
                    <span className="text-slate-400">{adjustment.description}</span>
                  </li>
                ))}
              </ul>
            </div>
          ) : null}
        </section>
      ) : null}

      {recordOpen ? (
        <RecordWithdrawalDialog
          onCancel={() => setRecordOpen(false)}
          onRecorded={onRecorded}
        />
      ) : null}
      {importOpen ? (
        <ImportBankCsvDialog
          onCancel={() => setImportOpen(false)}
          onImported={(result) => {
            setImportOpen(false);
            setMessage({
              tone: result.imported.length > 0 ? "ok" : "error",
              text:
                `Imported ${result.imported.length} withdrawal(s)` +
                (result.skipped_existing > 0
                  ? `, ${result.skipped_existing} already recorded`
                  : "") +
                (result.skipped_unmatched.length > 0
                  ? `, ${result.skipped_unmatched.length} unmatched line(s) skipped`
                  : "") +
                ".",
            });
            reload();
          }}
        />
      ) : null}
    </div>
  );
}
