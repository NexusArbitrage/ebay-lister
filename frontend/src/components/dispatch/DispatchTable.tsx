/**
 * The unified dispatch table — the printed Pick & Pack sheet.
 *
 * Rows are ordered **by bin** (natural order, unassigned last; the server's stage/age order is
 * kept inside one bin) and then grouped under a bin heading, so a picker walks the shelves once.
 * The same order is used on screen and on paper: this sorts the rows it is given and never
 * re-queries, so the printout can never disagree with the screen. Each row shows what to pull,
 * where it lives, who it is for and the fulfillment basics the backend joined locally: the
 * queue carries no price, no fee and no payout anywhere.
 *
 * Every row carries one **stage** badge and the button that moves it forward — *Picked* →
 * *Packed* → *Dispatched* — plus the undo for the stage it is in, because a stage is a stamp
 * and a mis-tap must always be correctable. A parcel eBay already reports `FULFILLED` arrives
 * here *label ready* with its carrier and tracking number filled in, 0 calls spent — and still
 * on the list, because buying the postage is not handing the parcel over.
 *
 * On paper the action buttons disappear and a `☐ Picked / ☐ Packed` column appears instead, so
 * one printed sheet is the whole shelf walk.
 */

import { Fragment } from "react";

import { absoluteMediaUrl } from "../../api/endpoints";
import type { DispatchItem, DispatchStage } from "../../api/types";

interface PickGroup {
  key: string;
  /** `null` is the unassigned group, which the backend puts last. */
  bin: string | null;
  rows: DispatchItem[];
}

/** Consecutive rows sharing a bin, for the shelf-walk headings. */
function groupByBin(rows: DispatchItem[]): PickGroup[] {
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

/**
 * Natural bin order, the same walk the backend sorts by: `A-2` before `A-10`, unassigned last.
 *
 * Compared chunk by chunk so a number inside the label counts as a number; anything without a
 * bin sorts after everything that has one.
 */
function compareBins(left: string | null, right: string | null): number {
  if (left === right) return 0;
  if (!left) return 1;
  if (!right) return -1;
  return left.localeCompare(right, undefined, { numeric: true, sensitivity: "base" });
}

/** The rows in bin order — a stable sort, so the server's stage/age order survives per bin. */
function inBinOrder(rows: DispatchItem[]): DispatchItem[] {
  return [...rows].sort((left, right) => compareBins(left.storage_bin, right.storage_bin));
}

/** `2026-12-10T14:03:00Z` → `10 Dec 14:03`, or `—` when the feed omitted the date. */
function formatDateTime(value: string | null): string {
  if (!value) return "—";
  return new Date(value).toLocaleString(undefined, {
    day: "numeric",
    month: "short",
    hour: "2-digit",
    minute: "2-digit",
  });
}

/** `2026-12-15T09:30:00Z` → `15 Dec 2026` — a shipping deadline is a day, not a minute. */
function formatDate(value: string | null): string {
  if (!value) return "—";
  return new Date(value).toLocaleDateString(undefined, {
    day: "numeric",
    month: "short",
    year: "numeric",
  });
}

const CHANNEL_LABELS: Record<DispatchItem["channel"], string> = {
  EBAY: "eBay",
  VINTED: "Vinted",
};

const CHANNEL_STYLES: Record<DispatchItem["channel"], string> = {
  EBAY: "bg-sky-50 text-sky-700 ring-sky-100",
  VINTED: "bg-teal-50 text-teal-700 ring-teal-100",
};

const STAGE_LABELS: Record<DispatchStage, string> = {
  OPEN: "To pick",
  PICKED: "Picked",
  PACKED: "Packed",
  DISPATCHED: "Dispatched",
};

const STAGE_STYLES: Record<DispatchStage, string> = {
  OPEN: "bg-slate-100 text-slate-600 ring-slate-200",
  PICKED: "bg-emerald-50 text-emerald-700 ring-emerald-100",
  PACKED: "bg-indigo-50 text-indigo-700 ring-indigo-100",
  DISPATCHED: "bg-slate-800 text-white ring-slate-700",
};

interface DispatchTableProps {
  items: DispatchItem[];
  loading: boolean;
  busyUnitId: number | null;
  onPick: (row: DispatchItem) => void;
  onUnpick: (row: DispatchItem) => void;
  onPack: (row: DispatchItem) => void;
  onUnpack: (row: DispatchItem) => void;
  onDispatch: (row: DispatchItem) => void;
  onUndispatch: (row: DispatchItem) => void;
}

export function DispatchTable({
  items,
  loading,
  busyUnitId,
  onPick,
  onUnpick,
  onPack,
  onUnpack,
  onDispatch,
  onUndispatch,
}: DispatchTableProps) {
  if (items.length === 0) {
    return (
      <section className="overflow-hidden rounded-xl border border-slate-200 bg-white shadow-sm">
        <p className="px-4 py-6 text-sm text-slate-500">
          {loading
            ? "Loading the pick list…"
            : "Nothing waiting. Sync eBay from the Inventory page or Vinted from the Vinted page and every sold SKU appears here with its bin; a parcel stays on this list until it is dispatched — a bought label only marks it label ready."}
        </p>
      </section>
    );
  }

  return (
    <section
      className="overflow-hidden rounded-xl border border-slate-200 bg-white shadow-sm print:overflow-visible print:rounded-none print:border-0 print:shadow-none"
      data-print="sheet"
    >
      <div className="overflow-x-auto print:overflow-visible">
        <table className="w-full min-w-[960px] text-sm print:min-w-0 print:text-xs">
          <thead className="bg-slate-50 text-left text-[11px] uppercase tracking-wide text-slate-500">
            <tr>
              {/* Print-only tick column: one sheet, no phone needed. The print widths below add
                  up to 100% of the six columns that survive on paper (the action column is
                  hidden), so the sheet fits one A4 portrait column without clipping. */}
              <th className="hidden px-2 py-2 text-center font-medium print:table-cell print:w-[9%] print:py-1.5">
                Done
              </th>
              <th className="px-4 py-2 font-medium print:w-[30%] print:px-2 print:py-1.5">
                Parcel / bin
              </th>
              <th className="px-3 py-2 font-medium print:w-[25%] print:px-2 print:py-1.5">
                Pull
              </th>
              <th className="px-3 py-2 font-medium print:w-[24%] print:px-2 print:py-1.5">
                Ship to
              </th>
              <th className="px-3 py-2 text-right font-medium print:w-[5%] print:px-2 print:py-1.5">
                Qty
              </th>
              <th className="px-3 py-2 text-right font-medium print:w-[7%] print:px-2 print:py-1.5">
                Available
              </th>
              <th className="px-3 py-2" data-print="hide" />
            </tr>
          </thead>
          <tbody>
            {groupByBin(inBinOrder(items)).map((group) => (
              <Fragment key={group.key}>
                <tr className="border-t border-slate-200 bg-slate-50/80">
                  <td
                    colSpan={7}
                    className="px-4 py-1.5 text-[11px] font-semibold uppercase tracking-wide text-slate-600 print:px-2 print:py-1"
                  >
                    {group.bin ? `Bin ${group.bin}` : "No bin — not put away yet"}
                    <span className="ml-2 font-normal normal-case tracking-normal text-slate-400">
                      {group.rows.length} row(s) ·{" "}
                      {group.rows.reduce(
                        (sum, row) => sum + (row.picked_at ? 0 : row.to_pick),
                        0,
                      )}{" "}
                      unit(s) to pull
                    </span>
                  </td>
                </tr>
                {group.rows.map((row) => (
                  <DispatchRow
                    key={row.unit_id}
                    row={row}
                    busy={busyUnitId === row.unit_id}
                    onPick={() => onPick(row)}
                    onUnpick={() => onUnpick(row)}
                    onPack={() => onPack(row)}
                    onUnpack={() => onUnpack(row)}
                    onDispatch={() => onDispatch(row)}
                    onUndispatch={() => onUndispatch(row)}
                  />
                ))}
              </Fragment>
            ))}
          </tbody>
        </table>
      </div>
      <p className="border-t border-slate-100 px-4 py-2 text-[11px] text-slate-400" data-print="hide">
        One row per order and SKU, in shelf-walk order: natural bin order (A-2 before A-10),
        unassigned last, oldest parcel first inside a bin. Available is the product&rsquo;s current
        quantity, so a red number means the shelf cannot cover the pick. A bold count is more than
        one unit from the same bin. Printing prints this sheet — bin order, tick boxes, buyer,
        postcode and tracking — for the rows on screen. Picking never changes stock, and this
        screen never shows a price, a fee or a payout.
      </p>
    </section>
  );
}

interface DispatchRowProps {
  row: DispatchItem;
  busy: boolean;
  onPick: () => void;
  onUnpick: () => void;
  onPack: () => void;
  onUnpack: () => void;
  onDispatch: () => void;
  onUndispatch: () => void;
}

function DispatchRow({
  row,
  busy,
  onPick,
  onUnpick,
  onPack,
  onUnpack,
  onDispatch,
  onUndispatch,
}: DispatchRowProps) {
  const picked = row.picked_at !== null;
  const short = !picked && row.available < row.to_pick;
  return (
    <tr
      className={`border-t border-slate-100 ${
        busy ? "opacity-60" : picked ? "bg-slate-50/60" : "hover:bg-slate-50"
      }`}
    >
      {/* Print only: the tick boxes a picker fills in with a pen. */}
      <td className="hidden px-2 py-2 text-center align-middle text-[11px] leading-5 text-slate-600 print:table-cell print:py-1.5">
        <span className="block">☐ Picked</span>
        <span className="block">☐ Packed</span>
      </td>
      <td className="px-4 py-2 print:px-2 print:py-1.5">
        <div className="flex items-center gap-2">
          <span className="grid h-11 w-11 shrink-0 place-items-center overflow-hidden rounded-md bg-slate-100 text-[10px] text-slate-400 print:h-8 print:w-8">
            {row.thumbnail_url ? (
              <img
                src={absoluteMediaUrl(row.thumbnail_url)}
                alt={row.title ?? row.sku_code}
                loading="lazy"
                className="h-full w-full object-cover"
              />
            ) : (
              row.channel.slice(0, 2)
            )}
          </span>
          <div className="min-w-0">
            <div className="flex flex-wrap items-center gap-1.5">
              <span
                className="rounded bg-slate-800 px-1.5 py-0.5 font-mono text-[11px] font-semibold text-white"
                title={row.storage_bin ? `Bin ${row.storage_bin}` : "No bin assigned"}
              >
                {row.storage_bin || "—"}
              </span>
              <span
                className={`rounded-full px-1.5 py-0.5 text-[10px] font-semibold uppercase tracking-wide ring-1 ring-inset ${CHANNEL_STYLES[row.channel]}`}
              >
                {CHANNEL_LABELS[row.channel]}
              </span>
              <span
                className={`rounded-full px-1.5 py-0.5 text-[10px] font-semibold uppercase tracking-wide ring-1 ring-inset ${STAGE_STYLES[row.stage]}`}
                title={stageHint(row)}
              >
                {STAGE_LABELS[row.stage]}
              </span>
            </div>
            <p className="mt-0.5 max-w-[180px] truncate font-mono text-[11px] text-slate-600 print:max-w-none print:whitespace-normal print:break-all">
              {row.order_ref}
            </p>
            <p className="text-[11px] text-slate-400">{formatDateTime(row.ordered_at)}</p>
          </div>
        </div>
      </td>
      <td className="max-w-[260px] px-3 py-2 print:px-2 print:py-1.5">
        <p
          className="truncate text-slate-800 print:whitespace-normal"
          title={row.title ?? row.sku_code}
        >
          {row.title || "Untitled item"}
        </p>
        <p className="truncate font-mono text-[11px] text-slate-400 print:whitespace-normal print:break-all">
          {row.sku_code}
        </p>
        <span
          className={`mt-1 inline-block rounded-full px-1.5 py-0.5 text-[10px] font-semibold uppercase tracking-wide ring-1 ring-inset ${
            row.label_ready
              ? "bg-emerald-50 text-emerald-700 ring-emerald-100"
              : "bg-amber-50 text-amber-800 ring-amber-200"
          }`}
          title={
            row.label_ready
              ? "A label exists for this parcel (bought on the marketplace)"
              : "No label on record yet — buy one before this goes out"
          }
        >
          {row.label_ready ? "Label ready" : "No label"}
        </span>
      </td>
      <td className="max-w-[240px] px-3 py-2 print:px-2 print:py-1.5">
        <p
          className="truncate text-[12px] font-semibold text-slate-800 print:whitespace-normal"
          title={row.buyer_name ?? undefined}
        >
          {row.buyer_name || "—"}
          {row.buyer_postcode ? (
            <span className="ml-1 font-mono text-[11px] font-semibold text-slate-600">
              {row.buyer_postcode}
            </span>
          ) : null}
        </p>
        {/* On paper the tracking number wraps instead of leaving a clipped "…" tail. */}
        <p className="truncate font-mono text-[11px] text-slate-700 print:whitespace-normal print:break-all">
          {[row.carrier_name, row.tracking_code].filter(Boolean).join(" · ") || "No carrier yet"}
        </p>
        <p className="text-[11px] text-slate-400">
          Ship by {formatDate(row.shipping_deadline_date)}
          {row.shipping_label_url ? (
            <>
              {" · "}
              <a
                href={row.shipping_label_url}
                target="_blank"
                rel="noreferrer"
                className="font-medium text-brand-700 underline decoration-dotted hover:text-brand-600"
              >
                Label
              </a>
            </>
          ) : null}
        </p>
      </td>
      <td
        className={`px-3 py-2 text-right text-base font-semibold tabular-nums print:px-2 print:py-1.5 print:text-sm ${
          row.to_pick > 1 ? "text-amber-700" : "text-slate-800"
        }`}
        title={row.to_pick > 1 ? `Pull ${row.to_pick} units from this bin` : undefined}
      >
        {row.to_pick > 1 ? (
          <span className="rounded bg-amber-100 px-1.5 py-0.5 ring-1 ring-inset ring-amber-200">
            {row.to_pick}×
          </span>
        ) : (
          row.to_pick
        )}
      </td>
      <td
        className={`px-3 py-2 text-right text-base font-semibold tabular-nums print:px-2 print:py-1.5 print:text-sm ${
          short ? "text-rose-600" : "text-slate-600"
        }`}
        title={short ? `Only ${row.available} on the shelf for ${row.to_pick} to pull` : undefined}
      >
        {row.available}
      </td>
      <td className="px-3 py-2 text-right" data-print="hide">
        <div className="flex flex-wrap items-center justify-end gap-1">
          {row.stage === "OPEN" ? (
            <ActionButton tone="advance" busy={busy} busyLabel="Saving…" onClick={onPick}>
              Picked
            </ActionButton>
          ) : null}
          {row.stage === "PICKED" ? (
            <>
              <ActionButton tone="advance" busy={busy} busyLabel="Saving…" onClick={onPack}>
                Packed
              </ActionButton>
              <ActionButton tone="undo" busy={busy} busyLabel="Saving…" onClick={onUnpick}>
                Unpick
              </ActionButton>
            </>
          ) : null}
          {row.stage === "PACKED" ? (
            <>
              <ActionButton tone="advance" busy={busy} busyLabel="Saving…" onClick={onDispatch}>
                Dispatched
              </ActionButton>
              <ActionButton tone="undo" busy={busy} busyLabel="Saving…" onClick={onUnpack}>
                Unpack
              </ActionButton>
            </>
          ) : null}
          {row.stage === "DISPATCHED" ? (
            <ActionButton tone="undo" busy={busy} busyLabel="Saving…" onClick={onUndispatch}>
              Undispatch
            </ActionButton>
          ) : null}
        </div>
      </td>
    </tr>
  );
}

/** The tooltip on a stage badge: what the row's stamps say, with the moments when known. */
function stageHint(row: DispatchItem): string {
  if (row.stage === "DISPATCHED") {
    const when = formatStamp(row.dispatched_at);
    return when ? `Dispatched ${when}` : "Dispatched";
  }
  if (row.stage === "PACKED") {
    const when = formatStamp(row.packed_at);
    return when ? `Packed ${when}` : "Packed, not sent yet";
  }
  if (row.stage === "PICKED") {
    const when = formatStamp(row.picked_at);
    return when ? `Picked ${when}` : "Picked, not packed yet";
  }
  return "Nothing pulled off the shelf yet";
}

/** `2026-12-10T14:03:00Z` → `10 Dec 14:03`, or `null` when the stamp is missing. */
function formatStamp(value: string | null): string | null {
  return value ? formatDateTime(value) : null;
}

interface ActionButtonProps {
  tone: "advance" | "undo";
  busy: boolean;
  busyLabel: string;
  onClick: () => void;
  children: string;
}

/** One stage button: the advance tone is coloured, the undo is neutral. */
function ActionButton({ tone, busy, busyLabel, onClick, children }: ActionButtonProps) {
  return (
    <button
      type="button"
      onClick={onClick}
      disabled={busy}
      className={`rounded-md border px-2 py-1 text-xs font-medium disabled:opacity-50 ${
        tone === "advance"
          ? "border-emerald-300 text-emerald-800 hover:bg-emerald-50"
          : "border-slate-300 text-slate-700 hover:bg-slate-100"
      }`}
    >
      {busy ? busyLabel : children}
    </button>
  );
}

