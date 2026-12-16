/**
 * The Finances KPI strip: the five numbers a payout report exists for, plus the funds cache.
 *
 * Every value comes from `GET /finances/summary` (0 eBay calls). Realized profit renders as
 * `—` — never `£0.00` — until every sale order has a known COGS, the same "unknown is not
 * zero" rule the margin calculator follows.
 */

import type { FinancesSummary } from "../../api/types";
import { formatMoney } from "../review/reviewOptions";

interface Tile {
  label: string;
  value: string;
  hint: string;
  tone: string;
}

interface FinancesKpiBarProps {
  summary: FinancesSummary;
}

export function FinancesKpiBar({ summary }: FinancesKpiBarProps) {
  const currency = summary.currency;
  const profit = summary.realized_net_profit_cents;
  const tiles: Tile[] = [
    {
      label: "Net payouts",
      value: formatMoney(summary.payout_total_cents, currency),
      hint: `${summary.payouts_count} payout(s) in ${summary.window_days}d`,
      tone: "text-slate-900",
    },
    {
      label: "Gross sales",
      value: formatMoney(summary.gross_sales_cents, currency),
      hint: `${formatMoney(summary.refunds_cents, currency)} refunds · buyer postage included`,
      tone: "text-emerald-700",
    },
    {
      label: "eBay fees",
      value: formatMoney(summary.total_fees_cents, currency),
      hint: `selling ${formatMoney(summary.selling_fees_cents, currency)} · ads ${formatMoney(
        summary.ad_fees_cents,
        currency,
      )}`,
      tone: "text-amber-700",
    },
    {
      label: "Shipping labels",
      value: formatMoney(summary.shipping_labels_cents, currency),
      hint: "eBay postage, already inside the payout",
      tone: "text-slate-600",
    },
    {
      label: "Realized profit",
      value: profit === null ? "—" : formatMoney(profit, currency),
      hint: summary.profit_cogs_complete
        ? `minus ${formatMoney(summary.matched_cogs_cents, currency)} COGS${
            summary.seller_output_vat_cents > 0
              ? ` · VAT ${formatMoney(summary.seller_output_vat_cents, currency)}`
              : ""
          }`
        : `${summary.missing_cogs_orders} order(s) missing COGS — set costs to see profit`,
      tone: profit === null ? "text-slate-400" : "text-brand-700",
    },
  ];

  const funds = summary.funds;
  const fundsCurrency = funds.currency ?? currency;
  const fundsTiles: { label: string; value: string }[] = [
    { label: "Available", value: formatMoney(funds.available_cents, fundsCurrency) },
    { label: "Processing", value: formatMoney(funds.processing_cents, fundsCurrency) },
    { label: "On hold", value: formatMoney(funds.on_hold_cents, fundsCurrency) },
  ];

  return (
    <section aria-label="Finances summary">
      <div className="grid gap-3 sm:grid-cols-2 xl:grid-cols-5">
        {tiles.map((tile) => (
          <div
            key={tile.label}
            className="rounded-xl border border-slate-200 bg-white px-4 py-3 shadow-sm"
          >
            <p className="text-xs font-medium text-slate-500">{tile.label}</p>
            <p className={`mt-1 text-lg font-semibold tabular-nums ${tile.tone}`}>{tile.value}</p>
            <p className="mt-0.5 text-[11px] leading-snug text-slate-400">{tile.hint}</p>
          </div>
        ))}
      </div>

      <div className="mt-3 flex flex-wrap items-center justify-between gap-2 rounded-xl border border-slate-200 bg-white px-4 py-2.5 text-xs text-slate-600 shadow-sm">
        <div className="flex flex-wrap items-center gap-4">
          <span className="font-semibold uppercase tracking-wide text-slate-400">
            eBay funds
          </span>
          {fundsTiles.map((tile) => (
            <span key={tile.label} className="flex items-baseline gap-1.5">
              <span className="text-slate-500">{tile.label}</span>
              <span className="font-semibold tabular-nums text-slate-800">{tile.value}</span>
            </span>
          ))}
        </div>
        <span className="text-[11px] text-slate-400">
          {funds.fetched_at
            ? `cached ${new Date(funds.fetched_at).toLocaleString()} (0 eBay calls)`
            : "no funds summary cached yet — run a sync"}
        </span>
      </div>

      {summary.warnings.length > 0 ? (
        <ul className="mt-3 space-y-1 rounded-lg border border-amber-200 bg-amber-50 px-3 py-2 text-xs text-amber-800">
          {summary.warnings.map((warning) => (
            <li key={warning}>{warning}</li>
          ))}
        </ul>
      ) : null}
    </section>
  );
}
