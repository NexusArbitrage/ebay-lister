import { skuApi } from "../../api/endpoints";
import type { Sku, SkuStatus } from "../../api/types";

interface SkuDirectoryProps {
  skus: Sku[];
  total: number;
  page: number;
  pageSize: number;
  status: SkuStatus | "ALL";
  query: string;
  busy: boolean;
  onStatusChange: (status: SkuStatus | "ALL") => void;
  onQueryChange: (query: string) => void;
  onPageChange: (page: number) => void;
  onVoid: (code: string) => void;
  /** Put a row into the on-demand print list above (copies are edited there). */
  onAddToPrint: (code: string) => void;
}

const STATUS_FILTERS: readonly (SkuStatus | "ALL")[] = [
  "ALL",
  "GENERATED",
  "ASSIGNED",
  "VOID",
];

const STATUS_BADGE: Record<SkuStatus, string> = {
  GENERATED: "bg-emerald-50 text-emerald-700",
  ASSIGNED: "bg-brand-50 text-brand-700",
  VOID: "bg-slate-100 text-slate-500",
};

const BUTTON_CLASS =
  "rounded-md border border-slate-300 bg-white px-2.5 py-1 text-xs font-medium text-slate-700 " +
  "transition-colors hover:border-slate-400 hover:bg-slate-50 disabled:cursor-not-allowed " +
  "disabled:opacity-40";

export function SkuDirectory({
  skus,
  total,
  page,
  pageSize,
  status,
  query,
  busy,
  onStatusChange,
  onQueryChange,
  onPageChange,
  onVoid,
  onAddToPrint,
}: SkuDirectoryProps) {
  const pageCount = Math.max(1, Math.ceil(total / pageSize));
  const firstRow = total === 0 ? 0 : (page - 1) * pageSize + 1;
  const lastRow = Math.min(total, page * pageSize);

  return (
    <section className="rounded-xl border border-slate-200 bg-white shadow-sm">
      <div className="flex flex-wrap items-end justify-between gap-3 border-b border-slate-100 p-4">
        <div>
          <h3 className="text-sm font-semibold text-slate-900">SKU directory</h3>
          <p className="mt-0.5 text-xs text-slate-500">
            Every printed code. Reprint a single label or void an unused one.
          </p>
        </div>
        <div className="flex flex-wrap items-center gap-2">
          <div className="flex rounded-lg border border-slate-200 p-0.5">
            {STATUS_FILTERS.map((option) => (
              <button
                key={option}
                type="button"
                onClick={() => onStatusChange(option)}
                className={[
                  "rounded-md px-2.5 py-1 text-xs font-medium transition-colors",
                  option === status
                    ? "bg-slate-900 text-white"
                    : "text-slate-600 hover:bg-slate-100",
                ].join(" ")}
              >
                {option}
              </button>
            ))}
          </div>
          <input
            type="search"
            value={query}
            placeholder="Search code…"
            onChange={(event) => onQueryChange(event.target.value)}
            className="w-40 rounded-lg border border-slate-300 px-3 py-1.5 text-sm outline-none focus:border-brand-500 focus:ring-2 focus:ring-brand-100"
          />
        </div>
      </div>

      {skus.length === 0 ? (
        <p className="px-4 py-8 text-center text-sm text-slate-500">
          No codes match this filter yet.
        </p>
      ) : (
        <div className="overflow-x-auto">
          <table className="min-w-full divide-y divide-slate-200 text-sm">
            <thead className="bg-slate-50 text-left text-xs uppercase tracking-wide text-slate-500">
              <tr>
                <th className="px-4 py-2 font-medium">Code</th>
                <th className="px-4 py-2 font-medium">Status</th>
                <th className="px-4 py-2 font-medium">Issued</th>
                <th className="px-4 py-2 text-right font-medium">Actions</th>
              </tr>
            </thead>
            <tbody className="divide-y divide-slate-100">
              {skus.map((sku) => (
                <tr key={sku.id}>
                  <td className="px-4 py-2.5 font-mono text-xs text-slate-800">{sku.code}</td>
                  <td className="px-4 py-2.5">
                    <span
                      className={`inline-flex rounded-full px-2 py-0.5 text-xs font-medium ${STATUS_BADGE[sku.status]}`}
                    >
                      {sku.status}
                    </span>
                  </td>
                  <td className="px-4 py-2.5 text-xs text-slate-500">
                    {new Date(sku.created_at).toLocaleDateString()}
                  </td>
                  <td className="px-4 py-2.5">
                    <div className="flex items-center justify-end gap-1.5">
                      <button
                        type="button"
                        className={BUTTON_CLASS}
                        disabled={busy || sku.status === "VOID"}
                        title={
                          sku.status === "VOID"
                            ? "A voided code is burnt — its label could never be scanned in."
                            : "Add this code to the on-demand print list above"
                        }
                        onClick={() => onAddToPrint(sku.code)}
                      >
                        Add to print list
                      </button>
                      <a
                        className={BUTTON_CLASS}
                        href={skuApi.singleLabelUrl(sku.code)}
                        target="_blank"
                        rel="noreferrer"
                      >
                        Label PDF
                      </a>
                      <button
                        type="button"
                        className={BUTTON_CLASS}
                        disabled={busy || sku.status !== "GENERATED"}
                        onClick={() => onVoid(sku.code)}
                      >
                        Void
                      </button>
                    </div>
                  </td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      )}

      <div className="flex flex-wrap items-center justify-between gap-2 border-t border-slate-100 px-4 py-3 text-xs text-slate-500">
        <span>
          {firstRow}–{lastRow} of {total} codes
        </span>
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
    </section>
  );
}
