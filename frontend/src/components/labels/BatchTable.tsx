import { skuApi } from "../../api/endpoints";
import type { SkuBatch } from "../../api/types";

interface BatchTableProps {
  batches: SkuBatch[];
  busy: boolean;
  onRegenerate: (batchId: number) => void;
  onVoidUnassigned: (batch: SkuBatch) => void;
}

const BUTTON_CLASS =
  "rounded-md border border-slate-300 bg-white px-2.5 py-1 text-xs font-medium text-slate-700 " +
  "transition-colors hover:border-slate-400 hover:bg-slate-50 disabled:cursor-not-allowed " +
  "disabled:opacity-40";
const LINK_CLASS =
  "rounded-md bg-brand-600 px-2.5 py-1 text-xs font-medium text-white transition-colors " +
  "hover:bg-brand-700";

function formatTimestamp(value: string): string {
  const parsed = new Date(value);
  return Number.isNaN(parsed.getTime()) ? value : parsed.toLocaleString();
}

export function BatchTable({
  batches,
  busy,
  onRegenerate,
  onVoidUnassigned,
}: BatchTableProps) {
  if (batches.length === 0) {
    return (
      <div className="rounded-xl border border-dashed border-slate-300 bg-white px-6 py-8 text-center">
        <h3 className="text-sm font-semibold text-slate-800">No label batches yet</h3>
        <p className="mx-auto mt-1 max-w-md text-sm text-slate-500">
          Generate a batch above, open the PDF, and stick one label on the first photo of
          each item before you shoot the rest.
        </p>
      </div>
    );
  }

  return (
    <div className="overflow-hidden rounded-xl border border-slate-200 bg-white shadow-sm">
      {/* Bounded height: growing batch history must not push the directory off the page. */}
      <div className="max-h-72 overflow-auto">
        <table className="min-w-full divide-y divide-slate-200 text-sm">
          <thead className="bg-slate-50 text-left text-xs uppercase tracking-wide text-slate-500">
            <tr>
              <th className="sticky top-0 bg-slate-50 px-4 py-2 font-medium">Batch</th>
              <th className="sticky top-0 bg-slate-50 px-4 py-2 font-medium">Codes</th>
              <th className="sticky top-0 bg-slate-50 px-4 py-2 font-medium">Layout</th>
              <th className="sticky top-0 bg-slate-50 px-4 py-2 font-medium">Created</th>
              <th className="sticky top-0 bg-slate-50 px-4 py-2 font-medium">Status</th>
              <th className="sticky top-0 bg-slate-50 px-4 py-2 text-right font-medium">Actions</th>
            </tr>
          </thead>
          <tbody className="divide-y divide-slate-100">
            {batches.map((batch) => (
              <tr key={batch.id} className="align-top">
                <td className="px-4 py-3">
                  <p className="font-medium text-slate-900">
                    {batch.label ?? `Batch #${batch.id}`}
                  </p>
                  <p className="text-xs text-slate-400">
                    #{batch.id} · {batch.page_count} page
                    {batch.page_count === 1 ? "" : "s"} · QR {batch.qr_size_mm} mm
                  </p>
                </td>
                <td className="px-4 py-3">
                  <p className="font-mono text-xs text-slate-700">
                    {batch.first_code} – {batch.last_code}
                  </p>
                  <p className="text-xs text-slate-400">{batch.count} codes</p>
                </td>
                <td className="px-4 py-3">
                  <p className="text-slate-700">{batch.layout_name}</p>
                  <p className="text-xs text-slate-400">{batch.layout}</p>
                </td>
                <td className="px-4 py-3 text-xs text-slate-500">
                  {formatTimestamp(batch.created_at)}
                </td>
                <td className="px-4 py-3 text-xs">
                  <span className="mr-1 inline-flex rounded-full bg-emerald-50 px-2 py-0.5 text-emerald-700">
                    {batch.generated} unused
                  </span>
                  <span className="mr-1 inline-flex rounded-full bg-brand-50 px-2 py-0.5 text-brand-700">
                    {batch.assigned} used
                  </span>
                  <span className="inline-flex rounded-full bg-slate-100 px-2 py-0.5 text-slate-500">
                    {batch.voided} void
                  </span>
                </td>
                <td className="px-4 py-3">
                  <div className="flex flex-wrap items-center justify-end gap-1.5">
                    <a
                      className={LINK_CLASS}
                      href={skuApi.labelSheetUrl(batch)}
                      target="_blank"
                      rel="noreferrer"
                    >
                      {batch.pdf_available ? "Download PDF" : "Generate PDF"}
                    </a>
                    <button
                      type="button"
                      className={BUTTON_CLASS}
                      disabled={busy}
                      onClick={() => onRegenerate(batch.id)}
                    >
                      Regenerate
                    </button>
                    <button
                      type="button"
                      className={BUTTON_CLASS}
                      disabled={busy || batch.generated === 0}
                      onClick={() => onVoidUnassigned(batch)}
                    >
                      Void unused
                    </button>
                  </div>
                </td>
              </tr>
            ))}
          </tbody>
        </table>
      </div>
    </div>
  );
}
