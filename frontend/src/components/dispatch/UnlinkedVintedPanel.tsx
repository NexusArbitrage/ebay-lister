/**
 * The unlinked-Vinted warning panel — parcels the pick list cannot carry.
 *
 * A Vinted order whose item does not resolve to a catalogue product has no shelf position, so
 * it cannot become a pick row. It is still a sale that has to ship: this panel lists those lines
 * with everything needed to find the parcel (buyer, carrier, deadline, label link). It is a
 * collapsible `<details>` so it never pushes the shelf walk off the screen, and it prints only
 * when there is something in it.
 */

import { absoluteMediaUrl } from "../../api/endpoints";
import type { DispatchUnlinkedItem } from "../../api/types";

interface UnlinkedVintedPanelProps {
  count: number;
  items: DispatchUnlinkedItem[];
}

/** `2026-12-15T09:30:00Z` → `15 Dec 2026`, or `—`. */
function formatDate(value: string | null): string {
  if (!value) return "—";
  return new Date(value).toLocaleDateString(undefined, {
    day: "numeric",
    month: "short",
    year: "numeric",
  });
}

export function UnlinkedVintedPanel({ count, items }: UnlinkedVintedPanelProps) {
  if (count === 0) return null;
  return (
    <details
      className="mt-4 overflow-hidden rounded-xl border border-amber-200 bg-amber-50/60 shadow-sm"
      open={count <= 3}
    >
      <summary className="flex cursor-pointer items-center justify-between gap-2 px-4 py-3 text-sm font-semibold text-amber-900">
        <span>
          {count} Vinted order line(s) cannot be picked — no catalogue SKU
        </span>
        <span className="text-[11px] font-normal text-amber-700">
          link the product by SKU to get a bin
        </span>
      </summary>
      {items.length === 0 ? (
        <p className="px-4 pb-3 text-xs text-amber-800">Nothing to list.</p>
      ) : (
        <ul className="divide-y divide-amber-100 border-t border-amber-200 bg-white">
          {items.map((line) => (
            <li key={`${line.order_ref}-${line.sku_code ?? "none"}`} className="flex items-center gap-3 px-4 py-2">
              <span className="grid h-8 w-8 shrink-0 place-items-center overflow-hidden rounded-md bg-amber-100 text-[10px] text-amber-700">
                {line.thumbnail_url ? (
                  <img
                    src={absoluteMediaUrl(line.thumbnail_url)}
                    alt={line.title ?? "Unlinked Vinted item"}
                    loading="lazy"
                    className="h-full w-full object-cover"
                  />
                ) : (
                  "V"
                )}
              </span>
              <div className="min-w-0 flex-1">
                <p className="truncate text-sm text-slate-800" title={line.title ?? undefined}>
                  {line.title || "Untitled item"}
                </p>
                <p className="truncate font-mono text-[11px] text-slate-500">
                  {line.order_ref}
                  {line.sku_code ? ` · SKU ${line.sku_code}` : " · no SKU"}
                </p>
              </div>
              <div className="min-w-[180px] text-right">
                <p className="truncate text-[12px] text-slate-700">{line.buyer_name || "—"}</p>
                <p className="text-[11px] text-slate-400">
                  {[line.carrier_name, formatDate(line.shipping_deadline_date)]
                    .filter(Boolean)
                    .join(" · ")}
                </p>
              </div>
              {line.shipping_label_url ? (
                <a
                  href={line.shipping_label_url}
                  target="_blank"
                  rel="noreferrer"
                  className="shrink-0 text-xs font-medium text-brand-700 underline decoration-dotted hover:text-brand-600"
                >
                  Label
                </a>
              ) : null}
            </li>
          ))}
        </ul>
      )}
      {count > items.length ? (
        <p className="border-t border-amber-100 bg-white px-4 py-2 text-[11px] text-amber-700">
          Showing the first {items.length} of {count}.
        </p>
      ) : null}
    </details>
  );
}
