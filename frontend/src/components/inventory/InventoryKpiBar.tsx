/**
 * The inventory KPI strip.
 *
 * Six numbers, and every one of them is a filter: "3 out of stock" is only useful if clicking it
 * shows those three listings. The counts come from the whole catalogue (`counts` in the list
 * response), so they stay honest while a search narrows the table below.
 */

import type { InventoryCounts, InventoryState } from "../../api/types";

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
  return (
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
  );
}
