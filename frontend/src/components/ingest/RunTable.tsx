import { Fragment } from "react";

import type { IngestionDetailItem, IngestionRun, IngestionStatus } from "../../api/types";

interface RunTableProps {
  runs: IngestionRun[];
  total: number;
  page: number;
  pageSize: number;
  busy: boolean;
  expandedRunId: number | null;
  detail: IngestionRun | null;
  detailLoading: boolean;
  onToggle: (runId: number) => void;
  onPageChange: (page: number) => void;
}

const BUTTON_CLASS =
  "rounded-md border border-slate-300 bg-white px-2.5 py-1 text-xs font-medium text-slate-700 " +
  "transition-colors hover:border-slate-400 hover:bg-slate-50 disabled:cursor-not-allowed " +
  "disabled:opacity-40";

const STATUS_BADGE: Record<IngestionStatus, string> = {
  RUNNING: "bg-brand-50 text-brand-700",
  COMPLETED: "bg-emerald-50 text-emerald-700",
  COMPLETED_WITH_ERRORS: "bg-amber-50 text-amber-700",
  FAILED: "bg-rose-50 text-rose-700",
};

const ACTION_BADGE: Record<string, string> = {
  ingested: "bg-emerald-50 text-emerald-700",
  orphan: "bg-amber-50 text-amber-700",
  duplicate: "bg-slate-100 text-slate-500",
  error: "bg-rose-50 text-rose-700",
};

const COLUMN_COUNT = 8;

function formatTimestamp(value: string | null): string {
  if (!value) return "—";
  const parsed = new Date(value);
  return Number.isNaN(parsed.getTime()) ? value : parsed.toLocaleString();
}

function DetailRow({ item }: { item: IngestionDetailItem }) {
  const tone = ACTION_BADGE[item.action] ?? "bg-slate-100 text-slate-600";
  const facts: string[] = [];
  if (item.qr_code) facts.push(`QR ${item.qr_code}`);
  if (item.product_id !== undefined && item.product_id !== null) {
    facts.push(`product #${item.product_id}`);
  }
  if (item.sort_index !== undefined && item.sort_index !== null) {
    facts.push(`slot ${item.sort_index}`);
  }
  if (item.captured_at) facts.push(`shot ${formatTimestamp(item.captured_at)}`);
  if (item.captured_at_source) facts.push(`time from ${item.captured_at_source}`);

  return (
    <li className="flex flex-wrap items-baseline gap-x-2 gap-y-1 px-4 py-1.5">
      <span className={`inline-flex rounded-full px-2 py-0.5 text-xs font-medium ${tone}`}>
        {item.action}
      </span>
      <span className="font-mono text-xs text-slate-700">{item.file}</span>
      {item.message ? <span className="text-xs text-slate-500">{item.message}</span> : null}
      {facts.length > 0 ? (
        <span className="text-xs text-slate-400">{facts.join(" · ")}</span>
      ) : null}
    </li>
  );
}

export function RunTable({
  runs,
  total,
  page,
  pageSize,
  busy,
  expandedRunId,
  detail,
  detailLoading,
  onToggle,
  onPageChange,
}: RunTableProps) {
  const pageCount = Math.max(1, Math.ceil(total / pageSize));

  if (runs.length === 0) {
    return (
      <div className="rounded-xl border border-dashed border-slate-300 bg-white px-6 py-8 text-center">
        <h3 className="text-sm font-semibold text-slate-800">No ingestion runs yet</h3>
        <p className="mx-auto mt-1 max-w-md text-sm text-slate-500">
          Trigger a scan or drop a photo into the inbox; every scan is recorded here with its
          per-file audit trail.
        </p>
      </div>
    );
  }

  return (
    <div className="overflow-hidden rounded-xl border border-slate-200 bg-white shadow-sm">
      <div className="overflow-x-auto">
        <table className="min-w-full divide-y divide-slate-200 text-sm">
          <thead className="bg-slate-50 text-left text-xs uppercase tracking-wide text-slate-500">
            <tr>
              <th className="px-4 py-2 font-medium">Run</th>
              <th className="px-4 py-2 font-medium">Started</th>
              <th className="px-4 py-2 font-medium">Status</th>
              <th className="px-4 py-2 font-medium">Files</th>
              <th className="px-4 py-2 font-medium">Linked</th>
              <th className="px-4 py-2 font-medium">Orphans</th>
              <th className="px-4 py-2 font-medium">Products</th>
              <th className="px-4 py-2 text-right font-medium">Audit</th>
            </tr>
          </thead>
          <tbody className="divide-y divide-slate-100">
            {runs.map((run) => {
              const expanded = expandedRunId === run.id;
              return (
                <Fragment key={run.id}>
                  <tr className="align-top">
                    <td className="px-4 py-3">
                      <p className="font-medium text-slate-900">#{run.id}</p>
                      <p className="text-xs text-slate-400">{run.trigger}</p>
                    </td>
                    <td className="px-4 py-3 text-xs text-slate-500">
                      {formatTimestamp(run.started_at)}
                      {run.finished_at ? (
                        <p className="text-slate-400">done {formatTimestamp(run.finished_at)}</p>
                      ) : null}
                    </td>
                    <td className="px-4 py-3">
                      <span
                        className={`inline-flex rounded-full px-2 py-0.5 text-xs font-medium ${STATUS_BADGE[run.status]}`}
                      >
                        {run.status}
                      </span>
                      {run.error_count > 0 ? (
                        <p className="mt-1 text-xs text-rose-600">{run.error_count} error(s)</p>
                      ) : null}
                    </td>
                    <td className="px-4 py-3 text-xs text-slate-600">
                      {run.files_processed} / {run.files_seen}
                      <p className="text-slate-400">
                        {run.duplicates_skipped} duplicate(s) skipped
                      </p>
                    </td>
                    <td className="px-4 py-3 text-xs text-slate-600">{run.photos_linked}</td>
                    <td className="px-4 py-3 text-xs text-slate-600">{run.photos_orphaned}</td>
                    <td className="px-4 py-3 text-xs text-slate-600">{run.products_created}</td>
                    <td className="px-4 py-3 text-right">
                      <button
                        type="button"
                        className={BUTTON_CLASS}
                        disabled={busy}
                        onClick={() => onToggle(run.id)}
                      >
                        {expanded ? "Hide files" : "Files"}
                      </button>
                    </td>
                  </tr>
                  {expanded ? (
                    <tr>
                      <td colSpan={COLUMN_COUNT} className="bg-slate-50/60">
                        {detailLoading ? (
                          <p className="px-4 py-3 text-xs text-slate-500">Loading audit trail…</p>
                        ) : detail && detail.id === run.id ? (
                          <div className="py-2">
                            {detail.last_error ? (
                              <p className="mx-4 mb-2 rounded-lg border border-rose-200 bg-rose-50 px-3 py-2 text-xs text-rose-700">
                                {detail.last_error}
                              </p>
                            ) : null}
                            {detail.details && detail.details.items.length > 0 ? (
                              <ul className="max-h-64 divide-y divide-slate-100 overflow-y-auto">
                                {detail.details.items.map((item, index) => (
                                  <DetailRow key={`${item.file}-${index}`} item={item} />
                                ))}
                              </ul>
                            ) : (
                              <p className="px-4 py-2 text-xs text-slate-500">
                                This run found nothing to do.
                              </p>
                            )}
                          </div>
                        ) : (
                          <p className="px-4 py-3 text-xs text-slate-500">
                            No audit trail available for this run.
                          </p>
                        )}
                      </td>
                    </tr>
                  ) : null}
                </Fragment>
              );
            })}
          </tbody>
        </table>
      </div>

      <div className="flex flex-wrap items-center justify-between gap-2 border-t border-slate-100 px-4 py-3 text-xs text-slate-500">
        <span>{total} run(s)</span>
        <div className="flex items-center gap-2">
          <button
            type="button"
            className={BUTTON_CLASS}
            disabled={busy || page <= 1}
            onClick={() => onPageChange(page - 1)}
          >
            Previous
          </button>
          <span>
            Page {page} / {pageCount}
          </span>
          <button
            type="button"
            className={BUTTON_CLASS}
            disabled={busy || page >= pageCount}
            onClick={() => onPageChange(page + 1)}
          >
            Next
          </button>
        </div>
      </div>
    </div>
  );
}
