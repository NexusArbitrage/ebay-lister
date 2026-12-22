/**
 * "Import bank CSV" — the tolerant statement reader, preview first (Phase 2A, 0 Dotb calls).
 *
 * Paste or load a bank statement CSV: `POST /vinted/payouts/import/preview` parses it and
 * proposes a match for every credit line **without writing anything**. Lines whose description
 * or reference names Vinted / Mangopay / Dotb are flagged and selected by default; the owner
 * can widen the selection to every credit, then confirm with `POST /vinted/payouts/import`
 * (idempotent: re-importing the same file changes nothing).
 */

import { useState } from "react";

import { ApiError } from "../../api/client";
import { vintedApi } from "../../api/endpoints";
import type {
  VintedBankCsvImportResult,
  VintedBankCsvPreview,
} from "../../api/types";
import { formatMoney } from "../review/reviewOptions";

interface ImportBankCsvDialogProps {
  onCancel: () => void;
  onImported: (result: VintedBankCsvImportResult) => void;
}

function errorMessage(error: unknown): string {
  if (error instanceof ApiError) return error.message;
  return error instanceof Error ? error.message : "Request failed";
}

export function ImportBankCsvDialog({ onCancel, onImported }: ImportBankCsvDialogProps) {
  const [csv, setCsv] = useState("");
  const [preview, setPreview] = useState<VintedBankCsvPreview | null>(null);
  const [selected, setSelected] = useState<Set<number>>(new Set());
  const [showAllCredits, setShowAllCredits] = useState(false);
  const [loading, setLoading] = useState(false);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);

  const runPreview = async () => {
    setLoading(true);
    setError(null);
    try {
      const response = await vintedApi.previewBankCsv(csv);
      setPreview(response);
      setSelected(
        new Set(response.rows.filter((row) => row.selected_by_default).map((row) => row.row_index)),
      );
    } catch (failure) {
      setPreview(null);
      setError(errorMessage(failure));
    } finally {
      setLoading(false);
    }
  };

  const loadFile = (file: File | undefined) => {
    if (!file) return;
    const reader = new FileReader();
    reader.onload = () => {
      setCsv(String(reader.result ?? ""));
      setPreview(null);
      setError(null);
    };
    reader.onerror = () => setError("The file could not be read.");
    reader.readAsText(file);
  };

  const toggleRow = (rowIndex: number) => {
    setSelected((current) => {
      const next = new Set(current);
      if (next.has(rowIndex)) {
        next.delete(rowIndex);
      } else {
        next.add(rowIndex);
      }
      return next;
    });
  };

  const confirm = async () => {
    setBusy(true);
    setError(null);
    try {
      const result = await vintedApi.importBankCsv({
        csv,
        rows: [...selected].map((rowIndex) => ({ row_index: rowIndex })),
      });
      onImported(result);
    } catch (failure) {
      setError(errorMessage(failure));
    } finally {
      setBusy(false);
    }
  };

  const rows = preview?.rows ?? [];
  const visibleRows = showAllCredits ? rows : rows.filter((row) => row.is_vinted_candidate);

  return (
    <div
      className="fixed inset-0 z-50 flex items-center justify-center bg-slate-900/40 p-4"
      role="dialog"
      aria-modal="true"
      aria-labelledby="vinted-import-csv-title"
    >
      <div className="flex max-h-[92vh] w-full max-w-3xl flex-col overflow-y-auto rounded-xl bg-white p-5 shadow-xl">
        <h2 id="vinted-import-csv-title" className="text-base font-semibold text-slate-900">
          Import a bank statement CSV
        </h2>
        <p className="mt-1 text-sm text-slate-600">
          Paste the statement (or load the file). The preview parses it, flags the lines that
          look like Vinted, and proposes a match — nothing is written until you confirm.
        </p>

        <div className="mt-3 flex flex-wrap items-center gap-2">
          <label className="cursor-pointer rounded-lg border border-slate-300 bg-white px-3 py-1.5 text-xs font-medium text-slate-700 hover:bg-slate-50">
            Load CSV file…
            <input
              type="file"
              accept=".csv,text/csv,text/plain"
              className="hidden"
              onChange={(event) => loadFile(event.target.files?.[0])}
            />
          </label>
          <button
            type="button"
            onClick={() => void runPreview()}
            disabled={loading || csv.trim() === ""}
            className="rounded-lg bg-brand-600 px-3 py-1.5 text-xs font-semibold text-white hover:bg-brand-700 disabled:opacity-50"
          >
            {loading ? "Parsing…" : "Preview (0 writes)"}
          </button>
          {preview ? (
            <label className="flex items-center gap-1.5 text-[11px] text-slate-600">
              <input
                type="checkbox"
                checked={showAllCredits}
                onChange={(event) => setShowAllCredits(event.target.checked)}
                className="h-3.5 w-3.5 rounded border-slate-300 text-brand-600"
              />
              Show all credits ({preview.total_rows} row(s), {preview.vinted_candidates} Vinted)
            </label>
          ) : null}
        </div>

        <textarea
          value={csv}
          onChange={(event) => {
            setCsv(event.target.value);
            setPreview(null);
          }}
          rows={6}
          spellCheck={false}
          placeholder={"Date,Description,Reference,Amount\n21/12/2026,VINTED PAYOUT,VT-1,38.00"}
          className="mt-2 w-full rounded-lg border border-slate-300 px-3 py-2 font-mono text-[11px] text-slate-700"
        />

        {preview ? (
          <div className="mt-3">
            {visibleRows.length === 0 ? (
              <p className="rounded-lg bg-slate-50 px-3 py-2 text-xs text-slate-600">
                No Vinted-looking credit line in this statement — tick “Show all credits” to see
                every credit row.
              </p>
            ) : (
              <div className="max-h-64 overflow-y-auto rounded-lg border border-slate-200">
                <table className="min-w-full text-left text-[11px]">
                  <thead className="sticky top-0 bg-slate-50 text-[10px] uppercase tracking-wide text-slate-500">
                    <tr>
                      <th className="px-2 py-1" />
                      <th className="px-2 py-1">Date</th>
                      <th className="px-2 py-1 text-right">Amount</th>
                      <th className="px-2 py-1">Description</th>
                      <th className="px-2 py-1">Reference</th>
                      <th className="px-2 py-1">Match</th>
                    </tr>
                  </thead>
                  <tbody className="divide-y divide-slate-100">
                    {visibleRows.map((row) => (
                      <tr key={row.row_index}>
                        <td className="px-2 py-1">
                          <input
                            type="checkbox"
                            checked={selected.has(row.row_index)}
                            disabled={row.already_recorded}
                            onChange={() => toggleRow(row.row_index)}
                            className="h-3.5 w-3.5 rounded border-slate-300 text-brand-600 disabled:opacity-40"
                          />
                        </td>
                        <td className="px-2 py-1 tabular-nums text-slate-600">
                          {row.payout_date.slice(0, 10)}
                        </td>
                        <td className="px-2 py-1 text-right font-semibold tabular-nums text-slate-900">
                          {formatMoney(row.amount_cents, row.currency)}
                        </td>
                        <td className="max-w-[16rem] truncate px-2 py-1 text-slate-600">
                          {row.description || "—"}
                        </td>
                        <td className="px-2 py-1 text-slate-500">{row.reference || "—"}</td>
                        <td className="px-2 py-1">
                          <div className="flex flex-wrap items-center gap-1">
                            <span
                              className={`rounded-full px-1.5 py-0.5 text-[10px] font-semibold ${
                                row.proposal.strategy === "UNMATCHED"
                                  ? "bg-amber-50 text-amber-800"
                                  : "bg-emerald-50 text-emerald-700"
                              }`}
                            >
                              {row.proposal.strategy}
                            </span>
                            {row.proposal.matched.length > 0 ? (
                              <span className="text-[10px] text-slate-500">
                                {row.proposal.matched.length} order(s)
                              </span>
                            ) : null}
                            {row.already_recorded ? (
                              <span className="rounded-full bg-slate-100 px-1.5 py-0.5 text-[10px] font-semibold text-slate-500">
                                recorded
                              </span>
                            ) : null}
                            {row.is_vinted_candidate ? (
                              <span className="rounded-full bg-sky-50 px-1.5 py-0.5 text-[10px] font-semibold text-sky-700">
                                vinted?
                              </span>
                            ) : null}
                          </div>
                        </td>
                      </tr>
                    ))}
                  </tbody>
                </table>
              </div>
            )}
            <p className="mt-1 text-[11px] text-slate-400">
              {selected.size} line(s) selected · re-importing the same statement changes nothing
              (each row carries a deterministic fingerprint).
            </p>
          </div>
        ) : null}

        {error ? (
          <p className="mt-3 rounded-lg border border-rose-200 bg-rose-50 px-3 py-2 text-xs text-rose-700">
            {error}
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
            onClick={() => void confirm()}
            disabled={busy || preview === null || selected.size === 0}
            className="rounded-lg bg-brand-600 px-4 py-1.5 text-xs font-semibold text-white hover:bg-brand-700 disabled:opacity-50"
          >
            {busy ? "Importing…" : `Import ${selected.size} line(s)`}
          </button>
        </div>
      </div>
    </div>
  );
}
