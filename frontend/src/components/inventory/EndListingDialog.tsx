/**
 * Confirmation before a listing is ended.
 *
 * Withdrawing an offer is the one irreversible action on this page: eBay takes the listing down
 * immediately and the sale is gone. So it asks first, names the exact SKU and listing id, and
 * states what happens locally (the row becomes ENDED, the item stays in the inventory).
 */

import type { InventoryItem } from "../../api/types";

interface EndListingDialogProps {
  item: InventoryItem;
  busy: boolean;
  error: string | null;
  onCancel: () => void;
  onConfirm: () => void;
}

export function EndListingDialog({
  item,
  busy,
  error,
  onCancel,
  onConfirm,
}: EndListingDialogProps) {
  return (
    <div
      className="fixed inset-0 z-50 flex items-center justify-center bg-slate-900/40 p-4"
      role="dialog"
      aria-modal="true"
      aria-labelledby="end-listing-title"
    >
      <div className="w-full max-w-md rounded-xl bg-white p-5 shadow-xl">
        <h2 id="end-listing-title" className="text-base font-semibold text-slate-900">
          End this listing?
        </h2>
        <p className="mt-1 text-sm text-slate-600">
          <span className="font-medium text-slate-800">{item.title || item.sku_code}</span>
          <span className="ml-2 font-mono text-xs text-slate-400">{item.sku_code}</span>
        </p>
        <dl className="mt-3 grid gap-1 rounded-lg bg-slate-50 px-3 py-2 text-xs text-slate-600">
          <div className="flex justify-between gap-3">
            <dt className="text-slate-500">Offer</dt>
            <dd className="font-mono">{item.ebay_offer_id ?? "—"}</dd>
          </div>
          <div className="flex justify-between gap-3">
            <dt className="text-slate-500">Listing</dt>
            <dd className="font-mono">{item.ebay_listing_id ?? "—"}</dd>
          </div>
          <div className="flex justify-between gap-3">
            <dt className="text-slate-500">Units left</dt>
            <dd className="tabular-nums">{item.quantity}</dd>
          </div>
        </dl>
        <p className="mt-3 text-xs text-slate-500">
          eBay withdraws the offer immediately (one API call). The product stays in your
          inventory as <span className="font-medium">Ended</span> and can be published again
          later.
        </p>

        {error ? (
          <p className="mt-3 rounded-lg bg-rose-50 px-3 py-2 text-xs text-rose-700">{error}</p>
        ) : null}

        <div className="mt-4 flex justify-end gap-2">
          <button
            type="button"
            onClick={onCancel}
            disabled={busy}
            className="rounded-lg border border-slate-300 bg-white px-3 py-2 text-sm font-medium text-slate-700 hover:bg-slate-50 disabled:opacity-50"
          >
            Keep listing
          </button>
          <button
            type="button"
            onClick={onConfirm}
            disabled={busy}
            className="rounded-lg bg-rose-600 px-3 py-2 text-sm font-semibold text-white hover:bg-rose-700 disabled:opacity-50"
          >
            {busy ? "Ending…" : "End listing"}
          </button>
        </div>
      </div>
    </div>
  );
}
