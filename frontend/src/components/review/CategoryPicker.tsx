/**
 * Category search over the **local** eBay cache (`GET /api/v1/ebay/categories?q=`).
 *
 * The picker is the one widget in the review page that fetches for itself: typing must feel
 * instant, and the endpoint it calls is a SQLite query (0 eBay calls), so parking the
 * debounce and the dropdown state here keeps the page's request logic focused on the
 * product-mutating calls that actually need ordering (save → approve).
 *
 * When the cache is empty the widget says so and points at Settings, and the manual
 * category-id input next to it stays usable — exactly the "Step 5 works standalone" case.
 */

import { useEffect, useRef, useState } from "react";

import { ApiError } from "../../api/client";
import { ebayApi } from "../../api/endpoints";
import type { EbayCategory } from "../../api/types";

const DEBOUNCE_MS = 250;

interface CategoryPickerProps {
  /** The currently selected category id (may have been typed in manually). */
  categoryId: string;
  /** The label to show for the current selection. */
  categoryName: string;
  disabled?: boolean;
  error?: string;
  onSelect: (selection: { categoryId: string; categoryName: string }) => void;
}

export function CategoryPicker({
  categoryId,
  categoryName,
  disabled = false,
  error,
  onSelect,
}: CategoryPickerProps) {
  const [query, setQuery] = useState("");
  const [results, setResults] = useState<EbayCategory[]>([]);
  const [cachedTotal, setCachedTotal] = useState<number | null>(null);
  const [loading, setLoading] = useState(false);
  const [message, setMessage] = useState<string | null>(null);
  const [open, setOpen] = useState(false);
  const abortRef = useRef<AbortController | null>(null);

  useEffect(() => {
    return () => abortRef.current?.abort();
  }, []);

  useEffect(() => {
    const trimmed = query.trim();
    if (trimmed.length < 2) {
      setResults([]);
      setLoading(false);
      setMessage(null);
      return;
    }

    const timer = window.setTimeout(() => {
      abortRef.current?.abort();
      const controller = new AbortController();
      abortRef.current = controller;
      setLoading(true);
      void ebayApi
        .searchCategories(trimmed, { signal: controller.signal })
        .then((response) => {
          setResults(response.items);
          setCachedTotal(response.cached);
          setOpen(true);
          setMessage(
            response.cached === 0
              ? "No categories are cached yet — run “Sync Categories” on the Settings page."
              : response.items.length === 0
                ? "No cached category matches that search."
                : null,
          );
        })
        .catch((error: unknown) => {
          if (error instanceof DOMException && error.name === "AbortError") return;
          setMessage(error instanceof ApiError ? error.message : "Category search failed");
        })
        .finally(() => setLoading(false));
    }, DEBOUNCE_MS);

    return () => window.clearTimeout(timer);
  }, [query]);

  const choose = (category: EbayCategory) => {
    onSelect({ categoryId: category.category_id, categoryName: category.name });
    setOpen(false);
    setQuery("");
    setResults([]);
  };

  return (
    <div className="grid gap-1 text-xs font-medium text-slate-600">
      <div className="flex items-center justify-between">
        <span>Category</span>
        {categoryId ? (
          <span className="font-mono text-[11px] font-normal text-slate-500">
            {categoryId}
            {categoryName ? ` · ${categoryName}` : ""}
          </span>
        ) : (
          <span className="font-normal text-amber-600">not set</span>
        )}
      </div>

      <input
        type="search"
        value={query}
        disabled={disabled}
        placeholder="Search the cached eBay categories (e.g. t-shirt)"
        onChange={(event) => setQuery(event.target.value)}
        onFocus={() => setOpen(results.length > 0)}
        onKeyDown={(event) => {
          if (event.key === "Escape") setOpen(false);
          if (event.key === "Enter" && open && results.length > 0) {
            event.preventDefault();
            choose(results[0]);
          }
        }}
        className={[
          "rounded-lg border px-3 py-2 text-sm text-slate-900 outline-none focus:ring-2",
          error
            ? "border-rose-300 focus:border-rose-400 focus:ring-rose-100"
            : "border-slate-300 focus:border-brand-500 focus:ring-brand-100",
        ].join(" ")}
      />

      {open && results.length > 0 ? (
        <ul className="max-h-56 overflow-y-auto rounded-lg border border-slate-200 bg-white py-1 shadow-sm">
          {results.map((category) => (
            <li key={category.category_id}>
              <button
                type="button"
                onClick={() => choose(category)}
                className="flex w-full items-baseline justify-between gap-3 px-3 py-1.5 text-left text-xs hover:bg-brand-50"
              >
                <span className="truncate text-slate-700">{category.full_path ?? category.name}</span>
                <span className="shrink-0 font-mono text-[11px] text-slate-400">
                  {category.category_id}
                </span>
              </button>
            </li>
          ))}
        </ul>
      ) : null}

      {loading ? <span className="font-normal text-slate-400">Searching the cache…</span> : null}
      {message ? <span className="font-normal text-slate-500">{message}</span> : null}
      {cachedTotal !== null && cachedTotal > 0 && !message ? (
        <span className="font-normal text-slate-400">{cachedTotal} categories cached</span>
      ) : null}
      {error ? <span className="font-normal text-rose-600">{error}</span> : null}
    </div>
  );
}
