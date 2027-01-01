/**
 * The editable half of a draft, and the translation to/from the API payload.
 *
 * The form state is deliberately all strings (plus integer cents) because that is what
 * inputs hold: converting once, at the boundary, keeps "clear this field" unambiguous —
 * the API distinguishes `null` (clear) from absent (leave alone), and an empty input means
 * clear.
 */

import type {
  Product,
  ProductDetail,
  ProductUpdatePayload,
  VintedVatTreatment,
} from "../../api/types";

import { cleanSpecifics, emptyToNull } from "./reviewOptions";

export interface ListingForm {
  title: string;
  description: string;
  brand: string;
  productCode: string;
  categoryId: string;
  categoryName: string;
  /** The full breadcrumb of `categoryId` (`products.category_path`), "" when unknown. */
  categoryPath: string;
  conditionCode: string;
  priceCents: number | null;
  /**
   * How many the listing advertises (eBay `quantity`). Minimum 1: `0` is a sold-out/sync
   * outcome written by Inventory, never something this form hands in. Editable until the item
   * is live — after that the API answers `409 PRODUCT_QUANTITY_LOCKED`.
   */
  quantity: number;
  /** What the item cost to acquire (local money eBay never sees); null is "not known yet". */
  costCents: number | null;
  /** The owner's outbound postage estimate; null inherits the parcel class's rate. */
  postageCostCents: number | null;
  /** Parcel class from `ebay.postage_presets`; "" means the account's default postage. */
  postagePreset: string;
  /** A raw policy id pinned to this item; "" means the preset decides. */
  fulfillmentPolicyId: string;
  /**
   * Promoted Listings ad rate override as typed: "" inherits the account default, "0" opts the
   * item out, "2.0"–"100.0" (one decimal) promotes at that rate. Local only (0 eBay calls).
   */
  adRatePct: string;
  /**
   * VAT treatment printed on a Vinted invoice: "" inherits (zero-rated catalog list, then
   * standard), "STANDARD" / "ZERO" pin it. Local only (0 eBay calls), editable any status.
   */
  vatTreatment: VintedVatTreatment | "";
  storageBin: string;
  notes: string;
  itemSpecifics: Record<string, string>;
}

/** The draft's ad rate input as the API expects it (`null` = account default). */
export function adRateFromInput(raw: string): number | null {
  const trimmed = raw.trim();
  if (!trimmed) return null;
  const value = Number(trimmed);
  return Number.isFinite(value) ? value : null;
}

/** Only string aspects survive the JSON round trip from the API's `dict[str, Any]`. */
function specificStrings(raw: Record<string, unknown>): Record<string, string> {
  const result: Record<string, string> = {};
  for (const [key, value] of Object.entries(raw ?? {})) {
    result[key] = value === null || value === undefined ? "" : String(value);
  }
  return result;
}

export function formFromProduct(product: ProductDetail): ListingForm {
  return {
    title: product.title ?? "",
    description: product.description ?? "",
    brand: product.brand ?? "",
    productCode: product.product_code ?? "",
    categoryId: product.category_id ?? "",
    categoryName: product.category_name ?? "",
    categoryPath: product.category_path ?? "",
    conditionCode: product.condition_code ?? "",
    priceCents: product.price_cents,
    quantity: Math.max(1, product.quantity ?? 1),
    costCents: product.cost_cents,
    postageCostCents: product.postage_cost_cents,
    postagePreset: product.postage_preset ?? "",
    fulfillmentPolicyId: product.fulfillment_policy_id ?? "",
    adRatePct: product.ad_rate_pct === null ? "" : String(product.ad_rate_pct),
    vatTreatment: product.vat_treatment ?? "",
    storageBin: product.storage_bin ?? "",
    notes: product.notes ?? "",
    itemSpecifics: specificStrings(product.item_specifics),
  };
}

/**
 * Build the `PATCH` body. Every editable field is sent on purpose: a save is a
 * "make the draft look like this form" operation, so a cleared bin really is cleared.
 */
export function payloadFromForm(form: ListingForm): ProductUpdatePayload {
  return {
    title: form.title.trim(),
    description: emptyToNull(form.description),
    brand: emptyToNull(form.brand),
    product_code: emptyToNull(form.productCode),
    category_id: emptyToNull(form.categoryId),
    category_name: emptyToNull(form.categoryName),
    category_path: emptyToNull(form.categoryPath),
    condition_code: emptyToNull(form.conditionCode),
    price_cents: form.priceCents,
    quantity: form.quantity,
    cost_cents: form.costCents,
    postage_cost_cents: form.postageCostCents,
    // A cleared parcel class is `null` (inherit), not "" — the API's two-state field.
    postage_preset: emptyToNull(form.postagePreset),
    fulfillment_policy_id: emptyToNull(form.fulfillmentPolicyId),
    ad_rate_pct: adRateFromInput(form.adRatePct),
    // A cleared choice is `null` (inherit), not "" — the API's two-state field.
    vat_treatment: form.vatTreatment === "" ? null : form.vatTreatment,
    storage_bin: emptyToNull(form.storageBin),
    notes: emptyToNull(form.notes),
    item_specifics: cleanSpecifics(form.itemSpecifics),
  };
}

/**
 * The `PATCH` body for a save that must not touch what the operator did not edit.
 *
 * This is the **shared save rule** — *Save draft*, the pre-AI flush, approve and every state
 * transition send this payload. `payloadFromForm` sends the whole form ("make the draft look
 * like this"), but a draft arrives from ingestion with no copy at all, and sending
 * `description: null` for one is refused by the "a description is required" rule — so binning
 * an item, or setting its quantity/notes/price, before the AI pass writes the description would
 * fail on a field the operator never touched. Keep only the keys whose normalised value
 * differs — comparing the two *payloads* (not raw form fields) so trimming and `emptyToNull`
 * can never make the two builders disagree — and an untouched draft sends `{}`, which the
 * caller skips entirely.
 *
 * Every editable field (`ListingForm`'s 19) is covered because both sides go through
 * `payloadFromForm`, including `quantity` and the nullable pair `storage_bin` / `notes`: a
 * field cleared back to empty differs from the stored value, so it is sent as an explicit
 * `null` and the clear still persists.
 */
export function dirtyPayloadFromForm(
  product: ProductDetail,
  form: ListingForm,
): ProductUpdatePayload {
  const saved = payloadFromForm(formFromProduct(product));
  const payload = payloadFromForm(form);
  for (const key of Object.keys(payload) as (keyof ProductUpdatePayload)[]) {
    if (sameValue(saved[key], payload[key])) delete payload[key];
  }
  return payload;
}

/** Aspect maps compare by content; every other field is a primitive or `null`. */
function sameValue(left: unknown, right: unknown): boolean {
  if (typeof left === "object" || typeof right === "object") {
    return JSON.stringify(left ?? null) === JSON.stringify(right ?? null);
  }
  return left === right;
}

/**
 * Merge a category chip swap (`POST /products/{id}/category`) into the open form.
 *
 * Only the taxonomy-coupled fields change — category, condition and item specifics — so any
 * dirty title/description/notes/price the reviewer is typing survive the swap untouched.
 */
export function mergeCategoryIntoForm(
  form: ListingForm,
  product: Pick<
    Product,
    "category_id" | "category_name" | "category_path" | "condition_code" | "item_specifics"
  >,
): ListingForm {
  return {
    ...form,
    categoryId: product.category_id ?? "",
    categoryName: product.category_name ?? "",
    categoryPath: product.category_path ?? "",
    conditionCode: product.condition_code ?? form.conditionCode,
    itemSpecifics: specificStrings(product.item_specifics),
  };
}

/** `true` when the form differs from what the server last returned. */
export function isDirty(product: ProductDetail, form: ListingForm): boolean {
  const saved = formFromProduct(product);
  if (saved.title !== form.title.trim()) return true;
  if (saved.description !== form.description) return true;
  if (saved.brand !== form.brand) return true;
  if (saved.productCode !== form.productCode) return true;
  if (saved.categoryId !== form.categoryId) return true;
  if (saved.categoryName !== form.categoryName) return true;
  if (saved.categoryPath !== form.categoryPath) return true;
  if (saved.conditionCode !== form.conditionCode) return true;
  if (saved.priceCents !== form.priceCents) return true;
  if (saved.quantity !== form.quantity) return true;
  if (saved.costCents !== form.costCents) return true;
  if (saved.postageCostCents !== form.postageCostCents) return true;
  if (saved.postagePreset !== form.postagePreset) return true;
  if (saved.fulfillmentPolicyId !== form.fulfillmentPolicyId) return true;
  if (saved.adRatePct !== form.adRatePct) return true;
  if (saved.vatTreatment !== form.vatTreatment) return true;
  if (saved.storageBin !== form.storageBin) return true;
  if (saved.notes !== form.notes) return true;
  return (
    JSON.stringify(cleanSpecifics(saved.itemSpecifics)) !==
    JSON.stringify(cleanSpecifics(form.itemSpecifics))
  );
}
