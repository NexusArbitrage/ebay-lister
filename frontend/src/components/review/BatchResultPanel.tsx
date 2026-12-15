/**
 * The per-SKU ledger of one batch action (postage, approve, publish or AI generation).
 *
 * One shared panel for all four batch actions so a skipped or failed row always looks the
 * same wherever it came from: badge, clickable SKU, then the backend's code/message (and for
 * an approval failure, each field message). Clicking a SKU opens that product in the editor —
 * a failed approval lands straight on the draft that needs fixing.
 */

import type { BatchActionResponse, BatchItemResult } from "../../api/types";

interface BatchResultPanelProps {
  title: string;
  result: BatchActionResponse;
  onOpen: (productId: number) => void;
  onDismiss: () => void;
}

const OUTCOME_STYLES: Record<BatchItemResult["outcome"], string> = {
  SUCCEEDED: "bg-emerald-50 text-emerald-700",
  SKIPPED: "bg-amber-50 text-amber-700",
  FAILED: "bg-rose-50 text-rose-700",
};

const OUTCOME_LABELS: Record<BatchItemResult["outcome"], string> = {
  SUCCEEDED: "done",
  SKIPPED: "skipped",
  FAILED: "failed",
};

export function BatchResultPanel({
  title,
  result,
  onOpen,
  onDismiss,
}: BatchResultPanelProps) {
  return (
    <section
      aria-label={title}
      className="rounded-xl border border-slate-200 bg-white p-3 shadow-sm"
    >
      <div className="mb-2 flex items-start justify-between gap-2">
        <div>
          <h3 className="text-sm font-semibold text-slate-900">{title}</h3>
          <p className="text-xs text-slate-500">
            <span className="text-emerald-700">{result.succeeded} succeeded</span>
            {" · "}
            <span className="text-amber-700">{result.skipped} skipped</span>
            {" · "}
            <span className="text-rose-700">{result.failed} failed</span>
            {" of "}
            {result.total}
          </p>
        </div>
        <button
          type="button"
          onClick={onDismiss}
          className="rounded-md border border-slate-300 px-2 py-1 text-xs text-slate-500 hover:bg-slate-50"
        >
          Dismiss
        </button>
      </div>

      {result.results.length === 0 ? (
        <p className="text-xs text-slate-400">No products were reported.</p>
      ) : (
        <ul className="grid max-h-64 gap-1 overflow-y-auto">
          {result.results.map((row) => (
            <li
              key={row.product_id}
              className="flex items-start gap-2 rounded-lg border border-slate-100 px-2 py-1.5 text-xs"
            >
              <span
                className={`mt-0.5 shrink-0 rounded px-1.5 py-0.5 text-[10px] font-semibold uppercase ${OUTCOME_STYLES[row.outcome]}`}
              >
                {OUTCOME_LABELS[row.outcome]}
              </span>
              <div className="min-w-0 flex-1">
                <button
                  type="button"
                  onClick={() => onOpen(row.product_id)}
                  className="font-mono text-xs font-semibold text-brand-700 underline-offset-2 hover:underline"
                  title="Open this product in the editor"
                >
                  {row.sku_code ?? `#${row.product_id}`}
                </button>
                {row.message ? (
                  <p className="text-slate-600">{row.message}</p>
                ) : null}
                {row.fields ? (
                  <ul className="mt-0.5 grid gap-0.5 text-rose-600">
                    {Object.entries(row.fields).map(([field, message]) => (
                      <li key={field}>
                        <span className="font-mono">{field}</span>: {message}
                      </li>
                    ))}
                  </ul>
                ) : null}
                {row.code && !row.message ? (
                  <p className="text-slate-400">{row.code}</p>
                ) : null}
              </div>
            </li>
          ))}
        </ul>
      )}
    </section>
  );
}
