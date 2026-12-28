/**
 * The draft editor for one `vinted_listings` row (Stage 2A).
 *
 * Everything here except the two write buttons is a **local** read (`GET /vinted/listings/{id}`,
 * the cached taxonomy reads) or a **local** write (`PATCH`). The one button that talks to Dotb
 * is "Prepare Dotb draft" (`POST /vinted/listings/{id}/push`): one `POST /items` (or
 * `PATCH /items/{id}` after that) plus one photo upload per photo Dotb does not have yet. It
 * never schedules and never publishes — the item comes back as a Dotb **pending** item with
 * `vinted_id: null`. Scheduling/publishing is Stage 2B and stays gated behind
 * `VINTED_DIRECT_PUBLISH_ENABLED`, which this build only reports in a muted footer note.
 *
 * Refusals are shown in the operator's language: `VINTED_ITEM_INVALID` (422) rings the input
 * named by `details.field`, `VINTED_PHOTO_REJECTED` (422) marks the photo named by
 * `details.photo_id`, and `VINTED_SELLING_ACCOUNT_MISSING` / `VINTED_WRITE_DISABLED` (409)
 * say which switch has to move before a push can succeed.
 */

import { useCallback, useEffect, useMemo, useState } from "react";

import { productApi, vintedApi } from "../../api/endpoints";
import type {
  VintedCatalog,
  VintedCatalogOptionsResponse,
  VintedColor,
  VintedItemAttribute,
  VintedListing,
  VintedListingUpdatePayload,
  VintedParcelInput,
} from "../../api/types";
import { MoneyInput } from "../review/MoneyInput";
import { emptyToNull } from "../review/reviewOptions";
import {
  describeListingFailure,
  invalidFieldClass,
  rejectedPhotoId,
  type ListingFailure,
} from "./listingErrors";
import { listingStatusHint, listingStatusLabel, listingStatusTone } from "./listingStyles";

interface ListingDraftEditorProps {
  listingId: number;
  /** `VINTED_DIRECT_PUBLISH_ENABLED` as the API reports it (footer note only). */
  directPublishEnabled: boolean;
  onClose: () => void;
  /** Refresh the list after a save, a push, a photo upload or a delete. */
  onChanged: () => void;
}

/** Vinted refuses a third colour id, so the picker stops at two. */
const MAX_COLOR_IDS = 2;

interface CatalogChoice {
  id: number;
  label: string;
  selectable: boolean;
}

/** Depth-first flatten of the nested catalog tree into `<select>` options. */
function flattenCatalogs(
  nodes: VintedCatalog[],
  depth = 0,
  out: CatalogChoice[] = [],
): CatalogChoice[] {
  for (const node of nodes) {
    const children = node.children ?? [];
    out.push({
      id: node.id,
      label: `${"— ".repeat(depth)}${node.title ?? `#${node.id}`}`,
      selectable: children.length === 0,
    });
    if (children.length > 0) flattenCatalogs(children, depth + 1, out);
  }
  return out;
}

function textOf(value: string | null | undefined): string {
  return value ?? "";
}

function numberOrNull(raw: string): number | null {
  const trimmed = raw.trim();
  if (trimmed === "") return null;
  const parsed = Number(trimmed);
  return Number.isFinite(parsed) ? parsed : null;
}

/** What `VINTED_ITEM_INVALID` / the 409 refusals mean for the operator, in one sentence. */
function failureHint(failure: ListingFailure): string | null {
  switch (failure.code) {
    case "VINTED_SELLING_ACCOUNT_MISSING":
      return "Lock a selling account in Settings → Vinted selling account (0 Dotb calls), then push again.";
    case "VINTED_WRITE_DISABLED":
      return "VINTED_WRITE_ENABLED is false in the backend environment, so every Dotb write is refused before a call is made.";
    case "VINTED_ITEM_INVALID":
      return failure.field
        ? `Fix the highlighted field (${failure.field}) and save before pushing again.`
        : null;
    case "VINTED_PHOTO_REJECTED":
      return "Dotb accepts JPEG, PNG or WebP photos of at most 8 MB. Re-crop the photo in the product gallery, then push again.";
    case "VINTED_ITEM_NOT_EDITABLE":
      return "This item already has a Vinted draft or is live, so Dotb has no way to change its photos.";
    case "VINTED_API_ERROR":
      return "Dotb answered the call with an error — the message above is Dotb's own.";
    case "DOTB_NOT_CONFIGURED":
    case "DOTB_AUTH_FAILED":
      return "The Dotb API token is missing or refused; check DOTB_API_TOKEN and restart the API.";
    default:
      return null;
  }
}

export function ListingDraftEditor({
  listingId,
  directPublishEnabled,
  onClose,
  onChanged,
}: ListingDraftEditorProps) {
  const [listing, setListing] = useState<VintedListing | null>(null);
  const [loading, setLoading] = useState(true);
  const [loadError, setLoadError] = useState<string | null>(null);
  const [reloadToken, setReloadToken] = useState(0);

  // The editable draft (local fields only — every one of these is a SQLite write).
  const [title, setTitle] = useState("");
  const [description, setDescription] = useState("");
  const [priceCents, setPriceCents] = useState<number | null>(null);
  const [skuCode, setSkuCode] = useState("");
  const [location, setLocation] = useState("");
  const [purchaseCents, setPurchaseCents] = useState<number | null>(null);
  const [catalogId, setCatalogId] = useState("");
  const [brandId, setBrandId] = useState("");
  const [brandText, setBrandText] = useState("");
  const [statusId, setStatusId] = useState("");
  const [sizeId, setSizeId] = useState("");
  const [packageSizeId, setPackageSizeId] = useState("");
  const [colorIds, setColorIds] = useState<number[]>([]);
  const [attributes, setAttributes] = useState<Record<string, number[]>>({});
  const [parcelHeight, setParcelHeight] = useState("");
  const [parcelLength, setParcelLength] = useState("");
  const [parcelWidth, setParcelWidth] = useState("");
  const [parcelWeight, setParcelWeight] = useState("");

  // The cached taxonomy reads (1 hour TTL server-side).
  const [catalogs, setCatalogs] = useState<VintedCatalog[] | null>(null);
  const [options, setOptions] = useState<VintedCatalogOptionsResponse | null>(null);
  const [colors, setColors] = useState<VintedColor[] | null>(null);
  const [taxonomyError, setTaxonomyError] = useState<string | null>(null);
  const [brandQuery, setBrandQuery] = useState("");
  const [brandResults, setBrandResults] = useState<{ id: number; title: string | null }[] | null>(
    null,
  );
  const [brandLoading, setBrandLoading] = useState(false);

  // Actions.
  const [busy, setBusy] = useState<"save" | "push" | "photos" | "preview" | "delete" | null>(null);
  const [failure, setFailure] = useState<ListingFailure | null>(null);
  const [message, setMessage] = useState<string | null>(null);
  const [payloadText, setPayloadText] = useState<string | null>(null);

  const hydrate = useCallback((row: VintedListing) => {
    setTitle(textOf(row.title));
    setDescription(textOf(row.description));
    setPriceCents(row.price_cents ?? null);
    setSkuCode(textOf(row.sku_code));
    setLocation(textOf(row.location));
    setPurchaseCents(row.purchase_price_cents ?? null);
    setCatalogId(row.catalog_id ? String(row.catalog_id) : "");
    setBrandId(row.brand_id ? String(row.brand_id) : "");
    setBrandText(textOf(row.brand_text));
    setStatusId(row.status_id ? String(row.status_id) : "");
    setSizeId(row.size_id ? String(row.size_id) : "");
    setPackageSizeId(row.package_size_id ? String(row.package_size_id) : "");
    setColorIds(row.color_ids ?? []);
    const picked: Record<string, number[]> = {};
    for (const attribute of row.item_attributes ?? []) {
      if (attribute.code && attribute.ids?.length) picked[attribute.code] = [...attribute.ids];
    }
    setAttributes(picked);
    const dimensions = row.parcel?.dimensions ?? {};
    setParcelHeight(dimensions.height != null ? String(dimensions.height) : "");
    setParcelLength(dimensions.length != null ? String(dimensions.length) : "");
    setParcelWidth(dimensions.width != null ? String(dimensions.width) : "");
    setParcelWeight(row.parcel?.weight != null ? String(row.parcel.weight) : "");
  }, []);

  useEffect(() => {
    const controller = new AbortController();
    let active = true;
    setLoading(true);
    vintedApi
      .listing(listingId, controller.signal)
      .then((row) => {
        if (!active) return;
        setListing(row);
        hydrate(row);
        setLoadError(null);
        setFailure(null);
        setMessage(null);
        setPayloadText(null);
      })
      .catch((error: unknown) => {
        if (!active) return;
        if (error instanceof DOMException && error.name === "AbortError") return;
        setLoadError(describeListingFailure(error).text);
      })
      .finally(() => {
        if (active) setLoading(false);
      });
    return () => {
      active = false;
      controller.abort();
    };
  }, [listingId, hydrate, reloadToken]);


  // The catalog tree and the colour list: both cached one hour by the API.
  useEffect(() => {
    const controller = new AbortController();
    let active = true;
    vintedApi
      .taxonomyCatalogs(undefined, controller.signal)
      .then((response) => {
        if (active) setCatalogs(response.items);
      })
      .catch((error: unknown) => {
        if (!active) return;
        if (error instanceof DOMException && error.name === "AbortError") return;
        setTaxonomyError(describeListingFailure(error).text);
      });
    vintedApi
      .taxonomyColors(undefined, controller.signal)
      .then((response) => {
        if (active) setColors(response.items);
      })
      .catch((error: unknown) => {
        if (!active) return;
        if (error instanceof DOMException && error.name === "AbortError") return;
        setTaxonomyError(describeListingFailure(error).text);
      });
    return () => {
      active = false;
      controller.abort();
    };
  }, []);

  // Conditions, sizes, package sizes and attributes depend on the picked catalog.
  const catalogIdNumber = numberOrNull(catalogId);
  useEffect(() => {
    if (catalogIdNumber === null || catalogIdNumber <= 0) {
      setOptions(null);
      return;
    }
    const controller = new AbortController();
    let active = true;
    vintedApi
      .catalogOptions(catalogIdNumber, undefined, controller.signal)
      .then((response) => {
        if (active) setOptions(response);
      })
      .catch((error: unknown) => {
        if (!active) return;
        if (error instanceof DOMException && error.name === "AbortError") return;
        setOptions(null);
        setTaxonomyError(describeListingFailure(error).text);
      });
    return () => {
      active = false;
      controller.abort();
    };
  }, [catalogIdNumber]);

  // Brand search is a Dotb call (cached per query), so it only runs on a typed query.
  useEffect(() => {
    const query = brandQuery.trim();
    if (query.length < 2) {
      setBrandResults(null);
      return;
    }
    let active = true;
    const timer = window.setTimeout(() => {
      setBrandLoading(true);
      vintedApi
        .taxonomyBrands(query)
        .then((response) => {
          if (active) setBrandResults(response.items);
        })
        .catch((error: unknown) => {
          if (!active) return;
          setBrandResults([]);
          setTaxonomyError(describeListingFailure(error).text);
        })
        .finally(() => {
          if (active) setBrandLoading(false);
        });
    }, 350);
    return () => {
      active = false;
      window.clearTimeout(timer);
    };
  }, [brandQuery]);

  const catalogChoices = useMemo(() => flattenCatalogs(catalogs ?? []), [catalogs]);
  const catalogMissing =
    catalogIdNumber !== null && !catalogChoices.some((choice) => choice.id === catalogIdNumber);


  const buildPayload = (): VintedListingUpdatePayload => {
    const dimensions: Record<string, number> = {};
    for (const [key, raw] of [
      ["height", parcelHeight],
      ["length", parcelLength],
      ["width", parcelWidth],
    ] as const) {
      const value = numberOrNull(raw);
      if (value !== null) dimensions[key] = value;
    }
    const weight = numberOrNull(parcelWeight);
    const parcel: VintedParcelInput | null =
      Object.keys(dimensions).length === 0 && weight === null
        ? null
        : { dimensions, weight: weight ?? 0 };
    const itemAttributes: VintedItemAttribute[] = Object.entries(attributes)
      .filter(([, ids]) => ids.length > 0)
      .map(([code, ids]) => ({ code, ids }));
    return {
      sku_code: emptyToNull(skuCode),
      title: emptyToNull(title),
      description: emptyToNull(description),
      price_cents: priceCents,
      catalog_id: catalogIdNumber,
      brand_id: numberOrNull(brandId),
      brand_text: emptyToNull(brandText),
      status_id: numberOrNull(statusId),
      size_id: numberOrNull(sizeId),
      package_size_id: numberOrNull(packageSizeId),
      color_ids: colorIds,
      item_attributes: itemAttributes,
      parcel,
      location: emptyToNull(location),
      purchase_price_cents: purchaseCents,
    };
  };

  /** Re-read the row without touching the form (the API commits `attempts` / `last_error`). */
  const refreshRow = useCallback(async () => {
    try {
      const row = await vintedApi.listing(listingId);
      setListing(row);
    } catch {
      /* the banner already carries the failure that made us refresh */
    }
  }, [listingId]);

  const save = async () => {
    if (!listing) return;
    setBusy("save");
    setFailure(null);
    setMessage(null);
    try {
      const row = await vintedApi.updateListing(listing.id, buildPayload());
      setListing(row);
      hydrate(row);
      onChanged();
      setMessage("Draft saved locally — 0 Dotb calls.");
    } catch (error) {
      setFailure(describeListingFailure(error));
    } finally {
      setBusy(null);
    }
  };

  const push = async () => {
    if (!listing) return;
    setBusy("push");
    setFailure(null);
    setMessage(null);
    try {
      // 0 Dotb calls: land whatever is on screen first so the push never sends a stale draft.
      await vintedApi.updateListing(listing.id, buildPayload());
      const result = await vintedApi.pushListing(listing.id);
      setListing(result.listing);
      hydrate(result.listing);
      onChanged();
      setMessage(
        `${result.created ? "Created" : "Updated"} the Dotb draft ${
          result.dotb_item_id ?? "(no id returned)"
        } — ${result.photos_uploaded}/${result.photos_total} photo(s) uploaded in ${
          result.dotb_calls
        } Dotb call(s). It is a Dotb pending item: nothing is scheduled or live.`,
      );
    } catch (error) {
      setFailure(describeListingFailure(error));
      await refreshRow();
      onChanged();
    } finally {
      setBusy(null);
    }
  };

  const uploadPhotos = async () => {
    if (!listing) return;
    setBusy("photos");
    setFailure(null);
    setMessage(null);
    try {
      const result = await vintedApi.uploadListingPhotos(listing.id);
      setListing(result.listing);
      hydrate(result.listing);
      onChanged();
      setMessage(
        `${result.photos_uploaded}/${result.photos_total} photo(s) uploaded in ${result.dotb_calls} Dotb call(s).`,
      );
    } catch (error) {
      setFailure(describeListingFailure(error));
      await refreshRow();
      onChanged();
    } finally {
      setBusy(null);
    }
  };

  const previewPayload = async () => {
    setBusy("preview");
    setFailure(null);
    setMessage(null);
    try {
      const response = await vintedApi.listingPayload(listingId);
      setPayloadText(JSON.stringify(response.payload, null, 2));
    } catch (error) {
      setFailure(describeListingFailure(error));
    } finally {
      setBusy(null);
    }
  };

  const remove = async () => {
    if (!listing) return;
    const warning = listing.dotb_item_id
      ? `This also deletes the Dotb pending item ${listing.dotb_item_id} (1 Dotb call).`
      : "Nothing was ever sent to Dotb, so no Dotb call is made.";
    if (!window.confirm(`Delete Vinted draft #${listing.id}? ${warning}`)) return;
    setBusy("delete");
    setFailure(null);
    setMessage(null);
    try {
      await vintedApi.deleteListing(listing.id);
      onChanged();
      onClose();
    } catch (error) {
      setFailure(describeListingFailure(error));
      await refreshRow();
    } finally {
      setBusy(null);
    }
  };

  const editable = listing?.editable ?? false;
  const currency = listing?.currency ?? "GBP";
  const rejectedId = failure ? rejectedPhotoId(failure) : null;
  const hint = failure ? failureHint(failure) : null;
  const inputClass =
    "w-full rounded-lg border border-slate-300 bg-white px-3 py-2 text-sm text-slate-900 focus:border-brand-500 focus:outline-none";
  const labelClass = "text-[11px] font-semibold uppercase tracking-wide text-slate-500";

  if (loading && listing === null) {
    return (
      <div className="fixed inset-0 z-40 flex items-center justify-center bg-slate-900/40 p-4">
        <p className="rounded-xl bg-white px-4 py-3 text-xs text-slate-600 shadow-xl">
          Loading Vinted draft #{listingId}…
        </p>
      </div>
    );
  }

  if (listing === null) {
    return (
      <div className="fixed inset-0 z-40 flex items-center justify-center bg-slate-900/40 p-4">
        <div className="w-full max-w-md rounded-xl bg-white p-5 shadow-xl">
          <h2 className="text-sm font-semibold text-slate-900">
            Vinted draft #{listingId} could not be loaded
          </h2>
          <p className="mt-2 text-xs text-rose-700">{loadError ?? "Request failed"}</p>
          <div className="mt-4 flex justify-end gap-2">
            <button
              type="button"
              onClick={() => setReloadToken((token) => token + 1)}
              className="rounded-lg border border-slate-300 bg-white px-3 py-1.5 text-xs font-semibold text-slate-700 hover:bg-slate-50"
            >
              Retry
            </button>
            <button
              type="button"
              onClick={onClose}
              className="rounded-lg bg-slate-800 px-3 py-1.5 text-xs font-semibold text-white hover:bg-slate-900"
            >
              Close
            </button>
          </div>
        </div>
      </div>
    );
  }

  const pendingPhotos = listing.photos.filter((photo) => !photo.uploaded).length;

  return (
    <div
      className="fixed inset-0 z-40 flex items-start justify-center overflow-y-auto bg-slate-900/40 p-4"
      role="dialog"
      aria-modal="true"
      aria-labelledby="vinted-draft-title"
    >
      <div className="my-4 w-full max-w-3xl rounded-xl bg-white shadow-xl">
        <div className="flex flex-wrap items-start justify-between gap-2 border-b border-slate-200 p-4">
          <div>
            <h2 id="vinted-draft-title" className="text-base font-semibold text-slate-900">
              Vinted draft #{listing.id}
              {listing.sku_code ? (
                <span className="ml-2 font-mono text-xs text-slate-500">{listing.sku_code}</span>
              ) : null}
            </h2>
            <div className="mt-1 flex flex-wrap items-center gap-2 text-[11px] text-slate-500">
              <span
                className={`rounded-full px-2 py-0.5 text-[11px] font-semibold ${listingStatusTone(
                  listing.status,
                )}`}
                title={listingStatusHint(listing.status)}
              >
                {listingStatusLabel(listing.status)}
              </span>
              <span>
                product #{listing.product_id ?? "—"} · source {listing.source} · attempts{" "}
                {listing.attempts}
              </span>
              {listing.dotb_item_id ? (
                <span className="font-mono">Dotb item {listing.dotb_item_id}</span>
              ) : (
                <span>no Dotb item yet</span>
              )}
              {listing.vinted_id ? (
                <span className="font-mono">Vinted {listing.vinted_id}</span>
              ) : null}
            </div>
          </div>
          <button
            type="button"
            onClick={onClose}
            disabled={busy !== null}
            className="rounded-lg border border-slate-300 bg-white px-3 py-1 text-xs font-semibold text-slate-700 hover:bg-slate-50 disabled:opacity-50"
          >
            Close
          </button>
        </div>

        {!editable ? (
          <p className="mx-4 mt-3 rounded-lg border border-amber-200 bg-amber-50 px-3 py-2 text-xs text-amber-800">
            {listingStatusHint(listing.status)} — this row is read-only here: Dotb has no
            photo-delete route and an item past the pending stage cannot be edited (409
            VINTED_ITEM_NOT_EDITABLE). Delete it and create a new draft to change its photos.
          </p>
        ) : null}

        {listing.last_error ? (
          <p className="mx-4 mt-3 rounded-lg border border-rose-200 bg-rose-50 px-3 py-2 text-xs text-rose-700">
            <span className="font-semibold">Last error on this row:</span> {listing.last_error}
          </p>
        ) : null}

        {failure ? (
          <div className="mx-4 mt-3 rounded-lg border border-rose-200 bg-rose-50 px-3 py-2 text-xs text-rose-700">
            <div className="flex flex-wrap items-center gap-2">
              <span className="font-semibold">
                {failure.status ? `${failure.status} · ` : ""}
                {failure.code ?? "failure"}
              </span>
              <span>{failure.text}</span>
            </div>
            {hint ? <p className="mt-1 text-rose-600">{hint}</p> : null}
          </div>
        ) : null}

        {message ? (
          <p className="mx-4 mt-3 rounded-lg bg-emerald-50 px-3 py-2 text-xs text-emerald-700">
            {message}
          </p>
        ) : null}


        <div className="grid gap-4 p-4">
          <section className="grid gap-3">
            <h3 className="text-sm font-semibold text-slate-800">The draft</h3>
            <label className="grid gap-1">
              <span className={labelClass}>Title (Dotb: 5–100 chars, title case)</span>
              <input
                type="text"
                value={title}
                onChange={(event) => setTitle(event.target.value)}
                disabled={!editable}
                aria-invalid={failure?.field === "title"}
                className={`${inputClass}${invalidFieldClass(failure, "title")}`}
              />
            </label>
            <label className="grid gap-1">
              <span className={labelClass}>Description (Dotb: 5–2000 chars)</span>
              <textarea
                value={description}
                onChange={(event) => setDescription(event.target.value)}
                disabled={!editable}
                rows={6}
                aria-invalid={failure?.field === "description"}
                className={`${inputClass}${invalidFieldClass(failure, "description")}`}
              />
            </label>
            <div className="grid gap-3 sm:grid-cols-2">
              <label className="grid gap-1">
                <span className={labelClass}>Price</span>
                <MoneyInput
                  value={priceCents}
                  currency={currency}
                  onChange={setPriceCents}
                  disabled={!editable}
                  invalid={failure?.field === "price"}
                />
              </label>
              <label className="grid gap-1">
                <span className={labelClass}>SKU (sent as the item&apos;s sku)</span>
                <input
                  type="text"
                  value={skuCode}
                  onChange={(event) => setSkuCode(event.target.value)}
                  disabled={!editable}
                  className={inputClass}
                />
              </label>
              <label className="grid gap-1">
                <span className={labelClass}>Location (optional)</span>
                <input
                  type="text"
                  value={location}
                  onChange={(event) => setLocation(event.target.value)}
                  disabled={!editable}
                  className={inputClass}
                />
              </label>
              <label className="grid gap-1">
                <span className={labelClass}>Purchase price (for the margin, never sent)</span>
                <MoneyInput
                  value={purchaseCents}
                  currency={currency}
                  onChange={setPurchaseCents}
                  disabled={!editable}
                />
              </label>
            </div>
            <p className="text-[11px] text-slate-400">
              Every field here is saved to SQLite only (0 Dotb calls). Nothing reaches Vinted until
              “Prepare Dotb draft”, and even that stops at a Dotb pending item.
            </p>
          </section>

          <section className="grid gap-2 border-t border-slate-100 pt-3">
            <h3 className="text-sm font-semibold text-slate-800">
              Photos ({listing.photos.length} · {listing.photos_synced} synced to Dotb)
            </h3>
            {listing.photos.length === 0 ? (
              <p className="rounded-lg bg-amber-50 px-3 py-2 text-[11px] text-amber-800">
                The product has no active photos, so the Dotb draft would be created without any.
                Add photos to the product first.
              </p>
            ) : (
              <ul className="flex flex-wrap gap-2">
                {listing.photos.map((photo) => (
                  <li
                    key={photo.photo_id}
                    className={`w-24 overflow-hidden rounded-lg border ${
                      rejectedId === photo.photo_id
                        ? "border-rose-400 ring-2 ring-rose-200"
                        : "border-slate-200"
                    }`}
                    title={`${photo.filename}${
                      photo.missing_on_disk ? " — missing from disk" : ""
                    }`}
                  >
                    <span className="block h-24 w-full bg-slate-100">
                      {photo.missing_on_disk ? (
                        <span className="grid h-full w-full place-items-center text-[10px] text-slate-400">
                          missing file
                        </span>
                      ) : (
                        <img
                          src={productApi.photoUrlById(photo.photo_id, "thumb")}
                          alt={photo.filename}
                          loading="lazy"
                          className="h-full w-full object-cover"
                        />
                      )}
                    </span>
                    <span
                      className={`block px-1 py-0.5 text-[10px] font-semibold ${
                        photo.uploaded
                          ? "bg-emerald-50 text-emerald-700"
                          : "bg-slate-50 text-slate-500"
                      }`}
                    >
                      {photo.uploaded ? "on Dotb" : "not uploaded"}
                    </span>
                  </li>
                ))}
              </ul>
            )}
            <p className="text-[11px] text-slate-400">
              Dotb accepts JPEG, PNG or WebP up to 8 MB each. The photo set there is append-only:
              change photos on the product and re-sync.
            </p>
          </section>


          <section className="grid gap-3 border-t border-slate-100 pt-3">
            <h3 className="text-sm font-semibold text-slate-800">Vinted taxonomy</h3>
            {taxonomyError ? (
              <p className="rounded-lg bg-amber-50 px-3 py-2 text-[11px] text-amber-800">
                {taxonomyError}
              </p>
            ) : null}

            <label className="grid gap-1">
              <span className={labelClass}>Catalog (category)</span>
              <select
                value={catalogId}
                onChange={(event) => {
                  setCatalogId(event.target.value);
                  setStatusId("");
                  setSizeId("");
                  setPackageSizeId("");
                }}
                disabled={!editable}
                aria-invalid={failure?.field === "catalog_id"}
                className={`${inputClass}${invalidFieldClass(failure, "catalog_id")}`}
              >
                <option value="">
                  {catalogs === null ? "Loading the catalog tree…" : "— pick a catalog —"}
                </option>
                {catalogMissing && catalogIdNumber !== null ? (
                  <option value={catalogId}>#{catalogIdNumber} (not in the loaded tree)</option>
                ) : null}
                {catalogChoices.map((choice) => (
                  <option key={choice.id} value={String(choice.id)} disabled={!choice.selectable}>
                    {choice.label}
                    {choice.selectable ? "" : " (category — pick a sub-category)"}
                  </option>
                ))}
              </select>
              <span className="text-[11px] text-slate-400">
                The cached `GET /catalogs` tree (one hour). Conditions, sizes, package sizes and
                attributes below come from the picked catalog.
              </span>
            </label>

            <div className="grid gap-3 sm:grid-cols-3">
              <ChoiceSelect
                label="Condition"
                value={statusId}
                onChange={setStatusId}
                options={options?.conditions ?? []}
                disabled={!editable}
                hint={
                  options === null
                    ? "Pick a catalog first"
                    : options.conditions.length === 0
                      ? "This catalog lists no conditions"
                      : undefined
                }
              />
              <ChoiceSelect
                label="Size"
                value={sizeId}
                onChange={setSizeId}
                options={options?.sizes ?? []}
                disabled={!editable}
                hint={
                  options === null
                    ? "Pick a catalog first"
                    : options.sizes.length === 0
                      ? "This catalog is one-size"
                      : undefined
                }
              />
              <ChoiceSelect
                label="Package size"
                value={packageSizeId}
                onChange={setPackageSizeId}
                options={options?.package_sizes ?? []}
                disabled={!editable}
                hint={
                  options === null
                    ? "Pick a catalog first"
                    : options.package_sizes.length === 0
                      ? "No package sizes for this catalog"
                      : undefined
                }
              />
            </div>

            <div className="grid gap-1">
              <span className={labelClass}>Brand</span>
              <div className="flex flex-wrap items-center gap-2">
                {brandId ? (
                  <span className="inline-flex items-center gap-1 rounded-full bg-brand-50 px-2 py-0.5 text-[11px] font-semibold text-brand-700">
                    {brandText || `brand #${brandId}`}
                    <button
                      type="button"
                      onClick={() => setBrandId("")}
                      disabled={!editable}
                      title="Clear the picked brand id"
                      className="text-brand-500 hover:text-brand-700 disabled:opacity-50"
                    >
                      ×
                    </button>
                  </span>
                ) : (
                  <span className="text-[11px] text-slate-400">no brand id picked</span>
                )}
                <input
                  type="search"
                  value={brandQuery}
                  onChange={(event) => setBrandQuery(event.target.value)}
                  disabled={!editable}
                  placeholder="Search Vinted brands (a Dotb call, cached one hour)"
                  className="min-w-56 flex-1 rounded-lg border border-slate-300 bg-white px-3 py-1.5 text-xs text-slate-800 focus:border-brand-500 focus:outline-none"
                />
              </div>
              {brandLoading ? (
                <span className="text-[11px] text-slate-400">Searching brands…</span>
              ) : null}
              {brandResults !== null && brandResults.length === 0 ? (
                <span className="text-[11px] text-slate-400">
                  No Vinted brand matches — type the brand text below instead.
                </span>
              ) : null}
              {brandResults !== null && brandResults.length > 0 ? (
                <ul className="max-h-32 overflow-y-auto rounded-lg border border-slate-200">
                  {brandResults.map((brand) => (
                    <li key={brand.id}>
                      <button
                        type="button"
                        onClick={() => {
                          setBrandId(String(brand.id));
                          setBrandText(brand.title ?? "");
                          setBrandQuery("");
                          setBrandResults(null);
                        }}
                        className="w-full px-2 py-1 text-left text-xs text-slate-700 hover:bg-slate-50"
                      >
                        {brand.title ?? `#${brand.id}`}
                      </button>
                    </li>
                  ))}
                </ul>
              ) : null}
              <input
                type="text"
                value={brandText}
                onChange={(event) => setBrandText(event.target.value)}
                disabled={!editable}
                placeholder="Brand text (free text, sent alongside the brand id)"
                className="rounded-lg border border-slate-300 bg-white px-3 py-1.5 text-xs text-slate-800 focus:border-brand-500 focus:outline-none"
              />
            </div>

            <div className="grid gap-1">
              <span className={labelClass}>
                Colours ({colorIds.length}/{MAX_COLOR_IDS} — Dotb refuses a third)
              </span>
              {colors === null ? (
                <span className="text-[11px] text-slate-400">Loading the colour list…</span>
              ) : (
                <div className="flex max-h-32 flex-wrap gap-1 overflow-y-auto">
                  {colors.map((color) => {
                    const active = colorIds.includes(color.id);
                    return (
                      <button
                        key={color.id}
                        type="button"
                        disabled={!editable || (!active && colorIds.length >= MAX_COLOR_IDS)}
                        onClick={() =>
                          setColorIds(
                            active
                              ? colorIds.filter((id) => id !== color.id)
                              : [...colorIds, color.id],
                          )
                        }
                        className={`inline-flex items-center gap-1 rounded-full border px-2 py-0.5 text-[11px] font-medium disabled:opacity-40 ${
                          active
                            ? "border-brand-400 bg-brand-50 text-brand-700"
                            : "border-slate-200 bg-white text-slate-600 hover:bg-slate-50"
                        }`}
                      >
                        {color.hex ? (
                          <span
                            className="h-2 w-2 rounded-full border border-slate-200"
                            style={{ backgroundColor: color.hex }}
                          />
                        ) : null}
                        {color.title ?? `#${color.id}`}
                      </button>
                    );
                  })}
                </div>
              )}
            </div>

            {options && options.item_attributes.length > 0 ? (
              <div className="grid gap-2">
                <span className={labelClass}>Attributes</span>
                <div className="grid gap-2 sm:grid-cols-2">
                  {options.item_attributes.map((attribute) => (
                    <label key={attribute.code} className="grid gap-1">
                      <span className="text-[11px] text-slate-500">
                        {attribute.title ?? attribute.code}
                      </span>
                      <select
                        multiple
                        size={Math.min(4, Math.max(2, attribute.options.length))}
                        value={(attributes[attribute.code] ?? []).map(String)}
                        disabled={!editable}
                        onChange={(event) => {
                          const ids = Array.from(event.target.selectedOptions)
                            .map((option) => Number(option.value))
                            .filter((id) => Number.isFinite(id) && id > 0);
                          setAttributes((current) => ({ ...current, [attribute.code]: ids }));
                        }}
                        className="w-full rounded-lg border border-slate-300 bg-white px-2 py-1 text-xs text-slate-800 focus:border-brand-500 focus:outline-none"
                      >
                        {attribute.options.map((option) => (
                          <option key={option.id} value={String(option.id)}>
                            {option.title ?? `#${option.id}`}
                          </option>
                        ))}
                      </select>
                    </label>
                  ))}
                </div>
                <span className="text-[11px] text-slate-400">
                  Ctrl/Cmd-click to pick more than one value; an attribute with nothing picked is
                  dropped from the payload.
                </span>
              </div>
            ) : null}
          </section>

          <section
            className={`grid gap-2 border-t border-slate-100 pt-3 ${
              failure?.field === "parcel" ? "-mx-1 rounded-lg bg-rose-50 p-1" : ""
            }`}
          >
            <h3 className="text-sm font-semibold text-slate-800">Measured parcel (optional)</h3>
            <div className="grid gap-3 sm:grid-cols-4">
              <label className="grid gap-1">
                <span className={labelClass}>Height (cm)</span>
                <input
                  type="text"
                  inputMode="decimal"
                  value={parcelHeight}
                  onChange={(event) => setParcelHeight(event.target.value)}
                  disabled={!editable}
                  className={inputClass}
                />
              </label>
              <label className="grid gap-1">
                <span className={labelClass}>Length (cm)</span>
                <input
                  type="text"
                  inputMode="decimal"
                  value={parcelLength}
                  onChange={(event) => setParcelLength(event.target.value)}
                  disabled={!editable}
                  className={inputClass}
                />
              </label>
              <label className="grid gap-1">
                <span className={labelClass}>Width (cm)</span>
                <input
                  type="text"
                  inputMode="decimal"
                  value={parcelWidth}
                  onChange={(event) => setParcelWidth(event.target.value)}
                  disabled={!editable}
                  className={inputClass}
                />
              </label>
              <label className="grid gap-1">
                <span className={labelClass}>Weight (kg)</span>
                <input
                  type="text"
                  inputMode="decimal"
                  value={parcelWeight}
                  onChange={(event) => setParcelWeight(event.target.value)}
                  disabled={!editable}
                  className={inputClass}
                />
              </label>
            </div>
            <p className="text-[11px] text-slate-400">
              Leave all four blank to send no parcel. Vinted refuses a longest side over 100 cm, a
              height + length + width over 250 cm and 31 kg or more — the API checks this before
              any Dotb call (422, field <span className="font-mono">parcel</span>).
            </p>
          </section>

          {payloadText !== null ? (
            <section className="grid gap-2 border-t border-slate-100 pt-3">
              <div className="flex items-center justify-between gap-2">
                <h3 className="text-sm font-semibold text-slate-800">
                  Payload a push would send (0 Dotb calls)
                </h3>
                <button
                  type="button"
                  onClick={() => setPayloadText(null)}
                  className="rounded-lg border border-slate-300 bg-white px-2 py-0.5 text-[11px] font-semibold text-slate-600 hover:bg-slate-50"
                >
                  Hide
                </button>
              </div>
              <pre className="max-h-64 overflow-auto rounded-lg bg-slate-900 p-3 text-[11px] leading-relaxed text-slate-100">
                {payloadText}
              </pre>
              <p className="text-[11px] text-slate-400">
                Built from the <span className="font-semibold">saved</span> row — save the draft
                first to preview the edits above.
              </p>
            </section>
          ) : null}
        </div>


        <div className="grid gap-3 border-t border-slate-200 bg-slate-50 p-4">
          <div className="flex flex-wrap items-center gap-2">
            <button
              type="button"
              onClick={() => void save()}
              disabled={busy !== null || !editable}
              title="PATCH /vinted/listings/{id} — SQLite only, 0 Dotb calls"
              className="rounded-lg border border-slate-300 bg-white px-3 py-1.5 text-xs font-semibold text-slate-700 hover:bg-slate-100 disabled:opacity-50"
            >
              {busy === "save" ? "Saving…" : "Save draft"}
            </button>
            <button
              type="button"
              onClick={() => void previewPayload()}
              disabled={busy !== null}
              title="GET /vinted/listings/{id}/payload — the exact POST /items body, 0 Dotb calls"
              className="rounded-lg border border-slate-300 bg-white px-3 py-1.5 text-xs font-semibold text-slate-700 hover:bg-slate-100 disabled:opacity-50"
            >
              {busy === "preview" ? "Building…" : "Preview payload"}
            </button>
            <button
              type="button"
              onClick={() => void push()}
              disabled={busy !== null || !editable}
              title="POST /vinted/listings/{id}/push — creates or refreshes the Dotb pending item. Never schedules, never publishes."
              className="rounded-lg bg-brand-600 px-4 py-1.5 text-xs font-semibold text-white hover:bg-brand-700 disabled:opacity-50"
            >
              {busy === "push" ? "Preparing…" : "Prepare Dotb draft"}
            </button>
            {listing.dotb_item_id && pendingPhotos > 0 ? (
              <button
                type="button"
                onClick={() => void uploadPhotos()}
                disabled={busy !== null || !editable}
                title="POST /vinted/listings/{id}/photos — one Dotb call per missing photo"
                className="rounded-lg border border-slate-300 bg-white px-3 py-1.5 text-xs font-semibold text-slate-700 hover:bg-slate-100 disabled:opacity-50"
              >
                {busy === "photos" ? "Uploading…" : `Upload ${pendingPhotos} photo(s)`}
              </button>
            ) : null}
            <button
              type="button"
              onClick={() => void remove()}
              disabled={busy !== null}
              title="DELETE /vinted/listings/{id} — deletes the Dotb pending item too when there is one"
              className="ml-auto rounded-lg border border-rose-200 bg-white px-3 py-1.5 text-xs font-semibold text-rose-700 hover:bg-rose-50 disabled:opacity-50"
            >
              {busy === "delete" ? "Deleting…" : "Delete draft"}
            </button>
          </div>
          <p className="text-[11px] text-slate-500">
            “Prepare Dotb draft” saves the draft, then creates (or refreshes) the Dotb{" "}
            <span className="font-semibold">pending</span> item and uploads the photos Dotb does
            not have yet. It never schedules and never publishes — the item comes back with no
            Vinted id.
          </p>
          <p className="text-[11px] text-slate-400">
            {directPublishEnabled
              ? "Stage 2B: VINTED_DIRECT_PUBLISH_ENABLED is true in the API, but scheduling and publishing are not wired into this build — a draft still stops at the Dotb pending item."
              : "Stage 2B: VINTED_DIRECT_PUBLISH_ENABLED is false in the API, so scheduling and publishing are unavailable — a draft stops at the Dotb pending item."}
          </p>
        </div>
      </div>
    </div>
  );
}


interface ChoiceSelectProps {
  label: string;
  value: string;
  onChange: (next: string) => void;
  options: { id: number; title: string | null }[];
  disabled?: boolean;
  hint?: string;
}

/** One "pick from the catalog's options" select, used for condition / size / package size. */
function ChoiceSelect({
  label,
  value,
  onChange,
  options,
  disabled = false,
  hint,
}: ChoiceSelectProps) {
  const known = value === "" || options.some((option) => String(option.id) === value);
  return (
    <label className="grid gap-1">
      <span className="text-[11px] font-semibold uppercase tracking-wide text-slate-500">
        {label}
      </span>
      <select
        value={value}
        onChange={(event) => onChange(event.target.value)}
        disabled={disabled}
        className="w-full rounded-lg border border-slate-300 bg-white px-3 py-2 text-sm text-slate-900 focus:border-brand-500 focus:outline-none disabled:bg-slate-50"
      >
        <option value="">— not set —</option>
        {known ? null : <option value={value}>#{value} (not in this catalog)</option>}
        {options.map((option) => (
          <option key={option.id} value={String(option.id)}>
            {option.title ?? `#${option.id}`}
          </option>
        ))}
      </select>
      {hint ? <span className="text-[11px] text-slate-400">{hint}</span> : null}
    </label>
  );
}

