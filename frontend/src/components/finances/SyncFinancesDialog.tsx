/**
 * Estimate-first confirmation before a Finances sync.
 *
 * `POST /finances/sync/estimate` is local (0 eBay calls) and re-quotes as the window changes,
 * so the dialog names the minimum cost (3 calls) and what is already cached before anything is
 * spent. A sync is re-runnable: rows upsert by eBay id and fee lines are replaced, never
 * duplicated.
 */

import { useEffect, useState } from "react";

import { ApiError } from "../../api/client";
import { financesApi } from "../../api/endpoints";
import type { FinancesSyncEstimate, FinancesSyncRequest } from "../../api/types";

const ESTIMATE_DEBOUNCE_MS = 200;

//: The API's 409 for a missing/invalid RFC 9421 signature names "digital signature".
const SIGNATURE_ERROR_PATTERN = /digital signature/i;

//: Windows the picker offers; 90 days is the default and matches the backend.
const WINDOW_OPTIONS: { days: number; label: string }[] = [
  { days: 30, label: "Last 30 days" },
  { days: 90, label: "Last 90 days" },
  { days: 180, label: "Last 180 days" },
  { days: 365, label: "Last 365 days" },
];

interface SyncFinancesDialogProps {
  busy: boolean;
  error: string | null;
  onCancel: () => void;
  onConfirm: (payload: FinancesSyncRequest) => void;
}

function errorMessage(error: unknown): string {
  if (error instanceof ApiError) return error.message;
  return error instanceof Error ? error.message : "Request failed";
}

export function SyncFinancesDialog({
  busy,
  error,
  onCancel,
  onConfirm,
}: SyncFinancesDialogProps) {
  const [days, setDays] = useState(90);
  const [force, setForce] = useState(false);
  const [estimate, setEstimate] = useState<FinancesSyncEstimate | null>(null);
  const [estimating, setEstimating] = useState(false);
  const [estimateError, setEstimateError] = useState<string | null>(null);

  useEffect(() => {
    const controller = new AbortController();
    let active = true;
    setEstimating(true);
    const timer = window.setTimeout(() => {
      financesApi
        .estimateSync({ days }, controller.signal)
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
      controller.abort();
    };
  }, [days]);

  const scopeMissing = estimate?.finances_scope === false;
  const signatureMissing = error !== null && SIGNATURE_ERROR_PATTERN.test(error);
  const canConfirm = !busy && estimate !== null && !scopeMissing && !signatureMissing;

  return (
    <div
      className="fixed inset-0 z-50 flex items-center justify-center bg-slate-900/40 p-4"
      role="dialog"
      aria-modal="true"
      aria-labelledby="finances-sync-title"
    >
      <div className="flex max-h-[90vh] w-full max-w-xl flex-col rounded-xl bg-white p-5 shadow-xl">
        <h2 id="finances-sync-title" className="text-base font-semibold text-slate-900">
          Sync payouts &amp; fees from eBay
        </h2>
        <p className="mt-1 text-sm text-slate-600">
          Reads the Sell Finances API: payouts, every transaction with its fee lines, and the
          seller funds summary. Re-running corrects rows in place — nothing is duplicated.
        </p>

        <div className="mt-3 grid gap-2 sm:grid-cols-2">
          <label className="flex items-center justify-between gap-3 rounded-lg border border-slate-200 px-3 py-2 text-xs text-slate-700">
            <span className="font-medium">Window</span>
            <select
              value={days}
              onChange={(event) => setDays(Number(event.target.value))}
              className="rounded border border-slate-300 px-2 py-1 text-xs text-slate-700"
            >
              {WINDOW_OPTIONS.map((option) => (
                <option key={option.days} value={option.days}>
                  {option.label}
                </option>
              ))}
            </select>
          </label>
          <label className="flex items-center justify-between gap-3 rounded-lg border border-slate-200 px-3 py-2 text-xs text-slate-700">
            <span className="font-medium">
              Force re-fetch
              <span className="mt-0.5 block text-[11px] text-slate-400">
                Skip the 5-minute repeat guard
              </span>
            </span>
            <input
              type="checkbox"
              checked={force}
              onChange={(event) => setForce(event.target.checked)}
              className="h-4 w-4 rounded border-slate-300 text-brand-600 focus:ring-brand-200"
            />
          </label>
        </div>

        <div className="mt-3 rounded-lg bg-slate-50 px-3 py-2 text-xs text-slate-600">
          {estimateError ? (
            <span className="text-rose-700">{estimateError}</span>
          ) : estimating && !estimate ? (
            <span>Pricing the sync (0 eBay calls)…</span>
          ) : estimate ? (
            <dl className="grid gap-1 sm:grid-cols-2">
              <div className="flex justify-between gap-2">
                <dt className="text-slate-500">Minimum cost</dt>
                <dd className="font-semibold tabular-nums text-slate-800">
                  {estimate.estimated_calls} eBay call(s)
                </dd>
              </div>
              <div className="flex justify-between gap-2">
                <dt className="text-slate-500">Window</dt>
                <dd className="tabular-nums">{estimate.window_days} day(s)</dd>
              </div>
              <div className="flex justify-between gap-2">
                <dt className="text-slate-500">Cached payouts</dt>
                <dd className="tabular-nums">{estimate.local_payouts}</dd>
              </div>
              <div className="flex justify-between gap-2">
                <dt className="text-slate-500">Cached transactions</dt>
                <dd className="tabular-nums">{estimate.local_transactions}</dd>
              </div>
              <div className="flex justify-between gap-2 sm:col-span-2">
                <dt className="text-slate-500">Last synced</dt>
                <dd>
                  {estimate.last_synced_at
                    ? new Date(estimate.last_synced_at).toLocaleString()
                    : "never"}
                </dd>
              </div>
            </dl>
          ) : null}
        </div>

        <p className="mt-2 text-[11px] text-slate-400">
          One payouts page, one transactions page and one funds summary = 3 calls; each extra
          page adds 1. Reading the report afterwards is always free.
        </p>

        {scopeMissing ? (
          <p className="mt-3 rounded-lg border border-amber-200 bg-amber-50 px-3 py-2 text-xs text-amber-800">
            The refresh token has no <span className="font-mono">sell.finances</span> scope.
            Re-run <span className="font-mono">scripts/ebay_oauth_bootstrap.py</span> and
            replace <span className="font-mono">EBAY_REFRESH_TOKEN</span>.
          </p>
        ) : null}

        {error && signatureMissing ? (
          <div className="mt-3 rounded-lg border border-amber-200 bg-amber-50 px-3 py-2 text-xs text-amber-800">
            <p className="font-semibold">
              eBay refused the request: the UK/EU digital signature is missing or invalid.
            </p>
            <p className="mt-1">
              Sell Finances calls must be signed (RFC 9421). Run{" "}
              <span className="font-mono">scripts/ebay_signing_key_bootstrap.py</span> once, add{" "}
              <span className="font-mono">EBAY_SIGNING_JWE</span> and{" "}
              <span className="font-mono">EBAY_SIGNING_PRIVATE_KEY</span> to{" "}
              <span className="font-mono">backend/.env</span>, then restart the API.
            </p>
            <p className="mt-1 text-[11px] text-amber-700">{error}</p>
          </div>
        ) : error ? (
          <p className="mt-3 rounded-lg border border-rose-200 bg-rose-50 px-3 py-2 text-xs text-rose-700">
            {error}
          </p>
        ) : null}

        <div className="mt-4 flex justify-end gap-2">
          <button
            type="button"
            onClick={onCancel}
            disabled={busy}
            className="rounded-lg border border-slate-300 bg-white px-3 py-1.5 text-xs font-semibold text-slate-700 hover:bg-slate-50 disabled:opacity-50"
          >
            Cancel
          </button>
          <button
            type="button"
            onClick={() => onConfirm({ days, force })}
            disabled={!canConfirm}
            className="rounded-lg bg-brand-600 px-4 py-1.5 text-xs font-semibold text-white hover:bg-brand-700 disabled:opacity-50"
          >
            {busy ? "Syncing…" : `Sync now (${estimate?.estimated_calls ?? 3}+ calls)`}
          </button>
        </div>
      </div>
    </div>
  );
}
