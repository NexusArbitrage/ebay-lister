/**
 * Expandable Seller Hub change summary for the most recent sync run.
 *
 * Every difference the sync found is a `listing_sync_changes` row. Open rows
 * (`resolution === "CONFLICT"`) get one-click decisions: Use eBay (pull locally), Keep mine
 * (push local to eBay) or Ignore (acknowledge). Reads are local (0 eBay calls); only
 * "Keep mine" spends calls (1 for price/quantity, 2 for copy).
 */

import { useCallback, useEffect, useState } from "react";

import { ApiError } from "../../api/client";
import { inventoryApi } from "../../api/endpoints";
import type { SyncChange, SyncChangeResolveAction, SyncRunDetail } from "../../api/types";

interface SellerHubChangesPanelProps {
  /** The run the sync just produced, or `null` to load the newest run. */
  runId: number | null;
  /** Labels for product ids on the current page (older runs fall back to `Product #id`). */
  labelById: Record<number, string>;
  /** Called after a resolution so the table reloads too. */
  onResolved: () => void;
}

function errorMessage(error: unknown): string {
  if (error instanceof ApiError) return error.message;
  return error instanceof Error ? error.message : "Request failed";
}

function formatValue(value: unknown): string {
  if (value === null || value === undefined || value === "") return "—";
  if (typeof value === "string") return value.length > 90 ? `${value.slice(0, 87)}…` : value;
  if (typeof value === "number" || typeof value === "boolean") return String(value);
  try {
    const text = JSON.stringify(value);
    return text.length > 90 ? `${text.slice(0, 87)}…` : text;
  } catch {
    return String(value);
  }
}

function changeLabel(change: SyncChange): string {
  const kind = change.kind.replace("_", " ").toLowerCase();
  return change.field ? `${kind} · ${change.field.replace("_", " ")}` : kind;
}

function scopeLabel(scope: SyncRunDetail["scope"]): string {
  if (scope === "SINGLE") return "single row";
  if (scope === "SELECTED") return "selected batch";
  return "catalogue";
}

const ACTION_CLASS =
  "rounded-md border border-slate-300 px-2 py-1 text-[11px] font-medium text-slate-700 hover:bg-slate-50 disabled:opacity-40";
const PRIMARY_ACTION_CLASS =
  "rounded-md bg-brand-600 px-2 py-1 text-[11px] font-semibold text-white hover:bg-brand-700 disabled:opacity-40";

export function SellerHubChangesPanel({
  runId,
  labelById,
  onResolved,
}: SellerHubChangesPanelProps) {
  const [detail, setDetail] = useState<SyncRunDetail | null>(null);
  const [expanded, setExpanded] = useState(false);
  const [reloadToken, setReloadToken] = useState(0);
  const [busyId, setBusyId] = useState<number | null>(null);
  const [notice, setNotice] = useState<string | null>(null);
  const [error, setError] = useState<string | null>(null);

  useEffect(() => {
    let active = true;
    const load = async () => {
      try {
        let targetId = runId;
        if (targetId === null) {
          const page = await inventoryApi.runs({ pageSize: 1 });
          targetId = page.items[0]?.id ?? null;
        }
        if (targetId === null) {
          if (active) setDetail(null);
          return;
        }
        const result = await inventoryApi.run(targetId);
        if (active) {
          setDetail(result);
          setError(null);
        }
      } catch (failure) {
        if (active) setError(errorMessage(failure));
      }
    };
    void load();
    return () => {
      active = false;
    };
  }, [runId, reloadToken]);

  const refresh = useCallback(() => setReloadToken((token) => token + 1), []);

  if (detail === null) {
    return null;
  }

  const openRows = detail.changes.filter((change) => change.resolution === "CONFLICT");
  const ordered = [...detail.changes].sort((left, right) => {
    const leftOpen = left.resolution === "CONFLICT" ? 0 : 1;
    const rightOpen = right.resolution === "CONFLICT" ? 0 : 1;
    return leftOpen - rightOpen || left.id - right.id;
  });

  const resolve = async (change: SyncChange, action: SyncChangeResolveAction) => {
    setBusyId(change.id);
    setNotice(null);
    setError(null);
    try {
      const response = await inventoryApi.resolveChange(change.id, action);
      const calls = response.ebay_calls > 0 ? ` (${response.ebay_calls} eBay call(s))` : "";
      setNotice(`${response.message ?? "Resolved."}${calls}`);
      refresh();
      onResolved();
    } catch (failure) {
      setError(errorMessage(failure));
    } finally {
      setBusyId(null);
    }
  };

  return (
    <section className="mt-3 rounded-xl border border-slate-200 bg-white px-3 py-2 shadow-sm">
      <div className="flex flex-wrap items-center justify-between gap-2">
        <button
          type="button"
          onClick={() => setExpanded((current) => !current)}
          aria-expanded={expanded}
          className="flex flex-wrap items-center gap-2 text-left text-xs font-medium text-slate-700 hover:text-brand-700"
        >
          <span className="text-slate-400">{expanded ? "▾" : "▸"}</span>
          Seller Hub changes · run #{detail.id} · {scopeLabel(detail.scope)}
          <span className="rounded bg-slate-100 px-1.5 py-0.5 text-[10px] text-slate-600">
            {detail.changes.length} recorded
          </span>
          <span
            className={`rounded px-1.5 py-0.5 text-[10px] font-semibold ${
              openRows.length > 0
                ? "bg-amber-50 text-amber-700"
                : "bg-emerald-50 text-emerald-700"
            }`}
          >
            {openRows.length > 0 ? `${openRows.length} open` : "all resolved"}
          </span>
        </button>
        <span className="text-[11px] tabular-nums text-slate-400">
          {detail.ebay_calls} eBay call(s) · {detail.products_updated} updated
        </span>
      </div>

      {expanded ? (
        <div className="mt-2 border-t border-slate-100 pt-2">
          {notice ? (
            <p className="mb-2 rounded-lg bg-emerald-50 px-2 py-1 text-[11px] text-emerald-700">
              {notice}
            </p>
          ) : null}
          {error ? (
            <p className="mb-2 rounded-lg bg-rose-50 px-2 py-1 text-[11px] text-rose-700">
              {error}
            </p>
          ) : null}
          {ordered.length === 0 ? (
            <p className="text-[11px] text-slate-500">
              Nothing differed — eBay already agreed with your listings on this run.
            </p>
          ) : (
            <ul className="max-h-72 space-y-1.5 overflow-y-auto pr-1">
              {ordered.map((change) => {
                const open = change.resolution === "CONFLICT";
                const busy = busyId === change.id;
                return (
                  <li
                    key={change.id}
                    className={`rounded-lg border px-2.5 py-1.5 text-[11px] ${
                      open ? "border-amber-200 bg-amber-50/40" : "border-slate-200"
                    }`}
                  >
                    <div className="flex flex-wrap items-center justify-between gap-2">
                      <span className="min-w-0">
                        <span className="font-medium text-slate-800">
                          {labelById[change.product_id] ?? `Product #${change.product_id}`}
                        </span>
                        <span className="ml-2 text-slate-500">{changeLabel(change)}</span>
                      </span>
                      <span className="rounded bg-slate-100 px-1.5 py-0.5 text-[10px] font-medium text-slate-600">
                        {change.resolution.replace(/_/g, " ").toLowerCase()}
                      </span>
                    </div>
                    <p className="mt-0.5 text-slate-500">
                      eBay: <span className="font-mono">{formatValue(change.ebay_value)}</span> ·
                      local: <span className="font-mono">{formatValue(change.local_value)}</span>
                    </p>
                    {change.message ? (
                      <p className="mt-0.5 text-slate-500">{change.message}</p>
                    ) : null}
                    {open ? (
                      <div className="mt-1.5 flex flex-wrap gap-1">
                        {change.kind === "LISTING_MISSING" ? (
                          <button
                            type="button"
                            disabled={busy}
                            onClick={() => void resolve(change, "MARK_ENDED")}
                            className={PRIMARY_ACTION_CLASS}
                            title="Mark the listing ended locally (0 eBay calls)"
                          >
                            Mark ended
                          </button>
                        ) : (
                          <>
                            <button
                              type="button"
                              disabled={busy}
                              onClick={() => void resolve(change, "PULL_LOCALLY")}
                              className={PRIMARY_ACTION_CLASS}
                              title="Adopt eBay's value locally (0 eBay calls)"
                            >
                              Use eBay
                            </button>
                            <button
                              type="button"
                              disabled={busy}
                              onClick={() => void resolve(change, "PUSH_LOCAL")}
                              className={ACTION_CLASS}
                              title="Push the local value to eBay (spends 1–2 eBay calls)"
                            >
                              Keep mine
                            </button>
                          </>
                        )}
                        <button
                          type="button"
                          disabled={busy}
                          onClick={() => void resolve(change, "ACKNOWLEDGE")}
                          className={ACTION_CLASS}
                          title="Ignore this flag; keep the local value (0 eBay calls)"
                        >
                          Ignore
                        </button>
                      </div>
                    ) : null}
                  </li>
                );
              })}
            </ul>
          )}
        </div>
      ) : null}
    </section>
  );
}
