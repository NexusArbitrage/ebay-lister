/**
 * Estimate-first confirmation before a Seller Hub sync.
 *
 * `POST /inventory/sync/estimate` is local and costs **0 eBay calls**, so the dialog re-quotes
 * as the checkboxes change and names the exact call count before anything is spent. Protected
 * rows (drafts, publish-in-flight, refresh-pending, unlisted, no-SKU) are listed with their
 * skip code and cost nothing.
 */

import { useEffect, useMemo, useState } from "react";

import { ApiError } from "../../api/client";
import { inventoryApi } from "../../api/endpoints";
import type { InventorySyncEstimate, InventorySyncRequest } from "../../api/types";

const ESTIMATE_DEBOUNCE_MS = 200;

/** What the dialog acts on: the catalogue, or an explicit row selection. */
export interface SyncTarget {
  productIds?: number[];
  /** Catalogue sync defaults to reading the orders feed; row/selected sync defaults to off. */
  includeOrdersDefault: boolean;
  label: string;
}

interface SyncDialogProps {
  target: SyncTarget;
  busy: boolean;
  error: string | null;
  onCancel: () => void;
  onConfirm: (payload: InventorySyncRequest) => void;
}

function errorMessage(error: unknown): string {
  if (error instanceof ApiError) return error.message;
  return error instanceof Error ? error.message : "Request failed";
}

export function SyncDialog({ target, busy, error, onCancel, onConfirm }: SyncDialogProps) {
  const [includeOrders, setIncludeOrders] = useState(target.includeOrdersDefault);
  const [includeUntracked, setIncludeUntracked] = useState(false);
  const [estimate, setEstimate] = useState<InventorySyncEstimate | null>(null);
  const [estimating, setEstimating] = useState(false);
  const [estimateError, setEstimateError] = useState<string | null>(null);

  const payload = useMemo<InventorySyncRequest>(
    () => ({
      ...(target.productIds ? { product_ids: target.productIds } : {}),
      include_untracked: includeUntracked,
      include_orders: includeOrders,
    }),
    [target.productIds, includeUntracked, includeOrders],
  );
  const payloadKey = JSON.stringify(payload);

  useEffect(() => {
    let active = true;
    setEstimating(true);
    const timer = window.setTimeout(() => {
      inventoryApi
        .estimateSync(JSON.parse(payloadKey) as InventorySyncRequest)
        .then((result) => {
          if (!active) return;
          setEstimate(result);
          setEstimateError(null);
        })
        .catch((failure: unknown) => {
          if (!active) return;
          setEstimate(null);
          setEstimateError(errorMessage(failure));
        })
        .finally(() => {
          if (active) setEstimating(false);
        });
    }, ESTIMATE_DEBOUNCE_MS);
    return () => {
      active = false;
      window.clearTimeout(timer);
    };
  }, [payloadKey]);

  const canConfirm = !busy && estimate !== null && estimate.eligible > 0;
  const isCatalogue = !target.productIds;

  return (
    <div
      className="fixed inset-0 z-50 flex items-center justify-center bg-slate-900/40 p-4"
      role="dialog"
      aria-modal="true"
      aria-labelledby="sync-dialog-title"
    >
      <div className="flex max-h-[90vh] w-full max-w-2xl flex-col rounded-xl bg-white p-5 shadow-xl">
        <h2 id="sync-dialog-title" className="text-base font-semibold text-slate-900">
          Sync from eBay
        </h2>
        <p className="mt-1 text-sm text-slate-600">{target.label}</p>

        <p className="mt-2 rounded-lg bg-slate-50 px-3 py-2 text-xs text-slate-600">
          Price and quantity use a 3-way merge (eBay-only changes apply; local-only changes are
          kept; both-changed is flagged as a conflict and keeps your value). Listing copy is
          flag-only by default. Drafts, publish-in-flight, refresh-pending and unlisted rows are
          skipped before any call.
        </p>

        <div className="mt-3 grid gap-2 sm:grid-cols-2">
          <label className="flex items-center justify-between gap-3 rounded-lg border border-slate-200 px-3 py-2 text-xs text-slate-700">
            <span>
              Include orders feed
              <span className="mt-0.5 block text-[11px] text-slate-400">
                1 extra call: units sold + dispatch pick list.
              </span>
            </span>
            <input
              type="checkbox"
              checked={includeOrders}
              onChange={(event) => setIncludeOrders(event.target.checked)}
              className="h-4 w-4 rounded border-slate-300 text-brand-600 focus:ring-brand-200"
            />
          </label>
          <label className="flex items-center justify-between gap-3 rounded-lg border border-slate-200 px-3 py-2 text-xs text-slate-700">
            <span>
              Include eBay-only SKUs
              <span className="mt-0.5 block text-[11px] text-slate-400">
                Opt-in: one offer lookup per SKU eBay has that you do not track.
              </span>
            </span>
            <input
              type="checkbox"
              checked={includeUntracked}
              disabled={!isCatalogue}
              onChange={(event) => setIncludeUntracked(event.target.checked)}
              className="h-4 w-4 rounded border-slate-300 text-brand-600 focus:ring-brand-200 disabled:opacity-40"
            />
          </label>
        </div>

        <div className="mt-3 rounded-lg border border-slate-200 bg-slate-50 px-3 py-2 text-xs text-slate-600">
          {estimateError ? (
            <p className="text-rose-700">{estimateError}</p>
          ) : estimate ? (
            <>
              <p className="font-medium text-slate-800">
                {estimate.eligible} of {estimate.items.length} listing(s) will sync ·{" "}
                <span className="tabular-nums">{estimate.ebay_calls}</span> eBay call(s)
                {estimating ? " · updating…" : ""}
              </p>
              <p className="mt-0.5 tabular-nums text-[11px] text-slate-500">
                {isCatalogue ? "item pages" : "item gets"} {estimate.inventory_calls} · offer
                lookups {estimate.offer_lookups} · orders {estimate.orders_calls} · label
                lookups {estimate.label_calls} · scope {estimate.scope}
              </p>
            </>
          ) : (
            <p>Pricing the sync (0 eBay calls)…</p>
          )}
        </div>

        {estimate && estimate.items.length > 0 ? (
          <ul className="mt-3 max-h-56 space-y-1.5 overflow-y-auto pr-1">
            {estimate.items.map((item) => (
              <li
                key={item.product_id}
                className="rounded-lg border border-slate-200 px-2.5 py-1.5 text-xs text-slate-600"
              >
                <div className="flex flex-wrap items-center justify-between gap-2">
                  <span className="min-w-0 truncate">
                    <span className="font-medium text-slate-800">
                      {item.title || item.sku_code || `Product #${item.product_id}`}
                    </span>
                    <span className="ml-2 font-mono text-[11px] text-slate-400">
                      {item.sku_code}
                    </span>
                  </span>
                  {item.eligible ? (
                    <span className="tabular-nums text-slate-500">{item.calls} call(s)</span>
                  ) : (
                    <span className="rounded bg-amber-50 px-1.5 py-0.5 text-[10px] font-medium text-amber-700">
                      {item.code}
                    </span>
                  )}
                </div>
                {!item.eligible && item.message ? (
                  <p className="mt-1 text-[11px] text-rose-600">{item.message}</p>
                ) : null}
              </li>
            ))}
          </ul>
        ) : null}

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
            Cancel
          </button>
          <button
            type="button"
            onClick={() => onConfirm(payload)}
            disabled={!canConfirm}
            className="rounded-lg bg-brand-600 px-3 py-2 text-sm font-semibold text-white hover:bg-brand-700 disabled:cursor-not-allowed disabled:opacity-50"
          >
            {busy
              ? "Syncing…"
              : estimate && estimate.eligible > 0
                ? `Sync (${estimate.ebay_calls} call(s))`
                : "Nothing to sync"}
          </button>
        </div>
      </div>
    </div>
  );
}
