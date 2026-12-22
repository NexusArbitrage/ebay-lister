/**
 * Vinted → VAT: the cash-basis VAT summary by rate (Phase 2A, 0 Dotb calls).
 *
 * Groups the issued documents by their cash-basis `tax_point_date` (the withdrawal date, never
 * the issue date) and shows the per-rate rows straight from each document's frozen
 * `vat_breakdown` — credit notes arrive negative in the same rows. Three flags travel with the
 * totals: documents still waiting for a tax point, credit notes dated by their issue moment
 * (`ISSUED`) instead of a real refund date, and cleared orders that have no invoice at all.
 *
 * The API refuses to add currencies together: a window holding two currencies answers 409
 * until the owner picks one, and this tab offers the currency picker for exactly that.
 */

import { useEffect, useState } from "react";

import { ApiError } from "../../api/client";
import { vintedApi } from "../../api/endpoints";
import type { VintedVatSummary } from "../../api/types";
import { EmptyState } from "../EmptyState";
import { formatMoney } from "../review/reviewOptions";

function errorMessage(error: unknown): string {
  if (error instanceof ApiError) return error.message;
  return error instanceof Error ? error.message : "Request failed";
}

function currencyList(error: unknown): string[] {
  if (!(error instanceof ApiError)) return [];
  const raw = error.details.currencies;
  if (!Array.isArray(raw)) return [];
  return raw.map((value) => String(value));
}

export function VatSummaryTab() {
  const [from, setFrom] = useState("");
  const [to, setTo] = useState("");
  const [currency, setCurrency] = useState("");
  const [summary, setSummary] = useState<VintedVatSummary | null>(null);
  const [choices, setChoices] = useState<string[]>([]);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState<string | null>(null);
  const [reloadToken, setReloadToken] = useState(0);

  useEffect(() => {
    const controller = new AbortController();
    let active = true;
    setLoading(true);
    vintedApi
      .vatSummary({
        from: from || undefined,
        to: to || undefined,
        currency: currency || undefined,
        signal: controller.signal,
      })
      .then((response) => {
        if (!active) return;
        setSummary(response);
        setChoices(response.currencies_available);
        setError(null);
      })
      .catch((failure: unknown) => {
        if (!active) return;
        if (failure instanceof DOMException && failure.name === "AbortError") return;
        setSummary(null);
        const offered = currencyList(failure);
        if (offered.length > 0) setChoices(offered);
        setError(errorMessage(failure));
      })
      .finally(() => {
        if (active) setLoading(false);
      });
    return () => {
      active = false;
      controller.abort();
    };
  }, [from, to, currency, reloadToken]);

  return (
    <div>
      <div className="mb-3 flex flex-wrap items-end gap-2">
        <label className="flex flex-col gap-1 text-[11px] text-slate-600">
          <span className="font-medium">From</span>
          <input
            type="date"
            value={from}
            onChange={(event) => setFrom(event.target.value)}
            className="rounded border border-slate-300 px-2 py-1 text-xs text-slate-800"
          />
        </label>
        <label className="flex flex-col gap-1 text-[11px] text-slate-600">
          <span className="font-medium">To</span>
          <input
            type="date"
            value={to}
            onChange={(event) => setTo(event.target.value)}
            className="rounded border border-slate-300 px-2 py-1 text-xs text-slate-800"
          />
        </label>
        <label className="flex flex-col gap-1 text-[11px] text-slate-600">
          <span className="font-medium">Currency</span>
          <select
            value={currency}
            onChange={(event) => setCurrency(event.target.value)}
            className="rounded border border-slate-300 px-2 py-1 text-xs text-slate-700"
          >
            <option value="">Auto ({choices.length === 1 ? choices[0] : "must pick"})</option>
            {choices.map((code) => (
              <option key={code} value={code}>
                {code}
              </option>
            ))}
          </select>
        </label>
        <button
          type="button"
          onClick={() => setReloadToken((token) => token + 1)}
          disabled={loading}
          className="rounded-lg border border-slate-300 bg-white px-3 py-1.5 text-xs font-medium text-slate-600 hover:bg-slate-50 disabled:opacity-50"
        >
          Refresh
        </button>
        <span className="text-[11px] text-slate-500">
          Cash basis: documents group by the withdrawal date (tax point), credit notes negative
        </span>
      </div>

      {error ? (
        <p className="mb-3 rounded-lg border border-amber-200 bg-amber-50 px-3 py-2 text-xs text-amber-800">
          {error}
          {choices.length > 1 ? (
            <span className="mt-1 block">
              Pick one of {choices.join(", ")} above — the summary never adds currencies
              together.
            </span>
          ) : null}
        </p>
      ) : null}

      {summary === null ? (
        loading ? null : (
          <EmptyState
            title="No VAT summary to show"
            description="Once a withdrawal is recorded, the invoices it batches take the payout date as their cash-basis tax point and appear here by rate."
            points={[
              "A mixed-rate bundle shows one row per rate (20% and 0%)",
              "A refund reverses its invoice in the period it was refunded",
              "Documents without a tax point yet are flagged, never silently dropped",
            ]}
          />
        )
      ) : (
        <>
          <div className="mb-3 grid gap-2 sm:grid-cols-4">
            <div className="rounded-xl border border-slate-200 bg-white px-4 py-3 shadow-sm">
              <p className="text-xs font-medium text-slate-500">Output VAT</p>
              <p className="mt-1 text-lg font-semibold tabular-nums text-brand-700">
                {formatMoney(summary.vat_cents, summary.currency)}
              </p>
              <p className="mt-0.5 text-[11px] text-slate-400">
                net {formatMoney(summary.net_cents, summary.currency)} · gross{" "}
                {formatMoney(summary.gross_cents, summary.currency)}
              </p>
            </div>
            <div className="rounded-xl border border-slate-200 bg-white px-4 py-3 shadow-sm">
              <p className="text-xs font-medium text-slate-500">Documents in window</p>
              <p className="mt-1 text-lg font-semibold tabular-nums text-slate-900">
                {summary.document_count}
              </p>
              <p className="mt-0.5 text-[11px] text-slate-400">
                {summary.invoice_count} invoice(s) · {summary.credit_note_count} credit note(s)
              </p>
            </div>
            <div className="rounded-xl border border-slate-200 bg-white px-4 py-3 shadow-sm">
              <p className="text-xs font-medium text-slate-500">Pending tax point</p>
              <p className="mt-1 text-lg font-semibold tabular-nums text-amber-700">
                {summary.pending_tax_point}
              </p>
              <p className="mt-0.5 text-[11px] text-slate-400">
                invoiced orders no withdrawal has batched yet
              </p>
            </div>
            <div className="rounded-xl border border-slate-200 bg-white px-4 py-3 shadow-sm">
              <p className="text-xs font-medium text-slate-500">Needs attention</p>
              <p className="mt-1 text-lg font-semibold tabular-nums text-slate-900">
                {summary.estimated_tax_points + summary.uninvoiced_cleared}
              </p>
              <p className="mt-0.5 text-[11px] text-slate-400">
                {summary.estimated_tax_points} estimated (ISSUED) · {summary.uninvoiced_cleared}{" "}
                cleared order(s) uninvoiced
              </p>
            </div>
          </div>

          {summary.rows.length === 0 ? (
            <p className="rounded-lg bg-slate-50 px-3 py-2 text-xs text-slate-600">
              No document has a tax point in this window ({summary.currency}).
            </p>
          ) : (
            <div className="overflow-x-auto rounded-xl border border-slate-200 bg-white">
              <table className="min-w-full text-left text-xs">
                <thead className="bg-slate-50 text-[11px] uppercase tracking-wide text-slate-500">
                  <tr>
                    <th className="px-3 py-2">Rate</th>
                    <th className="px-3 py-2">Treatment</th>
                    <th className="px-3 py-2 text-right">Documents</th>
                    <th className="px-3 py-2 text-right">Net</th>
                    <th className="px-3 py-2 text-right">VAT</th>
                    <th className="px-3 py-2 text-right">Gross</th>
                  </tr>
                </thead>
                <tbody className="divide-y divide-slate-100">
                  {summary.rows.map((row) => (
                    <tr key={`${row.vat_rate}-${row.vat_treatment}`}>
                      <td className="px-3 py-2 font-semibold text-slate-800">{row.vat_rate}%</td>
                      <td className="px-3 py-2 text-slate-600">{row.vat_treatment}</td>
                      <td className="px-3 py-2 text-right tabular-nums text-slate-600">
                        {row.document_count}
                      </td>
                      <td className="px-3 py-2 text-right tabular-nums text-slate-700">
                        {formatMoney(row.net_cents, summary.currency)}
                      </td>
                      <td className="px-3 py-2 text-right tabular-nums text-slate-900">
                        {formatMoney(row.vat_cents, summary.currency)}
                      </td>
                      <td className="px-3 py-2 text-right tabular-nums text-slate-700">
                        {formatMoney(row.gross_cents, summary.currency)}
                      </td>
                    </tr>
                  ))}
                </tbody>
                <tfoot className="bg-slate-50 text-xs font-semibold text-slate-800">
                  <tr>
                    <td className="px-3 py-2" colSpan={2}>
                      Total ({summary.currency})
                    </td>
                    <td className="px-3 py-2 text-right tabular-nums">
                      {summary.document_count}
                    </td>
                    <td className="px-3 py-2 text-right tabular-nums">
                      {formatMoney(summary.net_cents, summary.currency)}
                    </td>
                    <td className="px-3 py-2 text-right tabular-nums">
                      {formatMoney(summary.vat_cents, summary.currency)}
                    </td>
                    <td className="px-3 py-2 text-right tabular-nums">
                      {formatMoney(summary.gross_cents, summary.currency)}
                    </td>
                  </tr>
                </tfoot>
              </table>
            </div>
          )}

          {summary.estimated_tax_points > 0 ? (
            <p className="mt-2 rounded-lg border border-amber-200 bg-amber-50 px-3 py-2 text-[11px] text-amber-800">
              {summary.estimated_tax_points} credit note(s) carry an{" "}
              <span className="font-mono">ISSUED</span> tax point — the mirror had no refund date,
              so the issue moment was used and the summary flags it.
            </p>
          ) : null}
        </>
      )}
    </div>
  );
}
