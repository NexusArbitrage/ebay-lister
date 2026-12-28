/**
 * Vinted — mirrored orders, their money-cycle state, the Dotb sync, the listing drafts, the
 * invoices, the cash-basis payouts and the VAT summary (`/vinted`).
 *
 * Call budget is the contract:
 *
 * 1. **Almost everything on screen is free.** The status strip (with the selling-account pill),
 *    the balance KPI bar, the orders table, the filters, the order drawer, the Listings tab's
 *    drafts, the Payouts tab (record a withdrawal, import a bank CSV, export a payout) and the
 *    VAT tab are local reads/writes of SQLite (0 Dotb calls).
 * 2. **Sync is the one button that reads Dotb.** It mirrors accounts, orders, items and events
 *    and reports exactly how many Dotb calls it spent.
 * 3. **Nothing is written to Vinted.** `VINTED_WRITE_ENABLED=false` and
 *    `VINTED_DIRECT_PUBLISH_ENABLED=false`; every write method refuses before the transport.
 *    Stage 2A's "Prepare Dotb draft" only creates (or refreshes) a Dotb **pending** item — it
 *    never schedules and never publishes, and the schedule routes are not wired into the UI.
 */

import { useEffect, useState } from "react";

import { ApiError } from "../api/client";
import { vintedApi } from "../api/endpoints";
import type {
  VintedBalanceResponse,
  VintedOrder,
  VintedOrderLifecycle,
  VintedSellingAccountListResponse,
  VintedSyncStatusResponse,
} from "../api/types";
import { EmptyState } from "../components/EmptyState";
import { PageHeader } from "../components/PageHeader";
import { ListingsTab } from "../components/vinted/ListingsTab";
import { PayoutsTab } from "../components/vinted/PayoutsTab";
import { VatSummaryTab } from "../components/vinted/VatSummaryTab";
import { VintedKpiBar } from "../components/vinted/VintedKpiBar";
import { VintedOrderDrawer } from "../components/vinted/VintedOrderDrawer";
import { VintedOrdersTable } from "../components/vinted/VintedOrdersTable";
import { VintedSyncBar } from "../components/vinted/VintedSyncBar";
import { LIFECYCLE_LABELS, LIFECYCLE_ORDER } from "../components/vinted/lifecycleStyles";

const PAGE_SIZE = 50;

type Tab = "orders" | "listings" | "payouts" | "vat";

const TABS: { id: Tab; label: string }[] = [
  { id: "orders", label: "Orders" },
  { id: "listings", label: "Listings" },
  { id: "payouts", label: "Payouts" },
  { id: "vat", label: "VAT" },
];

function errorMessage(error: unknown): string {
  if (error instanceof ApiError) return error.message;
  return error instanceof Error ? error.message : "Request failed";
}

export function VintedOrdersPage() {
  const [status, setStatus] = useState<VintedSyncStatusResponse | null>(null);
  const [balance, setBalance] = useState<VintedBalanceResponse | null>(null);
  const [sellingAccount, setSellingAccount] = useState<VintedSellingAccountListResponse | null>(
    null,
  );
  const [tab, setTab] = useState<Tab>("orders");
  const [rows, setRows] = useState<VintedOrder[]>([]);
  const [total, setTotal] = useState(0);
  const [lifecycle, setLifecycle] = useState<VintedOrderLifecycle | "ALL">("ALL");
  const [query, setQuery] = useState("");
  const [appliedQuery, setAppliedQuery] = useState("");
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState<string | null>(null);
  const [message, setMessage] = useState<{ tone: "ok" | "error"; text: string } | null>(null);
  const [reloadToken, setReloadToken] = useState(0);
  const [syncing, setSyncing] = useState(false);
  const [invoicing, setInvoicing] = useState(false);
  const [openOrderId, setOpenOrderId] = useState<string | null>(null);

  // Debounce the free-text filter so typing does not refetch on every keystroke.
  useEffect(() => {
    const timer = window.setTimeout(() => setAppliedQuery(query.trim()), 300);
    return () => window.clearTimeout(timer);
  }, [query]);

  useEffect(() => {
    const controller = new AbortController();
    let active = true;
    setLoading(true);
    Promise.all([
      vintedApi.status(controller.signal),
      vintedApi.balance(controller.signal),
      vintedApi.orders({
        lifecycle: lifecycle === "ALL" ? undefined : lifecycle,
        q: appliedQuery || undefined,
        limit: PAGE_SIZE,
        signal: controller.signal,
      }),
    ])
      .then(([nextStatus, nextBalance, page]) => {
        if (!active) return;
        setStatus(nextStatus);
        setBalance(nextBalance);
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
  }, [lifecycle, appliedQuery, reloadToken]);

  const reload = () => setReloadToken((token) => token + 1);

  // The selling-account lock is a local read (0 Dotb calls). The page keeps the state so the
  // status strip's pill and the Listings tab's setup banner never disagree.
  useEffect(() => {
    const controller = new AbortController();
    let active = true;
    vintedApi
      .sellingAccount(controller.signal)
      .then((next) => {
        if (active) setSellingAccount(next);
      })
      .catch(() => {
        // The lock panel on the Listings tab (and Settings) reports its own failure.
      });
    return () => {
      active = false;
      controller.abort();
    };
  }, [reloadToken]);

  const syncNow = async () => {
    setSyncing(true);
    setMessage(null);
    try {
      const outcome = await vintedApi.sync({});
      const ok = outcome.status === "COMPLETED" && outcome.errors.length === 0;
      setMessage({
        tone: ok ? "ok" : "error",
        text:
          `Mirrored ${outcome.orders_fetched} order(s) (${outcome.orders_created} new), ` +
          `${outcome.items_upserted} item(s), ${outcome.events_processed} event(s) processed, ` +
          `${outcome.orders_cleared} cleared, ${outcome.invoices_issued} invoice(s) and ` +
          `${outcome.credit_notes_issued} credit note(s) issued — ` +
          `${outcome.dotb_calls} Dotb call(s).` +
          (outcome.errors.length > 0 ? ` ${outcome.errors.join(" ")}` : ""),
      });
      reload();
    } catch (failure) {
      setMessage({ tone: "error", text: errorMessage(failure) });
    } finally {
      setSyncing(false);
    }
  };

  // Local ledger only (0 Dotb calls): issues every due invoice and reports the skips.
  const generateInvoices = async () => {
    setInvoicing(true);
    setMessage(null);
    try {
      const outcome = await vintedApi.generateInvoices({});
      const issued = outcome.issued.map((invoice) => invoice.invoice_number);
      const credited = outcome.credit_notes.map((invoice) => invoice.invoice_number);
      const skipped = outcome.skipped.length;
      const parts: string[] = [];
      if (issued.length > 0) {
        parts.push(`Issued ${issued.length} invoice(s): ${issued.join(", ")}.`);
      }
      if (credited.length > 0) {
        parts.push(
          `Credited ${credited.length} refunded or cancelled order(s): ${credited.join(", ")}.`,
        );
      }
      if (parts.length === 0) {
        parts.push("No invoice was due.");
      }
      if (skipped > 0) {
        parts.push(
          `${skipped} order(s) skipped — open an order to see why (VAT review, not ready…).`,
        );
      }
      setMessage({
        tone: issued.length > 0 || credited.length > 0 ? "ok" : "error",
        text: parts.join(" "),
      });
      reload();
    } catch (failure) {
      setMessage({ tone: "error", text: errorMessage(failure) });
    } finally {
      setInvoicing(false);
    }
  };

  return (
    <>
      <PageHeader
        title="Vinted"
        subtitle="Vinted orders mirrored from Dotb through a read-only API link: what is in transit, what is delivered and waiting to clear, and what has cleared. The Listings tab writes local drafts and prepares Dotb pending items — never a schedule and never a publish. Reading this page spends nothing — only Sync Vinted talks to Dotb."
        badge="Orders, drafts & payouts"
        actions={
          <div className="flex items-center gap-2">
            <button
              type="button"
              onClick={() => void generateInvoices()}
              disabled={invoicing || syncing || loading}
              title="Issue every due invoice into the local ledger — 0 Dotb calls"
              className="rounded-lg border border-slate-300 bg-white px-3 py-1.5 text-sm font-medium text-slate-700 hover:bg-slate-50 disabled:opacity-50"
            >
              {invoicing ? "Issuing…" : "Issue due invoices"}
            </button>
            <button
              type="button"
              onClick={reload}
              disabled={loading || syncing}
              className="rounded-lg border border-slate-300 bg-white px-3 py-1.5 text-sm font-medium text-slate-700 hover:bg-slate-50 disabled:opacity-50"
            >
              Refresh
            </button>
          </div>
        }
      />

      <VintedSyncBar
        status={status}
        sellingAccount={sellingAccount}
        syncing={syncing}
        onSync={() => void syncNow()}
      />

      <VintedKpiBar balance={balance} />

      <div
        className="mb-4 flex items-center gap-1 rounded-lg border border-slate-200 bg-white p-1"
        role="tablist"
        aria-label="Vinted views"
      >
        {TABS.map((item) => (
          <button
            key={item.id}
            type="button"
            role="tab"
            aria-selected={tab === item.id}
            onClick={() => setTab(item.id)}
            className={`rounded-md px-3 py-1 text-xs font-medium ${
              tab === item.id
                ? "bg-brand-600 text-white"
                : "text-slate-600 hover:bg-slate-100"
            }`}
          >
            {item.label}
          </button>
        ))}
      </div>

      {tab === "payouts" ? <PayoutsTab onChanged={reload} /> : null}
      {tab === "vat" ? <VatSummaryTab /> : null}

      {tab === "listings" ? (
        status !== null ? (
          <ListingsTab
            status={status}
            sellingAccount={sellingAccount}
            onSellingAccountChanged={setSellingAccount}
          />
        ) : (
          <div className="rounded-xl border border-slate-200 bg-white px-4 py-3 text-xs text-slate-500">
            {error
              ? `The Vinted status could not be read, so the drafts cannot be gated: ${error}`
              : "Loading the Vinted status…"}
          </div>
        )
      ) : null}

      {tab === "orders" ? (
        <>
          <section className="mb-3 flex flex-wrap items-center gap-2">
            <div
              className="flex flex-wrap items-center gap-1 rounded-lg border border-slate-200 bg-white p-1"
              role="group"
              aria-label="Lifecycle filter"
            >
              <button
                type="button"
                onClick={() => setLifecycle("ALL")}
                className={`rounded-md px-2 py-1 text-xs font-medium ${
                  lifecycle === "ALL"
                    ? "bg-brand-600 text-white"
                    : "text-slate-600 hover:bg-slate-100"
                }`}
              >
                All
              </button>
              {LIFECYCLE_ORDER.map((state) => (
                <button
                  key={state}
                  type="button"
                  onClick={() => setLifecycle(state)}
                  className={`rounded-md px-2 py-1 text-xs font-medium ${
                    lifecycle === state
                      ? "bg-brand-600 text-white"
                      : "text-slate-600 hover:bg-slate-100"
                  }`}
                >
                  {LIFECYCLE_LABELS[state]}
                </button>
              ))}
            </div>
            <input
              type="search"
              value={query}
              onChange={(event) => setQuery(event.target.value)}
              placeholder="Buyer, title, SKU or order id"
              aria-label="Search Vinted orders"
              className="w-64 rounded-lg border border-slate-300 bg-white px-3 py-1.5 text-xs text-slate-700 placeholder:text-slate-400 focus:border-brand-500 focus:outline-none"
            />
            <span className="text-[11px] text-slate-500">
              {total > rows.length
                ? `Showing the newest ${rows.length} of ${total} orders — narrow the filter to see the rest.`
                : `${total} order(s)`}
            </span>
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

          <div className="mt-4">
            {rows.length > 0 ? (
              <VintedOrdersTable rows={rows} onOpen={setOpenOrderId} />
            ) : (
              <EmptyState
                title={loading ? "Loading Vinted orders…" : "No Vinted orders mirrored yet"}
                description="Press Sync Vinted to read your accounts, orders and events from Dotb. The sync is read-only: nothing is ever written back to Vinted."
                points={[
                  "Orders with their buyer, items and integer-cent money in the order's own currency",
                  "The money-cycle state: in transit → delivered hold → cleared available",
                  "The Dotb event timeline (polled and webhook deliveries dedupe on one key)",
                ]}
              />
            )}
          </div>

          <VintedOrderDrawer orderId={openOrderId} onClose={() => setOpenOrderId(null)} />
        </>
      ) : null}
    </>
  );
}
