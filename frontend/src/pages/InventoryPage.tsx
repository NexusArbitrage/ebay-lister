/**
 * Inventory — the live-listing management tab (`/inventory`).
 *
 * The review queue answers "what should I list next"; this page answers "what is live, at what
 * price, with how much stock left". Three things shape the design:
 *
 * 1. **Reads are free.** The table, the KPI bar and the drawer are local database reads, so the
 *    page can be searched and re-opened as often as the operator likes without spending an eBay
 *    call.
 * 2. **Writes are priced.** An inline price/quantity edit costs one call, the drawer's full save
 *    costs two, "End listing" costs one, and every response reports the number it spent — the
 *    banner shows it so the cost is never invisible.
 * 3. **Sync is explicit.** Nothing polls unless `EBAY_BACKGROUND_SYNC_MINUTES` is set: one button
 *    reconciles every listing (bounded by the page cap) and reports what came back, including a
 *    degraded order feed. The same sync writes the dispatch pick list under the table, which is
 *    what turns those sales into shelf work.
 */

import { useCallback, useEffect, useState } from "react";

import { ApiError } from "../api/client";
import { inventoryApi } from "../api/endpoints";
import type {
  InventoryCounts,
  InventoryDetail,
  InventoryItem,
  InventorySort,
  InventoryState,
  InventoryUpdatePayload,
} from "../api/types";
import { EmptyState } from "../components/EmptyState";
import { PageHeader } from "../components/PageHeader";
import { DetailDrawer } from "../components/inventory/DetailDrawer";
import { DispatchPickList } from "../components/inventory/DispatchPickList";
import { EndListingDialog } from "../components/inventory/EndListingDialog";
import { InventoryKpiBar } from "../components/inventory/InventoryKpiBar";
import { InventoryTable } from "../components/inventory/InventoryTable";

const PAGE_SIZE = 25;
const SEARCH_DEBOUNCE_MS = 300;

const EMPTY_COUNTS: InventoryCounts = {
  total: 0,
  live: 0,
  out_of_stock: 0,
  ended: 0,
  sold: 0,
  not_listed: 0,
  margin: {
    currency: "GBP",
    items: 0,
    cost_known: 0,
    cost_missing: 0,
    net_profit_items: 0,
    gross_cents: 0,
    fees_cents: 0,
    postage_cents: 0,
    cogs_cents: 0,
    net_profit_cents: null,
    margin_percent: null,
  },
};

const SORT_OPTIONS: { value: InventorySort; label: string }[] = [
  { value: "updated", label: "Recently synced" },
  { value: "newest", label: "Newest first" },
  { value: "oldest", label: "Oldest first" },
  { value: "title", label: "Title A→Z" },
  { value: "price", label: "Price low→high" },
  { value: "quantity", label: "Stock low→high" },
  { value: "sku", label: "SKU" },
];

const STATE_OPTIONS: { value: InventoryState | "ALL"; label: string }[] = [
  { value: "ALL", label: "All states" },
  { value: "LIVE", label: "Live" },
  { value: "OUT_OF_STOCK", label: "Out of stock" },
  { value: "ENDED", label: "Ended" },
  { value: "SOLD", label: "Sold" },
  { value: "NOT_LISTED", label: "Not listed" },
];

function errorMessage(error: unknown): string {
  if (error instanceof ApiError) return error.message;
  return error instanceof Error ? error.message : "Request failed";
}

export function InventoryPage() {
  const [items, setItems] = useState<InventoryItem[]>([]);
  const [counts, setCounts] = useState<InventoryCounts>(EMPTY_COUNTS);
  const [total, setTotal] = useState(0);
  const [page, setPage] = useState(1);

  const [query, setQuery] = useState("");
  const [search, setSearch] = useState("");
  const [state, setState] = useState<InventoryState | "ALL">("ALL");
  const [sort, setSort] = useState<InventorySort>("updated");

  const [busyId, setBusyId] = useState<number | null>(null);
  const [syncing, setSyncing] = useState(false);
  const [loading, setLoading] = useState(false);
  const [message, setMessage] = useState<{ tone: "ok" | "error"; text: string } | null>(null);
  const [reloadToken, setReloadToken] = useState(0);

  const [selectedId, setSelectedId] = useState<number | null>(null);
  const [endTarget, setEndTarget] = useState<InventoryItem | null>(null);
  const [endBusy, setEndBusy] = useState(false);
  const [endError, setEndError] = useState<string | null>(null);

  const reload = useCallback(() => setReloadToken((token) => token + 1), []);

  // Typing in the search box should not fire a request per keystroke.
  useEffect(() => {
    const timer = window.setTimeout(() => {
      setSearch(query.trim());
      setPage(1);
    }, SEARCH_DEBOUNCE_MS);
    return () => window.clearTimeout(timer);
  }, [query]);

  useEffect(() => {
    let active = true;
    setLoading(true);
    inventoryApi
      .list({ page, pageSize: PAGE_SIZE, q: search, state, sort })
      .then((result) => {
        if (!active) return;
        setItems(result.items);
        setCounts(result.counts);
        setTotal(result.total);
      })
      .catch((error: unknown) => {
        if (active) setMessage({ tone: "error", text: errorMessage(error) });
      })
      .finally(() => {
        if (active) setLoading(false);
      });
    return () => {
      active = false;
    };
  }, [page, search, state, sort, reloadToken]);

  const inlineUpdate = async (item: InventoryItem, patch: InventoryUpdatePayload) => {
    setBusyId(item.product_id);
    setMessage(null);
    try {
      const response = await inventoryApi.update(item.product_id, patch);
      setMessage({
        tone: "ok",
        text: `${item.sku_code}: saved in ${response.ebay_calls} eBay call(s).`,
      });
      reload();
    } catch (error) {
      setMessage({ tone: "error", text: `${item.sku_code}: ${errorMessage(error)}` });
    } finally {
      setBusyId(null);
    }
  };

  const syncAll = async () => {
    setSyncing(true);
    setMessage(null);
    try {
      const outcome = await inventoryApi.sync();
      const degraded = Boolean(outcome.orders_error) || outcome.errors.length > 0;
      setMessage({
        tone: degraded ? "error" : "ok",
        text:
          `Synced ${outcome.products_scanned} item(s) in ${outcome.ebay_calls} eBay call(s) — ` +
          `${outcome.products_updated} updated, ${outcome.listings_updated} listing row(s), ` +
          `${outcome.sold_skus} with sales, ${outcome.dispatch_units} pick row(s).` +
          (outcome.orders_error ? ` ${outcome.orders_error}` : "") +
          (outcome.errors.length > 0 ? ` ${outcome.errors.join(" ")}` : ""),
      });
      reload();
    } catch (error) {
      setMessage({ tone: "error", text: errorMessage(error) });
    } finally {
      setSyncing(false);
    }
  };

  const confirmEnd = async () => {
    if (!endTarget) return;
    setEndBusy(true);
    setEndError(null);
    try {
      const response = await inventoryApi.endListing(endTarget.product_id);
      setEndTarget(null);
      setMessage({
        tone: "ok",
        text:
          `${endTarget.sku_code}: listing ${response.listing_id ?? "withdrawn"} ended in ` +
          `${response.ebay_calls} eBay call.`,
      });
      reload();
    } catch (error) {
      setEndError(errorMessage(error));
    } finally {
      setEndBusy(false);
    }
  };

  const onSaved = (item: InventoryDetail, ebayCalls: number) => {
    setMessage({
      tone: "ok",
      text: `${item.sku_code}: listing saved in ${ebayCalls} eBay call(s).`,
    });
    reload();
  };

  const firstRow = total === 0 ? 0 : (page - 1) * PAGE_SIZE + 1;
  const lastRow = Math.min(page * PAGE_SIZE, total);
  const canGoBack = page > 1;
  const canGoForward = page * PAGE_SIZE < total;

  return (
    <>
      <PageHeader
        title="Inventory"
        subtitle="Everything you have on eBay, with the price, stock and listing state eBay reports back. Reads are free; every edit reports how many API calls it spent."
        badge="Live listings"
        actions={
          <div className="flex items-center gap-2">
            <button
              type="button"
              onClick={() => reload()}
              disabled={loading || syncing}
              className="rounded-lg border border-slate-300 bg-white px-3 py-1.5 text-sm font-medium text-slate-700 hover:bg-slate-50 disabled:opacity-50"
            >
              Refresh
            </button>
            <button
              type="button"
              onClick={() => void syncAll()}
              disabled={syncing}
              className="rounded-lg bg-brand-600 px-4 py-1.5 text-sm font-semibold text-white hover:bg-brand-700 disabled:opacity-50"
            >
              {syncing ? "Syncing…" : "Sync from eBay"}
            </button>
          </div>
        }
      />

      <InventoryKpiBar
        counts={counts}
        active={state}
        onSelect={(filter) => {
          setState(filter);
          setPage(1);
        }}
      />

      <section className="mt-4 flex flex-wrap items-center gap-2">
        <input
          type="search"
          value={query}
          onChange={(event) => setQuery(event.target.value)}
          placeholder="Search SKU, title, brand, MPN, bin or offer id"
          aria-label="Search inventory"
          className="min-w-[240px] flex-1 rounded-lg border border-slate-300 px-3 py-2 text-sm text-slate-900 outline-none focus:border-brand-500 focus:ring-2 focus:ring-brand-100"
        />
        <select
          value={state}
          onChange={(event) => {
            setState(event.target.value as InventoryState | "ALL");
            setPage(1);
          }}
          aria-label="Filter by state"
          className="rounded-lg border border-slate-300 px-3 py-2 text-sm text-slate-700"
        >
          {STATE_OPTIONS.map((option) => (
            <option key={option.value} value={option.value}>
              {option.label}
            </option>
          ))}
        </select>
        <select
          value={sort}
          onChange={(event) => {
            setSort(event.target.value as InventorySort);
            setPage(1);
          }}
          aria-label="Sort inventory"
          className="rounded-lg border border-slate-300 px-3 py-2 text-sm text-slate-700"
        >
          {SORT_OPTIONS.map((option) => (
            <option key={option.value} value={option.value}>
              {option.label}
            </option>
          ))}
        </select>
      </section>

      {message ? (
        <p
          className={`mt-3 rounded-lg px-3 py-2 text-xs ${
            message.tone === "ok" ? "bg-emerald-50 text-emerald-700" : "bg-rose-50 text-rose-700"
          }`}
        >
          {message.text}
        </p>
      ) : null}

      <section className="mt-4">
        {items.length === 0 ? (
          <EmptyState
            title={loading ? "Loading inventory…" : "Nothing matches this view"}
            description={
              total === 0
                ? "Publish approved drafts and they appear here with the quantity and price eBay reports."
                : "Clear the search or choose another state to see the rest of your stock."
            }
            points={
              total === 0
                ? [
                    "Sync from eBay pulls quantity, price, status and units sold",
                    "Price and quantity are editable straight in the table (one call each)",
                    "Ending a listing withdraws the offer and keeps the item as Ended",
                  ]
                : []
            }
          />
        ) : (
          <InventoryTable
            items={items}
            busyProductId={busyId}
            onOpen={(item) => setSelectedId(item.product_id)}
            onInlineUpdate={(item, patch) => void inlineUpdate(item, patch)}
            onEnd={(item) => {
              setEndError(null);
              setEndTarget(item);
            }}
          />
        )}
      </section>

      {total > PAGE_SIZE ? (
        <div className="mt-3 flex items-center justify-between text-xs text-slate-500">
          <span>
            {firstRow}–{lastRow} of {total}
          </span>
          <div className="flex gap-2">
            <button
              type="button"
              onClick={() => setPage((current) => Math.max(1, current - 1))}
              disabled={!canGoBack || loading}
              className="rounded-lg border border-slate-300 bg-white px-3 py-1 font-medium text-slate-700 hover:bg-slate-50 disabled:opacity-40"
            >
              Previous
            </button>
            <button
              type="button"
              onClick={() => setPage((current) => current + 1)}
              disabled={!canGoForward || loading}
              className="rounded-lg border border-slate-300 bg-white px-3 py-1 font-medium text-slate-700 hover:bg-slate-50 disabled:opacity-40"
            >
              Next
            </button>
          </div>
        </div>
      ) : null}

      {/* Same `reloadToken`: a sync writes pick rows, so the list refreshes with the table. */}
      <DispatchPickList reloadToken={reloadToken} />

      <DetailDrawer
        productId={selectedId}
        onClose={() => setSelectedId(null)}
        onSaved={onSaved}
        onEnd={(item) => {
          setEndError(null);
          setEndTarget(item);
        }}
      />

      {endTarget ? (
        <EndListingDialog
          item={endTarget}
          busy={endBusy}
          error={endError}
          onCancel={() => {
            setEndTarget(null);
            setEndError(null);
          }}
          onConfirm={() => void confirmEnd()}
        />
      ) : null}
    </>
  );
}



