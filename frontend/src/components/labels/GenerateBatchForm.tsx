import { useEffect, useState } from "react";
import type { FormEvent } from "react";

import type { LayoutPresetInfo, SkuBatchCreatePayload } from "../../api/types";

interface GenerateBatchFormProps {
  layouts: LayoutPresetInfo[];
  defaultLayout: string;
  busy: boolean;
  /** Resolves `true` when the batch was created, so the form can clear its label. */
  onCreate: (payload: SkuBatchCreatePayload) => Promise<boolean>;
}

const DEFAULT_COUNT = 30;
const DEFAULT_QR_MM = 25;
const MIN_COUNT = 1;
const MAX_COUNT = 500;

const FIELD_CLASS =
  "w-full rounded-lg border border-slate-300 bg-white px-3 py-2 text-sm text-slate-900 " +
  "shadow-sm outline-none focus:border-brand-500 focus:ring-2 focus:ring-brand-100";
const LABEL_CLASS = "mb-1 block text-xs font-medium uppercase tracking-wide text-slate-500";

export function GenerateBatchForm({
  layouts,
  defaultLayout,
  busy,
  onCreate,
}: GenerateBatchFormProps) {
  const [prefix, setPrefix] = useState("SKU");
  const [count, setCount] = useState(DEFAULT_COUNT);
  const [layout, setLayout] = useState(defaultLayout);
  const [label, setLabel] = useState("");
  const [qrSize, setQrSize] = useState(DEFAULT_QR_MM);
  const [includeText, setIncludeText] = useState(true);

  // Keep the selector valid when the preset list or the configured default changes.
  useEffect(() => {
    if (layouts.length === 0) return;
    setLayout((current) =>
      layouts.some((preset) => preset.key === current) ? current : defaultLayout,
    );
  }, [defaultLayout, layouts]);

  const selected = layouts.find((preset) => preset.key === layout);
  const pageCount = selected ? Math.max(1, Math.ceil(count / selected.per_page)) : 1;

  const handleSubmit = async (event: FormEvent) => {
    event.preventDefault();
    const created = await onCreate({
      count,
      prefix: prefix.trim() === "" ? undefined : prefix.trim(),
      layout: layout || undefined,
      qr_size_mm: qrSize,
      include_text: includeText,
      label: label.trim() === "" ? undefined : label.trim(),
    });
    if (created) {
      setLabel("");
    }
  };

  return (
    <form
      onSubmit={handleSubmit}
      className="rounded-xl border border-slate-200 bg-white p-4 shadow-sm"
    >
      <div className="mb-4 flex flex-wrap items-start justify-between gap-2">
        <div>
          <h3 className="text-sm font-semibold text-slate-900">Generate a label batch</h3>
          <p className="mt-0.5 text-xs text-slate-500">
            Codes come from the atomic SKU counter — a code is never reused, even after a
            void.
          </p>
        </div>
        <span className="rounded-full bg-slate-100 px-2 py-0.5 text-xs font-medium text-slate-500">
          {pageCount} page{pageCount === 1 ? "" : "s"}
        </span>
      </div>

      <div className="grid gap-3 sm:grid-cols-2 lg:grid-cols-3">
        <div>
          <label className={LABEL_CLASS} htmlFor="batch-prefix">
            Prefix
          </label>
          <input
            id="batch-prefix"
            className={FIELD_CLASS}
            value={prefix}
            maxLength={16}
            onChange={(event) => setPrefix(event.target.value.toUpperCase())}
            placeholder="SKU"
            autoComplete="off"
          />
        </div>

        <div>
          <label className={LABEL_CLASS} htmlFor="batch-count">
            Count ({MIN_COUNT}–{MAX_COUNT})
          </label>
          <input
            id="batch-count"
            className={FIELD_CLASS}
            type="number"
            min={MIN_COUNT}
            max={MAX_COUNT}
            value={count}
            onChange={(event) => setCount(Number(event.target.value))}
          />
        </div>

        <div>
          <label className={LABEL_CLASS} htmlFor="batch-layout">
            Layout preset
          </label>
          <select
            id="batch-layout"
            className={FIELD_CLASS}
            value={layout}
            onChange={(event) => setLayout(event.target.value)}
          >
            {layouts.length === 0 ? <option value={defaultLayout}>Loading…</option> : null}
            {layouts.map((preset) => (
              <option key={preset.key} value={preset.key}>
                {preset.name} · {preset.per_page}/page
              </option>
            ))}
          </select>
        </div>

        <div>
          <label className={LABEL_CLASS} htmlFor="batch-qr-size">
            QR size (mm)
          </label>
          <input
            id="batch-qr-size"
            className={FIELD_CLASS}
            type="number"
            min={10}
            max={60}
            value={qrSize}
            onChange={(event) => setQrSize(Number(event.target.value))}
          />
        </div>

        <div>
          <label className={LABEL_CLASS} htmlFor="batch-label">
            Batch label (optional)
          </label>
          <input
            id="batch-label"
            className={FIELD_CLASS}
            value={label}
            maxLength={120}
            onChange={(event) => setLabel(event.target.value)}
            placeholder="Kitchen shelf, week 32…"
          />
        </div>

        <label className="flex items-end gap-2 pb-2 text-sm text-slate-600">
          <input
            type="checkbox"
            className="h-4 w-4 rounded border-slate-300 text-brand-600 focus:ring-brand-500"
            checked={includeText}
            onChange={(event) => setIncludeText(event.target.checked)}
          />
          Print SKU text under QR
        </label>
      </div>

      <div className="mt-4 flex flex-wrap items-center justify-between gap-3">
        <p className="text-xs text-slate-500">
          {selected ? selected.description : "Pick a preset to see its sheet size."}
        </p>
        <button
          type="submit"
          disabled={busy}
          className="rounded-lg bg-brand-600 px-4 py-2 text-sm font-medium text-white shadow-sm transition-colors hover:bg-brand-700 disabled:cursor-not-allowed disabled:opacity-50"
        >
          {busy ? "Generating…" : "Generate labels"}
        </button>
      </div>
    </form>
  );
}
