/**
 * Print labels for specific codes, on demand, as many copies as asked for.
 *
 * This is a *reprint*: unlike the batch form above it mints nothing, caches nothing and never
 * touches a batch's `pdf_path`. The PDF is built from exactly the codes in the list, in list
 * order, with each code repeated for its copies — so two copies of `SKU-0007` land in adjacent
 * cells. The list is filled either by the search box here or by the directory's "Add to print
 * list" button (the page owns the list so both can reach it).
 */

import { useEffect, useState } from "react";

import { blobUrl, saveBlob } from "../../api/client";
import { skuApi } from "../../api/endpoints";
import type { LayoutPresetInfo, Sku } from "../../api/types";

/** One line of the print list: a code and how many copies of it. */
export interface PrintListItem {
  code: string;
  copies: number;
}

interface PrintLabelsPanelProps {
  layouts: LayoutPresetInfo[];
  defaultLayout: string;
  /** Owned by the page, so the directory's "Add to print" can append to it. */
  items: PrintListItem[];
  onItemsChange: (items: PrintListItem[]) => void;
}

/** Mirrors the API caps (`schemas/sku.py` + `sku_service`). */
const MAX_COPIES = 50;
const MAX_LABELS = 500;
const MIN_QR_MM = 10;
const MAX_QR_MM = 60;
/** Long enough that typing a code is one search, short enough to feel live. */
const SEARCH_DEBOUNCE_MS = 250;
const SEARCH_PAGE_SIZE = 8;

const FIELD_CLASS =
  "w-full rounded-lg border border-slate-300 bg-white px-3 py-2 text-sm text-slate-900 " +
  "shadow-sm outline-none focus:border-brand-500 focus:ring-2 focus:ring-brand-100";
const LABEL_CLASS = "mb-1 block text-xs font-medium uppercase tracking-wide text-slate-500";
const SMALL_BUTTON_CLASS =
  "rounded-md border border-slate-300 bg-white px-2.5 py-1 text-xs font-medium text-slate-700 " +
  "transition-colors hover:border-slate-400 hover:bg-slate-50 disabled:cursor-not-allowed " +
  "disabled:opacity-40";

function describeError(error: unknown): string {
  return error instanceof Error ? error.message : "Something went wrong.";
}

export function PrintLabelsPanel({
  layouts,
  defaultLayout,
  items,
  onItemsChange,
}: PrintLabelsPanelProps) {
  const [layout, setLayout] = useState(defaultLayout);
  const [qrSize, setQrSize] = useState<number | null>(null);
  const [search, setSearch] = useState("");
  const [results, setResults] = useState<Sku[]>([]);
  const [searching, setSearching] = useState(false);
  const [searchError, setSearchError] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);

  // Keep the selector valid when the preset list or the configured default changes.
  useEffect(() => {
    if (layouts.length === 0) return;
    setLayout((current) =>
      layouts.some((preset) => preset.key === current) ? current : defaultLayout,
    );
  }, [defaultLayout, layouts]);

  useEffect(() => {
    const trimmed = search.trim();
    if (trimmed === "") {
      setResults([]);
      setSearchError(null);
      return;
    }
    let active = true;
    const timer = window.setTimeout(() => {
      void (async () => {
        setSearching(true);
        try {
          const page = await skuApi.listSkus({
            page: 1,
            pageSize: SEARCH_PAGE_SIZE,
            status: "ALL",
            q: trimmed,
          });
          if (!active) return;
          setResults(page.items);
          setSearchError(null);
        } catch (caught) {
          if (active) setSearchError(describeError(caught));
        } finally {
          if (active) setSearching(false);
        }
      })();
    }, SEARCH_DEBOUNCE_MS);
    return () => {
      active = false;
      window.clearTimeout(timer);
    };
  }, [search]);

  const selected = layouts.find((preset) => preset.key === layout);
  const perPage = selected?.per_page ?? 1;
  const labelCount = items.reduce((total, item) => total + item.copies, 0);
  const pageCount = labelCount === 0 ? 0 : Math.max(1, Math.ceil(labelCount / perPage));
  const overCap = labelCount > MAX_LABELS;

  const setItems = (next: PrintListItem[]) => {
    onItemsChange(next);
    setError(null);
  };

  const addCode = (code: string) => {
    if (items.some((item) => item.code === code)) return;
    setItems([...items, { code, copies: 1 }]);
  };

  const setCopies = (code: string, copies: number) => {
    const clamped = Math.min(MAX_COPIES, Math.max(1, Math.floor(copies) || 1));
    setItems(items.map((item) => (item.code === code ? { ...item, copies: clamped } : item)));
  };

  const removeCode = (code: string) => {
    setItems(items.filter((item) => item.code !== code));
  };

  const print = async () => {
    if (items.length === 0 || overCap || busy) return;
    // Open the tab inside the click: a popup opened after the await would be blocked.
    const tab = window.open("", "_blank");
    setBusy(true);
    setError(null);
    try {
      const blob = await skuApi.printLabels({
        items: items.map((item) => ({ sku_code: item.code, copies: item.copies })),
        layout: layout || undefined,
        qr_size_mm: qrSize ?? undefined,
      });
      if (tab) {
        tab.location.href = blobUrl(blob);
      } else {
        saveBlob(blob, "labels.pdf");
      }
    } catch (caught) {
      tab?.close();
      setError(describeError(caught));
    } finally {
      setBusy(false);
    }
  };

  return (
    <section className="rounded-xl border border-slate-200 bg-white p-4 shadow-sm">
      <div className="mb-4 flex flex-wrap items-start justify-between gap-2">
        <div>
          <h3 className="text-sm font-semibold text-slate-900">Print labels on demand</h3>
          <p className="mt-0.5 text-xs text-slate-500">
            Reprint existing codes without minting new ones. Nothing is cached — pick the codes,
            say how many copies, print.
          </p>
        </div>
        <span className="rounded-full bg-slate-100 px-2 py-0.5 text-xs font-medium text-slate-500">
          {labelCount === 0
            ? "Nothing to print"
            : `${labelCount} label${labelCount === 1 ? "" : "s"} · ${pageCount} page${
                pageCount === 1 ? "" : "s"
              }`}
        </span>
      </div>

      <div className="grid gap-3 sm:grid-cols-2 lg:grid-cols-3">
        <div>
          <label className={LABEL_CLASS} htmlFor="print-sku-search">
            Find a code
          </label>
          <input
            id="print-sku-search"
            type="search"
            className={FIELD_CLASS}
            value={search}
            placeholder="SKU-0007"
            autoComplete="off"
            onChange={(event) => setSearch(event.target.value)}
          />
        </div>

        <div>
          <label className={LABEL_CLASS} htmlFor="print-layout">
            Layout preset
          </label>
          <select
            id="print-layout"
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
          <label className={LABEL_CLASS} htmlFor="print-qr-size">
            QR size (mm)
          </label>
          <input
            id="print-qr-size"
            className={FIELD_CLASS}
            type="number"
            min={MIN_QR_MM}
            max={MAX_QR_MM}
            value={qrSize ?? ""}
            placeholder="Account default"
            onChange={(event) => {
              const raw = event.target.value.trim();
              setQrSize(raw === "" ? null : Number(raw));
            }}
          />
        </div>
      </div>

      {searchError ? (
        <p className="mt-2 text-xs text-rose-600">{searchError}</p>
      ) : search.trim() !== "" ? (
        <div className="mt-3 rounded-lg border border-slate-200">
          {searching ? (
            <p className="px-3 py-2 text-xs text-slate-500">Searching…</p>
          ) : results.length === 0 ? (
            <p className="px-3 py-2 text-xs text-slate-500">
              No code matches “{search.trim()}”.
            </p>
          ) : (
            <ul className="divide-y divide-slate-100">
              {results.map((sku) => {
                const added = items.some((item) => item.code === sku.code);
                const printable = sku.status !== "VOID";
                return (
                  <li
                    key={sku.id}
                    className="flex items-center justify-between gap-2 px-3 py-2"
                  >
                    <span className="font-mono text-xs text-slate-800">{sku.code}</span>
                    <button
                      type="button"
                      className={SMALL_BUTTON_CLASS}
                      disabled={added || !printable}
                      title={
                        printable
                          ? undefined
                          : "A voided code is burnt — its label could never be scanned in."
                      }
                      onClick={() => addCode(sku.code)}
                    >
                      {added ? "In list" : printable ? "Add to print list" : "Void"}
                    </button>
                  </li>
                );
              })}
            </ul>
          )}
        </div>
      ) : null}

      {items.length === 0 ? (
        <p className="mt-4 rounded-lg border border-dashed border-slate-200 px-3 py-4 text-center text-xs text-slate-500">
          No codes picked yet — search above, or use “Add to print list” on a row in the
          directory below.
        </p>
      ) : (
        <div className="mt-4 overflow-x-auto rounded-lg border border-slate-200">
          <table className="min-w-full divide-y divide-slate-200 text-sm">
            <thead className="bg-slate-50 text-left text-xs uppercase tracking-wide text-slate-500">
              <tr>
                <th className="px-3 py-2 font-medium">Code</th>
                <th className="px-3 py-2 font-medium">Copies</th>
                <th className="px-3 py-2 text-right font-medium">Actions</th>
              </tr>
            </thead>
            <tbody className="divide-y divide-slate-100">
              {items.map((item) => (
                <tr key={item.code}>
                  <td className="px-3 py-2 font-mono text-xs text-slate-800">{item.code}</td>
                  <td className="px-3 py-2">
                    <input
                      type="number"
                      min={1}
                      max={MAX_COPIES}
                      value={item.copies}
                      aria-label={`Copies of ${item.code}`}
                      onChange={(event) => setCopies(item.code, Number(event.target.value))}
                      className="w-20 rounded-md border border-slate-300 px-2 py-1 text-sm outline-none focus:border-brand-500 focus:ring-2 focus:ring-brand-100"
                    />
                  </td>
                  <td className="px-3 py-2 text-right">
                    <button
                      type="button"
                      className={SMALL_BUTTON_CLASS}
                      disabled={busy}
                      onClick={() => removeCode(item.code)}
                    >
                      Remove
                    </button>
                  </td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      )}

      {error ? <p className="mt-3 text-xs text-rose-600">{error}</p> : null}
      {overCap ? (
        <p className="mt-3 text-xs text-rose-600">
          {labelCount} labels is over the {MAX_LABELS}-label limit for one PDF — split the
          print.
        </p>
      ) : null}

      <div className="mt-4 flex flex-wrap items-center justify-between gap-3">
        <p className="text-xs text-slate-500">
          {selected ? selected.description : "Pick a preset to see its sheet size."} Copies are
          capped at {MAX_COPIES} per code, {MAX_LABELS} labels per PDF.
        </p>
        <div className="flex items-center gap-2">
          <button
            type="button"
            className={SMALL_BUTTON_CLASS}
            disabled={busy || items.length === 0}
            onClick={() => setItems([])}
          >
            Clear list
          </button>
          <button
            type="button"
            disabled={busy || items.length === 0 || overCap}
            onClick={() => {
              void print();
            }}
            className="rounded-lg bg-brand-600 px-4 py-2 text-sm font-medium text-white shadow-sm transition-colors hover:bg-brand-700 disabled:cursor-not-allowed disabled:opacity-50"
          >
            {busy ? "Rendering…" : "Print labels"}
          </button>
        </div>
      </div>
    </section>
  );
}
