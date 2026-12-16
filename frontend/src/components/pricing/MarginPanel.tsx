/**
 * The margin panel — what this sale actually leaves behind, live as the fields are typed.
 *
 * The rule it renders is the backend's: an item with no COGS has an **unknown** profit, not a
 * 100%-margin one. So when the cost is blank the panel shows the fees and says what is missing
 * rather than a confident £0.00; the same goes for a draft with no price yet (which still gets
 * a break-even price, because that is the number a break-even is *for*).
 *
 * Nothing here spends an eBay call: `POST /pricing/quote` is arithmetic over the Settings
 * assumptions, and the panel says so.
 */

import type { MarginBreakdown } from "../../api/types";

import { formatMoney } from "../review/reviewOptions";
import { useMarginQuote } from "./useMarginQuote";

interface MarginPanelProps {
  priceCents: number | null;
  costCents: number | null;
  postageCostCents: number | null;
  postagePreset: string;
  currency: string;
  /** The item's Promoted Listings override: `null` = account default, `0` = opt out. */
  adRatePct?: number | null;
  /** Tighter spacing for the inventory drawer. */
  compact?: boolean;
}

function percent(value: number | null): string {
  return value === null ? "—" : `${value.toFixed(1)}%`;
}

function presetLabel(name: string): string {
  return name ? name.replace(/_/g, " ") : "account default";
}

function Line({
  label,
  value,
  tone = "plain",
  hint,
}: {
  label: string;
  value: string;
  tone?: "plain" | "muted" | "positive" | "negative";
  hint?: string;
}) {
  const valueTone =
    tone === "positive"
      ? "text-emerald-700"
      : tone === "negative"
        ? "text-rose-600"
        : tone === "muted"
          ? "text-slate-500"
          : "text-slate-800";
  return (
    <div className="flex items-baseline justify-between gap-3 border-b border-slate-100 py-1 last:border-b-0">
      <span className="text-slate-500">
        {label}
        {hint ? <span className="ml-1 text-[11px] text-slate-400">{hint}</span> : null}
      </span>
      <span className={`font-medium tabular-nums ${valueTone}`}>{value}</span>
    </div>
  );
}

export function MarginPanel({
  priceCents,
  costCents,
  postageCostCents,
  postagePreset,
  currency,
  adRatePct = null,
  compact = false,
}: MarginPanelProps) {
  const { quote, loading, error } = useMarginQuote({
    priceCents,
    costCents,
    postageCostCents,
    postagePreset,
    adRatePct,
  });

  const money = (cents: number | null) => formatMoney(cents, quote?.currency ?? currency);

  return (
    <div
      className={`rounded-xl border border-slate-200 bg-slate-50/60 ${
        compact ? "p-3" : "p-3 sm:p-4"
      }`}
    >
      <div className="mb-2 flex flex-wrap items-baseline justify-between gap-2">
        <h4 className="text-xs font-semibold uppercase tracking-wide text-slate-500">
          Margin estimate
        </h4>
        <span className="rounded-full bg-white px-2 py-0.5 text-[10px] font-medium text-slate-500 ring-1 ring-slate-200">
          0 eBay calls
        </span>
      </div>

      {error ? <p className="text-xs text-rose-600">{error}</p> : null}
      {!error && !quote ? (
        <p className="text-xs text-slate-500">{loading ? "Pricing…" : "No estimate yet."}</p>
      ) : null}

      {quote ? (
        <div className="grid gap-3 text-xs">
          {quote.net_profit_cents !== null ? (
            <div className="flex flex-wrap items-baseline gap-x-4 gap-y-1">
              <span
                className={`text-xl font-semibold tabular-nums ${
                  quote.net_profit_cents >= 0 ? "text-emerald-700" : "text-rose-600"
                }`}
              >
                {money(quote.net_profit_cents)}
              </span>
              <span className="text-slate-500">
                net profit · {percent(quote.margin_percent)} margin
                {quote.roi_percent !== null ? ` · ${percent(quote.roi_percent)} ROI` : ""}
              </span>
            </div>
          ) : (
            <p className="rounded-lg bg-amber-50 px-2 py-1.5 text-[11px] text-amber-800">
              {quote.cost_known
                ? "Set a price to see the profit — the fees below are already exact."
                : "Add a purchase cost to see the profit. Until then the margin is unknown, not 100%."}
            </p>
          )}

          <QuoteLines quote={quote} money={money} />
        </div>
      ) : null}
    </div>
  );
}

/** The fee/cost lines, split into two columns so the drawer stays short. */
function QuoteLines({
  quote,
  money,
}: {
  quote: MarginBreakdown;
  money: (cents: number | null) => string;
}) {
  return (
    <>
      <div className="grid gap-x-6 sm:grid-cols-2">
        <div>
          {quote.buyer_postage_cents > 0 ? (
            <Line label="Buyer-paid postage" value={money(quote.buyer_postage_cents)} />
          ) : null}
          <Line label="Gross" value={money(quote.gross_cents)} />
          <Line
            label="Final value fee"
            hint={`${quote.final_value_fee_percent}%`}
            value={money(quote.final_value_fee_cents)}
          />
          <Line label="Fixed fee" value={money(quote.fixed_fee_cents)} />
          {quote.ad_rate_percent > 0 ? (
            <Line
              label="Ad fee"
              hint={`${quote.ad_rate_percent}% of gross · ${
                quote.ad_rate_source === "product" ? "item rate" : "account default"
              }`}
              value={money(quote.ad_fee_cents)}
            />
          ) : null}
          <Line label="Total fees" value={money(quote.total_fees_cents)} />
        </div>
        <div>
          <Line
            label="Postage cost"
            hint={
              quote.postage_cost_source === "product"
                ? "your estimate"
                : `${presetLabel(quote.postage_preset)} rate`
            }
            value={money(quote.postage_cost_cents)}
          />
          <Line label="COGS" value={money(quote.cost_cents)} />
          <Line
            label="Break-even price"
            tone="muted"
            value={money(quote.break_even_price_cents)}
          />
        </div>
      </div>

      <p className="text-[11px] text-slate-400">
        Uses the fee assumptions in Settings (final value fee, fixed fee, account default ad rate
        and each parcel class&apos;s postage); an item&apos;s own ad rate overrides the default.
        Promoted Listings fees are charged on gross (item price + buyer postage). Nothing here
        is sent to eBay.
      </p>
    </>
  );
}

