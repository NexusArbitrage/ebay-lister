/**
 * Shared constants and formatting helpers for the review queue.
 *
 * `CONDITION_OPTIONS` mirrors eBay's Trading API `ConditionID` names the backend stores
 * (`app/db/enums.py` keeps only the code) and is the **fallback** list: once a leaf category is
 * chosen, both editors read that category's real permits from
 * `GET /api/v1/ebay/categories/{id}/conditions` (see `useConditionOptions`) and render eBay's
 * own labels instead. `USED_GOOD` stays the default because that is what the plan's label-first
 * workflow mostly shoots.
 */

export const TITLE_MAX_CHARS = 80;

export interface ConditionOption {
  value: string;
  label: string;
}

export const CONDITION_OPTIONS: ConditionOption[] = [
  { value: "NEW", label: "New" },
  { value: "NEW_OTHER", label: "New other (see details)" },
  { value: "USED_EXCELLENT", label: "Pre-owned: Excellent" },
  { value: "USED_VERY_GOOD", label: "Pre-owned: Very good" },
  { value: "USED_GOOD", label: "Pre-owned: Good" },
  { value: "USED_ACCEPTABLE", label: "Pre-owned: Acceptable" },
  { value: "FOR_PARTS_OR_NOT_WORKING", label: "For parts or not working" },
];

export const DEFAULT_CONDITION_CODE = "USED_GOOD";

/** One row of `GET /ebay/categories/{id}/conditions` (the fields the dropdown needs). */
export interface EbayConditionRow {
  condition_id: number;
  condition_code: string;
  label: string;
}

/**
 * eBay's own list for a leaf category → the shape the Condition selects render.
 *
 * The labels are eBay's (`"Used"` for `3000`), because that is what the marketplace shows the
 * buyer. Rows without an Inventory API `ConditionEnum` are dropped — the publisher could not
 * send them — and a duplicate code keeps the first label only.
 */
export function conditionOptionsFromEbay(rows: EbayConditionRow[]): ConditionOption[] {
  const options: ConditionOption[] = [];
  const seen = new Set<string>();
  for (const row of rows) {
    const value = row.condition_code.trim();
    if (!value || seen.has(value)) continue;
    const label = row.label.trim();
    const fallback =
      label || CONDITION_OPTIONS.find((option) => option.value === value)?.label || value;
    options.push({ value, label: fallback });
    seen.add(value);
  }
  return options;
}

/**
 * Keep a value the category's list does not contain selectable.
 *
 * A draft saved before the lookup existed (or before the category changed) may hold a grade
 * eBay no longer offers there; dropping it from the list would show an empty select and hide
 * what the record actually says. The backend still reconciles it at publish time.
 */
export function conditionOptionsWithSelection(
  options: ConditionOption[],
  selected: string,
): ConditionOption[] {
  const value = selected.trim();
  if (!value || options.some((option) => option.value === value)) return options;
  const known = CONDITION_OPTIONS.find((option) => option.value === value);
  return [...options, { value, label: known?.label ?? value }];
}

/** `2450, "USD"` → `"$24.50"`; falls back to a plain pair for unusual currencies. */
export function formatMoney(cents: number | null, currency = "USD"): string {
  if (cents === null || cents === undefined) return "—";
  const amount = cents / 100;
  try {
    return new Intl.NumberFormat(undefined, {
      style: "currency",
      currency,
    }).format(amount);
  } catch {
    return `${amount.toFixed(2)} ${currency}`;
  }
}

/**
 * Parse what a human types into integer cents.
 *
 * Accepts `24`, `24.5`, `24.50`, `$24.50`, `1,299.99`. Blank returns `null` (price is
 * optional until approval), and anything that cannot be a two-decimal amount also returns
 * `null` — the input itself refuses those keystrokes, so a half-typed `24.` simply means
 * "2400 for now" instead of surfacing `NaN` to the form.
 */
export function parseMoneyToCents(input: string): number | null {
  const cleaned = input.replace(/[^0-9.,-]/g, "").replace(/,/g, "").trim();
  if (cleaned === "") return null;
  if (!/^-?\d*(\.\d{0,2})?$/.test(cleaned)) return null;
  const amount = Number.parseFloat(cleaned);
  if (!Number.isFinite(amount)) return null;
  return Math.round(amount * 100);
}

/** Cents → the string a money input shows (`2450` → `"24.50"`). */
export function centsToInput(cents: number | null): string {
  if (cents === null || cents === undefined) return "";
  return (cents / 100).toFixed(2);
}

/** Trim a text field, mapping empty strings to `null` (the API clears on explicit null). */
export function emptyToNull(value: string): string | null {
  const trimmed = value.trim();
  return trimmed === "" ? null : trimmed;
}

/** Drop blank keys/values so the API never stores an empty item specific. */
export function cleanSpecifics(entries: Record<string, string>): Record<string, string> {
  const cleaned: Record<string, string> = {};
  for (const [key, value] of Object.entries(entries)) {
    const aspect = key.trim();
    const text = value.trim();
    if (aspect && text) cleaned[aspect] = text;
  }
  return cleaned;
}
