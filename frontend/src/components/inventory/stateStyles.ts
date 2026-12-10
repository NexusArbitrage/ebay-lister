/**
 * Shared presentation for the five derived listing states.
 *
 * `LIVE` / `OUT_OF_STOCK` / `ENDED` / `SOLD` / `NOT_LISTED` are computed on the server from the
 * product and its offer (`inventory_service.inventory_state`), so the UI never derives them
 * itself — it only decides how they look.
 */

import type { InventoryState } from "../../api/types";

export const STATE_LABELS: Record<InventoryState, string> = {
  LIVE: "Live",
  OUT_OF_STOCK: "Out of stock",
  ENDED: "Ended",
  SOLD: "Sold",
  NOT_LISTED: "Not listed",
};

export const STATE_TONES: Record<InventoryState, string> = {
  LIVE: "bg-emerald-50 text-emerald-700 ring-emerald-100",
  OUT_OF_STOCK: "bg-amber-50 text-amber-700 ring-amber-100",
  ENDED: "bg-slate-100 text-slate-600 ring-slate-200",
  SOLD: "bg-brand-50 text-brand-700 ring-brand-100",
  NOT_LISTED: "bg-slate-100 text-slate-500 ring-slate-200",
};
