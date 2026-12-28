/**
 * Vinted → Listings (Stage 2A): the local draft rows, the selling-account lock banner and the
 * jump into the draft editor.
 *
 * Everything this tab renders is a local read (`GET /vinted/listings`, 0 Dotb calls). The one
 * write from the UI is inside the editor: "Prepare Dotb draft" (`POST …/push`), which creates
 * (or refreshes) a Dotb **pending** item and never schedules or publishes. Stage 2B's schedule
 * and publish routes are deliberately not exposed — the footer note only reports
 * `status.direct_publish_enabled`.
 *
 * Two gates are surfaced up front because both refuse a push with a 409 before any Dotb call:
 * the selling-account lock (`!sellingAccount.configured` → the setup banner renders the lock
 * inline) and `VINTED_WRITE_ENABLED` (`!status.write_enabled` → an amber note).
 */

import { useCallback, useEffect, useState } from "react";

import { productApi, vintedApi } from "../../api/endpoints";
import type {
  VintedListing,
  VintedListingStatus,
  VintedSellingAccountListResponse,
  VintedSyncStatusResponse,
} from "../../api/types";
import { EmptyState } from "../EmptyState";
import { formatMoney } from "../review/reviewOptions";
import { ListingDraftEditor } from "./ListingDraftEditor";
import { NewListingDialog } from "./NewListingDialog";
import { SellingAccountLock } from "./SellingAccountLock";
import { describeListingFailure, type ListingFailure } from "./listingErrors";
import {
  LISTING_STATUS_LABELS,
  LISTING_STATUS_ORDER,
  listingStatusHint,
  listingStatusLabel,
  listingStatusTone,
} from "./listingStyles";

const PAGE_SIZE = 25;

interface ListingsTabProps {
  status: VintedSyncStatusResponse;
  /** The page's copy of `GET /vinted/selling-account` (also drives the sync-bar pill). */
  sellingAccount: VintedSellingAccountListResponse | null;
  onSellingAccountChanged: (next: VintedSellingAccountListResponse) => void;
}

function updatedLabel(value: string): string {
  const parsed = new Date(value);
  if (Number.isNaN(parsed.getTime())) return "—";
  return parsed.toLocaleString();
}

export function ListingsTab({
  status,
  sellingAccount,
  onSellingAccountChanged,
}: ListingsTabProps) {
  const [rows, setRows] = useState<VintedListing[]>([]);
  const [total, setTotal] = useState(0);
  const [loading, setLoading] = useState(true);
  const [loadingMore, setLoadingMore] = useState(false);
  const [statusFilter, setStatusFilter] = useState<VintedListingStatus | "ALL">("ALL");
  const [query, setQuery] = useState("");
  const [appliedQuery, setAppliedQuery] = useState("");
  const [failure, setFailure] = useState<ListingFailure | null>(null);
  const [reloadToken, setReloadToken] = useState(0);
  const [showNew, setShowNew] = useState(false);
  const [editingId, setEditingId] = useState<number | null>(null);

  // Debounce the free-text filter so typing does not refetch on every keystroke.
  useEffect(() => {
    const timer = window.setTimeout(() => setAppliedQuery(query.trim()), 300);
    return () => window.clearTimeout(timer);
  }, [query]);

  const listingQuery = (offset: number) => ({
    status: statusFilter === "ALL" ? undefined : statusFilter,
    q: appliedQuery || undefined,
    limit: PAGE_SIZE,
    offset,
  });

  useEffect(() => {
    const controller = new AbortController();
    let active = true;
    setLoading(true);
    vintedApi
      .listings({ ...listingQuery(0), signal: controller.signal })
      .then((page) => {
        if (!active) return;
        setRows(page.items);
        setTotal(page.total);
        setFailure(null);
      })
      .catch((error: unknown) => {
        if (!active) return;
        if (error instanceof DOMException && error.name === "AbortError") return;
        setFailure(describeListingFailure(error));
      })
      .finally(() => {
        if (active) setLoading(false);
      });
    return () => {
      active = false;
      controller.abort();
    };
    // `listingQuery` is rebuilt from exactly these two values, so they are the dependencies.
  }, [statusFilter, appliedQuery, reloadToken]);

  const reload = useCallback(() => setReloadToken((token) => token + 1), []);

  const loadMore = async () => {
    setLoadingMore(true);
    try {
      const page = await vintedApi.listings(listingQuery(rows.length));
      setRows((current) => [...current, ...page.items]);
      setTotal(page.total);
      setFailure(null);
    } catch (error) {
      setFailure(describeListingFailure(error));
    } finally {
      setLoadingMore(false);
    }
  };

  const unconfigured = sellingAccount !== null && !sellingAccount.configured;

  return (
    <div className="grid gap-3">
      {unconfigured ? (
        <div className="grid gap-3">
          <p className="rounded-lg border border-amber-200 bg-amber-50 px-3 py-2 text-xs text-amber-900">
            No Vinted selling account is locked yet, so a draft cannot be prepared on Dotb — the
            push answers <span className="font-mono">409 VINTED_SELLING_ACCOUNT_MISSING</span>.
            Lock one below; the lock is a local write (0 Dotb calls) and a sync never opts an
            account in.
          </p>
          <SellingAccountLock onChanged={onSellingAccountChanged} />
        </div>
      ) : null}

      {!status.write_enabled ? (
        <p className="rounded-lg border border-amber-200 bg-amber-50 px-3 py-2 text-xs text-amber-900">
          <span className="font-mono">VINTED_WRITE_ENABLED</span> is false in the API, so creating
          a draft, pushing it to Dotb, uploading a photo and deleting a draft all answer{" "}
          <span className="font-mono">409 VINTED_WRITE_DISABLED</span> before any Dotb call. You
          can still write the local fields and preview the payload.
        </p>
      ) : null}

      <section className="flex flex-wrap items-center gap-2">
        <div
          className="flex flex-wrap items-center gap-1 rounded-lg border border-slate-200 bg-white p-1"
          role="group"
          aria-label="Listing status filter"
        >
          <button
            type="button"
            onClick={() => setStatusFilter("ALL")}
            className={`rounded-md px-2 py-1 text-xs font-medium ${
              statusFilter === "ALL"
                ? "bg-brand-600 text-white"
                : "text-slate-600 hover:bg-slate-100"
            }`}
          >
            All
          </button>
          {LISTING_STATUS_ORDER.map((state) => (
            <button
              key={state}
              type="button"
              onClick={() => setStatusFilter(state)}
              title={listingStatusHint(state)}
              className={`rounded-md px-2 py-1 text-xs font-medium ${
                statusFilter === state
                  ? "bg-brand-600 text-white"
                  : "text-slate-600 hover:bg-slate-100"
              }`}
            >
              {LISTING_STATUS_LABELS[state]}
            </button>
          ))}
        </div>
        <input
          type="search"
          value={query}
          onChange={(event) => setQuery(event.target.value)}
          placeholder="Title, SKU or draft id"
          aria-label="Search Vinted drafts"
          className="w-64 rounded-lg border border-slate-300 bg-white px-3 py-1.5 text-xs text-slate-700 placeholder:text-slate-400 focus:border-brand-500 focus:outline-none"
        />
        <button
          type="button"
          onClick={reload}
          disabled={loading}
          className="rounded-lg border border-slate-300 bg-white px-3 py-1.5 text-xs font-medium text-slate-700 hover:bg-slate-50 disabled:opacity-50"
        >
          Refresh
        </button>
        <span className="text-[11px] text-slate-500">
          {total > rows.length
            ? `Showing ${rows.length} of ${total} draft(s) — load more or narrow the filter.`
            : `${total} draft(s)`}
        </span>
        <button
          type="button"
          onClick={() => setShowNew(true)}
          className="ml-auto rounded-lg bg-brand-600 px-3 py-1.5 text-xs font-semibold text-white hover:bg-brand-700"
        >
          New Vinted draft
        </button>
      </section>

      {failure ? (
        <div className="rounded-lg border border-rose-200 bg-rose-50 px-3 py-2 text-xs text-rose-800">
          <p className="font-semibold">
            {failure.code ? `${failure.code}: ` : ""}
            {failure.text}
          </p>
          {failure.field ? (
            <p className="mt-0.5 text-rose-700">
              Highlighted field: <span className="font-mono">{failure.field}</span>
            </p>
          ) : null}
        </div>
      ) : null}



      {rows.length === 0 ? (
        <EmptyState
          title={loading ? "Loading Vinted drafts…" : "No Vinted drafts yet"}
          description="A draft is anchored to one of your products: its title, description, price, SKU and photos are prefilled from the product. Everything on this tab is a local read (0 Dotb calls)."
          points={[
            "Pick a product, then edit the title, price, catalog, brand, colours and parcel",
            "“Prepare Dotb draft” creates (or refreshes) the Dotb pending item and uploads its missing photos",
            "Nothing is ever scheduled or published from this build — Stage 2B stays gated",
          ]}
        />
      ) : (
        <div className="overflow-x-auto rounded-xl border border-slate-200 bg-white shadow-sm">
          <table className="min-w-full divide-y divide-slate-200 text-xs">
            <thead className="bg-slate-50 text-left text-[11px] uppercase tracking-wide text-slate-500">
              <tr>
                <th className="px-3 py-2">Draft</th>
                <th className="px-3 py-2">Title / SKU</th>
                <th className="px-3 py-2">Price</th>
                <th className="px-3 py-2">Status</th>
                <th className="px-3 py-2">Dotb item</th>
                <th className="px-3 py-2">Updated</th>
                <th className="px-3 py-2" />
              </tr>
            </thead>
            <tbody className="divide-y divide-slate-100">
              {rows.map((row) => {
                const cover = row.photos[0];
                return (
                  <tr
                    key={row.id}
                    onClick={() => setEditingId(row.id)}
                    className="cursor-pointer hover:bg-slate-50"
                  >
                    <td className="px-3 py-2">
                      <div className="flex items-center gap-2">
                        {cover ? (
                          <img
                            src={productApi.photoUrlById(cover.photo_id, "thumb")}
                            alt=""
                            loading="lazy"
                            className="h-10 w-10 rounded-md border border-slate-200 object-cover"
                          />
                        ) : (
                          <span className="grid h-10 w-10 place-items-center rounded-md border border-dashed border-slate-300 text-[10px] text-slate-400">
                            none
                          </span>
                        )}
                        <span className="font-mono text-[11px] text-slate-500">#{row.id}</span>
                      </div>
                    </td>
                    <td className="px-3 py-2">
                      <p className="max-w-xs truncate font-semibold text-slate-800">
                        {row.title ?? "—"}
                      </p>
                      <p className="text-[11px] text-slate-500">
                        {row.sku_code ?? "no SKU"}
                        {row.product_id ? ` · product #${row.product_id}` : ""}
                      </p>
                    </td>
                    <td className="px-3 py-2 tabular-nums text-slate-700">
                      {formatMoney(row.price_cents, row.currency ?? undefined)}
                    </td>
                    <td className="px-3 py-2">
                      <span
                        title={listingStatusHint(row.status)}
                        className={`inline-flex rounded-full px-2 py-0.5 text-[11px] font-semibold ${listingStatusTone(
                          row.status,
                        )}`}
                      >
                        {listingStatusLabel(row.status)}
                      </span>
                      {row.last_error ? (
                        <p className="mt-1 max-w-[14rem] truncate text-[11px] text-rose-700">
                          {row.last_error}
                        </p>
                      ) : null}
                    </td>
                    <td className="px-3 py-2 font-mono text-[11px] text-slate-500">
                      {row.dotb_item_id ? (
                        <>
                          <span className="block">{row.dotb_item_id}</span>
                          <span className="text-slate-400">
                            {row.dotb_item_status ?? "—"}
                            {row.vinted_id ? ` · vinted ${row.vinted_id}` : ""}
                          </span>
                        </>
                      ) : (
                        "—"
                      )}
                    </td>
                    <td className="px-3 py-2 text-[11px] text-slate-500">
                      {updatedLabel(row.updated_at)}
                    </td>
                    <td className="px-3 py-2 text-right">
                      <button
                        type="button"
                        onClick={(event) => {
                          event.stopPropagation();
                          setEditingId(row.id);
                        }}
                        className="rounded-lg border border-slate-300 bg-white px-2 py-1 text-[11px] font-semibold text-slate-700 hover:bg-slate-100"
                      >
                        {row.editable ? "Open" : "View"}
                      </button>
                    </td>
                  </tr>
                );
              })}
            </tbody>
          </table>
        </div>
      )}

      {total > rows.length ? (
        <button
          type="button"
          onClick={() => void loadMore()}
          disabled={loadingMore}
          className="mx-auto rounded-lg border border-slate-300 bg-white px-3 py-1.5 text-xs font-medium text-slate-700 hover:bg-slate-50 disabled:opacity-50"
        >
          {loadingMore ? "Loading…" : `Load ${Math.min(PAGE_SIZE, total - rows.length)} more`}
        </button>
      ) : null}

      {showNew ? (
        <NewListingDialog
          onCancel={() => setShowNew(false)}
          onPicked={(listingId) => {
            setShowNew(false);
            setEditingId(listingId);
            reload();
          }}
        />
      ) : null}

      {editingId !== null ? (
        <ListingDraftEditor
          listingId={editingId}
          directPublishEnabled={status.direct_publish_enabled}
          onClose={() => setEditingId(null)}
          onChanged={reload}
        />
      ) : null}
    </div>
  );
}

