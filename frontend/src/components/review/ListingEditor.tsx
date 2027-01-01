/**
 * The listing form: what the operator edits, and the buttons that change its state.
 *
 * Layout follows the order a reviewer actually works in — "Notes for AI" (the facts the
 * camera misses, read by the model and never published), then title, the long description,
 * then price/condition/postage/taxonomy, then the physical facts (bin, product code), then
 * aspects. Nothing here calls the API directly: the page owns the requests so that "save
 * before approve", the notes save-on-blur and the keyboard shortcuts have a single
 * implementation.
 */

import type {
  AiGeneration,
  CategoryCandidate,
  ProductDetail,
  StatusHistoryEntry,
} from "../../api/types";

import { skuApi } from "../../api/endpoints";

import { CategoryPicker } from "./CategoryPicker";
import { ItemSpecificsEditor } from "./ItemSpecificsEditor";
import { MoneyInput } from "./MoneyInput";
import { VerifiedFacts } from "./VerifiedFacts";
import { CompsPanel } from "../pricing/CompsPanel";
import { MarginPanel } from "../pricing/MarginPanel";
import type { ListingForm } from "./listingForm";
import { adRateFromInput } from "./listingForm";
import {
  TITLE_MAX_CHARS,
  conditionOptionsWithSelection,
  postagePresetHint,
  postagePresetOptionsWithSelection,
  requiredAspectGaps,
} from "./reviewOptions";
import { useCategoryAspects } from "./useCategoryAspects";
import { useConditionOptions } from "./useConditionOptions";
import { usePostagePresets } from "./usePostagePresets";

interface ListingEditorProps {
  product: ProductDetail;
  form: ListingForm;
  fieldErrors: Record<string, string>;
  history: StatusHistoryEntry[];
  generations: AiGeneration[];
  /** Known bins for the Storage bin input's autocomplete (owned by the page). */
  binOptions: string[];
  busy: boolean;
  saving: boolean;
  generating: boolean;
  dirty: boolean;
  /** `false` once the listing is live: the backend refuses a notes edit (409). */
  notesEditable: boolean;
  /** `false` once the listing is live: eBay/Inventory hold the stock figure (409 after). */
  quantityEditable: boolean;
  notesSaving: boolean;
  /** `true` right after a notes-only save succeeded (the subtle "Saved" hint). */
  notesSaved: boolean;
  onFormChange: (patch: Partial<ListingForm>) => void;
  /** Save the notes alone, keeping other unsaved edits in the form. */
  onNotesBlur: () => void;
  onSave: () => void;
  onApprove: () => void;
  onUnapprove: () => void;
  onArchive: () => void;
  /** Ask for confirmation, then hard-delete the draft and free its SKU (DRAFT only). */
  onDelete: () => void;
  onGenerate: (force: boolean) => void;
  /** Re-read the label and re-verify the product facts (`generate?refresh_facts=true`). */
  onRefreshFacts: () => void;
  /** `true` while that refresh is in flight. */
  refreshingFacts: boolean;
  onApplyGeneration: (generationId: number) => void;
  /** Swap to an AI-suggested runner-up category (POST /products/{id}/category). */
  onSelectCandidate: (candidate: CategoryCandidate) => void;
}

const STATUS_TONES: Record<string, string> = {
  DRAFT: "bg-slate-100 text-slate-700",
  APPROVED: "bg-emerald-50 text-emerald-700",
  PUBLISHING: "bg-sky-50 text-sky-700",
  PUBLISH_FAILED: "bg-rose-50 text-rose-700",
  PUBLISHED: "bg-brand-50 text-brand-700",
  SOLD: "bg-violet-50 text-violet-700",
  ENDED: "bg-slate-100 text-slate-500",
  ARCHIVED: "bg-slate-100 text-slate-500",
};

export function ListingEditor({
  product,
  form,
  fieldErrors,
  history,
  generations,
  binOptions,
  busy,
  saving,
  generating,
  dirty,
  notesEditable,
  quantityEditable,
  notesSaving,
  notesSaved,
  onFormChange,
  onNotesBlur,
  onSave,
  onApprove,
  onUnapprove,
  onArchive,
  onDelete,
  onGenerate,
  onRefreshFacts,
  refreshingFacts,
  onApplyGeneration,
  onSelectCandidate,
}: ListingEditorProps) {
  const titleLength = form.title.trim().length;
  const titleTone =
    titleLength > TITLE_MAX_CHARS
      ? "text-rose-600"
      : titleLength > TITLE_MAX_CHARS - 10
        ? "text-amber-600"
        : "text-slate-400";
  // eBay only accepts the grades the picked leaf category publishes; the list is fetched per
  // category (0 calls once cached) and the presets stand in while it is unknown.
  const conditions = useConditionOptions(form.categoryId);
  const conditionOptions = conditionOptionsWithSelection(
    conditions.options,
    form.conditionCode,
  );
  // Parcel classes: one stored document (`ebay.postage_presets`) behind both editors, read from
  // a local row so the dropdown works with no eBay credentials. A blank choice inherits the
  // account's default postage — what every listing did before P3 — and a pinned policy id beats
  // the class, so it is always shown rather than silently winning.
  const presets = usePostagePresets();
  const postageOptions = postagePresetOptionsWithSelection(presets.options, form.postagePreset);
  const selectedPostage = postageOptions.find((option) => option.name === form.postagePreset);
  const postageHint = presets.loading
    ? "Loading the parcel classes from Settings…"
    : (presets.message ?? postagePresetHint(selectedPostage));
  // The aspects eBay publishes for the picked category: required ones are badged and
  // SELECTION_ONLY ones become dropdowns. No cache yet simply means no rules to show — the
  // backend validates the same list at approve time, so this hint is guidance, not the gate.
  const aspects = useCategoryAspects(form.categoryId);
  const aspectGaps = requiredAspectGaps(aspects.options, form.itemSpecifics, {
    brand: form.brand,
    productCode: form.productCode,
  });
  const aspectsHint = aspects.loading
    ? "Loading this category's eBay item specifics…"
    : aspects.message
      ? aspects.message
      : aspects.options.length === 0
        ? "Pick a leaf eBay category to see the item specifics it requires."
        : aspectGaps.length > 0
          ? `eBay requires: ${aspectGaps.join(", ")}.`
          : "Every item specific this category requires is filled in.";

  return (
    <div className="flex flex-col gap-4">
      <div className="flex flex-wrap items-start justify-between gap-2 rounded-xl border border-slate-200 bg-white p-3">
        <div>
          <div className="flex flex-wrap items-center gap-2">
            <span className="text-sm font-semibold text-slate-900">{product.sku_code}</span>
            <span
              className={`rounded-full px-2 py-0.5 text-[11px] font-semibold ${
                STATUS_TONES[product.status] ?? "bg-slate-100 text-slate-600"
              }`}
            >
              {product.status}
            </span>
            {dirty ? (
              <span className="rounded-full bg-amber-50 px-2 py-0.5 text-[11px] font-medium text-amber-700">
                unsaved edits
              </span>
            ) : null}
          </div>
          <p className="mt-1 text-xs text-slate-500">
            {product.active_photo_count} listing photo(s) ·{" "}
            {product.latest_generation
              ? `AI ${product.latest_generation.status.toLowerCase()} · ${product.latest_generation.model}`
              : "no AI generation yet"}
            {product.archived_at
              ? ` · archived ${new Date(product.archived_at).toLocaleString()}`
              : ""}
          </p>
        </div>

        <div className="flex flex-wrap items-center gap-2">
          <button
            type="button"
            onClick={onSave}
            disabled={busy || saving || !dirty}
            className="rounded-lg border border-slate-300 px-3 py-1.5 text-sm font-medium text-slate-700 transition-colors hover:bg-slate-50 disabled:opacity-40"
          >
            {saving ? "Saving…" : "Save draft"}
          </button>
          {product.status === "DRAFT" ? (
            <button
              type="button"
              onClick={onApprove}
              disabled={busy || saving}
              className="rounded-lg bg-emerald-600 px-3 py-1.5 text-sm font-medium text-white transition-colors hover:bg-emerald-700 disabled:opacity-50"
            >
              Approve listing
            </button>
          ) : (
            <button
              type="button"
              onClick={onUnapprove}
              disabled={busy || saving || product.status !== "APPROVED"}
              className="rounded-lg border border-emerald-200 bg-emerald-50 px-3 py-1.5 text-sm font-medium text-emerald-700 transition-colors hover:bg-emerald-100 disabled:opacity-40"
            >
              Send back to review
            </button>
          )}
          <button
            type="button"
            onClick={onArchive}
            disabled={busy || saving || product.status === "ARCHIVED"}
            className="rounded-lg border border-rose-200 px-3 py-1.5 text-sm font-medium text-rose-600 transition-colors hover:bg-rose-50 disabled:opacity-40"
          >
            Archive
          </button>
          {product.status === "DRAFT" ? (
            <button
              type="button"
              onClick={onDelete}
              disabled={busy || saving}
              title="Delete the draft for good and free its SKU"
              className="rounded-lg bg-rose-600 px-3 py-1.5 text-sm font-medium text-white transition-colors hover:bg-rose-700 disabled:opacity-50"
            >
              Delete draft
            </button>
          ) : null}
        </div>
      </div>

      <VerifiedFacts
        facts={product.latest_generation?.resolved_facts}
        onRefreshFacts={onRefreshFacts}
        refreshing={refreshingFacts}
        disabled={busy || generating || saving}
      />

      <section className="rounded-xl border border-slate-200 bg-white p-4">
        <label className="grid gap-1">
          <span className="flex items-baseline justify-between gap-2 text-xs font-medium text-slate-600">
            Notes for AI
            <span className="text-xs font-normal text-emerald-600">
              {notesSaving ? "Saving…" : notesSaved ? "Saved" : ""}
            </span>
          </span>
          <textarea
            value={form.notes}
            disabled={busy}
            readOnly={!notesEditable}
            rows={2}
            placeholder="A flaw on the hem, pit-to-pit 21in, no original box…"
            onChange={(event) => onFormChange({ notes: event.target.value })}
            onBlur={onNotesBlur}
            className={[
              "rounded-lg border px-3 py-2 text-sm text-slate-900 outline-none focus:ring-2",
              notesEditable
                ? "border-slate-300 focus:border-brand-500 focus:ring-brand-100"
                : "border-slate-200 bg-slate-50 text-slate-500",
            ].join(" ")}
          />
          <span className="text-[11px] font-normal text-slate-400">
            {notesEditable
              ? "Facts the camera misses — flaws, measurements, what's included. The AI reads these as true; they are saved on blur and never published."
              : "Locked — notes on a live listing stay as they were when it was published."}
          </span>
        </label>
      </section>

      <section className="rounded-xl border border-slate-200 bg-white p-4">
        <label className="grid gap-1">
          <span className="flex items-baseline justify-between text-xs font-medium text-slate-600">
            Title
            <span className={`text-xs tabular-nums ${titleTone}`}>
              {titleLength} / {TITLE_MAX_CHARS}
            </span>
          </span>
          <input
            type="text"
            value={form.title}
            disabled={busy}
            placeholder="What the buyer searches for"
            onChange={(event) => onFormChange({ title: event.target.value })}
            className={[
              "rounded-lg border px-3 py-2 text-sm text-slate-900 outline-none focus:ring-2",
              fieldErrors.title
                ? "border-rose-300 focus:border-rose-400 focus:ring-rose-100"
                : "border-slate-300 focus:border-brand-500 focus:ring-brand-100",
            ].join(" ")}
          />
          <FieldError message={fieldErrors.title} />
        </label>

        <div className="mt-3 grid gap-1">
          <span className="flex items-baseline justify-between gap-2 text-xs font-medium text-slate-600">
            Description
            <span className="flex flex-wrap items-center gap-2 text-xs text-slate-400">
              {generations.length > 0 ? (
                <select
                  aria-label="Apply an older AI draft"
                  value=""
                  disabled={busy}
                  onChange={(event) => {
                    const value = Number(event.target.value);
                    if (value) onApplyGeneration(value);
                  }}
                  className="rounded-md border border-slate-300 bg-white px-1.5 py-1 text-xs text-slate-600"
                >
                  <option value="">History…</option>
                  {generations.map((generation) => (
                    <option
                      key={generation.id}
                      value={generation.id}
                      disabled={generation.status !== "SUCCESS"}
                    >
                      #{generation.id} · {new Date(generation.created_at).toLocaleString()} ·{" "}
                      {generation.status.toLowerCase()}
                    </option>
                  ))}
                </select>
              ) : null}
              <button
                type="button"
                disabled={busy || generating || product.active_photo_count === 0}
                onClick={() => onGenerate(generations.length > 0)}
                title={
                  product.active_photo_count === 0
                    ? "Add a photo before generating"
                    : "Draft the copy from the product photos"
                }
                className="rounded-md bg-brand-600 px-2 py-1 text-xs font-medium text-white transition-colors hover:bg-brand-700 disabled:opacity-40"
              >
                {generating
                  ? "Generating…"
                  : generations.length > 0
                    ? "Regenerate"
                    : "Generate AI"}
              </button>
            </span>
          </span>
          <textarea
            value={form.description}
            disabled={busy}
            rows={8}
            placeholder="Measurements, features, what's included…"
            onChange={(event) => onFormChange({ description: event.target.value })}
            className={[
              "rounded-lg border px-3 py-2 text-sm leading-relaxed text-slate-900 outline-none focus:ring-2",
              fieldErrors.description
                ? "border-rose-300 focus:border-rose-400 focus:ring-rose-100"
                : "border-slate-300 focus:border-brand-500 focus:ring-brand-100",
            ].join(" ")}
          />
          <FieldError message={fieldErrors.description} />
          <p className="text-[11px] text-slate-400">
            Guardrails remove rep/replica, condition claims and packaging promises. A
            Condition/Flaw section needs a real flaw in Notes for AI; the product code is added
            as the last line automatically.
          </p>
        </div>
      </section>

      <section className="rounded-xl border border-slate-200 bg-white p-4">
        <div className="grid gap-3 sm:grid-cols-2">
          <label className="grid gap-1 text-xs font-medium text-slate-600">
            Price
            <MoneyInput
              value={form.priceCents}
              currency={product.currency}
              disabled={busy}
              invalid={Boolean(fieldErrors.price_cents)}
              onChange={(cents) => onFormChange({ priceCents: cents })}
            />
            <FieldError message={fieldErrors.price_cents} />
          </label>

          <div className="grid gap-1 text-xs font-medium text-slate-600">
            <label htmlFor={`listing-quantity-${product.id}`}>Quantity</label>
            <div className="flex items-stretch gap-2">
              <input
                id={`listing-quantity-${product.id}`}
                type="number"
                min={1}
                step={1}
                value={form.quantity}
                disabled={busy || !quantityEditable}
                onChange={(event) =>
                  onFormChange({
                    quantity: Math.max(1, Math.floor(Number(event.target.value) || 1)),
                  })
                }
                className={[
                  "min-w-0 flex-1 rounded-lg border px-3 py-2 text-sm text-slate-900 outline-none focus:ring-2",
                  fieldErrors.quantity
                    ? "border-rose-300 focus:border-rose-400 focus:ring-rose-100"
                    : "border-slate-300 focus:border-brand-500 focus:ring-brand-100",
                  quantityEditable ? "" : "border-slate-200 bg-slate-50 text-slate-500",
                ].join(" ")}
              />
              <a
                className="inline-flex shrink-0 items-center rounded-lg border border-slate-300 bg-white px-3 py-2 text-xs font-medium text-slate-700 shadow-sm transition-colors hover:border-brand-300 hover:bg-brand-50 hover:text-brand-700"
                href={skuApi.singleLabelUrl(product.sku_code, 20, form.quantity)}
                target="_blank"
                rel="noreferrer"
                title="A PDF with one label per page — one page per unit of quantity"
              >
                Print {form.quantity} label{form.quantity === 1 ? "" : "s"}
              </a>
            </div>
            <span className="text-[11px] font-normal text-slate-400">
              {quantityEditable
                ? "How many you have to sell — eBay lists this as the available quantity. Minimum 1; sold-out (0) is written by Inventory."
                : "Locked — live stock changes on the Inventory tab (one eBay call per edit)."}
            </span>
            <FieldError message={fieldErrors.quantity} />
          </div>

          <label className="grid gap-1 text-xs font-medium text-slate-600">
            Purchase cost <span className="font-normal text-slate-400">(optional)</span>
            <MoneyInput
              value={form.costCents}
              currency={product.currency}
              disabled={busy}
              onChange={(cents) => onFormChange({ costCents: cents })}
            />
            <span className="text-[11px] font-normal text-slate-400">
              For the margin only — never sent to eBay.
            </span>
          </label>

          <label className="grid gap-1 text-xs font-medium text-slate-600">
            Postage cost <span className="font-normal text-slate-400">(optional)</span>
            <MoneyInput
              value={form.postageCostCents}
              currency={product.currency}
              disabled={busy}
              onChange={(cents) => onFormChange({ postageCostCents: cents })}
            />
            <span className="text-[11px] font-normal text-slate-400">
              Blank uses the parcel class&apos;s rate from Settings.
            </span>
          </label>

          <label className="grid gap-1 text-xs font-medium text-slate-600">
            Condition
            <select
              value={form.conditionCode}
              disabled={busy}
              onChange={(event) => onFormChange({ conditionCode: event.target.value })}
              className={[
                "rounded-lg border px-2 py-2 text-sm text-slate-900 outline-none focus:ring-2",
                fieldErrors.condition_code
                  ? "border-rose-300 focus:border-rose-400 focus:ring-rose-100"
                  : "border-slate-300 focus:border-brand-500 focus:ring-brand-100",
              ].join(" ")}
            >
              <option value="">Choose a condition…</option>
              {conditionOptions.map((option) => (
                <option key={option.value} value={option.value}>
                  {option.label}
                </option>
              ))}
            </select>
            {conditions.loading ? (
              <span className="font-normal text-slate-400">
                Loading eBay&apos;s conditions for this category…
              </span>
            ) : conditions.message ? (
              <span className="font-normal text-slate-500">{conditions.message}</span>
            ) : conditions.source === "ebay" ? (
              <span className="font-normal text-slate-400">
                Only the grades this category accepts are listed.
              </span>
            ) : null}
            <FieldError message={fieldErrors.condition_code} />
          </label>

          <div className="grid gap-1 text-xs font-medium text-slate-600">
            <span>Postage</span>
            <select
              aria-label="Postage"
              value={form.postagePreset}
              disabled={busy}
              onChange={(event) => onFormChange({ postagePreset: event.target.value })}
              className={[
                "rounded-lg border px-2 py-2 text-sm text-slate-900 outline-none focus:ring-2",
                fieldErrors.postage_preset
                  ? "border-rose-300 focus:border-rose-400 focus:ring-rose-100"
                  : "border-slate-300 focus:border-brand-500 focus:ring-brand-100",
              ].join(" ")}
            >
              <option value="">Account default postage</option>
              {postageOptions.map((option) => (
                <option key={option.name} value={option.name}>
                  {option.label}
                </option>
              ))}
            </select>
            <span className="text-[11px] font-normal text-slate-400">{postageHint}</span>
            {form.fulfillmentPolicyId ? (
              <span className="flex flex-wrap items-center gap-1 text-[11px] font-normal text-amber-700">
                Pinned to policy{" "}
                <span className="font-mono">{form.fulfillmentPolicyId}</span> — it overrides the
                parcel class.
                <button
                  type="button"
                  disabled={busy}
                  onClick={() => onFormChange({ fulfillmentPolicyId: "" })}
                  className="rounded px-1 font-medium text-brand-700 underline-offset-2 hover:underline disabled:cursor-not-allowed disabled:text-slate-300"
                >
                  Clear pin
                </button>
              </span>
            ) : null}
            <FieldError message={fieldErrors.postage_preset} />
          </div>

          <label className="grid gap-1 text-xs font-medium text-slate-600">
            Promoted Listings ad rate % <span className="font-normal text-slate-400">(optional)</span>
            <input
              type="number"
              min={0}
              max={100}
              step={0.1}
              value={form.adRatePct}
              disabled={busy}
              placeholder="Account default"
              onChange={(event) => onFormChange({ adRatePct: event.target.value })}
              className={[
                "rounded-lg border px-3 py-2 text-sm text-slate-900 outline-none focus:ring-2",
                fieldErrors.ad_rate_pct
                  ? "border-rose-300 focus:border-rose-400 focus:ring-rose-100"
                  : "border-slate-300 focus:border-brand-500 focus:ring-brand-100",
              ].join(" ")}
            />
            <span className="text-[11px] font-normal text-slate-400">
              Blank uses the account default; 0 excludes this item; eBay&apos;s minimum is 2.0%.
              Saved locally (0 eBay calls) — a live ad changes only via Apply on the inventory tab.
            </span>
            <FieldError message={fieldErrors.ad_rate_pct} />
          </label>

          <CategoryPicker
            categoryId={form.categoryId}
            categoryName={form.categoryName}
            categoryPath={form.categoryPath}
            categorySource={product.category_source}
            candidates={product.category_candidates}
            disabled={busy}
            error={fieldErrors.category_id}
            onSelect={({ categoryId, categoryName, categoryPath }) =>
              onFormChange({ categoryId, categoryName, categoryPath })
            }
            onSelectCandidate={onSelectCandidate}
          />

          <label className="grid gap-1 text-xs font-medium text-slate-600">
            Category ID <span className="font-normal text-slate-400">(manual)</span>
            <input
              type="text"
              value={form.categoryId}
              disabled={busy}
              placeholder="15687"
              // A typed id has no cached breadcrumb, so the stored path is dropped rather than
              // left behind describing the previous category.
              onChange={(event) =>
                onFormChange({ categoryId: event.target.value, categoryPath: "" })
              }
              className={[
                "rounded-lg border px-3 py-2 text-sm text-slate-900 outline-none focus:ring-2",
                fieldErrors.category_id
                  ? "border-rose-300 focus:border-rose-400 focus:ring-rose-100"
                  : "border-slate-300 focus:border-brand-500 focus:ring-brand-100",
              ].join(" ")}
            />
          </label>

          <label className="grid gap-1 text-xs font-medium text-slate-600">
            Category name
            <input
              type="text"
              value={form.categoryName}
              disabled={busy}
              placeholder="Men's T-Shirts"
              onChange={(event) => onFormChange({ categoryName: event.target.value })}
              className="rounded-lg border border-slate-300 px-3 py-2 text-sm text-slate-900 outline-none focus:border-brand-500 focus:ring-2 focus:ring-brand-100"
            />
          </label>

          <label className="grid gap-1 text-xs font-medium text-slate-600">
            Brand
            <input
              type="text"
              value={form.brand}
              disabled={busy}
              placeholder="Screen Stars"
              onChange={(event) => onFormChange({ brand: event.target.value })}
              className="rounded-lg border border-slate-300 px-3 py-2 text-sm text-slate-900 outline-none focus:border-brand-500 focus:ring-2 focus:ring-brand-100"
            />
          </label>

          <label className="grid gap-1 text-xs font-medium text-slate-600">
            Product code <span className="font-normal text-slate-400">(optional)</span>
            <input
              type="text"
              value={form.productCode}
              disabled={busy}
              placeholder="774920"
              onChange={(event) => onFormChange({ productCode: event.target.value })}
              className="rounded-lg border border-slate-300 px-3 py-2 text-sm text-slate-900 outline-none focus:border-brand-500 focus:ring-2 focus:ring-brand-100"
            />
          </label>

          <label className="grid gap-1 text-xs font-medium text-slate-600">
            Storage bin <span className="font-normal text-slate-400">(optional)</span>
            <input
              type="text"
              value={form.storageBin}
              list="review-bin-options"
              maxLength={64}
              disabled={busy}
              placeholder="BIN-A3"
              onChange={(event) => onFormChange({ storageBin: event.target.value })}
              onBlur={(event) =>
                onFormChange({ storageBin: event.target.value.trim().toUpperCase() })
              }
              className="rounded-lg border border-slate-300 px-3 py-2 text-sm uppercase text-slate-900 outline-none focus:border-brand-500 focus:ring-2 focus:ring-brand-100"
            />
            <datalist id="review-bin-options">
              {binOptions.map((bin) => (
                <option key={bin} value={bin} />
              ))}
            </datalist>
            <span className="text-[11px] font-normal text-slate-400">
              Never blocks approval — set or clear it whenever the item moves. Local only
              (0 eBay calls).
            </span>
          </label>

          <label className="grid gap-1 text-xs font-medium text-slate-600">
            VAT treatment <span className="font-normal text-slate-400">(Vinted invoices)</span>
            <select
              value={form.vatTreatment}
              disabled={busy}
              onChange={(event) =>
                onFormChange({
                  vatTreatment: event.target.value as ListingForm["vatTreatment"],
                })
              }
              className="rounded-lg border border-slate-300 px-3 py-2 text-sm text-slate-900 outline-none focus:border-brand-500 focus:ring-2 focus:ring-brand-100"
            >
              <option value="">Inherit (catalog rule, then standard)</option>
              <option value="STANDARD">Standard rate (20%)</option>
              <option value="ZERO">Zero-rated (0%)</option>
            </select>
            <span className="text-[11px] font-normal text-slate-400">
              Printed on Vinted invoices only. Editable in any status; an invoice already
              issued keeps the treatment it snapshotted. Local only (0 eBay calls).
            </span>
          </label>

        </div>

        <div className="mt-3">
          <MarginPanel
            priceCents={form.priceCents}
            costCents={form.costCents}
            postageCostCents={form.postageCostCents}
            postagePreset={form.postagePreset}
            currency={product.currency}
            adRatePct={adRateFromInput(form.adRatePct)}
          />
        </div>
      </section>

      <CompsPanel productId={product.id} />

      <section className="rounded-xl border border-slate-200 bg-white p-4">
        <div className="mb-2 flex flex-wrap items-center justify-between gap-2">
          <h3 className="text-sm font-semibold text-slate-900">Item specifics</h3>
          <button
            type="button"
            onClick={aspects.refresh}
            disabled={busy || !aspects.active || aspects.loading}
            title="Ask eBay for this category's current item specifics (bypasses the cache)"
            className="rounded-md px-1.5 py-0.5 text-xs font-medium text-brand-700 underline-offset-2 hover:underline disabled:cursor-not-allowed disabled:text-slate-300 disabled:no-underline"
          >
            Refresh
          </button>
        </div>
        <p
          className={`mb-2 text-xs ${
            aspectGaps.length > 0 ? "text-amber-700" : "text-slate-500"
          }`}
        >
          {aspectsHint}
        </p>
        <ItemSpecificsEditor
          value={form.itemSpecifics}
          aspects={aspects.options}
          disabled={busy}
          error={fieldErrors.item_specifics}
          onChange={(next) => onFormChange({ itemSpecifics: next })}
        />
      </section>

      <section className="rounded-xl border border-slate-200 bg-white p-4">
        <h3 className="mb-2 text-sm font-semibold text-slate-900">Status history</h3>
        {history.length === 0 ? (
          <p className="text-xs text-slate-400">
            No transitions yet — approving this draft writes the first row.
          </p>
        ) : (
          <ol className="space-y-1 text-xs text-slate-600">
            {history
              .slice()
              .reverse()
              .map((entry) => (
                <li key={entry.id} className="flex flex-wrap items-center gap-1.5">
                  <span className="tabular-nums text-slate-400">
                    {new Date(entry.created_at).toLocaleString()}
                  </span>
                  <span className="font-medium">
                    {entry.from_status ?? "—"} → {entry.to_status}
                  </span>
                  <span className="rounded bg-slate-100 px-1.5 py-0.5 text-[10px] font-medium uppercase text-slate-500">
                    {entry.actor}
                  </span>
                  {entry.reason ? <span className="text-slate-400">{entry.reason}</span> : null}
                </li>
              ))}
          </ol>
        )}
      </section>
    </div>
  );
}

function FieldError({ message }: { message?: string }) {
  if (!message) return null;
  return <p className="text-xs text-rose-600">{message}</p>;
}

