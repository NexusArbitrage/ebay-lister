/**
 * "New Vinted draft" — pick a product, then `POST /vinted/listings` (0 Dotb calls).
 *
 * A draft is always anchored to a product: the title, description, price, SKU, brand and
 * country are prefilled from it server-side and the photos are that product's active ones.
 * A product can only have one row, so a second pick answers `409 VINTED_LISTING_EXISTS` with
 * the existing id — the dialog turns that into an "Open it" button instead of an error.
 */

import { useEffect, useState } from "react";

import { productApi, vintedApi } from "../../api/endpoints";
import type { ProductListItem } from "../../api/types";
import { formatMoney } from "../review/reviewOptions";
import {
  describeListingFailure,
  existingListingId,
  type ListingFailure,
} from "./listingErrors";

interface NewListingDialogProps {
  onCancel: () => void;
  /** Called with the id of the row to open (the new draft, or the one that already exists). */
  onPicked: (listingId: number) => void;
}

const PAGE_SIZE = 25;

export function NewListingDialog({ onCancel, onPicked }: NewListingDialogProps) {
  const [query, setQuery] = useState("");
  const [appliedQuery, setAppliedQuery] = useState("");
  const [products, setProducts] = useState<ProductListItem[]>([]);
  const [total, setTotal] = useState(0);
  const [loading, setLoading] = useState(true);
  const [selectedId, setSelectedId] = useState<number | null>(null);
  const [busy, setBusy] = useState(false);
  const [failure, setFailure] = useState<ListingFailure | null>(null);

  // Debounce the search so typing does not refetch the product page on every keystroke.
  useEffect(() => {
    const timer = window.setTimeout(() => setAppliedQuery(query.trim()), 300);
    return () => window.clearTimeout(timer);
  }, [query]);

  useEffect(() => {
    let active = true;
    setLoading(true);
    productApi
      .list({ q: appliedQuery || undefined, pageSize: PAGE_SIZE })
      .then((page) => {
        if (!active) return;
        setProducts(page.items);
        setTotal(page.total);
        setFailure(null);
      })
      .catch((error: unknown) => {
        if (!active) return;
        setFailure(describeListingFailure(error));
      })
      .finally(() => {
        if (active) setLoading(false);
      });
    return () => {
      active = false;
    };
  }, [appliedQuery]);

  const create = async () => {
    if (selectedId === null) return;
    setBusy(true);
    setFailure(null);
    try {
      const listing = await vintedApi.createListing({ product_id: selectedId });
      onPicked(listing.id);
    } catch (error) {
      setFailure(describeListingFailure(error));
    } finally {
      setBusy(false);
    }
  };

  const existingId = failure ? existingListingId(failure) : null;

  return (
    <div
      className="fixed inset-0 z-50 flex items-center justify-center bg-slate-900/40 p-4"
      role="dialog"
      aria-modal="true"
      aria-labelledby="vinted-new-draft-title"
    >
      <div className="flex max-h-[92vh] w-full max-w-3xl flex-col overflow-y-auto rounded-xl bg-white p-5 shadow-xl">
        <h2 id="vinted-new-draft-title" className="text-base font-semibold text-slate-900">
          New Vinted draft
        </h2>
        <p className="mt-1 text-sm text-slate-600">
          Pick the product this draft is for. Creating it is local only (0 Dotb calls): the
          title, description, price, SKU and photos come from the product, and nothing reaches
          Dotb until “Prepare Dotb draft”.
        </p>

        <input
          type="search"
          value={query}
          onChange={(event) => setQuery(event.target.value)}
          placeholder="Search products by title, SKU or brand"
          aria-label="Search products"
          className="mt-3 w-full rounded-lg border border-slate-300 bg-white px-3 py-2 text-xs text-slate-700 placeholder:text-slate-400 focus:border-brand-500 focus:outline-none"
        />

        <div className="mt-3 max-h-72 overflow-y-auto rounded-lg border border-slate-200">
          {loading ? (
            <p className="px-3 py-3 text-xs text-slate-500">Loading products…</p>
          ) : products.length === 0 ? (
            <p className="px-3 py-3 text-xs text-slate-500">
              No product matches “{appliedQuery}”. Drafts always start from a product — its
              photos are the ones Dotb uploads.
            </p>
          ) : (
            <table className="min-w-full text-left text-xs">
              <thead className="sticky top-0 bg-slate-50 text-[10px] uppercase tracking-wide text-slate-500">
                <tr>
                  <th className="px-2 py-1" />
                  <th className="px-2 py-1">SKU</th>
                  <th className="px-2 py-1">Title</th>
                  <th className="px-2 py-1 text-right">Price</th>
                  <th className="px-2 py-1 text-right">Photos</th>
                </tr>
              </thead>
              <tbody className="divide-y divide-slate-100">
                {products.map((product) => (
                  <tr
                    key={product.id}
                    onClick={() => setSelectedId(product.id)}
                    className={`cursor-pointer ${
                      selectedId === product.id ? "bg-brand-50" : "hover:bg-slate-50"
                    }`}
                  >
                    <td className="px-2 py-1">
                      <input
                        type="radio"
                        name="vinted-new-draft-product"
                        checked={selectedId === product.id}
                        onChange={() => setSelectedId(product.id)}
                        className="h-3.5 w-3.5 border-slate-300 text-brand-600"
                      />
                    </td>
                    <td className="px-2 py-1 font-mono text-[11px] text-slate-600">
                      {product.sku_code}
                    </td>
                    <td className="px-2 py-1 text-slate-800">
                      {product.title ?? <span className="text-slate-400">untitled</span>}
                      <span className="ml-1 text-[10px] text-slate-400">
                        {product.brand ? `· ${product.brand}` : ""}
                      </span>
                    </td>
                    <td className="px-2 py-1 text-right tabular-nums text-slate-700">
                      {formatMoney(product.price_cents, product.currency)}
                    </td>
                    <td className="px-2 py-1 text-right text-slate-600">
                      {product.active_photo_count}
                    </td>
                  </tr>
                ))}
              </tbody>
            </table>
          )}
        </div>

        <p className="mt-1 text-[11px] text-slate-400">
          {total > products.length
            ? `Showing ${products.length} of ${total} product(s) — narrow the search to see the rest.`
            : `${total} product(s)`}
        </p>

        {failure ? (
          <p className="mt-3 rounded-lg border border-rose-200 bg-rose-50 px-3 py-2 text-xs text-rose-700">
            {failure.text}
            {existingId !== null ? (
              <button
                type="button"
                onClick={() => onPicked(existingId)}
                className="ml-2 rounded-lg border border-rose-300 bg-white px-2 py-0.5 text-[11px] font-semibold text-rose-700 hover:bg-rose-50"
              >
                Open draft #{existingId}
              </button>
            ) : null}
          </p>
        ) : null}

        <div className="mt-4 flex justify-end gap-2">
          <button
            type="button"
            onClick={onCancel}
            disabled={busy}
            className="rounded-lg border border-slate-300 bg-white px-3 py-1.5 text-xs font-semibold text-slate-700 hover:bg-slate-50 disabled:opacity-50"
          >
            Cancel
          </button>
          <button
            type="button"
            onClick={() => void create()}
            disabled={busy || selectedId === null}
            title="POST /vinted/listings — a local row, 0 Dotb calls"
            className="rounded-lg bg-brand-600 px-4 py-1.5 text-xs font-semibold text-white hover:bg-brand-700 disabled:opacity-50"
          >
            {busy ? "Creating…" : "Create local draft"}
          </button>
        </div>
      </div>
    </div>
  );
}

