/**
 * Dispatch — the unified eBay + Vinted pick list (`/dispatch`).
 *
 * The warehouse screen: one shelf walk across both marketplaces, written by the eBay inventory
 * sync and the Vinted mirror's derivation, read here for **0 network calls**.
 *
 * 1. **Every route is free.** The list, the pick/pack/dispatch stamps, their three undos and
 *    `Refresh Vinted` (a re-derive of the local mirror, never a Dotb sync) are all local SQLite
 *    reads/writes.
 * 2. **No money on this screen.** The payload has no price, fee or payout field at all, so a
 *    picker can work the queue without ever having the finances side in front of them.
 * 3. **Every stage is a stamp.** Picking, packing and dispatching never move stock; the row
 *    stays on the list until it is dispatched, so each tap leaves its next action one click
 *    away, and every stage has an undo for a mis-tap. A parcel eBay already reports `FULFILLED`
 *    arrives *label ready* — with its carrier, tracking number, buyer name and postcode at 0
 *    calls — and stays on the list, because buying the postage is not handing the parcel over.
 * 4. **`Dispatch all packed` closes a packing session.** One tap stamps every `PACKED` parcel
 *    (idempotent, 0 calls) and reports anything that went out with no label on record.
 * 5. **Printing prints the shelf walk.** The sheet is the rows currently on screen, in bin
 *    order, with a date/count/label summary header and `☐ Picked / ☐ Packed` tick boxes.
 * 6. **Unlinked Vinted lines are surfaced.** A Vinted item with no catalogue SKU cannot become a
 *    pick row, so it appears in a warning panel beside the queue instead of being missed.
 */

import { useEffect, useState } from "react";

import { ApiError } from "../api/client";
import { dispatchApi } from "../api/endpoints";
import type {
  DispatchChannel,
  DispatchItem,
  DispatchQueue,
  DispatchStageFilter,
} from "../api/types";
import { PageHeader } from "../components/PageHeader";
import { DispatchTable } from "../components/dispatch/DispatchTable";
import { DispatchToolbar } from "../components/dispatch/DispatchToolbar";
import { UnlinkedVintedPanel } from "../components/dispatch/UnlinkedVintedPanel";

const EMPTY_QUEUE: DispatchQueue = {
  items: [],
  total: 0,
  open_total: 0,
  units: 0,
  orders: 0,
  short: 0,
  picked: 0,
  packed: 0,
  labels_pending: 0,
  by_channel: {},
  truncated: false,
  unlinked_vinted_count: 0,
  unlinked_vinted_items: [],
};

/** What the printed sheet says it is: the tab and channel the rows came from. */
const STAGE_TITLES: Record<DispatchStageFilter, string> = {
  ACTIVE: "Active queue (not dispatched yet)",
  OPEN: "To pick",
  PICKED: "Picked, not packed",
  PACKED: "Packed, not dispatched",
  DISPATCHED: "Dispatched history",
  ALL: "Every row",
};

const CHANNEL_TITLES: Record<DispatchChannel | "ALL", string> = {
  ALL: "eBay + Vinted",
  EBAY: "eBay",
  VINTED: "Vinted",
};

function errorMessage(error: unknown): string {
  if (error instanceof ApiError) return error.message;
  return error instanceof Error ? error.message : "Request failed";
}

export function DispatchPage() {
  const [channel, setChannel] = useState<DispatchChannel | "ALL">("ALL");
  const [stage, setStage] = useState<DispatchStageFilter>("ACTIVE");
  const [queue, setQueue] = useState<DispatchQueue>(EMPTY_QUEUE);
  const [loading, setLoading] = useState(true);
  const [refreshing, setRefreshing] = useState(false);
  const [busyUnitId, setBusyUnitId] = useState<number | null>(null);
  const [bulkBusy, setBulkBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [message, setMessage] = useState<{ tone: "ok" | "error"; text: string } | null>(null);
  const [reloadToken, setReloadToken] = useState(0);

  const reload = () => setReloadToken((token) => token + 1);

  useEffect(() => {
    const controller = new AbortController();
    let active = true;
    setLoading(true);
    dispatchApi
      .list({
        channel: channel === "ALL" ? undefined : channel,
        stage,
        signal: controller.signal,
      })
      .then((result) => {
        if (!active) return;
        setQueue(result);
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
  }, [channel, stage, reloadToken]);

  const markPicked = async (row: DispatchItem) => {
    setBusyUnitId(row.unit_id);
    setError(null);
    try {
      const result = await dispatchApi.pick(row.unit_id);
      setMessage({
        tone: "ok",
        text:
          (result.already_picked
            ? `${row.order_ref} was already picked`
            : `Picked ${row.to_pick} × ${row.sku_code} for ${row.order_ref}`) +
          ` — ${result.remaining} open row(s) left, ready to pack.`,
      });
      reload();
    } catch (failure) {
      setError(errorMessage(failure));
    } finally {
      setBusyUnitId(null);
    }
  };

  const markUnpicked = async (row: DispatchItem) => {
    setBusyUnitId(row.unit_id);
    setError(null);
    try {
      const result = await dispatchApi.unpick(row.unit_id);
      setMessage({
        tone: "ok",
        text:
          (result.already_open
            ? `${row.order_ref} was already on the list`
            : `${row.order_ref} put back on the pick list`) +
          ` — ${result.remaining} open row(s) left.`,
      });
      reload();
    } catch (failure) {
      setError(errorMessage(failure));
    } finally {
      setBusyUnitId(null);
    }
  };

  const markPacked = async (row: DispatchItem) => {
    setBusyUnitId(row.unit_id);
    setError(null);
    try {
      const result = await dispatchApi.pack(row.unit_id);
      setMessage({
        tone: "ok",
        text:
          (result.already
            ? `${row.order_ref} was already packed`
            : `Packed ${row.order_ref} — one click from dispatched`) +
          ` — ${result.remaining} open row(s) left.`,
      });
      reload();
    } catch (failure) {
      setError(errorMessage(failure));
    } finally {
      setBusyUnitId(null);
    }
  };

  const markUnpacked = async (row: DispatchItem) => {
    setBusyUnitId(row.unit_id);
    setError(null);
    try {
      const result = await dispatchApi.unpack(row.unit_id);
      setMessage({
        tone: "ok",
        text: result.already
          ? `${row.order_ref} was not packed`
          : `${row.order_ref} is back at picked — ${result.remaining} open row(s) left.`,
      });
      reload();
    } catch (failure) {
      setError(errorMessage(failure));
    } finally {
      setBusyUnitId(null);
    }
  };

  const markDispatched = async (row: DispatchItem) => {
    setBusyUnitId(row.unit_id);
    setError(null);
    try {
      const result = await dispatchApi.dispatchUnit(row.unit_id);
      setMessage({
        tone: "ok",
        text: result.already
          ? `${row.order_ref} was already dispatched`
          : `Dispatched ${row.order_ref} — it left the queue.`,
      });
      reload();
    } catch (failure) {
      setError(errorMessage(failure));
    } finally {
      setBusyUnitId(null);
    }
  };

  const markUndispatched = async (row: DispatchItem) => {
    setBusyUnitId(row.unit_id);
    setError(null);
    try {
      const result = await dispatchApi.undispatch(row.unit_id);
      setMessage({
        tone: "ok",
        text: result.already
          ? `${row.order_ref} was not dispatched`
          : `${row.order_ref} is back on the work list — ${result.remaining} open row(s) left.`,
      });
      reload();
    } catch (failure) {
      setError(errorMessage(failure));
    } finally {
      setBusyUnitId(null);
    }
  };

  // "Dispatch all packed": one local tap for every boxed parcel (idempotent, 0 calls).
  const dispatchPacked = async () => {
    setBulkBusy(true);
    setError(null);
    try {
      const result = await dispatchApi.packedDispatch();
      setMessage({
        tone: result.without_label > 0 ? "error" : "ok",
        text:
          (result.dispatched === 0
            ? `Nothing to dispatch — ${result.already} parcel(s) had already left`
            : `Dispatched ${result.dispatched} packed parcel(s)`) +
          (result.without_label > 0
            ? ` — ${result.without_label} went out with no label on record`
            : "") +
          ` — ${result.remaining} open row(s) left.`,
      });
      reload();
    } catch (failure) {
      setError(errorMessage(failure));
    } finally {
      setBulkBusy(false);
    }
  };

  // Local re-derive of the mirror, 0 Dotb calls: the mirror sync stays on the Vinted page.
  const refreshVinted = async () => {
    setRefreshing(true);
    setError(null);
    try {
      const result = await dispatchApi.refreshVinted();
      setMessage({
        tone: "ok",
        text:
          (result.written === 0
            ? "Vinted pick rows were already up to date"
            : `Re-derived ${result.written} Vinted pick row(s) from the mirror`) +
          ` — ${result.open_total} open row(s) in total, ` +
          `${result.unlinked_vinted_count} unlinked Vinted line(s). 0 Dotb calls.`,
      });
      reload();
    } catch (failure) {
      setError(errorMessage(failure));
    } finally {
      setRefreshing(false);
    }
  };

  return (
    <>
      <div data-print="hide">
        <PageHeader
          title="Dispatch"
          subtitle="One pick list across eBay and Vinted. Every row is written locally by the eBay inventory sync or the Vinted mirror, so opening this page, stamping a pick, pack or dispatch and undoing it cost nothing — nothing here talks to eBay, Dotb or Xero. A label bought on the marketplace makes a parcel label ready; only the dispatch tap says it left."
          badge="Pick list"
        />
      </div>

      <DispatchToolbar
        channel={channel}
        onChannelChange={setChannel}
        stage={stage}
        onStageChange={setStage}
        queue={queue}
        loading={loading}
        refreshing={refreshing}
        bulkBusy={bulkBusy}
        onRefreshVinted={() => void refreshVinted()}
        onDispatchPacked={() => void dispatchPacked()}
        onReload={reload}
        onPrint={() => window.print()}
      />

      {/* Print only: what this sheet is, when it was printed and what it adds up to. */}
      <div className="mb-3 hidden print:block">
        <h1 className="text-base font-bold uppercase tracking-wide">
          Pick &amp; Pack — {STAGE_TITLES[stage]} · {CHANNEL_TITLES[channel]}
        </h1>
        <p className="text-[11px] text-slate-600">
          Printed {new Date().toLocaleString()} · {queue.total} row(s) · {queue.units} unit(s) ·
          {" "}
          {queue.orders} parcel(s) · {Math.max(0, queue.total - queue.labels_pending)} label
          ready · {queue.labels_pending} no label · bin order
        </p>
      </div>

      {message ? (
        <p
          className={`mb-3 rounded-lg px-3 py-2 text-xs ${
            message.tone === "ok" ? "bg-emerald-50 text-emerald-700" : "bg-amber-50 text-amber-800"
          }`}
          data-print="hide"
        >
          {message.text}
        </p>
      ) : null}

      {error ? (
        <p
          className="mb-3 rounded-lg border border-rose-200 bg-rose-50 px-3 py-2 text-xs text-rose-700"
          data-print="hide"
        >
          {error}
        </p>
      ) : null}

      {queue.truncated ? (
        <p
          className="mb-3 rounded-lg border border-amber-200 bg-amber-50 px-3 py-2 text-xs text-amber-800"
          data-print="hide"
        >
          Showing the first {queue.total} row(s) of the shelf walk — {queue.open_total} row(s)
          are still open. Narrow by channel to see the rest.
        </p>
      ) : null}

      <DispatchTable
        items={queue.items}
        loading={loading}
        busyUnitId={busyUnitId}
        onPick={(row) => void markPicked(row)}
        onUnpick={(row) => void markUnpicked(row)}
        onPack={(row) => void markPacked(row)}
        onUnpack={(row) => void markUnpacked(row)}
        onDispatch={(row) => void markDispatched(row)}
        onUndispatch={(row) => void markUndispatched(row)}
      />

      <UnlinkedVintedPanel
        count={queue.unlinked_vinted_count}
        items={queue.unlinked_vinted_items}
      />

      <p className="mt-4 text-[11px] text-slate-400" data-print="hide">
        To fetch new orders run the eBay sync on the Inventory page or Sync Vinted on the Vinted
        page — those are the only buttons that call a marketplace.
      </p>
    </>
  );
}
