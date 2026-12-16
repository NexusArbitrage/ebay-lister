/**
 * Confirmation + live estimate before a stale-stock refresh ("end & recreate").
 *
 * A refresh withdraws the offer, reprices it (`PUT`), then republishes the same offer — so the
 * listing drops out of search the moment the operator confirms. This dialog therefore names the
 * exact batch, previews the price/margin outcome and the **exact** eBay call count before
 * anything is spent.
 *
 * The preview is `POST /inventory/refresh/estimate`, which is local arithmetic and costs **0**
 * eBay calls — so it is re-quoted (debounced) as the markdown and margin inputs change, and the
 * number on the confirm button is the number the execute call will spend.
 */

import { useEffect, useMemo, useState } from "react";

import { ApiError } from "../../api/client";
import { inventoryApi } from "../../api/endpoints";
import type {
  InventoryItem,
  InventoryRefreshEstimate,
  InventoryRefreshRequest,
} from "../../api/types";
import { formatMoney } from "../review/reviewOptions";

const ESTIMATE_DEBOUNCE_MS = 300;

/** Helper copy under the minimum-margin field — the field is only usable with a markdown. */
const MARGIN_HINT_ACTIVE =
  "Optional. Blank = no floor; 0 = never below break-even (needs a purchase cost). " +
  "A price already under the floor is never raised.";
const MARGIN_HINT_IDLE =
  "Set a markdown above 0 to use a margin floor — recreating at today's price needs no " +
  "purchase cost.";

/** What the dialog acts on: explicit rows, or every LIVE listing at least `staleDays` old. */
export interface RefreshTarget {
  productIds?: number[];
  staleDays?: number;
  /** One line naming what the run will touch (shown under the heading). */
  label: string;
}

interface RefreshListingsDialogProps {
  target: RefreshTarget;
  /** The rows behind an explicit target (for currency + the fallback preview). */
  items: InventoryItem[];
  busy: boolean;
  error: string | null;
  onCancel: () => void;
  onConfirm: (payload: InventoryRefreshRequest) => void;
}

function errorMessage(error: unknown): string {
  if (error instanceof ApiError) return error.message;
  return error instanceof Error ? error.message : "Request failed";
}

/** 0…90 percent; anything unparseable means "no change". */
function percent(value: string): number {
  const parsed = Number(value);
  if (!Number.isFinite(parsed)) return 0;
  return Math.min(90, Math.max(0, parsed));
}

function money(cents: number | null, currency: string): string {
  return cents === null ? "—" : formatMoney(cents, currency);
}

const INPUT_CLASS =
  "mt-1 w-full rounded-lg border border-slate-300 px-3 py-2 text-sm text-slate-900 tabular-nums outline-none focus:border-brand-500 focus:ring-2 focus:ring-brand-100";

export function RefreshListingsDialog({
  target,
  items,
  busy,
  error,
  onCancel,
  onConfirm,
}: RefreshListingsDialogProps) {
  const [markdown, setMarkdown] = useState("0");
  // Blank = no floor, and the floor is ignored unless a markdown is set: the backend only prices
  // it to clamp a cut, so recreating at today's price never asks for a purchase cost (COGS).
  const [minMargin, setMinMargin] = useState("");
  const [estimate, setEstimate] = useState<InventoryRefreshEstimate | null>(null);
  const [estimating, setEstimating] = useState(false);
  const [estimateError, setEstimateError] = useState<string | null>(null);
  const currency = items[0]?.currency ?? "GBP";

  const markdownPct = percent(markdown);
  const marginActive = markdownPct > 0;

  const payload = useMemo<InventoryRefreshRequest>(
    () => ({
      ...(target.productIds
        ? { product_ids: target.productIds }
        : { stale_days: target.staleDays ?? 30 }),
      markdown_pct: markdownPct,
      min_margin_pct:
        marginActive && minMargin.trim() !== "" ? percent(minMargin) : null,
    }),
    [target, markdownPct, marginActive, minMargin],
  );
  const payloadKey = JSON.stringify(payload);

  // Re-quote on every edit, debounced: the estimate is 0 eBay calls, so this is free.
  useEffect(() => {
    let active = true;
    setEstimating(true);
    const timer = window.setTimeout(() => {
      inventoryApi
        .estimateRefresh(JSON.parse(payloadKey) as InventoryRefreshRequest)
        .then((result) => {
          if (!active) return;
          setEstimate(result);
          setEstimateError(null);
        })
        .catch((failure: unknown) => {
          if (!active) return;
          setEstimate(null);
          setEstimateError(errorMessage(failure));
        })
        .finally(() => {
          if (active) setEstimating(false);
        });
    }, ESTIMATE_DEBOUNCE_MS);
    return () => {
      active = false;
      window.clearTimeout(timer);
    };
  }, [payloadKey]);

  const canConfirm = !busy && estimate !== null && estimate.eligible > 0;

  return (
    <div
      className="fixed inset-0 z-50 flex items-center justify-center bg-slate-900/40 p-4"
      role="dialog"
      aria-modal="true"
      aria-labelledby="refresh-listings-title"
    >
      <div className="flex max-h-[90vh] w-full max-w-2xl flex-col rounded-xl bg-white p-5 shadow-xl">
        <h2 id="refresh-listings-title" className="text-base font-semibold text-slate-900">
          End &amp; recreate listings?
        </h2>
        <p className="mt-1 text-sm text-slate-600">{target.label}</p>

        <p className="mt-2 rounded-lg bg-amber-50 px-3 py-2 text-xs text-amber-800">
          eBay withdraws each offer immediately — the listing leaves search for a moment, then
          comes back as a new listing with the same offer id, the same photos and the same SKU.
        </p>

        <div className="mt-3 grid gap-3 sm:grid-cols-2">
          <label className="block">
            <span className="text-xs font-medium text-slate-600">Markdown on relist (%)</span>
            <input
              type="number"
              min={0}
              max={90}
              step={0.5}
              value={markdown}
              onChange={(event) => setMarkdown(event.target.value)}
              className={INPUT_CLASS}
            />
            <span className="mt-1 block text-[11px] text-slate-400">
              0 keeps today&apos;s price (no cost needed). The cut stops at the minimum margin.
            </span>
          </label>
          <label className="block">
            <span className="text-xs font-medium text-slate-600">Minimum margin (%)</span>
            <input
              type="number"
              min={0}
              max={90}
              step={0.5}
              value={minMargin}
              placeholder={marginActive ? "None" : "—"}
              disabled={!marginActive}
              onChange={(event) => setMinMargin(event.target.value)}
              className={`${INPUT_CLASS} disabled:cursor-not-allowed disabled:bg-slate-100 disabled:text-slate-400`}
            />
            <span className="mt-1 block text-[11px] text-slate-400">
              {marginActive ? MARGIN_HINT_ACTIVE : MARGIN_HINT_IDLE}
            </span>
          </label>
        </div>

        <div className="mt-3 rounded-lg border border-slate-200 bg-slate-50 px-3 py-2 text-xs text-slate-600">
          {estimateError ? (
            <p className="text-rose-700">{estimateError}</p>
          ) : estimate ? (
            <>
              <p className="font-medium text-slate-800">
                {estimate.eligible} of {estimate.items.length} listing(s) can be refreshed ·{" "}
                <span className="tabular-nums">{estimate.ebay_calls}</span> eBay call(s)
                {estimating ? " · updating…" : ""}
              </p>
              <p className="mt-0.5 tabular-nums text-[11px] text-slate-500">
                withdraw {estimate.withdraw_calls} · reprice {estimate.update_calls} · publish{" "}
                {estimate.publish_calls} (chunks of {estimate.chunk_size}) · ads{" "}
                {estimate.ad_calls}
                {estimate.ad_reason ? ` (${estimate.ad_reason})` : ""}
              </p>
              {estimate.overflow > 0 ? (
                <p className="mt-0.5 text-[11px] text-amber-700">
                  {estimate.overflow} more stale listing(s) are beyond the 25-item batch cap — run
                  this again afterwards.
                </p>
              ) : null}
            </>
          ) : (
            <p>Pricing the batch (0 eBay calls)…</p>
          )}
        </div>

        {estimate && estimate.items.length > 0 ? (
          <ul className="mt-3 max-h-56 space-y-1.5 overflow-y-auto pr-1">
            {estimate.items.map((item) => (
              <li
                key={item.product_id}
                className="rounded-lg border border-slate-200 px-2.5 py-1.5 text-xs text-slate-600"
              >
                <div className="flex flex-wrap items-center justify-between gap-2">
                  <span className="min-w-0 truncate">
                    <span className="font-medium text-slate-800">
                      {item.title || item.sku_code}
                    </span>
                    <span className="ml-2 font-mono text-[11px] text-slate-400">
                      {item.sku_code}
                    </span>
                  </span>
                  {item.eligible ? (
                    <span className="tabular-nums text-slate-500">
                      {money(item.current_price_cents, currency)} →{" "}
                      <span className="font-medium text-slate-800">
                        {money(item.price_cents, currency)}
                      </span>
                    </span>
                  ) : null}
                </div>
                {item.eligible ? (
                  <div className="mt-1 flex flex-wrap items-center gap-1 text-[10px]">
                    {item.needs_withdraw ? (
                      <span className="rounded bg-slate-100 px-1.5 py-0.5 text-slate-600">
                        withdraw
                      </span>
                    ) : (
                      <span className="rounded bg-sky-50 px-1.5 py-0.5 text-sky-700">resume</span>
                    )}
                    {item.needs_update ? (
                      <span className="rounded bg-brand-50 px-1.5 py-0.5 text-brand-700">
                        reprice
                      </span>
                    ) : null}
                    {item.floor_price_cents !== null ? (
                      <span className="rounded bg-slate-50 px-1.5 py-0.5 tabular-nums text-slate-500">
                        floor {money(item.floor_price_cents, currency)}
                      </span>
                    ) : null}
                    {item.below_floor ? (
                      <span className="rounded bg-amber-50 px-1.5 py-0.5 font-medium text-amber-700">
                        BELOW_FLOOR — relisted at today&apos;s price
                      </span>
                    ) : null}
                  </div>
                ) : (
                  <p className="mt-1 text-[11px] text-rose-600">
                    {item.code}
                    {item.message ? ` — ${item.message}` : ""}
                  </p>
                )}
              </li>
            ))}
          </ul>
        ) : null}

        {error ? (
          <p className="mt-3 rounded-lg bg-rose-50 px-3 py-2 text-xs text-rose-700">{error}</p>
        ) : null}

        <div className="mt-4 flex justify-end gap-2">
          <button
            type="button"
            onClick={onCancel}
            disabled={busy}
            className="rounded-lg border border-slate-300 bg-white px-3 py-2 text-sm font-medium text-slate-700 hover:bg-slate-50 disabled:opacity-50"
          >
            Keep listings as they are
          </button>
          <button
            type="button"
            onClick={() => onConfirm(payload)}
            disabled={!canConfirm}
            className="rounded-lg bg-rose-600 px-3 py-2 text-sm font-semibold text-white hover:bg-rose-700 disabled:cursor-not-allowed disabled:opacity-50"
          >
            {busy
              ? "Refreshing…"
              : `End & recreate (${estimate ? estimate.ebay_calls : 0} call(s))`}
          </button>
        </div>
      </div>
    </div>
  );
}
