/**
 * The dispatch pick list (roadmap P2) — the parcels eBay has already sold, as shelf work.
 *
 * The inventory table answers "what is live and how much is left"; this table answers "what do I
 * pull off the shelf, and where is it". Each row is one `(order, SKU)` pair written by the last
 * inventory sync, so opening the page costs nothing: this is a local read with no eBay call.
 *
 * `Available` sits next to `To pick` on purpose — the product's *current* quantity is joined at
 * read time, so a row the shelf cannot cover goes red before the operator walks to the bin, and
 * this column can never disagree with the quantity column one section above.
 *
 * "Picked" is a stamp, not a delete: the row keeps its pack history and a later sync can never
 * put a pulled unit back on the list.
 */

import { Fragment, useEffect, useState } from "react";

import { ApiError } from "../../api/client";
import { inventoryApi } from "../../api/endpoints";
import type { DispatchPick, DispatchPickList as DispatchPickListData } from "../../api/types";

const EMPTY_LIST: DispatchPickListData = { items: [], total: 0, units: 0, orders: 0, short: 0 };

function errorMessage(error: unknown): string {
  if (error instanceof ApiError) return error.message;
  return error instanceof Error ? error.message : "Request failed";
}

interface PickGroup {
  key: string;
  /** `null` is the unassigned group, which the backend puts last. */
  bin: string | null;
  rows: DispatchPick[];
}

/**
 * Consecutive rows sharing a bin, for the shelf-walk headings.
 *
 * The backend already returns the perfect walk order (natural bin order, unassigned last,
 * oldest parcel first inside a bin); this only adds a heading where the bin changes and never
 * re-sorts, so the UI can never disagree with the order the server sent.
 */
function groupByBin(rows: DispatchPick[]): PickGroup[] {
  const groups: PickGroup[] = [];
  for (const row of rows) {
    const bin = row.storage_bin;
    const last = groups[groups.length - 1];
    if (last && last.bin === bin) {
      last.rows.push(row);
      continue;
    }
    groups.push({ key: `${bin ?? "unassigned"}-${row.unit_id}`, bin, rows: [row] });
  }
  return groups;
}

/** `2026-12-10T14:03:00Z` → `10 Dec 14:03`, or `—` when the feed omitted `creationDate`. */
function formatOrderedAt(value: string | null): string {
  if (!value) return "—";
  return new Date(value).toLocaleString(undefined, {
    day: "numeric",
    month: "short",
    hour: "2-digit",
    minute: "2-digit",
  });
}

interface DispatchPickListProps {
  /** Bumped by the page after a sync, so the list shows the rows it just wrote. */
  reloadToken?: number;
}

export function DispatchPickList({ reloadToken = 0 }: DispatchPickListProps) {
  const [data, setData] = useState<DispatchPickListData>(EMPTY_LIST);
  const [loading, setLoading] = useState(true);
  const [busyUnitId, setBusyUnitId] = useState<number | null>(null);
  const [error, setError] = useState<string | null>(null);

  useEffect(() => {
    let active = true;
    const controller = new AbortController();
    setLoading(true);
    inventoryApi
      .dispatch(controller.signal)
      .then((result) => {
        if (!active) return;
        setData(result);
        setError(null);
      })
      .catch((failure: unknown) => {
        if (active) setError(errorMessage(failure));
      })
      .finally(() => {
        if (active) setLoading(false);
      });
    return () => {
      active = false;
      controller.abort();
    };
  }, [reloadToken]);

  const markPicked = async (row: DispatchPick) => {
    setBusyUnitId(row.unit_id);
    setError(null);
    try {
      const response = await inventoryApi.markPicked(row.unit_id);
      // The row leaves the open list; the header is recomputed from what is left, which is how
      // the backend derives the same three numbers (`remaining` is authoritative for the count).
      setData((current) => {
        const items = current.items.filter((item) => item.unit_id !== row.unit_id);
        return {
          items,
          total: response.remaining,
          units: items.reduce((sum, item) => sum + item.to_pick, 0),
          orders: new Set(items.map((item) => item.ebay_order_id)).size,
          short: items.filter((item) => item.available < item.to_pick).length,
        };
      });
    } catch (failure) {
      setError(errorMessage(failure));
    } finally {
      setBusyUnitId(null);
    }
  };

  return (
    <section className="mt-6 overflow-hidden rounded-xl border border-slate-200 bg-white shadow-sm">
      <header className="flex flex-wrap items-center justify-between gap-2 border-b border-slate-100 px-4 py-3">
        <div>
          <h2 className="text-sm font-semibold text-slate-800">Dispatch pick list</h2>
          <p className="text-[11px] text-slate-500">
            {data.total === 0
              ? "Nothing on the shelf to pull right now."
              : `${data.orders} order(s) · ${data.total} row(s) · ${data.units} unit(s) to pull`}
          </p>
        </div>
        <p className="text-[11px] text-slate-400">
          {data.short > 0 ? (
            <span className="font-semibold text-rose-600">{data.short} short · </span>
          ) : null}
          written by the last sync · local read, 0 eBay calls
        </p>
      </header>

      {error ? <p className="px-4 pt-3 text-xs text-rose-700">{error}</p> : null}

      {data.items.length === 0 ? (
        <p className="px-4 py-6 text-sm text-slate-500">
          {loading
            ? "Loading the pick list…"
            : "No open picks. Sync from eBay and every sold SKU appears here with its bin."}
        </p>
      ) : (
        <div className="overflow-x-auto">
          <table className="w-full min-w-[720px] text-sm">
            <thead className="bg-slate-50 text-left text-[11px] uppercase tracking-wide text-slate-500">
              <tr>
                <th className="px-4 py-2 font-medium">Order</th>
                <th className="px-3 py-2 font-medium">Pull</th>
                <th className="px-3 py-2 text-right font-medium">To pick</th>
                <th className="px-3 py-2 text-right font-medium">Available</th>
                <th className="px-3 py-2" />
              </tr>
            </thead>
            <tbody>
              {groupByBin(data.items).map((group) => (
                <Fragment key={group.key}>
                  <tr className="border-t border-slate-200 bg-slate-50/80">
                    <td
                      colSpan={5}
                      className="px-4 py-1.5 text-[11px] font-semibold uppercase tracking-wide text-slate-600"
                    >
                      {group.bin ? `Bin ${group.bin}` : "No bin — not put away yet"}
                      <span className="ml-2 font-normal normal-case tracking-normal text-slate-400">
                        {group.rows.length} row(s) ·{" "}
                        {group.rows.reduce((sum, row) => sum + row.to_pick, 0)} unit(s)
                      </span>
                    </td>
                  </tr>
                  {group.rows.map((row) => (
                    <PickRowView
                      key={row.unit_id}
                      row={row}
                      busy={busyUnitId === row.unit_id}
                      onPicked={() => void markPicked(row)}
                    />
                  ))}
                </Fragment>
              ))}
            </tbody>
          </table>
          <p className="border-t border-slate-100 px-4 py-2 text-[11px] text-slate-400">
            One row per order and SKU, in shelf-walk order: natural bin order (A-2 before
            A-10), unassigned last, oldest parcel first inside a bin. Available is the
            product's current quantity, so a red number means the shelf cannot cover the pick.
          </p>
        </div>
      )}
    </section>
  );
}

interface PickRowViewProps {
  row: DispatchPick;
  busy: boolean;
  onPicked: () => void;
}

/** One pick, with `Available` red whenever the shelf cannot cover it. */
function PickRowView({ row, busy, onPicked }: PickRowViewProps) {
  const short = row.available < row.to_pick;
  return (
    <tr className={`border-t border-slate-100 ${busy ? "opacity-60" : "hover:bg-slate-50"}`}>
      <td className="px-4 py-2">
        <p className="font-mono text-[11px] text-slate-600">{row.ebay_order_id}</p>
        <p className="text-[11px] text-slate-400">{formatOrderedAt(row.ordered_at)}</p>
      </td>
      <td className="max-w-[320px] px-3 py-2">
        <p className="truncate text-slate-800" title={row.title ?? row.sku_code}>
          {row.title || "Untitled item"}
        </p>
        <p className="truncate font-mono text-[11px] text-slate-400">{row.sku_code}</p>
      </td>
      <td className="px-3 py-2 text-right text-base font-semibold tabular-nums text-slate-800">
        {row.to_pick}
      </td>
      <td
        className={`px-3 py-2 text-right text-base font-semibold tabular-nums ${
          short ? "text-rose-600" : "text-slate-600"
        }`}
        title={short ? `Only ${row.available} on the shelf for ${row.to_pick} to pull` : undefined}
      >
        {row.available}
      </td>
      <td className="px-3 py-2 text-right">
        <button
          type="button"
          onClick={onPicked}
          disabled={busy}
          className="rounded-md border border-emerald-300 px-2 py-1 text-xs font-medium text-emerald-800 hover:bg-emerald-50 disabled:opacity-50"
        >
          {busy ? "Saving…" : "Picked"}
        </button>
      </td>
    </tr>
  );
}
