/**
 * The inventory table.
 *
 * One row per tracked product, with the things an operator changes most often editable in
 * place: price and quantity (1 eBay call each) and the storage bin (local, 0 calls). Everything
 * else is a read: the state pill (derived, never stored), the offer ids the row is keyed by,
 * and when eBay last agreed with us.
 *
 * Inline edits commit one field at a time on purpose: `PATCH /inventory/{id}` with only
 * `price_cents`/`quantity` costs exactly one eBay call, while the drawer's full save costs two.
 * A bin edit goes through `PATCH /products/{id}` and never touches eBay.
 *
 * The checkbox column drives the page-scoped bulk put-away bar above the table.
 */

import { productApi } from "../../api/endpoints";
import type { InventoryItem, InventoryUpdatePayload } from "../../api/types";
import { formatMoney } from "../review/reviewOptions";
import { EditableBinCell } from "./EditableBinCell";
import { EditableNumberCell } from "./EditableNumberCell";
import { STATE_LABELS, STATE_TONES } from "./stateStyles";

/** `2026-12-10T14:03:00Z` → `10 Dec 14:03`, or `never`. */
function formatSyncTime(value: string | null): string {
  if (!value) return "never";
  return new Date(value).toLocaleString(undefined, {
    day: "numeric",
    month: "short",
    hour: "2-digit",
    minute: "2-digit",
  });
}

/**
 * The row's profit, or an honest "—" when the COGS is still unknown.
 *
 * A £0.00 here would read as "this sale makes nothing"; the em dash plus the tooltip says what
 * is actually true — nobody has typed what the item cost yet. The percentage is the margin on
 * the gross (price + buyer-paid postage), matching the margin panel exactly.
 */
function MarginCell({ item }: { item: InventoryItem }) {
  const { margin } = item;
  if (margin.net_profit_cents === null) {
    return (
      <span
        className="text-[11px] text-slate-400"
        title={
          margin.price_cents === null
            ? "Set a price to see the margin."
            : "Add a purchase cost to see the margin."
        }
      >
        —
      </span>
    );
  }
  return (
    <div>
      <p
        className={`tabular-nums font-medium ${
          margin.net_profit_cents >= 0 ? "text-emerald-700" : "text-rose-600"
        }`}
      >
        {formatMoney(margin.net_profit_cents, margin.currency)}
      </p>
      {margin.margin_percent !== null ? (
        <p className="text-[11px] tabular-nums text-slate-400">
          {margin.margin_percent.toFixed(1)}%
        </p>
      ) : null}
    </div>
  );
}

/** Only a live offer can be withdrawn — ended and sold rows have nothing left to end. */
function endable(item: InventoryItem): boolean {
  return (
    Boolean(item.ebay_offer_id) && (item.state === "LIVE" || item.state === "OUT_OF_STOCK")
  );
}

/**
 * "End & recreate" needs a live listing, or a refresh that withdrew the offer and never
 * republished it (`refresh_pending`) — that stranded row is finished, not started over.
 */
function refreshable(item: InventoryItem): boolean {
  return Boolean(item.ebay_offer_id) && (item.state === "LIVE" || item.refresh_pending);
}

interface InventoryTableProps {
  items: InventoryItem[];
  busyProductId: number | null;
  /** Product ids ticked on this page (page-scoped bulk put-away). */
  selectedIds: ReadonlySet<number>;
  /** Id of the page's `<datalist>` of known bins. */
  binListId: string;
  onToggleSelect: (productId: number, selected: boolean) => void;
  onToggleSelectAll: (selected: boolean) => void;
  onOpen: (item: InventoryItem) => void;
  onInlineUpdate: (item: InventoryItem, patch: InventoryUpdatePayload) => void;
  onInlineBinUpdate: (item: InventoryItem, storageBin: string | null) => void;
  onSync: (item: InventoryItem) => void;
  onEnd: (item: InventoryItem) => void;
  onRefresh: (item: InventoryItem) => void;
}

export function InventoryTable({
  items,
  busyProductId,
  selectedIds,
  binListId,
  onToggleSelect,
  onToggleSelectAll,
  onOpen,
  onInlineUpdate,
  onInlineBinUpdate,
  onSync,
  onEnd,
  onRefresh,
}: InventoryTableProps) {
  const allSelected =
    items.length > 0 && items.every((item) => selectedIds.has(item.product_id));
  return (
    <div className="overflow-x-auto rounded-xl border border-slate-200 bg-white shadow-sm">
      <table className="w-full min-w-[1040px] text-sm">
        <thead className="bg-slate-50 text-left text-[11px] uppercase tracking-wide text-slate-500">
          <tr>
            <th className="w-8 px-2 py-2">
              <input
                type="checkbox"
                aria-label="Select all rows on this page"
                checked={allSelected}
                onChange={(event) => onToggleSelectAll(event.target.checked)}
              />
            </th>
            <th className="px-3 py-2 font-medium">Item</th>
            <th className="px-3 py-2 font-medium">State</th>
            <th className="px-3 py-2 font-medium">Bin</th>
            <th className="px-3 py-2 text-right font-medium">Price</th>
            <th className="px-3 py-2 text-right font-medium">Qty</th>
            <th className="px-3 py-2 text-right font-medium">Margin</th>
            <th className="px-3 py-2 text-right font-medium">Sold</th>
            <th className="px-3 py-2 font-medium">eBay</th>
            <th className="px-3 py-2 font-medium">Synced</th>
            <th className="px-3 py-2" />
          </tr>
        </thead>
        <tbody>
          {items.map((item) => {
            const busy = busyProductId === item.product_id;
            const editable = item.state !== "NOT_LISTED";
            const selected = selectedIds.has(item.product_id);
            return (
              <tr
                key={item.product_id}
                className={`border-t border-slate-100 ${
                  busy ? "opacity-60" : selected ? "bg-brand-50/40" : "hover:bg-slate-50"
                }`}
              >
                <td className="px-2 py-2">
                  <input
                    type="checkbox"
                    aria-label={`Select ${item.sku_code}`}
                    checked={selected}
                    onChange={(event) => onToggleSelect(item.product_id, event.target.checked)}
                  />
                </td>
                <td className="max-w-[280px] px-3 py-2">
                  <div className="flex items-center gap-2">
                    {item.primary_photo_id ? (
                      <img
                        src={productApi.photoUrlById(
                          item.primary_photo_id,
                          "thumb",
                          item.primary_photo_version,
                        )}
                        alt=""
                        className="h-10 w-10 shrink-0 rounded-md border border-slate-200 object-cover"
                        loading="lazy"
                      />
                    ) : (
                      <span className="grid h-10 w-10 shrink-0 place-items-center rounded-md border border-dashed border-slate-200 text-[10px] text-slate-400">
                        none
                      </span>
                    )}
                    <div className="min-w-0">
                      <button
                        type="button"
                        onClick={() => onOpen(item)}
                        className="block w-full truncate text-left font-medium text-slate-800 hover:text-brand-700"
                        title={item.title ?? item.sku_code}
                      >
                        {item.title || "Untitled draft"}
                      </button>
                      <p className="truncate font-mono text-[11px] text-slate-400">
                        {item.sku_code}
                      </p>
                    </div>
                  </div>
                </td>
                <td className="px-3 py-2">
                  <span
                    className={`inline-flex rounded-full px-2 py-0.5 text-[11px] font-semibold ring-1 ring-inset ${STATE_TONES[item.state]}`}
                  >
                    {STATE_LABELS[item.state]}
                  </span>
                  <div className="mt-1 flex flex-wrap items-center gap-1">
                    {item.state === "LIVE" && item.stale_days !== null ? (
                      <span
                        className={`rounded px-1.5 py-0.5 text-[10px] tabular-nums ${
                          item.stale_days >= 60
                            ? "bg-amber-50 text-amber-700"
                            : "bg-slate-100 text-slate-500"
                        }`}
                        title={`Listed ${item.stale_days} day(s) ago${
                          item.refreshed_at ? " (since its last refresh)" : ""
                        }`}
                      >
                        {item.stale_days}d listed
                      </span>
                    ) : null}
                    {item.refresh_count > 0 ? (
                      <span
                        className="rounded bg-brand-50 px-1.5 py-0.5 text-[10px] font-medium text-brand-700"
                        title={`Refreshed ${item.refresh_count} time(s)${
                          item.refreshed_at
                            ? `; last on ${formatSyncTime(item.refreshed_at)}`
                            : ""
                        }`}
                      >
                        ↻ {item.refresh_count}
                      </span>
                    ) : null}
                    {item.refresh_pending ? (
                      <span
                        className="rounded bg-rose-50 px-1.5 py-0.5 text-[10px] font-medium text-rose-700"
                        title="A refresh withdrew this listing and has not republished it yet — use Recreate to finish."
                      >
                        refresh pending
                      </span>
                    ) : null}
                    {item.has_drift ? (
                      <span
                        className="rounded bg-amber-50 px-1.5 py-0.5 text-[10px] font-medium text-amber-700"
                        title={`Seller Hub copy differs from the local listing: ${item.drift_fields.join(", ")}`}
                      >
                        drift: {item.drift_fields.join(", ")}
                      </span>
                    ) : null}
                    {item.missing_on_ebay ? (
                      <span
                        className="rounded bg-rose-50 px-1.5 py-0.5 text-[10px] font-medium text-rose-700"
                        title={`eBay did not return this listing${
                          item.missing_on_ebay_at
                            ? ` since ${formatSyncTime(item.missing_on_ebay_at)}`
                            : ""
                        } — it will auto-end after the grace window.`}
                      >
                        missing on eBay
                      </span>
                    ) : null}
                  </div>
                </td>
                <td className="w-28 px-2 py-2">
                  <EditableBinCell
                    value={item.storage_bin}
                    disabled={busy}
                    label={`Storage bin for ${item.sku_code}`}
                    listId={binListId}
                    onCommit={(storageBin) => onInlineBinUpdate(item, storageBin)}
                  />
                </td>

                <td className="w-28 px-2 py-2">
                  <EditableNumberCell
                    mode="money"
                    currency={item.currency}
                    value={item.price_cents}
                    disabled={!editable || busy}
                    label={`Price for ${item.sku_code}`}
                    onCommit={(cents) => onInlineUpdate(item, { price_cents: cents })}
                  />
                </td>

                <td className="w-24 px-2 py-2">
                  <EditableNumberCell
                    mode="integer"
                    value={item.quantity}
                    disabled={!editable || busy}
                    label={`Quantity for ${item.sku_code}`}
                    onCommit={(quantity) => onInlineUpdate(item, { quantity })}
                  />
                </td>

                <td className="px-3 py-2 text-right">
                  <MarginCell item={item} />
                </td>

                <td className="px-3 py-2 text-right tabular-nums text-slate-600">
                  {item.quantity_sold}
                </td>

                <td className="px-3 py-2">
                  <p className="font-mono text-[11px] text-slate-500">
                    {item.ebay_offer_id ?? "—"}
                  </p>
                  <p className="font-mono text-[11px] text-slate-400">
                    {item.ebay_listing_id ?? "no listing id"}
                  </p>
                </td>

                <td className="px-3 py-2">
                  <p className="text-[11px] text-slate-500">
                    {formatSyncTime(item.last_synced_at)}
                  </p>
                  {item.last_sync_error ? (
                    <p
                      className="max-w-[180px] truncate text-[11px] text-rose-600"
                      title={item.last_sync_error}
                    >
                      {item.last_sync_error}
                    </p>
                  ) : null}
                </td>

                <td className="px-3 py-2">
                  <div className="flex items-center justify-end gap-1">
                    <button
                      type="button"
                      onClick={() => onSync(item)}
                      disabled={busy}
                      title="Sync this row from eBay — quoted first; 2 calls without the orders feed"
                      className="rounded-md border border-slate-300 px-2 py-1 text-xs font-medium text-slate-700 hover:bg-slate-50 disabled:cursor-not-allowed disabled:border-slate-200 disabled:text-slate-300 disabled:hover:bg-transparent"
                    >
                      Sync
                    </button>
                    <button
                      type="button"
                      onClick={() => onOpen(item)}
                      className="rounded-md border border-slate-300 px-2 py-1 text-xs font-medium text-slate-700 hover:bg-slate-50"
                    >
                      Edit
                    </button>
                    <button
                      type="button"
                      onClick={() => onRefresh(item)}
                      disabled={!refreshable(item) || busy}
                      title={
                        item.refresh_pending
                          ? "Finish the interrupted refresh: republish the withdrawn offer"
                          : "End & recreate: withdraw, reprice and republish to look newly listed"
                      }
                      className="rounded-md border border-slate-300 px-2 py-1 text-xs font-medium text-slate-700 hover:bg-slate-50 disabled:cursor-not-allowed disabled:border-slate-200 disabled:text-slate-300 disabled:hover:bg-transparent"
                    >
                      {item.refresh_pending ? "Finish" : "Recreate"}
                    </button>
                    <button
                      type="button"
                      onClick={() => onEnd(item)}
                      disabled={!endable(item) || busy}
                      className="rounded-md border border-rose-200 px-2 py-1 text-xs font-medium text-rose-700 hover:bg-rose-50 disabled:cursor-not-allowed disabled:border-slate-200 disabled:text-slate-300 disabled:hover:bg-transparent"
                    >
                      End
                    </button>
                  </div>
                </td>
              </tr>
            );
          })}
        </tbody>
      </table>
      <p className="border-t border-slate-100 px-3 py-2 text-[11px] text-slate-400">
        Price and quantity cells save in one eBay call. The bin cell is local data — moving or
        clearing a shelf label costs nothing and works in every status. Everything else is edited
        in the drawer, which costs two: the inventory item is replaced, then the offer. A
        purchase cost is local money — saving one alone costs nothing. Recreate withdraws the
        offer and republishes it as a new listing (1–3 calls, quoted in the dialog before it
        runs); the age chip counts from the last publish or refresh. Sync compares with Seller
        Hub: eBay-only price/quantity changes apply, both-changed conflicts stay local and are
        flagged, draft copy drift is flag-only, and missing listings are flagged before the
        grace window ends them.
      </p>
    </div>
  );
}

