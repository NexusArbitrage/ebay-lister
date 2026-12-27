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
import { Link } from "react-router-dom";

import { ApiError } from "../api/client";
import { inventoryApi, productApi } from "../api/endpoints";
import type {
  InventoryCounts,
  InventoryDetail,
  InventoryItem,
  InventoryRefreshRequest,
  InventorySort,
  InventoryState,
  InventorySyncRequest,
  InventoryUpdatePayload,
} from "../api/types";
import { EmptyState } from "../components/EmptyState";
import { PageHeader } from "../components/PageHeader";
import { DetailDrawer } from "../components/inventory/DetailDrawer";
import { EndListingDialog } from "../components/inventory/EndListingDialog";
import { InventoryKpiBar } from "../components/inventory/InventoryKpiBar";
import { InventoryTable } from "../components/inventory/InventoryTable";
import {
  RefreshListingsDialog,
  type RefreshTarget,
} from "../components/inventory/RefreshListingsDialog";
import { SellerHubChangesPanel } from "../components/inventory/SellerHubChangesPanel";
import { SyncDialog, type SyncTarget } from "../components/inventory/SyncDialog";
import { useStorageBins } from "../hooks/useStorageBins";

const PAGE_SIZE = 25;
const SEARCH_DEBOUNCE_MS = 300;
//: The bin filter's sentinel for "has no bin", so the dropdown needs no second control.
const UNASSIGNED_FILTER = "__UNASSIGNED__";
const BIN_LIST_ID = "inventory-bin-options";

//: Server-side stale chips (``?stale_days=``): LIVE listings at least this old, counted from
//: the last publish or refresh. ``0`` means "any age" (no filter).
const STALE_CHIPS: { value: number; label: string }[] = [
  { value: 0, label: "Any age" },
  { value: 30, label: "30d+" },
  { value: 60, label: "60d+" },
  { value: 90, label: "90d+" },
];
//: The batch the page-level button targets when no stale chip is active.
const DEFAULT_STALE_DAYS = 30;

const EMPTY_COUNTS: InventoryCounts = {
  total: 0,
  live: 0,
  out_of_stock: 0,
  ended: 0,
  sold: 0,
  not_listed: 0,
  with_drift: 0,
  missing_on_ebay: 0,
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
  { value: "bin", label: "Bin (shelf order)" },
  { value: "stale", label: "Stalest first" },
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
  const [binFilter, setBinFilter] = useState<string>("");
  const [staleDays, setStaleDays] = useState(0);
  const [hasDriftOnly, setHasDriftOnly] = useState(false);
  const [sort, setSort] = useState<InventorySort>("updated");

  const [busyId, setBusyId] = useState<number | null>(null);
  const [syncBusy, setSyncBusy] = useState(false);
  const [loading, setLoading] = useState(false);
  const [message, setMessage] = useState<{ tone: "ok" | "error"; text: string } | null>(null);
  const [reloadToken, setReloadToken] = useState(0);

  // Two-way Seller Hub sync: the dialog quotes first (0 calls), then executes.
  const [syncTarget, setSyncTarget] = useState<SyncTarget | null>(null);
  const [syncError, setSyncError] = useState<string | null>(null);
  const [summaryRunId, setSummaryRunId] = useState<number | null>(null);

  // Page-scoped bulk put-away: tick rows, type or pick a bin, move them all in one local write.
  const [selectedIds, setSelectedIds] = useState<Set<number>>(new Set());
  const [bulkBin, setBulkBin] = useState("");
  const [bulkBusy, setBulkBusy] = useState(false);
  const { bins, refresh: refreshBins } = useStorageBins();

  const [selectedId, setSelectedId] = useState<number | null>(null);
  const [endTarget, setEndTarget] = useState<InventoryItem | null>(null);
  const [endBusy, setEndBusy] = useState(false);
  const [endError, setEndError] = useState<string | null>(null);

  // End & recreate: the dialog previews the 0-call estimate; this holds what it will act on.
  const [refreshTarget, setRefreshTarget] = useState<RefreshTarget | null>(null);
  const [refreshBusy, setRefreshBusy] = useState(false);
  const [refreshError, setRefreshError] = useState<string | null>(null);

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
      .list({
        page,
        pageSize: PAGE_SIZE,
        q: search,
        state,
        storageBin: binFilter && binFilter !== UNASSIGNED_FILTER ? binFilter : undefined,
        hasBin: binFilter === UNASSIGNED_FILTER ? false : undefined,
        staleDays: staleDays > 0 ? staleDays : undefined,
        hasDrift: hasDriftOnly ? true : undefined,
        sort,
      })
      .then((result) => {
        if (!active) return;
        setItems(result.items);
        setCounts(result.counts);
        setTotal(result.total);
        // Selection is page-scoped: drop ids that are no longer in view.
        const visible = new Set(result.items.map((item) => item.product_id));
        setSelectedIds((current) => {
          const next = new Set([...current].filter((id) => visible.has(id)));
          return next.size === current.size ? current : next;
        });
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
  }, [page, search, state, binFilter, staleDays, hasDriftOnly, sort, reloadToken]);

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

  // A bin edit is local data: it goes through `PATCH /products/{id}` and costs 0 eBay calls,
  // and it works in every status (sold/ended stock still sits on a shelf).
  const inlineBinUpdate = async (item: InventoryItem, storageBin: string | null) => {
    setBusyId(item.product_id);
    setMessage(null);
    try {
      await productApi.update(item.product_id, { storage_bin: storageBin });
      setMessage({
        tone: "ok",
        text: `${item.sku_code}: bin ${
          storageBin ? `set to ${storageBin}` : "cleared"
        } (local, 0 eBay calls).`,
      });
      refreshBins();
      reload();
    } catch (error) {
      setMessage({ tone: "error", text: `${item.sku_code}: ${errorMessage(error)}` });
    } finally {
      setBusyId(null);
    }
  };

  const bulkAssign = async (storageBin: string | null) => {
    if (selectedIds.size === 0) return;
    setBulkBusy(true);
    setMessage(null);
    try {
      const outcome = await productApi.assignBins({
        product_ids: [...selectedIds],
        storage_bin: storageBin,
      });
      const alreadyThere =
        outcome.unchanged_ids.length > 0
          ? ` · ${outcome.unchanged_ids.length} already there`
          : "";
      setMessage({
        tone: "ok",
        text: `${outcome.updated_ids.length} item(s) moved to ${
          outcome.storage_bin ?? "no bin"
        }${alreadyThere} (local, 0 eBay calls).`,
      });
      setBulkBin("");
      setSelectedIds(new Set());
      refreshBins();
      reload();
    } catch (error) {
      setMessage({ tone: "error", text: errorMessage(error) });
    } finally {
      setBulkBusy(false);
    }
  };

  const toggleSelect = (productId: number, selected: boolean) =>
    setSelectedIds((current) => {
      const next = new Set(current);
      if (selected) next.add(productId);
      else next.delete(productId);
      return next;
    });

  const toggleSelectAll = (selected: boolean) =>
    setSelectedIds(selected ? new Set(items.map((item) => item.product_id)) : new Set());

  const openSyncCatalogue = () => {
    setSyncError(null);
    setSyncTarget({
      includeOrdersDefault: true,
      label: "Every tracked listing — protected rows are skipped before any eBay call.",
    });
  };

  const openSyncForItem = (item: InventoryItem) => {
    setSyncError(null);
    setSyncTarget({
      productIds: [item.product_id],
      includeOrdersDefault: false,
      label: `${item.title || item.sku_code} · ${item.sku_code}`,
    });
  };

  const openSyncSelected = () => {
    if (selectedIds.size === 0) return;
    setSyncError(null);
    setSyncTarget({
      productIds: [...selectedIds],
      includeOrdersDefault: false,
      label: `Sync ${selectedIds.size} selected listing(s) on this page.`,
    });
  };

  const confirmSync = async (payload: InventorySyncRequest) => {
    setSyncBusy(true);
    setSyncError(null);
    setMessage(null);
    try {
      const outcome = await inventoryApi.sync(payload);
      const degraded = Boolean(outcome.orders_error) || outcome.errors.length > 0;
      const notes = [
        `${outcome.products_updated} updated`,
        `${outcome.listings_updated} listing row(s)`,
        `${outcome.sold_skus} with sales`,
        `${outcome.dispatch_units} pick row(s)`,
      ];
      if (outcome.conflicts > 0) notes.push(`${outcome.conflicts} conflict(s)`);
      if (outcome.drift_detected > 0) notes.push(`${outcome.drift_detected} drifted`);
      if (outcome.missing_listings > 0) notes.push(`${outcome.missing_listings} missing`);
      if (outcome.skipped.length > 0) notes.push(`${outcome.skipped.length} skipped`);
      setMessage({
        tone: degraded ? "error" : "ok",
        text:
          `Synced ${outcome.products_scanned} item(s) in ${outcome.ebay_calls} eBay call(s) — ` +
          `${notes.join(", ")}.` +
          (outcome.orders_error ? ` ${outcome.orders_error}` : "") +
          (outcome.errors.length > 0 ? ` ${outcome.errors.join(" ")}` : ""),
      });
      setSummaryRunId(outcome.run_id);
      setSyncTarget(null);
      reload();
    } catch (error) {
      setSyncError(errorMessage(error));
    } finally {
      setSyncBusy(false);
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

  const openRefreshForItem = (item: InventoryItem) => {
    setRefreshError(null);
    setRefreshTarget({
      productIds: [item.product_id],
      label: `${item.title || item.sku_code} · ${item.sku_code}${
        item.refresh_pending ? " (finishing an interrupted refresh)" : ""
      }`,
    });
  };

  const openRefreshForStale = () => {
    const days = staleDays > 0 ? staleDays : DEFAULT_STALE_DAYS;
    setRefreshError(null);
    setRefreshTarget({
      staleDays: days,
      label: `Every live listing at least ${days} days old (stalest first, up to 25 per run).`,
    });
  };

  /** Execute the refresh the dialog quoted: withdraw → reprice → republish, then report it. */
  const confirmRefresh = async (payload: InventoryRefreshRequest) => {
    setRefreshBusy(true);
    setRefreshError(null);
    setMessage(null);
    try {
      const response = await inventoryApi.refresh(payload);
      const notes: string[] = [];
      if (response.skipped > 0) notes.push(`${response.skipped} skipped`);
      if (response.failed > 0) {
        const failures = response.rows
          .filter((row) => row.outcome === "FAILED")
          .map((row) => `${row.sku_code} (${row.code ?? "failed"})`);
        notes.push(`${response.failed} failed: ${failures.join(", ")}`);
      }
      const belowFloor = response.rows.filter(
        (row) => row.outcome === "REFRESHED" && row.below_floor,
      );
      if (belowFloor.length > 0) {
        notes.push(`${belowFloor.length} relisted at an already-below-floor price`);
      }
      setRefreshTarget(null);
      setMessage({
        tone: response.failed > 0 ? "error" : "ok",
        text: `Refreshed ${response.refreshed} listing(s) in ${response.ebay_calls} eBay call(s)${
          notes.length > 0 ? ` — ${notes.join("; ")}` : ""
        }.`,
      });
      reload();
    } catch (error) {
      setRefreshError(errorMessage(error));
    } finally {
      setRefreshBusy(false);
    }
  };

  const onSaved = (item: InventoryDetail, ebayCalls: number, note?: string) => {
    setMessage({
      tone: "ok",
      text: note ?? `${item.sku_code}: listing saved in ${ebayCalls} eBay call(s).`,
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
              disabled={loading || syncBusy}
              className="rounded-lg border border-slate-300 bg-white px-3 py-1.5 text-sm font-medium text-slate-700 hover:bg-slate-50 disabled:opacity-50"
            >
              Refresh
            </button>
            <button
              type="button"
              onClick={openSyncCatalogue}
              disabled={syncBusy}
              className="rounded-lg bg-brand-600 px-4 py-1.5 text-sm font-semibold text-white hover:bg-brand-700 disabled:opacity-50"
            >
              {syncBusy ? "Syncing…" : "Sync from eBay"}
            </button>
          </div>
        }
      />

      <InventoryKpiBar
        counts={counts}
        active={state}
        driftActive={hasDriftOnly}
        onToggleDrift={() => {
          setHasDriftOnly((current) => !current);
          setPage(1);
        }}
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
          value={binFilter}
          onChange={(event) => {
            setBinFilter(event.target.value);
            setPage(1);
          }}
          aria-label="Filter by bin"
          className="rounded-lg border border-slate-300 px-3 py-2 text-sm text-slate-700"
        >
          <option value="">All bins</option>
          <option value={UNASSIGNED_FILTER}>Unassigned</option>
          {bins.map((bin) => (
            <option key={bin} value={bin}>
              {bin}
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
        <div
          className="flex items-center gap-1 rounded-lg border border-slate-200 bg-white p-1"
          role="group"
          aria-label="Filter by listing age"
        >
          {STALE_CHIPS.map((chip) => (
            <button
              key={chip.value}
              type="button"
              onClick={() => {
                setStaleDays(chip.value);
                // The stale filter is LIVE-only on the server: a stale chip plus "Ended" would
                // always be empty, so selecting an age resets the state filter to All.
                if (chip.value > 0) setState("ALL");
                setPage(1);
              }}
              className={`rounded-md px-2 py-1 text-xs font-medium ${
                staleDays === chip.value
                  ? "bg-brand-600 text-white"
                  : "text-slate-600 hover:bg-slate-100"
              }`}
            >
              {chip.label}
            </button>
          ))}
        </div>
        <button
          type="button"
          onClick={openRefreshForStale}
          title="Withdraw, optionally reprice and republish stale listings so they look newly listed"
          className="rounded-lg border border-slate-300 bg-white px-3 py-2 text-xs font-medium text-slate-700 hover:bg-slate-50"
        >
          End &amp; recreate {staleDays > 0 ? `${staleDays}d+` : `${DEFAULT_STALE_DAYS}d+`} stale…
        </button>
      </section>

      {/* One options list shared by the bulk bar and every inline bin cell in the table. */}
      <datalist id={BIN_LIST_ID}>
        {bins.map((bin) => (
          <option key={bin} value={bin} />
        ))}
      </datalist>

      {selectedIds.size > 0 ? (
        <section className="mt-3 flex flex-wrap items-center gap-2 rounded-lg border border-brand-200 bg-brand-50 px-3 py-2">
          <span className="text-xs font-medium text-brand-800">
            {selectedIds.size} selected on this page
          </span>
          <input
            type="text"
            value={bulkBin}
            list={BIN_LIST_ID}
            maxLength={64}
            placeholder="Bin label, e.g. BIN-A3"
            aria-label="Bin for the selected items"
            onChange={(event) => setBulkBin(event.target.value)}
            className="w-44 rounded-lg border border-slate-300 bg-white px-2 py-1.5 text-xs uppercase text-slate-900 outline-none focus:border-brand-500 focus:ring-2 focus:ring-brand-100"
          />
          <button
            type="button"
            disabled={bulkBusy || bulkBin.trim() === ""}
            onClick={() => void bulkAssign(bulkBin)}
            title="Put the selected items away in this bin (local, 0 eBay calls)"
            className="rounded-lg bg-brand-600 px-3 py-1.5 text-xs font-semibold text-white hover:bg-brand-700 disabled:cursor-not-allowed disabled:opacity-50"
          >
            {bulkBusy ? "Moving…" : "Put away"}
          </button>
          <button
            type="button"
            disabled={bulkBusy}
            onClick={() => void bulkAssign(null)}
            title="Clear the bin on the selected items (local, 0 eBay calls)"
            className="rounded-lg border border-slate-300 bg-white px-3 py-1.5 text-xs font-medium text-slate-700 hover:bg-slate-50 disabled:opacity-50"
          >
            Clear bin
          </button>
          <button
            type="button"
            disabled={bulkBusy || syncBusy}
            onClick={openSyncSelected}
            title="Sync the selected listings (quoted first; no orders feed)"
            className="rounded-lg border border-brand-300 bg-white px-3 py-1.5 text-xs font-semibold text-brand-700 hover:bg-brand-50 disabled:opacity-50"
          >
            Sync selected
          </button>
          <button
            type="button"
            onClick={() => setSelectedIds(new Set())}
            className="ml-auto rounded-lg px-2 py-1 text-xs font-medium text-slate-500 hover:text-slate-800"
          >
            Clear selection
          </button>
        </section>
      ) : null}

      {message ? (
        <p
          className={`mt-3 rounded-lg px-3 py-2 text-xs ${
            message.tone === "ok" ? "bg-emerald-50 text-emerald-700" : "bg-rose-50 text-rose-700"
          }`}
        >
          {message.text}
        </p>
      ) : null}

      <SellerHubChangesPanel
        runId={summaryRunId}
        labelById={Object.fromEntries(
          items.map((item) => [item.product_id, `${item.title || item.sku_code} · ${item.sku_code}`]),
        )}
        onResolved={reload}
      />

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
            selectedIds={selectedIds}
            binListId={BIN_LIST_ID}
            onToggleSelect={toggleSelect}
            onToggleSelectAll={toggleSelectAll}
            onOpen={(item) => setSelectedId(item.product_id)}
            onInlineUpdate={(item, patch) => void inlineUpdate(item, patch)}
            onInlineBinUpdate={(item, storageBin) => void inlineBinUpdate(item, storageBin)}
            onSync={openSyncForItem}
            onEnd={(item) => {
              setEndError(null);
              setEndTarget(item);
            }}
            onRefresh={openRefreshForItem}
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

      {/* The pick list lives on its own page now: the sync writes its rows, /dispatch reads them. */}
      <p className="mt-4 text-[11px] text-slate-400">
        Sold units become dispatch rows — pick, pack and ship them on the{" "}
        <Link to="/dispatch" className="font-medium text-brand-700 underline decoration-dotted">
          Dispatch page
        </Link>
        .
      </p>

      <DetailDrawer
        productId={selectedId}
        onClose={() => setSelectedId(null)}
        onSaved={onSaved}
        onEnd={(item) => {
          setEndError(null);
          setEndTarget(item);
        }}
        onRefresh={openRefreshForItem}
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

      {refreshTarget ? (
        <RefreshListingsDialog
          target={refreshTarget}
          items={items}
          busy={refreshBusy}
          error={refreshError}
          onCancel={() => {
            setRefreshTarget(null);
            setRefreshError(null);
          }}
          onConfirm={(payload) => void confirmRefresh(payload)}
        />
      ) : null}

      {syncTarget ? (
        <SyncDialog
          target={syncTarget}
          busy={syncBusy}
          error={syncError}
          onCancel={() => {
            setSyncTarget(null);
            setSyncError(null);
          }}
          onConfirm={(payload) => void confirmSync(payload)}
        />
      ) : null}
    </>
  );
}



