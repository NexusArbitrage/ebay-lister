/**
 * Shared constants and formatting helpers for the review queue.
 *
 * `CONDITION_OPTIONS` mirrors eBay's Trading API `ConditionID` names the backend stores
 * (`app/db/enums.py` keeps only the code) and is the **fallback** list: once a leaf category is
 * chosen, both editors read that category's real permits from
 * `GET /api/v1/ebay/categories/{id}/conditions` (see `useConditionOptions`) and render eBay's
 * own labels instead. `USED_EXCELLENT` stays the default because it is eBay's plain "Used"
 * (condition id 3000) — the one used grade nearly every leaf category publishes, so a draft can
 * never be rejected with 25021/25002 just for carrying a granular grade.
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

export const DEFAULT_CONDITION_CODE = "USED_EXCELLENT";

/** One row of `GET /ebay/categories/{id}/aspects` (the fields the editor needs). */
export interface EbayAspectRow {
  aspect_name: string;
  is_required: boolean;
  aspect_mode: string | null;
  allowed_values: string[] | null;
}

/**
 * An item-specific rule for the picked category, in the shape the editor renders.
 *
 * `selectionOnly` turns the value cell into a dropdown: eBay rejects a `SELECTION_ONLY` value it
 * does not publish, and the backend refuses the listing, so the reviewer should not be able to
 * type one in the first place.
 */
export interface AspectOption {
  name: string;
  isRequired: boolean;
  selectionOnly: boolean;
  allowedValues: string[];
}

/** Aspect names the product's own columns answer (mirrors `mapper.BRAND_ASPECT_NAMES`). */
export const BRAND_ASPECT_NAMES = ["brand"];
/** Aspect names the product's own columns answer (mirrors `mapper.MPN_ASPECT_NAMES`). */
export const MPN_ASPECT_NAMES = ["mpn", "manufacturer part number"];

/**
 * Spelling groups for one fact (mirrors the backend's `taxonomy.ASPECT_ALIASES`).
 *
 * eBay publishes the same aspect under different names in different leaf categories (`MPN` in
 * some, `Manufacturer Part Number` in others), and the backend's gate, aspect-fill merge and
 * payload all treat them as one — so the hint above the editor has to agree.
 */
const ASPECT_ALIAS_GROUPS: string[][] = [BRAND_ASPECT_NAMES, MPN_ASPECT_NAMES];

/** Every spelling of `name`'s alias group (lower-cased), or `[name]` when it has none. */
export function aspectAliasNames(name: string): string[] {
  const key = name.trim().toLowerCase();
  if (!key) return [];
  return ASPECT_ALIAS_GROUPS.find((group) => group.includes(key)) ?? [key];
}

/** eBay's per-category aspect list → the dropdowns/badges the item-specifics editor uses. */
export function aspectOptionsFromEbay(rows: EbayAspectRow[]): AspectOption[] {
  const options: AspectOption[] = [];
  const seen = new Set<string>();
  for (const row of rows) {
    const name = row.aspect_name.trim();
    const key = name.toLowerCase();
    if (!name || seen.has(key)) continue;
    const allowed = (row.allowed_values ?? [])
      .map((value) => value.trim())
      .filter((value) => value.length > 0);
    options.push({
      name,
      isRequired: row.is_required,
      selectionOnly:
        (row.aspect_mode ?? "").toUpperCase() === "SELECTION_ONLY" && allowed.length > 0,
      allowedValues: allowed,
    });
    seen.add(key);
  }
  return options;
}

/**
 * The rule for one aspect name (case-insensitive, like the backend's lookup).
 *
 * A row keyed with the other spelling of the same fact still finds the rule — an `MPN` row is
 * the `Manufacturer Part Number` aspect, so it gets the `req` badge and the dropdown too (the
 * backend sends it under the category's own name).
 */
export function aspectForName(
  options: AspectOption[],
  name: string,
): AspectOption | undefined {
  const names = aspectAliasNames(name);
  if (names.length === 0) return undefined;
  return options.find((option) => names.includes(option.name.trim().toLowerCase()));
}

/**
 * Keep a value the category's list no longer contains selectable.
 *
 * A draft saved before the list was refreshed can hold a value eBay dropped. Dropping it from the
 * dropdown would hide what the record says (and the backend still reports the mismatch), so it is
 * appended instead.
 */
export function aspectValuesWithSelection(option: AspectOption, selected: string): string[] {
  const value = selected.trim();
  if (!value) return option.allowedValues;
  const known = option.allowedValues.some(
    (allowed) => allowed.toLowerCase() === value.toLowerCase(),
  );
  return known ? option.allowedValues : [...option.allowedValues, value];
}

/**
 * Required aspects that still have no answer — the hint shown above the editor.
 *
 * Brand/MPN count as answered by the dedicated form fields, exactly like the backend's
 * `check_item_specifics`: the mapper mirrors those columns into the aspects at publish time, so
 * demanding them twice would flag a listing that is ready. Either spelling of the same fact
 * counts as an answer too (`MPN` fills a required `Manufacturer Part Number`), mirroring
 * `taxonomy.ASPECT_ALIASES` on the backend.
 */
export function requiredAspectGaps(
  options: AspectOption[],
  specifics: Record<string, string>,
  columns: { brand?: string; productCode?: string } = {},
): string[] {
  const answered = new Set(
    Object.entries(specifics)
      .filter(([, value]) => value.trim().length > 0)
      .map(([key]) => key.trim().toLowerCase()),
  );
  return options
    .filter((option) => {
      if (!option.isRequired) return false;
      const names = aspectAliasNames(option.name);
      if (names.some((name) => answered.has(name))) return false;
      if (names.some((name) => BRAND_ASPECT_NAMES.includes(name))) {
        return !(columns.brand ?? "").trim();
      }
      if (names.some((name) => MPN_ASPECT_NAMES.includes(name))) {
        return !(columns.productCode ?? "").trim();
      }
      return true;
    })
    .map((option) => option.name);
}

/**
 * The category aspects worth offering in the editor's "add" picker.
 *
 * A fact already present under any of its spellings is left out (adding `MPN` when the row
 * `Manufacturer Part Number` exists would just duplicate it), and required aspects come first —
 * the order the backend reports gaps in. The editor still lets a custom name be typed, because
 * eBay publishes far more optional aspects than the cache lists.
 */
export function addableAspectOptions(
  options: AspectOption[],
  specifics: Record<string, string>,
): AspectOption[] {
  const used = new Set(
    Object.keys(specifics)
      .map((key) => key.trim().toLowerCase())
      .filter((key) => key.length > 0),
  );
  const unused = options.filter(
    (option) => !aspectAliasNames(option.name).some((name) => used.has(name)),
  );
  return [
    ...unused.filter((option) => option.isRequired),
    ...unused.filter((option) => !option.isRequired),
  ];
}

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
export function formatMoney(cents: number | null, currency = "GBP"): string {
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

/* ------------------------------------------------------------------------- *
 * Postage presets — `GET /ebay/postage-presets` (roadmap P3)
 *
 * eBay has no notion of a parcel class: an offer carries exactly one `fulfillmentPolicyId`.
 * The owner thinks in classes (Large Letter, Small Parcel…), so `ebay.postage_presets` maps
 * each class to a synced policy id. A blank id is not a missing policy — it inherits the
 * account's default postage, which is what every pre-P3 listing shipped under.
 * ------------------------------------------------------------------------- */

/** One parcel class, in the shape both pickers render. */
export interface PostagePresetOption {
  name: string;
  label: string;
  /** Blank means "inherit the account default postage" rather than "no postage". */
  fulfillmentPolicyId: string;
}

/** One row of `GET /ebay/postage-presets` (the fields the pickers need). */
export interface EbayPostagePresetRow {
  name: string;
  label: string;
  fulfillment_policy_id: string;
}

/** The four classes the backend seeds — the fallback while the route is unreachable. */
export const POSTAGE_PRESET_OPTIONS: PostagePresetOption[] = [
  { name: "large_letter", label: "Large Letter", fulfillmentPolicyId: "" },
  { name: "small_parcel", label: "Small Parcel", fulfillmentPolicyId: "" },
  { name: "medium_parcel", label: "Medium Parcel", fulfillmentPolicyId: "" },
  { name: "tracked", label: "Tracked", fulfillmentPolicyId: "" },
];

/** The class a draft with no choice pre-selects (`postage.DEFAULT_PRESET_NAME`). */
export const DEFAULT_POSTAGE_PRESET = "small_parcel";

/** The list → the pickers' options. Names are lower-cased, like the API's `PresetStr`. */
export function postagePresetOptionsFromEbay(rows: EbayPostagePresetRow[]): PostagePresetOption[] {
  const options: PostagePresetOption[] = [];
  const seen = new Set<string>();
  for (const row of rows) {
    const name = row.name.trim().toLowerCase();
    if (!name || seen.has(name)) continue;
    const label =
      row.label.trim() ||
      POSTAGE_PRESET_OPTIONS.find((option) => option.name === name)?.label ||
      name.replace(/_/g, " ");
    options.push({ name, label, fulfillmentPolicyId: row.fulfillment_policy_id.trim() });
    seen.add(name);
  }
  return options;
}

/**
 * Keep a stored class selectable even when Settings no longer defines it.
 *
 * A draft saved before the preset was renamed still carries the old name, and an empty select
 * would hide what the record says. The backend refuses the unknown name on the next save, so
 * the label says so instead of pretending it is configured.
 */
export function postagePresetOptionsWithSelection(
  options: PostagePresetOption[],
  selected: string,
): PostagePresetOption[] {
  const name = selected.trim().toLowerCase();
  if (!name || options.some((option) => option.name === name)) return options;
  return [
    ...options,
    { name, label: `${name.replace(/_/g, " ")} (not configured)`, fulfillmentPolicyId: "" },
  ];
}

/** What the option actually does, shown under the dropdown. */
export function postagePresetHint(option: PostagePresetOption | undefined): string {
  if (!option) return "Every item ships under the account's default postage policy.";
  if (!option.fulfillmentPolicyId) {
    return `${option.label} inherits the account's default postage policy.`;
  }
  return `${option.label} ships under fulfillment policy ${option.fulfillmentPolicyId}.`;
}
