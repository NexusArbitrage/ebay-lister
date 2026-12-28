/**
 * Turn an `ApiError` from the Vinted listing routes into something the UI can render.
 *
 * The listing routes answer with a small, closed set of codes and every one of them means
 * something different to the operator:
 *
 * * `VINTED_WRITE_DISABLED` (409) — `VINTED_WRITE_ENABLED=false`: the env gate is shut.
 * * `VINTED_SELLING_ACCOUNT_MISSING` (409) — no account is locked (see `SellingAccountLock`).
 * * `VINTED_ITEM_INVALID` (422) — our own validation refused the draft; `details.field` names
 *   the input to highlight (`title`, `description`, `price`, `catalog_id`, `parcel` …).
 * * `VINTED_PHOTO_REJECTED` (422) — one local photo is over 8 MB, not JPEG/PNG/WebP or gone
 *   from disk; `details.photo_id` names it.
 * * `VINTED_ITEM_NOT_EDITABLE` (409) — the item already has a Vinted draft or is live.
 * * `VINTED_API_ERROR` (502) — Dotb answered with an error; the message is Dotb's own.
 * * `VINTED_LISTING_EXISTS` (409) — the product already has a row; `details.listing_id`.
 */

import { ApiError } from "../../api/client";

export interface ListingFailure {
  code: string | null;
  status: number | null;
  /** The sentence to show the operator (the API's own message when there is one). */
  text: string;
  /** `details.field` of a `VINTED_ITEM_INVALID` — the input to ring in red. */
  field: string | null;
  details: Record<string, unknown>;
}

const LISTING_FAILURE_CODES = new Set([
  "VINTED_WRITE_DISABLED",
  "VINTED_SELLING_ACCOUNT_MISSING",
  "VINTED_ITEM_INVALID",
  "VINTED_PHOTO_REJECTED",
  "VINTED_ITEM_NOT_EDITABLE",
  "VINTED_API_ERROR",
  "VINTED_LISTING_EXISTS",
  "DOTB_NOT_CONFIGURED",
  "DOTB_AUTH_FAILED",
  "DOTB_SCOPE_MISSING",
  "DOTB_PAYMENT_REQUIRED",
]);

function detailString(details: Record<string, unknown>, key: string): string | null {
  const value = details[key];
  return typeof value === "string" && value.trim() !== "" ? value : null;
}

function detailNumber(details: Record<string, unknown>, key: string): number | null {
  const value = details[key];
  return typeof value === "number" && Number.isFinite(value) ? value : null;
}

/** `true` when the failure is one of the listing routes' documented refusals. */
export function isListingFailure(failure: ListingFailure): boolean {
  return failure.code !== null && LISTING_FAILURE_CODES.has(failure.code);
}

export function describeListingFailure(error: unknown): ListingFailure {
  if (error instanceof ApiError) {
    return {
      code: error.code,
      status: error.status,
      text: error.message,
      field: detailString(error.details, "field"),
      details: error.details,
    };
  }
  return {
    code: null,
    status: null,
    text: error instanceof Error ? error.message : "Request failed",
    field: null,
    details: {},
  };
}

/** The `details.photo_id` of a `VINTED_PHOTO_REJECTED`, when the API named one. */
export function rejectedPhotoId(failure: ListingFailure): number | null {
  return detailNumber(failure.details, "photo_id");
}

/** The `details.listing_id` of a `VINTED_LISTING_EXISTS` (the row the picker should open). */
export function existingListingId(failure: ListingFailure): number | null {
  return detailNumber(failure.details, "listing_id");
}

/**
 * Extra classes for the input a failure points at (`""` when it points elsewhere).
 *
 * Appended after the input's own classes on purpose: Tailwind emits `border-rose-300` /
 * `bg-rose-50` after `border-slate-300` / `bg-white`, so the rose ring wins in the cascade.
 */
export function invalidFieldClass(failure: ListingFailure | null, field: string): string {
  if (failure === null || failure.field === null) return "";
  return failure.field === field ? " border-rose-300 bg-rose-50" : "";
}
