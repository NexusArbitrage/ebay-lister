/**
 * The inventory KPI strip.
 *
 * Six numbers, and every one of them is a filter: "3 out of stock" is only useful if clicking it
 * shows those three listings. The counts come from the whole catalogue (`counts` in the list
 * response), so they stay honest while a search narrows the table below.
 *
 * Under them sits the profit total (P5). It is deliberately not a seventh tile: a tile would be
 * clickable and imply a filter that does not exist, and — more importantly — the number covers
 * only the items that have a COGS. It says how many, and how many still need one, so an owner
 * can never mistake "unknown" for "zero profit".
 */

import type { InventoryCounts, InventoryState } from "../../api/types";
import { formatMoney } from "../review/reviewOptions";

type Filter = InventoryState | "ALL";

interface Tile {
  key: Filter;
  label: string;
  value: (counts: InventoryCounts) => number;
  hint: string;
  tone: string;
}

const TILES: Tile[] = [
  {
    key: "ALL",
    label: "Tracked items",
    value: (counts) => counts.total,
    hint: "everything not archived",
    tone: "text-slate-900",
  },
  {
    key: "LIVE",
    label: "Live",
    value: (counts) => counts.live,
    hint: "published and in stock",
    tone: "text-emerald-700",
  },
  {
    key: "OUT_OF_STOCK",
    label: "Out of stock",
    value: (counts) => counts.out_of_stock,
    hint: "live but nobody can buy",
    tone: "text-amber-700",
  },
  {
    key: "ENDED",
    label: "Ended",
    value: (counts) => counts.ended,
    hint: "offer withdrawn or expired",
    tone: "text-slate-600",
  },
  {
    key: "SOLD",
    label: "Sold",
    value: (counts) => counts.sold,
    hint: "every unit gone",
    tone: "text-brand-700",
  },
  {
    key: "NOT_LISTED",
    label: "Not listed",
    value: (counts) => counts.not_listed,
    hint: "no eBay offer yet",
    tone: "text-slate-500",
  },
];

interface InventoryKpiBarProps {
  counts: InventoryCounts;
  active: Filter;
  onSelect: (filter: Filter) => void;
}

export function InventoryKpiBar({ counts, active, onSelect }: InventoryKpiBarProps) {
  const margin = counts.margin;
  return (
    <div className="grid gap-2">
      <div className="grid gap-2 sm:grid-cols-3 lg:grid-cols-6">
        {TILES.map((tile) => {
          const selected = active === tile.key;
          return (
            <button
              key={tile.key}
              type="button"
              aria-pressed={selected}
              onClick={() => onSelect(selected ? "ALL" : tile.key)}
              className={[
                "rounded-xl border px-3 py-2 text-left transition-colors",
                selected
                  ? "border-brand-300 bg-brand-50 ring-1 ring-inset ring-brand-200"
                  : "border-slate-200 bg-white hover:bg-slate-50",
              ].join(" ")}
            >
              <p className="text-[11px] font-medium uppercase tracking-wide text-slate-500">
                {tile.label}
              </p>
              <p className={`text-xl font-semibold tabular-nums ${tile.tone}`}>
                {tile.value(counts)}
              </p>
              <p className="text-[11px] text-slate-400">{tile.hint}</p>
            </button>
          );
        })}
      </div>

      <div className="flex flex-wrap items-baseline gap-x-3 gap-y-1 rounded-xl border border-slate-200 bg-white px-3 py-2">
        <span className="text-[11px] font-medium uppercase tracking-wide text-slate-500">
          Net profit
        </span>
        {margin.net_profit_cents === null ? (
          <span className="text-xs text-slate-500">
            Add a purchase cost to any item to see a profit total — unknown costs are never
            counted as zero.
          </span>
        ) : (
          <>
            <span
              className={`text-lg font-semibold tabular-nums ${
                margin.net_profit_cents >= 0 ? "text-emerald-700" : "text-rose-600"
              }`}
            >
              {formatMoney(margin.net_profit_cents, margin.currency)}
            </span>
            <span className="text-xs text-slate-500">
              across {margin.net_profit_items} item{margin.net_profit_items === 1 ? "" : "s"}
              {margin.margin_percent !== null
                ? ` · ${margin.margin_percent.toFixed(1)}% margin`
                : ""}
            </span>
          </>
        )}
        {margin.cost_missing > 0 ? (
          <span className="text-xs text-amber-700">
            · {margin.cost_missing} item{margin.cost_missing === 1 ? "" : "s"} still need a cost
          </span>
        ) : null}
      </div>
    </div>
  );
}
