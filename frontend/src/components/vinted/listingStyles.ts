/**
 * Shared labels and Tailwind tones for the Vinted listing-draft states (Stage 2A).
 *
 * One table here keeps the Listings tab rows, the status filter chips and the draft editor
 * badge identical. `LOCAL` → `PENDING` is the whole of Stage 2A: a local draft, then a Dotb
 * **pending** item. `SCHEDULED` / `LIVE` only ever come from reading Dotb back (the schedule
 * routes are gated behind `VINTED_DIRECT_PUBLISH_ENABLED` and are not wired into the UI).
 */

import type { VintedListingStatus } from "../../api/types";

export const LISTING_STATUS_ORDER: VintedListingStatus[] = [
  "LOCAL",
  "PENDING",
  "VINTED_DRAFT",
  "SCHEDULED",
  "LIVE",
  "ENDED",
  "FAILED",
];

export const LISTING_STATUS_LABELS: Record<VintedListingStatus, string> = {
  LOCAL: "Local draft",
  PENDING: "Dotb draft",
  VINTED_DRAFT: "Vinted draft",
  SCHEDULED: "Scheduled",
  LIVE: "Live",
  ENDED: "Ended",
  FAILED: "Failed",
};

export const LISTING_STATUS_TONES: Record<VintedListingStatus, string> = {
  LOCAL: "bg-slate-100 text-slate-600",
  PENDING: "bg-sky-50 text-sky-700",
  VINTED_DRAFT: "bg-indigo-50 text-indigo-700",
  SCHEDULED: "bg-violet-50 text-violet-700",
  LIVE: "bg-emerald-50 text-emerald-700",
  ENDED: "bg-slate-100 text-slate-500",
  FAILED: "bg-rose-50 text-rose-700",
};

/** What the state means for the operator (the pill's tooltip). */
export const LISTING_STATUS_HINTS: Record<VintedListingStatus, string> = {
  LOCAL: "Local only — nothing has been sent to Dotb yet (0 Dotb calls)",
  PENDING: "A Dotb pending item exists — still a draft on Vinted, nothing is live",
  VINTED_DRAFT: "Dotb reports a Vinted draft — no longer editable from here",
  SCHEDULED: "Queued in a publish schedule (Stage 2B, gated)",
  LIVE: "Live on Vinted",
  ENDED: "Ended or sold elsewhere",
  FAILED: "The last push, photo upload or schedule failed — the row says why",
};

export function listingStatusLabel(value: string): string {
  return LISTING_STATUS_LABELS[value as VintedListingStatus] ?? value;
}

export function listingStatusTone(value: string): string {
  return LISTING_STATUS_TONES[value as VintedListingStatus] ?? "bg-slate-100 text-slate-600";
}

export function listingStatusHint(value: string): string {
  return LISTING_STATUS_HINTS[value as VintedListingStatus] ?? value;
}
