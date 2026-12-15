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
 *
 * eBay category names are long (`"Cameras & Photo > Camera, Drone & Photo Accessories >
 * Camera Lenses & Filters"`) and the identifying part is at the *end* of the breadcrumb, so no
 * option is truncated to one line: the leaf name is bold, the full path wraps underneath it in
 * small grey text, and a `title` carries the whole path for the native tooltip. Only rows with
 * `is_leaf === true` are buttons — parents are rendered muted and inert, because an offer filed
 * under a parent category is refused at publish time.
 */

import { useEffect, useRef, useState } from "react";

import { ApiError } from "../../api/client";
import { ebayApi } from "../../api/endpoints";
import type { CategoryCandidate, EbayCategory } from "../../api/types";

const DEBOUNCE_MS = 250;

/** What picking a leaf hands back to the form (the stored `products.category_path` included). */
export interface CategorySelection {
  categoryId: string;
  categoryName: string;
  /** The full breadcrumb of the chosen leaf, or its bare name when the cache has no path. */
  categoryPath: string;
}

interface CategoryPickerProps {
  /** The currently selected category id (may have been typed in manually). */
  categoryId: string;
  /** The label to show for the current selection. */
  categoryName: string;
  /** The breadcrumb stored for the current selection, echoed under the input. */
  categoryPath?: string;
  /** Who picked the current category: `"manual"`, `"ai"` or `null` (pre-0010 row). */
  categorySource?: "manual" | "ai" | null;
  /** The 3–5 eBay suggestions from the last AI grounding pass (runner-up chips). */
  candidates?: CategoryCandidate[];
  disabled?: boolean;
  error?: string;
  onSelect: (selection: CategorySelection) => void;
  /** Swap to an AI-suggested runner-up (`POST /products/{id}/category`). */
  onSelectCandidate?: (candidate: CategoryCandidate) => void;
}

/**
 * The breadcrumb of a cached row: eBay's `full_path`, falling back to the bare name.
 *
 * `full_path` is nullable (a row cached before the path was resolved), and showing the name
 * still beats an empty second line.
 */
function pathOf(category: EbayCategory): string {
  const path = category.full_path?.trim() ?? "";
  return path || category.name;
}

/**
 * Only a real leaf is selectable. Parent categories are shown for orientation but cannot be
 * chosen: eBay creates the offer and then refuses to publish it, which is a much worse place
 * to find out.
 */
function isSelectableCategory(category: EbayCategory): boolean {
  return category.is_leaf === true;
}

export function CategoryPicker({
  categoryId,
  categoryName,
  categoryPath = "",
  categorySource = null,
  candidates = [],
  disabled = false,
  error,
  onSelect,
  onSelectCandidate,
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
    onSelect({
      categoryId: category.category_id,
      categoryName: category.name,
      categoryPath: pathOf(category),
    });
    setOpen(false);
    setQuery("");
    setResults([]);
  };

  const selectable = results.filter(isSelectableCategory);
  const selectedPath = categoryPath.trim();
  const sourceBadge =
    categorySource === "ai" ? "AI pick" : categorySource === "manual" ? "Manual" : null;
  // Runner-up chips: every suggestion except the one already selected (3–5 at most).
  const runnerUps = candidates.filter((candidate) => candidate.category_id !== categoryId);

  return (
    <div className="grid gap-1 text-xs font-medium text-slate-600">
      <div className="flex items-center justify-between gap-2">
        <span>Category</span>
        {categoryId ? (
          <span className="font-mono text-[11px] font-normal text-slate-500">{categoryId}</span>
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
          // Enter takes the first *selectable* row: the top hit is often a parent category.
          if (event.key === "Enter" && open && selectable.length > 0) {
            event.preventDefault();
            choose(selectable[0]);
          }
        }}
        className={[
          "rounded-lg border px-3 py-2 text-sm text-slate-900 outline-none focus:ring-2",
          error
            ? "border-rose-300 focus:border-rose-400 focus:ring-rose-100"
            : "border-slate-300 focus:border-brand-500 focus:ring-brand-100",
        ].join(" ")}
      />

      {categoryId ? (
        <div
          className="rounded-lg border border-slate-200 bg-slate-50 px-2 py-1.5"
          title={selectedPath || undefined}
        >
          <div className="flex items-baseline justify-between gap-2">
            <p className="break-words text-sm font-bold text-slate-900">
              {categoryName.trim() || "Category name not set"}
            </p>
            {sourceBadge ? (
              <span
                className={`shrink-0 rounded-full px-1.5 py-0.5 text-[10px] font-semibold uppercase tracking-wide ${
                  categorySource === "ai"
                    ? "bg-brand-50 text-brand-700"
                    : "bg-slate-200 text-slate-600"
                }`}
              >
                {sourceBadge}
              </span>
            ) : null}
          </div>
          <p className="mt-0.5 whitespace-normal break-words text-[11px] font-normal text-slate-500">
            {selectedPath || "Full path not known yet — search again and pick the leaf to store it."}
          </p>
        </div>
      ) : null}

      {runnerUps.length > 0 ? (
        <div className="flex flex-col gap-1">
          <span className="text-[11px] font-normal text-slate-400">
            Other eBay suggestions — pick one to switch (saved as a manual category):
          </span>
          <div className="flex flex-wrap gap-1.5">
            {runnerUps.map((candidate) => {
              const path = candidate.category_path || candidate.category_name;
              const tooltip = candidate.relevancy !== null ? `${path} · relevancy ${candidate.relevancy}` : path;
              const chipDisabled = disabled || !candidate.selectable || !onSelectCandidate;
              return (
                <button
                  key={candidate.category_id}
                  type="button"
                  disabled={chipDisabled}
                  title={tooltip}
                  onClick={() => onSelectCandidate?.(candidate)}
                  className={[
                    "max-w-full rounded-full border px-2 py-1 text-left text-[11px] transition-colors",
                    chipDisabled
                      ? "cursor-not-allowed border-slate-200 bg-slate-50 text-slate-400"
                      : "border-slate-300 bg-white text-slate-700 hover:border-brand-400 hover:bg-brand-50",
                  ].join(" ")}
                >
                  <span className="font-semibold">{candidate.category_name}</span>
                  {candidate.category_id !== "" ? (
                    <span className="ml-1 font-mono text-[10px] text-slate-400">
                      {candidate.category_id}
                    </span>
                  ) : null}
                  {!candidate.selectable ? (
                    <span className="ml-1 rounded bg-slate-200/70 px-1 text-[9px] font-semibold uppercase tracking-wide text-slate-500">
                      parent
                    </span>
                  ) : null}
                </button>
              );
            })}
          </div>
        </div>
      ) : null}

      {open && results.length > 0 ? (
        <ul className="max-h-64 overflow-y-auto rounded-lg border border-slate-200 bg-white py-1 shadow-sm">
          {results.map((category) => {
            const path = pathOf(category);
            const selectableLeaf = isSelectableCategory(category);
            return (
              <li
                key={category.category_id}
                title={path}
                className={selectableLeaf ? "" : "bg-slate-50/70"}
              >
                {selectableLeaf ? (
                  <button
                    type="button"
                    onClick={() => choose(category)}
                    title={path}
                    className="w-full px-3 py-2 text-left hover:bg-brand-50 focus:bg-brand-50 focus:outline-none"
                  >
                    <span className="flex items-baseline justify-between gap-3">
                      <span className="whitespace-normal break-words text-xs font-bold text-slate-900">
                        {category.name}
                      </span>
                      <span className="shrink-0 font-mono text-[11px] text-slate-400">
                        {category.category_id}
                      </span>
                    </span>
                    <span className="mt-0.5 block whitespace-normal break-words text-[11px] font-normal text-slate-500">
                      {path}
                    </span>
                  </button>
                ) : (
                  <div aria-disabled="true" title={path} className="cursor-not-allowed px-3 py-2">
                    <span className="flex items-baseline justify-between gap-3">
                      <span className="whitespace-normal break-words text-xs font-medium text-slate-400">
                        {category.name}
                      </span>
                      <span className="shrink-0 font-mono text-[11px] text-slate-300">
                        {category.category_id}
                      </span>
                    </span>
                    <span className="mt-0.5 block whitespace-normal break-words text-[11px] font-normal text-slate-400">
                      {path}
                    </span>
                    <span className="mt-1 inline-block rounded bg-slate-200/70 px-1.5 py-0.5 text-[10px] font-semibold uppercase tracking-wide text-slate-500">
                      Parent · not selectable
                    </span>
                  </div>
                )}
              </li>
            );
          })}
        </ul>
      ) : null}

      {open && results.length > 0 && selectable.length === 0 ? (
        <span className="font-normal text-amber-600">
          Only parent categories match “{query.trim()}” — an eBay listing needs a leaf category, so
          add a more specific word to the search.
        </span>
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
