import { Fragment } from "react";

import { absoluteMediaUrl } from "../../api/endpoints";
import type { IngestionRun, IngestionRunFile, IngestionStatus } from "../../api/types";

interface RunTableProps {
  runs: IngestionRun[];
  total: number;
  page: number;
  pageSize: number;
  busy: boolean;
  expandedRunId: number | null;
  detail: IngestionRun | null;
  /** The expanded run's audit trail, duplicates matched against the database. */
  files: IngestionRunFile[];
  detailLoading: boolean;
  onToggle: (runId: number) => void;
  onPageChange: (page: number) => void;
  /** Ask to park a duplicate's photo in the Orphan Tray (the page confirms first). */
  onAllowOrphan: (file: IngestionRunFile) => void;
}

const BUTTON_CLASS =
  "rounded-md border border-slate-300 bg-white px-2.5 py-1 text-xs font-medium text-slate-700 " +
  "transition-colors hover:border-slate-400 hover:bg-slate-50 disabled:cursor-not-allowed " +
  "disabled:opacity-40";

const ALLOW_BUTTON_CLASS =
  "rounded-md bg-brand-600 px-2.5 py-1 text-xs font-medium text-white transition-colors " +
  "hover:bg-brand-700 disabled:cursor-not-allowed disabled:opacity-40";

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

function FileRow({
  file,
  busy,
  onAllowOrphan,
}: {
  file: IngestionRunFile;
  busy: boolean;
  onAllowOrphan: (file: IngestionRunFile) => void;
}) {
  const tone = ACTION_BADGE[file.action] ?? "bg-slate-100 text-slate-600";
  const facts: string[] = [];
  if (file.qr_code) facts.push(`QR ${file.qr_code}`);
  if (file.photo_id !== null) facts.push(`photo #${file.photo_id}`);
  if (file.product_id !== null) facts.push(`product #${file.product_id}`);
  if (file.sort_index !== null) facts.push(`slot ${file.sort_index}`);
  if (file.status) facts.push(file.status);
  if (file.captured_at) facts.push(`shot ${formatTimestamp(file.captured_at)}`);
  if (file.captured_at_source) facts.push(`time from ${file.captured_at_source}`);

  // A duplicate line names what it collided with: SKU, photo state, slot and where the bytes
  // that would move are sitting right now.
  const matched: string[] = [];
  if (file.matched_label) matched.push(file.matched_label);
  if (file.matched_slot) matched.push(file.matched_slot);
  if (file.matched_photo_id !== null) matched.push(`photo #${file.matched_photo_id}`);
  if (file.source === "inbox") matched.push("bytes from the queued inbox original");

  const canAct = file.action === "duplicate" && file.matched_photo_id !== null;

  return (
    <li className="flex flex-wrap items-center gap-x-3 gap-y-1 px-4 py-2">
      {file.matched_thumbnail_url ? (
        <img
          src={absoluteMediaUrl(file.matched_thumbnail_url)}
          alt=""
          className="h-10 w-10 shrink-0 rounded-md border border-slate-200 object-cover"
        />
      ) : null}
      <span className={`inline-flex rounded-full px-2 py-0.5 text-xs font-medium ${tone}`}>
        {file.action}
      </span>
      <span className="font-mono text-xs text-slate-700">{file.file}</span>
      {file.message ? <span className="text-xs text-slate-500">{file.message}</span> : null}
      {facts.length > 0 ? (
        <span className="text-xs text-slate-400">{facts.join(" · ")}</span>
      ) : null}
      {matched.length > 0 ? (
        <span className="text-xs font-medium text-slate-700">{matched.join(" · ")}</span>
      ) : null}
      {canAct ? (
        <span className="ml-auto flex items-center gap-2">
          {file.reason ? <span className="text-xs text-slate-400">{file.reason}</span> : null}
          <button
            type="button"
            className={ALLOW_BUTTON_CLASS}
            disabled={busy || !file.can_allow_orphan}
            title={
              file.can_allow_orphan
                ? "Park the already-ingested photo in the Orphan Tray"
                : (file.reason ?? undefined)
            }
            onClick={() => onAllowOrphan(file)}
          >
            {file.already_orphaned ? "In the Orphan Tray" : "Allow to orphans"}
          </button>
        </span>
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
  files,
  detailLoading,
  onToggle,
  onPageChange,
  onAllowOrphan,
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
                            {files.length > 0 ? (
                              <ul className="max-h-80 divide-y divide-slate-100 overflow-y-auto">
                                {files.map((file) => (
                                  <FileRow
                                    key={`${file.index}-${file.file}`}
                                    file={file}
                                    busy={busy}
                                    onAllowOrphan={onAllowOrphan}
                                  />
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
