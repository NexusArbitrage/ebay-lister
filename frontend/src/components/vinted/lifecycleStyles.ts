/**
 * Shared labels and Tailwind tones for the Vinted money-cycle states.
 *
 * The backend derives `lifecycle_state` (`IN_TRANSIT` → `DELIVERED_HOLD` → `CLEARED_AVAILABLE`,
 * plus `RETURNED_REFUNDED` / `CANCELLED`; `WITHDRAWN` is reserved for Phase 2). One table here
 * keeps the table pills, the filter chips and the drawer badge identical.
 */

import type { VintedOrderLifecycle } from "../../api/types";

export const LIFECYCLE_ORDER: VintedOrderLifecycle[] = [
  "IN_TRANSIT",
  "DELIVERED_HOLD",
  "CLEARED_AVAILABLE",
  "WITHDRAWN",
  "RETURNED_REFUNDED",
  "CANCELLED",
];

export const LIFECYCLE_LABELS: Record<VintedOrderLifecycle, string> = {
  IN_TRANSIT: "In transit",
  DELIVERED_HOLD: "Delivered · hold",
  CLEARED_AVAILABLE: "Cleared",
  WITHDRAWN: "Withdrawn",
  RETURNED_REFUNDED: "Returned / refunded",
  CANCELLED: "Cancelled",
};

export const LIFECYCLE_TONES: Record<VintedOrderLifecycle, string> = {
  IN_TRANSIT: "bg-sky-50 text-sky-700",
  DELIVERED_HOLD: "bg-amber-50 text-amber-800",
  CLEARED_AVAILABLE: "bg-emerald-50 text-emerald-700",
  WITHDRAWN: "bg-slate-100 text-slate-600",
  RETURNED_REFUNDED: "bg-rose-50 text-rose-700",
  CANCELLED: "bg-slate-100 text-slate-500",
};

/** Hints shown next to the lifecycle pill (what the state means for the payout). */
export const LIFECYCLE_HINTS: Record<VintedOrderLifecycle, string> = {
  IN_TRANSIT: "Paid, not delivered yet",
  DELIVERED_HOLD: "Delivered — inside the clear window, payout not available yet",
  CLEARED_AVAILABLE: "The hold elapsed — the payout is available",
  WITHDRAWN: "Reserved for Phase 2",
  RETURNED_REFUNDED: "A return / refund is in progress or done",
  CANCELLED: "The order was cancelled",
};

export function lifecycleLabel(value: string): string {
  return LIFECYCLE_LABELS[value as VintedOrderLifecycle] ?? value;
}

export function lifecycleTone(value: string): string {
  return LIFECYCLE_TONES[value as VintedOrderLifecycle] ?? "bg-slate-100 text-slate-600";
}

export function lifecycleHint(value: string): string {
  return LIFECYCLE_HINTS[value as VintedOrderLifecycle] ?? value;
}
