/**
 * Finances — payouts and their fee breakdown (`/finances`).
 *
 * The page is built around the call budget of the Sell Finances API:
 *
 * 1. **Everything on screen is free.** The KPI strip, the payouts table, the breakdown drawer
 *    and the CSV download are local reads of the synced mirror (0 eBay calls).
 * 2. **Sync is estimate-first.** The dialog quotes the minimum cost (3 calls: one payouts
 *    page, one transactions page, one funds summary) before anything is spent, and the result
 *    banner reports exactly how many calls were used.
 * 3. **Reconciliation is visible.** A payout row says `reconciled` only when its transactions
 *    sum to the banked amount; profit shows `—` until every sale order has a known COGS.
 */

import { useEffect, useState } from "react";

import { ApiError } from "../api/client";
import { financesApi } from "../api/endpoints";
import type {
  FinancesPayoutRow,
  FinancesSummary,
  FinancesSyncRequest,
} from "../api/types";
import { EmptyState } from "../components/EmptyState";
import { PageHeader } from "../components/PageHeader";
import { FinancesKpiBar } from "../components/finances/FinancesKpiBar";
import { PayoutDrawer } from "../components/finances/PayoutDrawer";
import { PayoutsTable } from "../components/finances/PayoutsTable";
import { SyncFinancesDialog } from "../components/finances/SyncFinancesDialog";

const WINDOW_CHIPS = [30, 90, 180, 365];
const PAGE_SIZE = 50;

function errorMessage(error: unknown): string {
  if (error instanceof ApiError) return error.message;
  return error instanceof Error ? error.message : "Request failed";
}

export function FinancesPage() {
  const [summary, setSummary] = useState<FinancesSummary | null>(null);
  const [rows, setRows] = useState<FinancesPayoutRow[]>([]);
  const [total, setTotal] = useState(0);
  const [days, setDays] = useState(90);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState<string | null>(null);
  const [message, setMessage] = useState<{ tone: "ok" | "error"; text: string } | null>(null);
  const [reloadToken, setReloadToken] = useState(0);

  const [syncOpen, setSyncOpen] = useState(false);
  const [syncing, setSyncing] = useState(false);
  const [syncError, setSyncError] = useState<string | null>(null);

  const [openPayoutId, setOpenPayoutId] = useState<string | null>(null);

  useEffect(() => {
    const controller = new AbortController();
    let active = true;
    setLoading(true);
    Promise.all([
      financesApi.summary(days, controller.signal),
      financesApi.payouts({ days, limit: PAGE_SIZE, signal: controller.signal }),
    ])
      .then(([nextSummary, page]) => {
        if (!active) return;
        setSummary(nextSummary);
        setRows(page.items);
        setTotal(page.total);
        setError(null);
      })
      .catch((failure: unknown) => {
        if (!active) return;
        if (failure instanceof DOMException && failure.name === "AbortError") return;
        setError(errorMessage(failure));
      })
      .finally(() => {
        if (active) setLoading(false);
      });
    return () => {
      active = false;
      controller.abort();
    };
  }, [days, reloadToken]);

  const reload = () => setReloadToken((token) => token + 1);

  const confirmSync = async (payload: FinancesSyncRequest) => {
    setSyncing(true);
    setSyncError(null);
    setMessage(null);
    try {
      const outcome = await financesApi.sync(payload);
      setSyncOpen(false);
      setMessage({
        tone: outcome.status === "COMPLETED" && outcome.errors.length === 0 ? "ok" : "error",
        text: outcome.skipped
          ? "A sync finished less than 5 minutes ago — skipped (0 eBay calls). Tick “Force re-fetch” to run it again."
          : `Synced ${outcome.payouts_fetched} payout(s) and ${outcome.transactions_fetched} transaction(s) ` +
            `(${outcome.fees_recorded} fee lines) in ${outcome.ebay_calls} eBay call(s) — ` +
            `${outcome.reconciled_payouts} reconciled, ${outcome.unreconciled_payouts} unreconciled` +
            `${outcome.errors.length > 0 ? `. ${outcome.errors.join(" ")}` : "."}`,
      });
      reload();
    } catch (failure) {
      setSyncError(errorMessage(failure));
    } finally {
      setSyncing(false);
    }
  };

  return (
    <>
      <PageHeader
        title="Finances"
        subtitle="eBay payouts, every fee and refund behind them, and what each payout actually earned. Reading this page spends nothing — only Sync talks to eBay."
        badge="Payouts & fees"
        actions={
          <div className="flex items-center gap-2">
            <button
              type="button"
              onClick={reload}
              disabled={loading || syncing}
              className="rounded-lg border border-slate-300 bg-white px-3 py-1.5 text-sm font-medium text-slate-700 hover:bg-slate-50 disabled:opacity-50"
            >
              Refresh
            </button>
            <button
              type="button"
              onClick={() => {
                setSyncError(null);
                setSyncOpen(true);
              }}
              disabled={syncing}
              className="rounded-lg bg-brand-600 px-4 py-1.5 text-sm font-semibold text-white hover:bg-brand-700 disabled:opacity-50"
            >
              {syncing ? "Syncing…" : "Sync from eBay"}
            </button>
          </div>
        }
      />

      <section className="mb-3 flex flex-wrap items-center gap-2">
        <div
          className="flex items-center gap-1 rounded-lg border border-slate-200 bg-white p-1"
          role="group"
          aria-label="Reporting window"
        >
          {WINDOW_CHIPS.map((value) => (
            <button
              key={value}
              type="button"
              onClick={() => setDays(value)}
              className={`rounded-md px-2 py-1 text-xs font-medium ${
                days === value ? "bg-brand-600 text-white" : "text-slate-600 hover:bg-slate-100"
              }`}
            >
              {value}d
            </button>
          ))}
        </div>
        {summary ? (
          <span className="text-[11px] text-slate-500">
            {new Date(summary.window_start).toLocaleDateString()} –{" "}
            {new Date(summary.window_end).toLocaleDateString()} · last synced{" "}
            {summary.last_synced_at
              ? new Date(summary.last_synced_at).toLocaleString()
              : " never"}
          </span>
        ) : null}
        {total > rows.length ? (
          <span className="text-[11px] text-amber-700">
            Showing the newest {rows.length} of {total} payouts — narrow the window to see the rest.
          </span>
        ) : null}
      </section>

      {message ? (
        <p
          className={`mb-3 rounded-lg px-3 py-2 text-xs ${
            message.tone === "ok"
              ? "bg-emerald-50 text-emerald-700"
              : "bg-amber-50 text-amber-800"
          }`}
        >
          {message.text}
        </p>
      ) : null}

      {error ? (
        <p className="mb-3 rounded-lg border border-rose-200 bg-rose-50 px-3 py-2 text-xs text-rose-700">
          {error}
        </p>
      ) : null}

      {summary ? <FinancesKpiBar summary={summary} /> : null}

      <div className="mt-4">
        {rows.length > 0 ? (
          <PayoutsTable rows={rows} onOpen={setOpenPayoutId} />
        ) : (
          <EmptyState
            title={loading ? "Loading payouts…" : "No payouts synced yet"}
            description="Sync from eBay to pull payouts, transactions and the seller funds summary into this app. The first sync costs 3 eBay calls; reading the report afterwards is free."
            points={[
              "Payouts with their bank reference and transaction count",
              "Every sale, refund, shipping label and fee line, reconciled against the payout amount",
              "Realized profit per payout once each sale order has a COGS",
            ]}
          />
        )}
      </div>

      {syncOpen ? (
        <SyncFinancesDialog
          busy={syncing}
          error={syncError}
          onCancel={() => setSyncOpen(false)}
          onConfirm={(payload) => void confirmSync(payload)}
        />
      ) : null}

      <PayoutDrawer
        payoutId={openPayoutId}
        onClose={() => setOpenPayoutId(null)}
        onRefreshed={reload}
      />
    </>
  );
}
