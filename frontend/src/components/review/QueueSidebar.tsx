/**
 * The left-hand worklist: filters, badge counts, the FIFO list and the bulk AI button.
 *
 * The list is intentionally dense — the operator scans SKU, title and price, then clicks.
 * "Bulk Generate AI" only offers the drafts in view that have no copy yet, which is exactly
 * the `has_ai=false` half of the queue and keeps the Gemini budget pointed at missing work.
 */

import { productApi } from "../../api/endpoints";
import type { AiJob, ProductListItem, ReviewQueueCounts } from "../../api/types";

import { formatMoney } from "./reviewOptions";

export type StatusFilter = "DRAFT" | "APPROVED" | "ALL";

const STATUS_LABELS: Record<StatusFilter, string> = {
  DRAFT: "Needs review",
  APPROVED: "Approved",
  ALL: "Everything",
};

interface QueueSidebarProps {
  items: ProductListItem[];
  total: number;
  page: number;
  pageSize: number;
  counts: ReviewQueueCounts | null;
  statusFilter: StatusFilter;
  search: string;
  storageBin: string;
  /** `has_bin=false`: only items with no bin yet ("not put away"). */
  unassignedOnly: boolean;
  /** Known bins for the Bin input's autocomplete (owned by the page, 0 eBay calls). */
  binOptions: string[];
  selectedId: number | null;
  loading: boolean;
  busy: boolean;
  bulkJob: AiJob | null;
  onStatusFilterChange: (status: StatusFilter) => void;
  onSearchChange: (value: string) => void;
  onStorageBinChange: (value: string) => void;
  onUnassignedOnlyChange: (value: boolean) => void;
  onSelect: (productId: number) => void;
  onPageChange: (page: number) => void;
  onBulkGenerate: () => void;
}

export function QueueSidebar({
  items,
  total,
  page,
  pageSize,
  counts,
  statusFilter,
  search,
  storageBin,
  unassignedOnly,
  binOptions,
  selectedId,
  loading,
  busy,
  bulkJob,
  onStatusFilterChange,
  onSearchChange,
  onStorageBinChange,
  onUnassignedOnlyChange,
  onSelect,
  onPageChange,
  onBulkGenerate,
}: QueueSidebarProps) {
  const missingAi = items.filter(
    (item) => item.ai_generated_at === null && item.status === "DRAFT",
  );
  const pageCount = Math.max(1, Math.ceil(total / pageSize));
  const jobRunning = bulkJob?.status === "PENDING" || bulkJob?.status === "RUNNING";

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
        <Badge label="No AI" value={counts?.draft_missing_ai_count ?? 0} tone="amber" />
        <Badge label="Approved" value={counts?.approved_count ?? 0} tone="emerald" />
      </div>

      <div className="grid gap-2">
        <label className="grid gap-1 text-xs font-medium text-slate-600">
          Status
          <select
            value={statusFilter}
            onChange={(event) => onStatusFilterChange(event.target.value as StatusFilter)}
            className="rounded-lg border border-slate-300 px-2 py-1.5 text-sm text-slate-800 outline-none focus:border-brand-500 focus:ring-2 focus:ring-brand-100"
          >
            {(Object.keys(STATUS_LABELS) as StatusFilter[]).map((key) => (
              <option key={key} value={key}>
                {STATUS_LABELS[key]}
              </option>
            ))}
          </select>
        </label>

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

      <button
        type="button"
        disabled={busy || jobRunning || missingAi.length === 0}
        onClick={onBulkGenerate}
        title={
          missingAi.length === 0
            ? "Every draft in view already has AI copy"
            : `Draft copy for ${missingAi.length} product(s) without AI copy`
        }
        className="rounded-lg bg-brand-600 px-3 py-2 text-sm font-medium text-white transition-colors hover:bg-brand-700 disabled:cursor-not-allowed disabled:bg-slate-300"
      >
        {jobRunning
          ? `Generating… ${bulkJob?.completed ?? 0}/${bulkJob?.product_count ?? 0}`
          : `Bulk Generate AI (${missingAi.length})`}
      </button>
      {bulkJob && !jobRunning ? (
        <p className="-mt-1 text-xs text-slate-500">
          Last job: {bulkJob.succeeded} drafted, {bulkJob.failed} failed ·{" "}
          {bulkJob.provider_calls} model call(s)
        </p>
      ) : null}

      <ul className="-mx-1 flex-1 divide-y divide-slate-100 overflow-y-auto lg:max-h-[calc(100vh-24rem)]">
        {loading && items.length === 0 ? (
          <li className="px-1 py-6 text-center text-xs text-slate-400">Loading queue…</li>
        ) : null}
        {!loading && items.length === 0 ? (
          <li className="px-1 py-6 text-center text-xs text-slate-400">
            Nothing here. Adjust the filters or ingest more photos.
          </li>
        ) : null}
        {items.map((item) => (
          <li key={item.id}>
            <button
              type="button"
              onClick={() => onSelect(item.id)}
              aria-current={item.id === selectedId}
              className={[
                "flex w-full items-center gap-2 rounded-lg px-1.5 py-2 text-left transition-colors",
                item.id === selectedId
                  ? "bg-brand-50 ring-1 ring-inset ring-brand-100"
                  : "hover:bg-slate-50",
              ].join(" ")}
            >
              <span className="h-11 w-11 shrink-0 overflow-hidden rounded-md bg-slate-100">
                {item.primary_photo_id ? (
                  <img
                    src={productApi.photoUrlById(item.primary_photo_id, "thumb")}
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

