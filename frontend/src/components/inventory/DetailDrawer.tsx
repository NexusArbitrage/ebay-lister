/**
 * The inventory drawer: one listing, fully editable.
 *
 * The table is for the two numbers that change weekly (price, quantity). The drawer is for the
 * rest of the listing — title, description, condition, category, brand/MPN and item specifics —
 * because those are the fields a revision touches, and the backend turns such a save into
 * exactly two eBay calls: replace the inventory item, then replace the offer (whose
 * `listingDescription` must be re-sent, since `updateOffer` is a full replace).
 *
 * Only what actually changed is sent, so opening the drawer and saving without edits costs
 * nothing and never trips eBay's "you already published this" class of errors.
 */

import { useCallback, useEffect, useState, type ReactNode } from "react";

import { ApiError } from "../../api/client";
import { inventoryApi, productApi } from "../../api/endpoints";
import type {
  InventoryDetail,
  InventoryItem,
  InventoryUpdatePayload,
  SyncChange,
  SyncChangeList,
  SyncChangeResolveAction,
} from "../../api/types";
import { ItemSpecificsEditor } from "../review/ItemSpecificsEditor";
import { MoneyInput } from "../review/MoneyInput";
import {
  DEFAULT_CONDITION_CODE,
  TITLE_MAX_CHARS,
  cleanSpecifics,
  conditionOptionsWithSelection,
  emptyToNull,
  postagePresetHint,
  postagePresetOptionsWithSelection,
  requiredAspectGaps,
} from "../review/reviewOptions";
import { useCategoryAspects } from "../review/useCategoryAspects";
import { useConditionOptions } from "../review/useConditionOptions";
import { usePostagePresets } from "../review/usePostagePresets";
import { CompsPanel } from "../pricing/CompsPanel";
import { MarginPanel } from "../pricing/MarginPanel";
import { adRateFromInput } from "../review/listingForm";
import { useStorageBins } from "../../hooks/useStorageBins";
import { STATE_LABELS, STATE_TONES } from "./stateStyles";

const BIN_LIST_ID = "drawer-bin-options";

interface FormState {
  title: string;
  description: string;
  brand: string;
  productCode: string;
  categoryId: string;
  categoryPath: string;
  conditionCode: string;
  specifics: Record<string, string>;
  priceCents: number | null;
  quantity: number;
  /** What the item cost to acquire (local only); null is "not known yet". */
  costCents: number | null;
  /** The owner's outbound postage estimate; null inherits the parcel class's rate. */
  postageCostCents: number | null;
  /** Parcel class from `ebay.postage_presets`; "" inherits the account's default postage. */
  postagePreset: string;
  /** A raw policy id pinned to this item; "" means the parcel class decides. */
  fulfillmentPolicyId: string;
  /** Promoted Listings ad rate as typed: "" = account default, "0" = opt out. */
  adRatePct: string;
  /** Local shelf label (never sent to eBay); "" clears it. */
  storageBin: string;
}

const EMPTY_FORM: FormState = {
  title: "",
  description: "",
  brand: "",
  productCode: "",
  categoryId: "",
  categoryPath: "",
  conditionCode: DEFAULT_CONDITION_CODE,
  specifics: {},
  priceCents: null,
  quantity: 1,
  costCents: null,
  postageCostCents: null,
  postagePreset: "",
  fulfillmentPolicyId: "",
  adRatePct: "",
  storageBin: "",
};

/** Field messages the API put in `details.fields` (its per-input 422 map), if any. */
function fieldMessages(error: ApiError): string[] {
  const fields = error.details.fields;
  if (typeof fields !== "object" || fields === null) return [];
  return Object.values(fields as Record<string, unknown>)
    .filter((value): value is string => typeof value === "string")
    .map((value) => value.trim())
    .filter((value) => value.length > 0);
}

/** Short, readable rendering of a change value (string, number or JSON object). */
function formatChangeValue(value: unknown): string {
  if (value === null || value === undefined || value === "") return "—";
  if (typeof value === "string") return value.length > 90 ? `${value.slice(0, 87)}…` : value;
  if (typeof value === "number" || typeof value === "boolean") return String(value);
  try {
    const text = JSON.stringify(value);
    return text.length > 90 ? `${text.slice(0, 87)}…` : text;
  } catch {
    return String(value);
  }
}

function errorMessage(error: unknown): string {
  if (error instanceof ApiError) {
    // A 422 from the aspect rules names the problem on a field, which is more useful than the
    // envelope's generic sentence ("The request could not be validated.").
    const fields = fieldMessages(error);
    return fields.length > 0 ? fields.join(" ") : error.message;
  }
  return error instanceof Error ? error.message : "Request failed";
}

/** eBay returns aspects as `{Brand: ["Nike"]}` in some payloads; the editor edits flat strings. */
function toStringRecord(raw: Record<string, unknown>): Record<string, string> {
  const flat: Record<string, string> = {};
  for (const [key, value] of Object.entries(raw)) {
    if (value === null || value === undefined) continue;
    flat[key] = Array.isArray(value) ? value.join(", ") : String(value);
  }
  return flat;
}

function toForm(item: InventoryDetail): FormState {
  return {
    title: item.title ?? "",
    description: item.description ?? "",
    brand: item.brand ?? "",
    productCode: item.product_code ?? "",
    categoryId: item.category_id ?? "",
    categoryPath: item.category_path ?? "",
    conditionCode: item.condition_code ?? DEFAULT_CONDITION_CODE,
    specifics: toStringRecord(item.item_specifics),
    priceCents: item.price_cents,
    quantity: item.quantity,
    costCents: item.cost_cents,
    postageCostCents: item.postage_cost_cents,
    postagePreset: item.postage_preset ?? "",
    fulfillmentPolicyId: item.fulfillment_policy_id ?? "",
    adRatePct: item.ad.ad_rate_pct === null ? "" : String(item.ad.ad_rate_pct),
    storageBin: item.storage_bin ?? "",
  };
}

function sameRecord(left: Record<string, string>, right: Record<string, string>): boolean {
  const leftKeys = Object.keys(left).sort();
  const rightKeys = Object.keys(right).sort();
  if (leftKeys.length !== rightKeys.length) return false;
  return leftKeys.every((key, index) => key === rightKeys[index] && left[key] === right[key]);
}

/** The `PATCH` body: every field the operator actually changed, and nothing else. */
function buildPatch(form: FormState, item: InventoryDetail): InventoryUpdatePayload {
  const patch: InventoryUpdatePayload = {};

  if (form.title.trim() !== (item.title ?? "")) patch.title = form.title.trim();
  if (form.description !== (item.description ?? "")) patch.description = form.description;

  const brand = emptyToNull(form.brand);
  if (brand !== (item.brand ?? null)) patch.brand = brand;
  const productCode = emptyToNull(form.productCode);
  if (productCode !== (item.product_code ?? null)) patch.product_code = productCode;

  const categoryId = emptyToNull(form.categoryId);
  if (categoryId !== (item.category_id ?? null)) patch.category_id = categoryId;
  const categoryPath = emptyToNull(form.categoryPath);
  if (categoryPath !== (item.category_path ?? null)) patch.category_path = categoryPath;

  const condition = emptyToNull(form.conditionCode);
  if (condition !== (item.condition_code ?? null)) patch.condition_code = condition;

  const specifics = cleanSpecifics(form.specifics);
  if (!sameRecord(specifics, toStringRecord(item.item_specifics))) {
    patch.item_specifics = specifics;
  }

  if (form.priceCents !== item.price_cents) patch.price_cents = form.priceCents;
  if (form.quantity !== item.quantity) patch.quantity = form.quantity;
  // COGS is local money: changing it alone costs 0 eBay calls (the backend's LOCAL_FIELDS).
  if (form.costCents !== item.cost_cents) patch.cost_cents = form.costCents;
  if (form.postageCostCents !== item.postage_cost_cents) {
    patch.postage_cost_cents = form.postageCostCents;
  }

  // Postage rides on the offer, so either field being sent triggers the inventory+offer copy.
  const postagePreset = emptyToNull(form.postagePreset);
  if (postagePreset !== (item.postage_preset ?? null)) patch.postage_preset = postagePreset;
  const policyId = emptyToNull(form.fulfillmentPolicyId);
  if (policyId !== (item.fulfillment_policy_id ?? null)) patch.fulfillment_policy_id = policyId;

  // Promoted Listings rate is local too (0 eBay calls): a live ad changes only via Apply/Remove,
  // which is why saving this field never re-rates an active campaign on eBay.
  const adRatePct = adRateFromInput(form.adRatePct);
  if (adRatePct !== item.ad.ad_rate_pct) patch.ad_rate_pct = adRatePct;

  // Local shelf label: normalised like the API does (trim → upper-case → blank clears) and
  // costing 0 eBay calls, so a typo-cased re-entry of the stored label is not a change.
  const storageBin = emptyToNull(form.storageBin.trim().toUpperCase());
  if (storageBin !== (item.storage_bin ?? null)) patch.storage_bin = storageBin;

  return patch;
}

interface DetailDrawerProps {
  /** `null` closes the drawer. */
  productId: number | null;
  onClose: () => void;
  /** `note` overrides the page's "saved in N call(s)" banner for actions with their own wording. */
  onSaved: (item: InventoryDetail, ebayCalls: number, note?: string) => void;
  onEnd: (item: InventoryItem) => void;
  /** Open the "End & recreate" dialog for this listing (withdraw → reprice → republish). */
  onRefresh: (item: InventoryItem) => void;
}

type Busy = "save" | "sync" | "ad" | "reopen" | null;

const INPUT_CLASS =
  "mt-1 w-full rounded-lg border border-slate-300 px-3 py-2 text-sm text-slate-900 outline-none focus:border-brand-500 focus:ring-2 focus:ring-brand-100";

/** Label + control pairing, so every field in the drawer lines up. */
function Field({
  label,
  hint,
  children,
}: {
  label: string;
  hint?: string;
  children: ReactNode;
}) {
  return (
    <label className="block">
      <span className="text-xs font-medium text-slate-600">{label}</span>
      {children}
      {hint ? <span className="mt-1 block text-[11px] text-slate-400">{hint}</span> : null}
    </label>
  );
}

export function DetailDrawer({ productId, onClose, onSaved, onEnd, onRefresh }: DetailDrawerProps) {
  const [detail, setDetail] = useState<InventoryDetail | null>(null);
  const [form, setForm] = useState<FormState>(EMPTY_FORM);
  const [changes, setChanges] = useState<SyncChangeList | null>(null);
  const [changeBusyId, setChangeBusyId] = useState<number | null>(null);
  const [busy, setBusy] = useState<Busy>(null);
  const [loading, setLoading] = useState(false);
  const [message, setMessage] = useState<{ tone: "ok" | "error"; text: string } | null>(null);
  /** Reopen option: also clear the category pick so the next AI run re-grounds it. */
  const [resetCategory, setResetCategory] = useState(false);
  const { bins, refresh: refreshBins } = useStorageBins();

  const load = useCallback(async (id: number) => {
    setLoading(true);
    try {
      const [next, changeList] = await Promise.all([
        inventoryApi.get(id),
        inventoryApi.changes(id),
      ]);
      setDetail(next);
      setForm(toForm(next));
      setChanges(changeList);
    } catch (error) {
      setMessage({ tone: "error", text: errorMessage(error) });
    } finally {
      setLoading(false);
    }
  }, []);

  useEffect(() => {
    setMessage(null);
    setResetCategory(false);
    if (productId === null) {
      setDetail(null);
      setForm(EMPTY_FORM);
      setChanges(null);
      return;
    }
    setDetail(null);
    void load(productId);
  }, [productId, load]);

  const update = <K extends keyof FormState,>(key: K, value: FormState[K]) =>
    setForm((current) => ({ ...current, [key]: value }));

  // The category's real condition list (Sell Metadata). Picking a category here is what warms
  // the backend's publish-time check; the presets stand in while the answer is unknown.
  const conditions = useConditionOptions(form.categoryId);
  const conditionOptions = conditionOptionsWithSelection(
    conditions.options,
    form.conditionCode,
  );
  const conditionHint = conditions.loading
    ? "Loading this category's eBay conditions…"
    : conditions.message ??
      (conditions.source === "ebay"
        ? "Only the grades this category accepts are listed."
        : undefined);

  // The parcel class list is the same stored document the review form reads (0 eBay calls), so
  // the two pickers cannot disagree about a label or a policy id.
  const presets = usePostagePresets();
  const postageOptions = postagePresetOptionsWithSelection(presets.options, form.postagePreset);
  const selectedPostage = postageOptions.find((option) => option.name === form.postagePreset);
  const postageHint = presets.loading
    ? "Loading the parcel classes from Settings…"
    : (presets.message ?? postagePresetHint(selectedPostage));

  // The category's item specifics (same contract as the review queue): required aspects are
  // badged, SELECTION_ONLY ones are dropdowns, and Refresh re-reads eBay's list on demand.
  const aspects = useCategoryAspects(form.categoryId);
  const aspectGaps = requiredAspectGaps(aspects.options, form.specifics, {
    brand: form.brand,
    productCode: form.productCode,
  });
  const aspectsHint = aspects.loading
    ? "Loading this category's eBay item specifics…"
    : aspects.message
      ? aspects.message
      : aspects.options.length === 0
        ? "No cached item specifics for this category yet."
        : aspectGaps.length > 0
          ? `eBay requires: ${aspectGaps.join(", ")}.`
          : "Every item specific this category requires is filled in.";

  const save = async () => {
    if (!detail) return;
    const patch = buildPatch(form, detail);
    if (Object.keys(patch).length === 0) {
      setMessage({ tone: "ok", text: "Nothing changed — no eBay call was made." });
      return;
    }
    setBusy("save");
    setMessage(null);
    try {
      const response = await inventoryApi.update(detail.product_id, patch);
      setDetail(response.item);
      setForm(toForm(response.item));
      const parts = [`Saved in ${response.ebay_calls} eBay call(s).`];
      if (response.details_updated) parts.push("Inventory item and offer replaced.");
      if (response.price_quantity_updated) parts.push("Price/quantity updated.");
      setMessage({ tone: "ok", text: [...parts, ...response.warnings].join(" ") });
      if (patch.storage_bin !== undefined) refreshBins();
      onSaved(response.item, response.ebay_calls);
    } catch (error) {
      setMessage({ tone: "error", text: errorMessage(error) });
    } finally {
      setBusy(null);
    }
  };

  /** Send an ended listing back to review (0 eBay calls); the offer id is kept for the relist. */
  const reopen = async () => {
    if (!detail) return;
    setBusy("reopen");
    setMessage(null);
    try {
      const response = await inventoryApi.reopenListing(detail.product_id, {
        reset_category: resetCategory,
      });
      setDetail(response.item);
      setForm(toForm(response.item));
      const parts = ["Reopened as a draft — 0 eBay calls."];
      if (response.previous_listing_id) {
        parts.push(`Listing ${response.previous_listing_id} archived; the offer is kept.`);
      }
      if (response.category_reset) parts.push("Category cleared for the next AI run.");
      parts.push("Approve and publish it again to relist.");
      setMessage({ tone: "ok", text: parts.join(" ") });
      onSaved(
        response.item,
        0,
        `${response.item.sku_code}: reopened as a draft (0 eBay calls).`,
      );
    } catch (error) {
      setMessage({ tone: "error", text: errorMessage(error) });
    } finally {
      setBusy(null);
    }
  };

  const sync = async () => {
    if (!detail) return;
    setBusy("sync");
    setMessage(null);
    try {
      // Row sync skips the orders feed: 2 calls (item GET + offer lookup), not 3.
      const outcome = await inventoryApi.syncOne(detail.product_id, { include_orders: false });
      await load(detail.product_id);
      const notes: string[] = [];
      if (outcome.conflicts > 0) notes.push(`${outcome.conflicts} conflict(s)`);
      if (outcome.drift_detected > 0) notes.push(`${outcome.drift_detected} drifted`);
      if (outcome.missing_listings > 0) notes.push(`${outcome.missing_listings} missing`);
      if (outcome.skipped.length > 0) {
        notes.push(outcome.skipped.map((skip) => `skipped (${skip.code})`).join(", "));
      }
      setMessage({
        tone: outcome.orders_error ? "error" : "ok",
        text:
          `Refreshed in ${outcome.ebay_calls} eBay call(s).` +
          (notes.length > 0 ? ` ${notes.join("; ")}.` : "") +
          (outcome.orders_error ? ` ${outcome.orders_error}` : ""),
      });
    } catch (error) {
      setMessage({ tone: "error", text: errorMessage(error) });
    } finally {
      setBusy(null);
    }
  };

  /** Resolve one open Seller Hub change (Use eBay / Keep mine / Ignore / Mark ended). */
  const resolveChange = async (change: SyncChange, action: SyncChangeResolveAction) => {
    if (!detail) return;
    setChangeBusyId(change.id);
    setMessage(null);
    try {
      const response = await inventoryApi.resolveChange(change.id, action);
      if (response.item) {
        setDetail(response.item);
        setForm(toForm(response.item));
        onSaved(response.item, response.ebay_calls);
      }
      setChanges(await inventoryApi.changes(detail.product_id));
      setMessage({
        tone: "ok",
        text:
          `${response.message ?? "Resolved."}` +
          (response.ebay_calls > 0 ? ` (${response.ebay_calls} eBay call(s))` : ""),
      });
    } catch (error) {
      setMessage({ tone: "error", text: errorMessage(error) });
    } finally {
      setChangeBusyId(null);
    }
  };

  /** Apply, remove or refresh the Promoted Listings ad — one counted eBay call each. */
  const adAction = async (kind: "apply" | "remove" | "sync") => {
    if (!detail) return;
    setBusy("ad");
    setMessage(null);
    try {
      const response =
        kind === "apply"
          ? await inventoryApi.applyAd(detail.product_id)
          : kind === "remove"
            ? await inventoryApi.removeAd(detail.product_id)
            : await inventoryApi.syncAd(detail.product_id);
      setDetail(response.item);
      setForm(toForm(response.item));
      const lead =
        kind === "apply"
          ? `Ad applied at ${response.ad.effective_ad_rate_pct ?? "?"}% — ${response.ebay_calls} eBay call(s).`
          : kind === "remove"
            ? `Ad removed — ${response.ebay_calls} eBay call(s).`
            : `Ad state refreshed — ${response.ebay_calls} eBay call(s).`;
      setMessage({
        tone: "ok",
        text: [lead, response.message].filter(Boolean).join(" "),
      });
      onSaved(response.item, response.ebay_calls);
    } catch (error) {
      setMessage({ tone: "error", text: errorMessage(error) });
    } finally {
      setBusy(null);
    }
  };

  if (productId === null) {
    return null;
  }

  const live = detail?.state === "LIVE" || detail?.state === "OUT_OF_STOCK";
  // A refresh needs a live listing, or a refresh that withdrew the offer and never republished.
  const canRefresh =
    Boolean(detail?.ebay_offer_id) &&
    (detail?.state === "LIVE" || Boolean(detail?.refresh_pending));
  // Only an ended listing can go back to review; the backend refuses every other status (409).
  const canReopen = detail?.state === "ENDED";
  const titleLength = form.title.trim().length;

  return (
    <div className="fixed inset-0 z-40 flex justify-end">
      <button
        type="button"
        aria-label="Close the inventory drawer"
        onClick={onClose}
        className="absolute inset-0 bg-slate-900/30"
      />
      <aside
        role="dialog"
        aria-modal="true"
        aria-label="Inventory listing"
        className="relative flex h-full w-full max-w-xl flex-col border-l border-slate-200 bg-white shadow-2xl"
      >
        <header className="flex items-start justify-between gap-3 border-b border-slate-200 px-4 py-3">
          <div className="min-w-0">
            <p className="truncate text-sm font-semibold text-slate-900">
              {detail?.title || detail?.sku_code || "Loading…"}
            </p>
            <p className="mt-0.5 flex flex-wrap items-center gap-2 text-[11px] text-slate-400">
              <span className="font-mono">{detail?.sku_code ?? "—"}</span>
              {detail ? (
                <span
                  className={`rounded-full px-2 py-0.5 font-semibold ring-1 ring-inset ${STATE_TONES[detail.state]}`}
                >
                  {STATE_LABELS[detail.state]}
                </span>
              ) : null}
            </p>
          </div>
          <button
            type="button"
            onClick={onClose}
            className="rounded-lg border border-slate-300 px-2 py-1 text-xs font-medium text-slate-600 hover:bg-slate-50"
          >
            Close
          </button>
        </header>

        <div className="flex-1 space-y-4 overflow-y-auto px-4 py-4">
          {message ? (
            <p
              className={`rounded-lg px-3 py-2 text-xs ${
                message.tone === "ok"
                  ? "bg-emerald-50 text-emerald-700"
                  : "bg-rose-50 text-rose-700"
              }`}
            >
              {message.text}
            </p>
          ) : null}

          {loading && !detail ? (
            <p className="text-sm text-slate-500">Loading the listing…</p>
          ) : null}

          {detail ? (
            <>
              {detail.photos.length > 0 ? (
                <div className="flex gap-2 overflow-x-auto pb-1">
                  {detail.photos.map((photo) => (
                    <img
                      key={photo.id}
                      src={productApi.photoUrl(photo, "thumb")}
                      alt={photo.filename}
                      className="h-16 w-16 shrink-0 rounded-md border border-slate-200 object-cover"
                      loading="lazy"
                    />
                  ))}
                </div>
              ) : null}

              <dl className="grid gap-1 rounded-lg bg-slate-50 px-3 py-2 text-[11px] text-slate-600 sm:grid-cols-2">
                <div className="flex justify-between gap-2">
                  <dt className="text-slate-500">Offer</dt>
                  <dd className="font-mono">{detail.ebay_offer_id ?? "—"}</dd>
                </div>
                <div className="flex justify-between gap-2">
                  <dt className="text-slate-500">Listing</dt>
                  <dd className="font-mono">{detail.ebay_listing_id ?? "—"}</dd>
                </div>
                <div className="flex justify-between gap-2">
                  <dt className="text-slate-500">Sold</dt>
                  <dd className="tabular-nums">{detail.quantity_sold}</dd>
                </div>
                <div className="flex justify-between gap-2">
                  <dt className="text-slate-500">Last sync</dt>
                  <dd>{detail.last_synced_at ? new Date(detail.last_synced_at).toLocaleString() : "never"}</dd>
                </div>
                <div className="flex justify-between gap-2">
                  <dt className="text-slate-500">Listing age</dt>
                  <dd className="tabular-nums">
                    {detail.stale_days === null ? "—" : `${detail.stale_days} day(s)`}
                    {detail.refresh_count > 0 ? ` · refreshed ${detail.refresh_count}×` : ""}
                  </dd>
                </div>
                {detail.last_sync_error ? (
                  <div className="sm:col-span-2 rounded bg-rose-50 px-2 py-1 text-rose-700">
                    {detail.last_sync_error}
                  </div>
                ) : null}
                {detail.refresh_pending ? (
                  <div className="sm:col-span-2 rounded bg-rose-50 px-2 py-1 text-rose-700">
                    A refresh withdrew this listing and has not republished it yet — use End &amp;
                    recreate to finish it (no second withdraw call).
                  </div>
                ) : null}
              </dl>

              {changes ? (
                <div className="rounded-lg border border-slate-200 p-3">
                  <div className="flex flex-wrap items-center justify-between gap-2">
                    <span className="text-xs font-semibold uppercase tracking-wide text-slate-500">
                      Seller Hub changes
                    </span>
                    <span className="text-[11px] text-slate-500">
                      {changes.open_count} open · {changes.total} recorded
                    </span>
                  </div>
                  {changes.items.length === 0 ? (
                    <p className="mt-1 text-[11px] text-slate-400">
                      No differences recorded yet.
                    </p>
                  ) : (
                    <ul className="mt-2 space-y-1.5">
                      {[...changes.items]
                        .sort(
                          (left, right) =>
                            (left.resolution === "CONFLICT" ? 0 : 1) -
                              (right.resolution === "CONFLICT" ? 0 : 1) || left.id - right.id,
                        )
                        .map((change) => {
                          const open = change.resolution === "CONFLICT";
                          const busyChange = changeBusyId === change.id;
                          return (
                            <li
                              key={change.id}
                              className={`rounded-lg border px-2.5 py-1.5 text-[11px] ${
                                open ? "border-amber-200 bg-amber-50/40" : "border-slate-200"
                              }`}
                            >
                              <div className="flex flex-wrap items-center justify-between gap-2">
                                <span className="font-medium text-slate-800">
                                  {change.kind.replace("_", " ").toLowerCase()}
                                  {change.field
                                    ? ` · ${change.field.replace("_", " ")}`
                                    : ""}
                                </span>
                                <span className="rounded bg-slate-100 px-1.5 py-0.5 text-[10px] text-slate-600">
                                  {change.resolution.replace(/_/g, " ").toLowerCase()}
                                </span>
                              </div>
                              <p className="mt-0.5 text-slate-500">
                                eBay:{" "}
                                <span className="font-mono">
                                  {formatChangeValue(change.ebay_value)}
                                </span>{" "}
                                · local:{" "}
                                <span className="font-mono">
                                  {formatChangeValue(change.local_value)}
                                </span>
                              </p>
                              {open ? (
                                <div className="mt-1.5 flex flex-wrap gap-1">
                                  {change.kind === "LISTING_MISSING" ? (
                                    <button
                                      type="button"
                                      disabled={busyChange}
                                      onClick={() => void resolveChange(change, "MARK_ENDED")}
                                      className="rounded-md bg-brand-600 px-2 py-1 text-[11px] font-semibold text-white hover:bg-brand-700 disabled:opacity-40"
                                    >
                                      Mark ended
                                    </button>
                                  ) : (
                                    <>
                                      <button
                                        type="button"
                                        disabled={busyChange}
                                        onClick={() => void resolveChange(change, "PULL_LOCALLY")}
                                        className="rounded-md bg-brand-600 px-2 py-1 text-[11px] font-semibold text-white hover:bg-brand-700 disabled:opacity-40"
                                      >
                                        Use eBay
                                      </button>
                                      <button
                                        type="button"
                                        disabled={busyChange}
                                        onClick={() => void resolveChange(change, "PUSH_LOCAL")}
                                        className="rounded-md border border-slate-300 px-2 py-1 text-[11px] font-medium text-slate-700 hover:bg-slate-50 disabled:opacity-40"
                                      >
                                        Keep mine
                                      </button>
                                    </>
                                  )}
                                  <button
                                    type="button"
                                    disabled={busyChange}
                                    onClick={() => void resolveChange(change, "ACKNOWLEDGE")}
                                    className="rounded-md border border-slate-300 px-2 py-1 text-[11px] font-medium text-slate-700 hover:bg-slate-50 disabled:opacity-40"
                                  >
                                    Ignore
                                  </button>
                                </div>
                              ) : null}
                            </li>
                          );
                        })}
                    </ul>
                  )}
                </div>
              ) : null}

              <div className="grid gap-3">
                <Field label="Title" hint={`${titleLength}/${TITLE_MAX_CHARS} characters`}>
                  <input
                    value={form.title}
                    maxLength={TITLE_MAX_CHARS}
                    onChange={(event) => update("title", event.target.value)}
                    className={INPUT_CLASS}
                  />
                </Field>

                <Field
                  label="Description"
                  hint="Sent verbatim to both the inventory item and the offer."
                >
                  <textarea
                    value={form.description}
                    rows={6}
                    onChange={(event) => update("description", event.target.value)}
                    className={INPUT_CLASS}
                  />
                </Field>

                <div className="grid gap-3 sm:grid-cols-2">
                  <Field label="Condition" hint={conditionHint}>
                    <select
                      value={form.conditionCode}
                      onChange={(event) => update("conditionCode", event.target.value)}
                      className={INPUT_CLASS}
                    >
                      {conditionOptions.map((option) => (
                        <option key={option.value} value={option.value}>
                          {option.label}
                        </option>
                      ))}
                    </select>
                  </Field>
                  <Field label="Brand">
                    <input
                      value={form.brand}
                      onChange={(event) => update("brand", event.target.value)}
                      className={INPUT_CLASS}
                    />
                  </Field>
                </div>

                <div className="grid gap-3 sm:grid-cols-2">
                  <Field label="MPN / product code">
                    <input
                      value={form.productCode}
                      onChange={(event) => update("productCode", event.target.value)}
                      className={INPUT_CLASS}
                    />
                  </Field>
                  <Field label="Category id" hint="eBay leaf category (numeric)">
                    <input
                      value={form.categoryId}
                      inputMode="numeric"
                      onChange={(event) => update("categoryId", event.target.value)}
                      className={INPUT_CLASS}
                    />
                  </Field>
                </div>

                <Field label="Category path">
                  <input
                    value={form.categoryPath}
                    onChange={(event) => update("categoryPath", event.target.value)}
                    className={INPUT_CLASS}
                  />
                </Field>

                <Field
                  label="Storage bin"
                  hint="Local only — never sent to eBay, editable in every status. Uppercase; blank clears."
                >
                  <>
                    <input
                      value={form.storageBin}
                      list={BIN_LIST_ID}
                      maxLength={64}
                      placeholder="BIN-A3"
                      onChange={(event) => update("storageBin", event.target.value)}
                      className={`${INPUT_CLASS} uppercase`}
                    />
                    <datalist id={BIN_LIST_ID}>
                      {bins.map((bin) => (
                        <option key={bin} value={bin} />
                      ))}
                    </datalist>
                  </>
                </Field>

                <div className="grid gap-3 sm:grid-cols-2">
                  <Field label="Price">
                    <MoneyInput
                      value={form.priceCents}
                      currency={detail.currency}
                      onChange={(cents) => update("priceCents", cents)}
                    />
                  </Field>
                  <Field
                    label="Quantity"
                    hint="0 marks it sold out; eBay keeps the offer published."
                  >
                    <input
                      type="number"
                      min={0}
                      value={form.quantity}
                      onChange={(event) =>
                        update("quantity", Math.max(0, Number(event.target.value) || 0))
                      }
                      className={INPUT_CLASS}
                    />
                  </Field>
                </div>

                <div className="grid gap-3 sm:grid-cols-2">
                  <Field label="Purchase cost" hint="Local only — never sent to eBay.">
                    <MoneyInput
                      value={form.costCents}
                      currency={detail.currency}
                      onChange={(cents) => update("costCents", cents)}
                    />
                  </Field>
                  <Field
                    label="Postage cost"
                    hint="Blank uses the parcel class's rate from Settings."
                  >
                    <MoneyInput
                      value={form.postageCostCents}
                      currency={detail.currency}
                      onChange={(cents) => update("postageCostCents", cents)}
                    />
                  </Field>
                </div>

                <Field
                  label="Promoted Listings ad rate %"
                  hint="Local only (0 eBay calls): blank uses the account default, 0 excludes this item, eBay's minimum is 2.0%. Use Apply ad below to re-rate a live listing."
                >
                  <input
                    type="number"
                    min={0}
                    max={100}
                    step={0.1}
                    value={form.adRatePct}
                    placeholder="Account default"
                    onChange={(event) => update("adRatePct", event.target.value)}
                    className={INPUT_CLASS}
                  />
                </Field>

                <MarginPanel
                  priceCents={form.priceCents}
                  costCents={form.costCents}
                  postageCostCents={form.postageCostCents}
                  postagePreset={form.postagePreset}
                  currency={detail.currency}
                  adRatePct={adRateFromInput(form.adRatePct)}
                  compact
                />

                <div className="rounded-lg border border-slate-200 p-3">
                  <div className="flex flex-wrap items-center justify-between gap-2">
                    <span className="text-xs font-semibold uppercase tracking-wide text-slate-500">
                      Promoted Listing
                    </span>
                    <span className="text-[11px] text-slate-500">
                      {detail.ad.ad_status ?? "not advertised"}
                      {detail.ad.ad_id ? ` · ${detail.ad.ad_id}` : ""}
                    </span>
                  </div>
                  <p className="mt-1 text-[11px] text-slate-500">
                    {detail.ad.effective_ad_rate_pct !== null
                      ? `Apply would bid ${detail.ad.effective_ad_rate_pct}%`
                      : "No ad rate resolves for this item (account default 0% and no override)."}
                    {detail.ad.live_ad_rate_pct !== null
                      ? ` · eBay confirmed ${detail.ad.live_ad_rate_pct}%`
                      : ""}
                  </p>
                  <div className="mt-2 flex flex-wrap gap-2">
                    <button
                      type="button"
                      onClick={() => void adAction("apply")}
                      disabled={!live || busy !== null}
                      title="Create or re-rate the Promoted Listings ad for this listing — 1 eBay call"
                      className="rounded-lg border border-slate-300 px-2.5 py-1.5 text-xs font-medium text-slate-700 hover:bg-slate-50 disabled:cursor-not-allowed disabled:opacity-40"
                    >
                      {busy === "ad" ? "Talking to eBay…" : "Apply ad (1 call)"}
                    </button>
                    <button
                      type="button"
                      onClick={() => void adAction("remove")}
                      disabled={!live || busy !== null}
                      title="Remove this listing's Promoted Listings ad — 1 eBay call"
                      className="rounded-lg border border-rose-200 px-2.5 py-1.5 text-xs font-medium text-rose-700 hover:bg-rose-50 disabled:cursor-not-allowed disabled:border-slate-200 disabled:text-slate-300 disabled:hover:bg-transparent"
                    >
                      Remove ad (1 call)
                    </button>
                    <button
                      type="button"
                      onClick={() => void adAction("sync")}
                      disabled={!detail || busy !== null}
                      title="Read adId, bid % and status back from eBay — 1 eBay call"
                      className="rounded-lg border border-slate-300 px-2.5 py-1.5 text-xs font-medium text-slate-700 hover:bg-slate-50 disabled:cursor-not-allowed disabled:opacity-40"
                    >
                      Refresh ads (1 call)
                    </button>
                  </div>
                  <p className="mt-1 text-[11px] text-slate-400">
                    Only live listings can be changed here; saving the ad rate above never spends a
                    call.
                  </p>
                </div>

                <div>
                  <span className="text-xs font-medium text-slate-600">Postage</span>
                  <select
                    aria-label="Postage"
                    value={form.postagePreset}
                    onChange={(event) => update("postagePreset", event.target.value)}
                    className={INPUT_CLASS}
                  >
                    <option value="">Account default postage</option>
                    {postageOptions.map((option) => (
                      <option key={option.name} value={option.name}>
                        {option.label}
                      </option>
                    ))}
                  </select>
                  <span className="mt-1 block text-[11px] text-slate-400">{postageHint}</span>
                  {form.fulfillmentPolicyId ? (
                    <span className="mt-1 flex flex-wrap items-center gap-1 text-[11px] text-amber-700">
                      Pinned to policy{" "}
                      <span className="font-mono">{form.fulfillmentPolicyId}</span> — it overrides
                      the parcel class.
                      <button
                        type="button"
                        onClick={() => update("fulfillmentPolicyId", "")}
                        className="rounded px-1 font-medium text-brand-700 underline-offset-2 hover:underline"
                      >
                        Clear pin
                      </button>
                    </span>
                  ) : null}
                </div>

                <div>
                  <div className="flex flex-wrap items-center justify-between gap-2">
                    <span className="text-xs font-medium text-slate-600">Item specifics</span>
                    <button
                      type="button"
                      onClick={aspects.refresh}
                      disabled={busy !== null || !aspects.active || aspects.loading}
                      title="Ask eBay for this category's current item specifics (bypasses the cache)"
                      className="rounded-md px-1.5 py-0.5 text-xs font-medium text-brand-700 underline-offset-2 hover:underline disabled:cursor-not-allowed disabled:text-slate-300 disabled:no-underline"
                    >
                      Refresh
                    </button>
                  </div>
                  <p
                    className={`mt-1 text-[11px] ${
                      aspectGaps.length > 0 ? "text-amber-700" : "text-slate-400"
                    }`}
                  >
                    {aspectsHint}
                  </p>
                  <div className="mt-1">
                    <ItemSpecificsEditor
                      value={form.specifics}
                      aspects={aspects.options}
                      onChange={(next) => update("specifics", next)}
                    />
                  </div>
                </div>

                <CompsPanel productId={detail.product_id} compact />
              </div>
            </>
          ) : null}
        </div>

        <footer className="flex flex-wrap items-center justify-between gap-2 border-t border-slate-200 px-4 py-3">
          <div className="flex flex-wrap items-center gap-2">
            <button
              type="button"
              onClick={() => detail && onEnd(detail)}
              disabled={!detail || !live || busy !== null}
              className="rounded-lg border border-rose-200 px-3 py-2 text-xs font-semibold text-rose-700 hover:bg-rose-50 disabled:cursor-not-allowed disabled:border-slate-200 disabled:text-slate-300 disabled:hover:bg-transparent"
            >
              End listing
            </button>
            <button
              type="button"
              onClick={() => detail && onRefresh(detail)}
              disabled={!detail || !canRefresh || busy !== null}
              title={
                detail?.refresh_pending
                  ? "Finish the interrupted refresh: republish the withdrawn offer"
                  : "Withdraw, optionally reprice, then republish as a new listing (1–3 eBay calls)"
              }
              className="rounded-lg border border-slate-300 px-3 py-2 text-xs font-semibold text-slate-700 hover:bg-slate-50 disabled:cursor-not-allowed disabled:border-slate-200 disabled:text-slate-300 disabled:hover:bg-transparent"
            >
              End &amp; recreate
            </button>
            {canReopen ? (
              <div className="flex flex-wrap items-center gap-2">
                <button
                  type="button"
                  onClick={() => void reopen()}
                  disabled={!detail || busy !== null}
                  title="Back to DRAFT for review: keeps the eBay offer, archives the dead listing id (0 eBay calls)"
                  className="rounded-lg border border-slate-300 px-3 py-2 text-xs font-semibold text-slate-700 hover:bg-slate-50 disabled:cursor-not-allowed disabled:border-slate-200 disabled:text-slate-300 disabled:hover:bg-transparent"
                >
                  {busy === "reopen" ? "Reopening…" : "Reopen to draft"}
                </button>
                <label className="flex items-center gap-1.5 text-[11px] text-slate-600">
                  <input
                    type="checkbox"
                    checked={resetCategory}
                    onChange={(event) => setResetCategory(event.target.checked)}
                    disabled={busy !== null}
                    className="h-3.5 w-3.5 rounded border-slate-300"
                  />
                  Also reset category for AI re-pick
                </label>
              </div>
            ) : null}
          </div>
          <div className="flex items-center gap-2">
            <button
              type="button"
              onClick={() => void sync()}
              disabled={!detail || busy !== null}
              className="rounded-lg border border-slate-300 px-3 py-2 text-xs font-medium text-slate-700 hover:bg-slate-50 disabled:opacity-50"
            >
              {busy === "sync" ? "Refreshing…" : "Sync from eBay"}
            </button>
            <button
              type="button"
              onClick={() => void save()}
              disabled={!detail || busy !== null}
              className="rounded-lg bg-brand-600 px-4 py-2 text-sm font-semibold text-white hover:bg-brand-700 disabled:opacity-50"
            >
              {busy === "save" ? "Saving…" : "Save listing"}
            </button>
          </div>
        </footer>
      </aside>
    </div>
  );
}


