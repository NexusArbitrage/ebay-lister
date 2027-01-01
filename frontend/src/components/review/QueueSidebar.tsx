/**
 * The left-hand worklist: quick filters, badge counts, the FIFO list and per-row selection.
 *
 * The list is intentionally dense — the operator scans SKU, title and price, then clicks.
 * Each row carries a checkbox for the sticky batch bar, and the four quick-filter chips flip
 * between "missing AI copy", drafts, ready-to-publish and everything without retyping the
 * API filters. Bulk actions themselves live on the page (see `BatchActionBar`).
 *
 * Under the count badges sits the one backlog-wide action: "Generate AI for all missing
 * drafts" works on every DRAFT without AI copy, not just the current page or filter. A row
 * also shows a small "notes" pill when the seller left Notes for AI on that draft.
 */

import { productApi } from "../../api/endpoints";
import type { ProductListItem, ReviewQueueCounts } from "../../api/types";

import { formatMoney } from "./reviewOptions";

export type QuickFilter = "NO_AI_DRAFT" | "DRAFTS" | "READY" | "EVERYTHING";

const QUICK_FILTERS: { key: QuickFilter; label: string }[] = [
  { key: "NO_AI_DRAFT", label: "No AI draft" },
  { key: "DRAFTS", label: "Drafts" },
  { key: "READY", label: "Ready to publish" },
  { key: "EVERYTHING", label: "Everything" },
];

interface QueueSidebarProps {
  items: ProductListItem[];
  total: number;
  page: number;
  pageSize: number;
  counts: ReviewQueueCounts | null;
  quickFilter: QuickFilter;
  search: string;
  storageBin: string;
  /** `has_bin=false`: only items with no bin yet ("not put away"). */
  unassignedOnly: boolean;
  /** Known bins for the Bin input's autocomplete (owned by the page, 0 eBay calls). */
  binOptions: string[];
  selectedId: number | null;
  /** Page-scoped batch selection (ticked checkboxes). */
  selectedIds: Set<number>;
  loading: boolean;
  busy: boolean;
  onQuickFilterChange: (filter: QuickFilter) => void;
  onSearchChange: (value: string) => void;
  onStorageBinChange: (value: string) => void;
  onUnassignedOnlyChange: (value: boolean) => void;
  onSelect: (productId: number) => void;
  onToggleSelect: (productId: number, checked: boolean) => void;
  onToggleSelectPage: (checked: boolean) => void;
  onPageChange: (page: number) => void;
  /** Backlog-wide: generate AI for every DRAFT without copy (ignores the current filters). */
  onGenerateAllMissing: () => void;
}

export function QueueSidebar({
  items,
  total,
  page,
  pageSize,
  counts,
  quickFilter,
  search,
  storageBin,
  unassignedOnly,
  binOptions,
  selectedId,
  selectedIds,
  loading,
  busy,
  onQuickFilterChange,
  onSearchChange,
  onStorageBinChange,
  onUnassignedOnlyChange,
  onSelect,
  onToggleSelect,
  onToggleSelectPage,
  onPageChange,
  onGenerateAllMissing,
}: QueueSidebarProps) {
  const pageCount = Math.max(1, Math.ceil(total / pageSize));
  const allSelected = items.length > 0 && items.every((item) => selectedIds.has(item.id));
  const missingAiCount = counts?.draft_missing_ai_count ?? 0;

  return (
    <aside className="flex w-full shrink-0 flex-col gap-3 rounded-xl border border-slate-200 bg-white p-3 lg:w-80">
      <div className="flex items-baseline justify-between">
        <h2 className="text-sm font-semibold text-slate-900">Queue</h2>
        <span className="text-xs text-slate-400">
          {loading ? "Loading…" : `${total} in view`}
        </span>
      </div>

      <div className="grid grid-cols-3 gap-1.5 text-center">
        <Badge label="Drafts" value={counts?.draft_count ?? 0} tone="brand" />
        <Badge label="No AI" value={missingAiCount} tone="amber" />
        <Badge label="Approved" value={counts?.approved_count ?? 0} tone="emerald" />
      </div>

      <button
        type="button"
        disabled={busy || loading || missingAiCount === 0}
        onClick={onGenerateAllMissing}
        title="Runs AI generation for every DRAFT without copy — all pages, ignoring search and bin filters"
        className="w-full rounded-lg border border-amber-200 bg-amber-50 px-2 py-1.5 text-xs font-medium text-amber-800 transition-colors hover:bg-amber-100 disabled:cursor-not-allowed disabled:opacity-40"
      >
        Generate AI for all missing drafts{missingAiCount > 0 ? ` (${missingAiCount})` : ""}
      </button>

      <div className="grid gap-1.5">
        <span className="text-xs font-medium text-slate-600">Quick filter</span>
        <div className="grid grid-cols-2 gap-1.5">
          {QUICK_FILTERS.map((filter) => (
            <button
              key={filter.key}
              type="button"
              aria-pressed={quickFilter === filter.key}
              onClick={() => onQuickFilterChange(filter.key)}
              className={[
                "rounded-lg border px-2 py-1.5 text-xs font-medium transition-colors",
                quickFilter === filter.key
                  ? "border-brand-500 bg-brand-50 text-brand-700"
                  : "border-slate-200 bg-white text-slate-600 hover:bg-slate-50",
              ].join(" ")}
            >
              {filter.label}
            </button>
          ))}
        </div>
      </div>

      <div className="grid gap-2">
        <div className="grid grid-cols-2 gap-2">
          <label className="grid gap-1 text-xs font-medium text-slate-600">
            Search
            <input
              type="search"
              value={search}
              placeholder="SKU, title…"
              onChange={(event) => onSearchChange(event.target.value)}
              className="rounded-lg border border-slate-300 px-2 py-1.5 text-sm text-slate-800 outline-none focus:border-brand-500 focus:ring-2 focus:ring-brand-100"
            />
          </label>

          <label className="grid gap-1 text-xs font-medium text-slate-600">
            Bin
            <input
              type="text"
              value={storageBin}
              list="queue-bin-options"
              maxLength={64}
              disabled={unassignedOnly}
              placeholder="BIN-A3"
              onChange={(event) => onStorageBinChange(event.target.value)}
              className="rounded-lg border border-slate-300 px-2 py-1.5 text-sm uppercase text-slate-800 outline-none focus:border-brand-500 focus:ring-2 focus:ring-brand-100 disabled:bg-slate-50 disabled:text-slate-400"
            />
            <datalist id="queue-bin-options">
              {binOptions.map((bin) => (
                <option key={bin} value={bin} />
              ))}
            </datalist>
          </label>
        </div>

        <label className="flex items-center gap-2 text-xs font-medium text-slate-600">
          <input
            type="checkbox"
            checked={unassignedOnly}
            onChange={(event) => onUnassignedOnlyChange(event.target.checked)}
          />
          Unassigned only
          <span className="font-normal text-slate-400">(no bin yet)</span>
        </label>
      </div>

      <label className="flex items-center justify-between rounded-lg border border-slate-100 bg-slate-50 px-2 py-1.5 text-xs font-medium text-slate-600">
        <span className="flex items-center gap-2">
          <input
            type="checkbox"
            checked={allSelected}
            disabled={items.length === 0 || busy}
            onChange={(event) => onToggleSelectPage(event.target.checked)}
          />
          Select page
        </span>
        <span className="font-normal text-slate-400">{selectedIds.size} selected</span>
      </label>

      <ul className="-mx-1 flex-1 divide-y divide-slate-100 overflow-y-auto lg:max-h-[calc(100vh-30rem)]">
        {loading && items.length === 0 ? (
          <li className="px-1 py-6 text-center text-xs text-slate-400">Loading queue…</li>
        ) : null}
        {!loading && items.length === 0 ? (
          <li className="px-1 py-6 text-center text-xs text-slate-400">
            Nothing here. Adjust the filters or ingest more photos.
          </li>
        ) : null}
        {items.map((item) => (
          <li key={item.id} className="flex items-start gap-1">
            <input
              type="checkbox"
              checked={selectedIds.has(item.id)}
              disabled={busy}
              aria-label={`Select ${item.sku_code}`}
              onChange={(event) => onToggleSelect(item.id, event.target.checked)}
              className="mt-4 ml-1 h-3.5 w-3.5 shrink-0"
            />
            <button
              type="button"
              onClick={() => onSelect(item.id)}
              aria-current={item.id === selectedId}
              className={[
                "flex min-w-0 flex-1 items-center gap-2 rounded-lg px-1.5 py-2 text-left transition-colors",
                item.id === selectedId
                  ? "bg-brand-50 ring-1 ring-inset ring-brand-100"
                  : "hover:bg-slate-50",
              ].join(" ")}
            >
              <span className="h-11 w-11 shrink-0 overflow-hidden rounded-md bg-slate-100">
                {item.primary_photo_id ? (
                  <img
                    src={productApi.photoUrlById(
                      item.primary_photo_id,
                      "thumb",
                      item.primary_photo_version,
                    )}
                    alt=""
                    className="h-full w-full object-cover"
                    loading="lazy"
                  />
                ) : null}
              </span>
              <span className="min-w-0 flex-1">
                <span className="flex items-center gap-1.5">
                  <span className="truncate text-xs font-semibold text-slate-700">
                    {item.sku_code}
                  </span>
                  {item.ai_generated_at ? null : (
                    <span className="rounded bg-amber-100 px-1 text-[10px] font-semibold uppercase text-amber-700">
                      no ai
                    </span>
                  )}
                  {item.has_notes ? (
                    <span
                      title="Has Notes for AI"
                      className="rounded bg-sky-100 px-1 text-[10px] font-semibold uppercase text-sky-700"
                    >
                      notes
                    </span>
                  ) : null}
                </span>
                <span className="mt-0.5 block truncate text-xs text-slate-500">
                  {item.title ?? "Untitled draft"}
                </span>
                <span className="mt-0.5 block text-xs text-slate-400">
                  {item.price_cents === null
                    ? "no price"
                    : formatMoney(item.price_cents, item.currency)}
                  {item.storage_bin ? ` · ${item.storage_bin}` : ""}
                </span>
              </span>
            </button>
          </li>
        ))}
      </ul>
      {pageCount > 1 ? (
        <div className="flex items-center justify-between text-xs text-slate-500">
          <button
            type="button"
            disabled={page <= 1 || loading}
            onClick={() => onPageChange(page - 1)}
            className="rounded-md border border-slate-300 px-2 py-1 disabled:opacity-40"
          >
            Prev
          </button>
          <span>
            Page {page} / {pageCount}
          </span>
          <button
            type="button"
            disabled={page >= pageCount || loading}
            onClick={() => onPageChange(page + 1)}
            className="rounded-md border border-slate-300 px-2 py-1 disabled:opacity-40"
          >
            Next
          </button>
        </div>
      ) : null}
    </aside>
  );
}

function Badge({
  label,
  value,
  tone,
}: {
  label: string;
  value: number;
  tone: "brand" | "amber" | "emerald";
}) {
  const styles = {
    brand: "bg-brand-50 text-brand-700",
    amber: "bg-amber-50 text-amber-700",
    emerald: "bg-emerald-50 text-emerald-700",
  }[tone];
  return (
    <div className={`rounded-lg px-1.5 py-2 ${styles}`}>
      <div className="text-base font-semibold tabular-nums">{value}</div>
      <div className="text-[10px] font-medium uppercase tracking-wide opacity-80">{label}</div>
    </div>
  );
}


