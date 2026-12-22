/**
 * "Record withdrawal" — the one-click manual payout flow (Phase 2A, 0 Dotb calls).
 *
 * Opens pre-filled with today's date and the currency's **unbatched cleared** total, so a
 * same-day full sweep is one click: the match preview (0 writes) proposes the orders, the
 * dialog ticks them, and the difference must reach zero before the Record button enables.
 * Adjustments (promo fee, bump, wardrobe spotlight, balance spend, other) explain any gap
 * between the banked amount and the orders' payouts.
 */

import { useEffect, useMemo, useState } from "react";

import { ApiError } from "../../api/client";
import { vintedApi } from "../../api/endpoints";
import type {
  VintedAdjustmentType,
  VintedMatchPreviewResponse,
  VintedPayout,
  VintedPayoutAdjustmentInput,
} from "../../api/types";
import { formatMoney } from "../review/reviewOptions";

const ADJUSTMENT_OPTIONS: VintedAdjustmentType[] = [
  "PROMO_FEE",
  "BUMP",
  "WARDROBE_SPOTLIGHT",
  "BALANCE_SPEND",
  "OTHER",
];

interface AdjustmentDraft {
  adjustment_type: VintedAdjustmentType;
  description: string;
  amount: string;
}

interface RecordWithdrawalDialogProps {
  onCancel: () => void;
  onRecorded: (payout: VintedPayout) => void;
}

function todayIso(): string {
  const now = new Date();
  const month = String(now.getMonth() + 1).padStart(2, "0");
  const day = String(now.getDate()).padStart(2, "0");
  return `${now.getFullYear()}-${month}-${day}`;
}

function centsToMajor(cents: number): string {
  return (cents / 100).toFixed(2);
}

function majorToCents(value: string): number | null {
  const cleaned = value.replace(/[^0-9.\-]/g, "");
  if (cleaned === "" || cleaned === "-" || cleaned === ".") return null;
  const parsed = Number(cleaned);
  if (!Number.isFinite(parsed)) return null;
  return Math.round(parsed * 100);
}

function errorMessage(error: unknown): string {
  if (error instanceof ApiError) return error.message;
  return error instanceof Error ? error.message : "Request failed";
}

export function RecordWithdrawalDialog({
  onCancel,
  onRecorded,
}: RecordWithdrawalDialogProps) {
  const [payoutDate, setPayoutDate] = useState(todayIso);
  const [currency, setCurrency] = useState("GBP");
  const [amount, setAmount] = useState("");
  const [bankReference, setBankReference] = useState("");
  const [preview, setPreview] = useState<VintedMatchPreviewResponse | null>(null);
  const [selected, setSelected] = useState<Set<string>>(new Set());
  const [adjustments, setAdjustments] = useState<AdjustmentDraft[]>([]);
  const [loading, setLoading] = useState(false);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [prefilled, setPrefilled] = useState(false);

  // Pre-fill the currency and the unbatched cleared total (the one-click same-day sweep).
  useEffect(() => {
    const controller = new AbortController();
    let active = true;
    vintedApi
      .balance(controller.signal)
      .then((response) => {
        if (!active || response.currencies.length === 0) return;
        const preferred =
          response.currencies.find((row) => row.currency === "GBP") ?? response.currencies[0];
        setCurrency(preferred.currency);
        if (!prefilled && preferred.unbatched_cleared_cents > 0) {
          setAmount(centsToMajor(preferred.unbatched_cleared_cents));
          setPrefilled(true);
        }
      })
      .catch(() => undefined);
    return () => {
      active = false;
      controller.abort();
    };
  }, [prefilled]);

  const amountCents = majorToCents(amount);

  useEffect(() => {
    if (amountCents === null || amountCents <= 0) {
      setPreview(null);
      setSelected(new Set());
      return;
    }
    const controller = new AbortController();
    let active = true;
    setLoading(true);
    const timer = window.setTimeout(() => {
      vintedApi
        .matchPreview({ payout_date: payoutDate, amount_cents: amountCents, currency })
        .then((response) => {
          if (!active) return;
          setPreview(response);
          setSelected(new Set(response.proposal.matched.map((order) => order.dotb_order_id)));
          setError(null);
        })
        .catch((failure: unknown) => {
          if (!active) return;
          setPreview(null);
          setError(errorMessage(failure));
        })
        .finally(() => {
          if (active) setLoading(false);
        });
    }, 300);
    return () => {
      active = false;
      window.clearTimeout(timer);
      controller.abort();
    };
  }, [payoutDate, amountCents, currency]);

  const parsedAdjustments = useMemo<VintedPayoutAdjustmentInput[]>(
    () =>
      adjustments
        .map((draft) => ({
          adjustment_type: draft.adjustment_type,
          description: draft.description.trim(),
          amount_cents: majorToCents(draft.amount) ?? 0,
        }))
        .filter((item) => item.amount_cents !== 0),
    [adjustments],
  );

  const allocatedCents = (preview?.eligible ?? [])
    .filter((order) => selected.has(order.dotb_order_id))
    .reduce((total, order) => total + order.payout_cents, 0);
  const adjustmentsCents = parsedAdjustments.reduce(
    (total, item) => total + item.amount_cents,
    0,
  );
  const differenceCents = (amountCents ?? 0) - (allocatedCents + adjustmentsCents);
  const canRecord =
    !busy &&
    amountCents !== null &&
    amountCents > 0 &&
    differenceCents === 0 &&
    (selected.size > 0 || parsedAdjustments.length > 0);

  const toggleOrder = (orderId: string) => {
    setSelected((current) => {
      const next = new Set(current);
      if (next.has(orderId)) {
        next.delete(orderId);
      } else {
        next.add(orderId);
      }
      return next;
    });
  };

  const patchAdjustment = (index: number, patch: Partial<AdjustmentDraft>) => {
    setAdjustments((current) =>
      current.map((draft, position) => (position === index ? { ...draft, ...patch } : draft)),
    );
  };

  const submit = async () => {
    if (amountCents === null) return;
    setBusy(true);
    setError(null);
    try {
      const payout = await vintedApi.recordPayout({
        payout_date: payoutDate,
        amount_cents: amountCents,
        currency,
        dotb_order_ids: [...selected],
        adjustments: parsedAdjustments,
        bank_reference: bankReference.trim() || null,
      });
      onRecorded(payout);
    } catch (failure) {
      setError(errorMessage(failure));
    } finally {
      setBusy(false);
    }
  };

  const proposal = preview?.proposal ?? null;
  const eligible = preview?.eligible ?? [];

  return (
    <div
      className="fixed inset-0 z-50 flex items-center justify-center bg-slate-900/40 p-4"
      role="dialog"
      aria-modal="true"
      aria-labelledby="vinted-record-payout-title"
    >
      <div className="flex max-h-[92vh] w-full max-w-2xl flex-col overflow-y-auto rounded-xl bg-white p-5 shadow-xl">
        <h2 id="vinted-record-payout-title" className="text-base font-semibold text-slate-900">
          Record a Vinted withdrawal
        </h2>
        <p className="mt-1 text-sm text-slate-600">
          Batch the cleared orders into one payout. Every number is local — 0 Dotb calls — and
          the payout stamps each order&apos;s <span className="font-mono">withdrawn_at</span> and
          its invoice&apos;s cash-basis tax point.
        </p>

        <div className="mt-3 grid gap-2 sm:grid-cols-3">
          <label className="flex flex-col gap-1 text-xs text-slate-600">
            <span className="font-medium">Withdrawal date</span>
            <input
              type="date"
              value={payoutDate}
              onChange={(event) => setPayoutDate(event.target.value)}
              className="rounded border border-slate-300 px-2 py-1 text-xs text-slate-800"
            />
          </label>
          <label className="flex flex-col gap-1 text-xs text-slate-600">
            <span className="font-medium">Banked amount</span>
            <input
              type="text"
              inputMode="decimal"
              value={amount}
              onChange={(event) => setAmount(event.target.value)}
              placeholder="0.00"
              className="rounded border border-slate-300 px-2 py-1 text-xs tabular-nums text-slate-800"
            />
          </label>
          <label className="flex flex-col gap-1 text-xs text-slate-600">
            <span className="font-medium">Currency</span>
            <input
              type="text"
              value={currency}
              maxLength={8}
              onChange={(event) => setCurrency(event.target.value.toUpperCase())}
              className="rounded border border-slate-300 px-2 py-1 text-xs text-slate-800"
            />
          </label>
        </div>

        <label className="mt-2 flex flex-col gap-1 text-xs text-slate-600">
          <span className="font-medium">Bank reference (optional)</span>
          <input
            type="text"
            value={bankReference}
            maxLength={255}
            onChange={(event) => setBankReference(event.target.value)}
            placeholder="e.g. the statement narrative"
            className="rounded border border-slate-300 px-2 py-1 text-xs text-slate-800"
          />
        </label>

        <div className="mt-3 rounded-lg bg-slate-50 px-3 py-2 text-xs text-slate-600">
          {loading && !preview ? (
            <span>Matching the cleared orders (0 writes)…</span>
          ) : proposal ? (
            <div className="flex flex-wrap items-center gap-3">
              <span
                className={`rounded-full px-2 py-0.5 text-[10px] font-semibold ${
                  proposal.strategy === "UNMATCHED"
                    ? "bg-amber-50 text-amber-800"
                    : "bg-emerald-50 text-emerald-700"
                }`}
              >
                {proposal.strategy}
              </span>
              <span>
                {proposal.eligible_count} eligible order(s) worth{" "}
                {formatMoney(proposal.eligible_total_cents, currency)}
              </span>
              <span className="tabular-nums">
                selected {formatMoney(allocatedCents, currency)} · adjustments{" "}
                {formatMoney(adjustmentsCents, currency)} · difference{" "}
                <span className={differenceCents === 0 ? "text-emerald-700" : "text-amber-700"}>
                  {formatMoney(differenceCents, currency)}
                </span>
              </span>
            </div>
          ) : (
            <span>Enter the banked amount to see the proposed orders.</span>
          )}
        </div>

        {eligible.length > 0 ? (
          <div className="mt-3 max-h-48 overflow-y-auto rounded-lg border border-slate-200">
            <table className="min-w-full text-left text-[11px]">
              <thead className="bg-slate-50 text-[10px] uppercase tracking-wide text-slate-500">
                <tr>
                  <th className="px-2 py-1" />
                  <th className="px-2 py-1">Order</th>
                  <th className="px-2 py-1">Cleared</th>
                  <th className="px-2 py-1 text-right">Payout</th>
                </tr>
              </thead>
              <tbody className="divide-y divide-slate-100">
                {eligible.map((order) => (
                  <tr key={order.dotb_order_id}>
                    <td className="px-2 py-1">
                      <input
                        type="checkbox"
                        checked={selected.has(order.dotb_order_id)}
                        onChange={() => toggleOrder(order.dotb_order_id)}
                        className="h-3.5 w-3.5 rounded border-slate-300 text-brand-600"
                      />
                    </td>
                    <td className="px-2 py-1 font-mono text-slate-600">
                      {order.dotb_order_id}
                    </td>
                    <td className="px-2 py-1 tabular-nums text-slate-500">
                      {order.cleared_at ? order.cleared_at.slice(0, 10) : "—"}
                    </td>
                    <td className="px-2 py-1 text-right tabular-nums text-slate-800">
                      {formatMoney(order.payout_cents, order.currency || currency)}
                    </td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        ) : null}

        <div className="mt-3">
          <div className="mb-1 flex items-center justify-between">
            <span className="text-xs font-medium text-slate-600">Adjustments</span>
            <button
              type="button"
              onClick={() =>
                setAdjustments((current) => [
                  ...current,
                  { adjustment_type: "PROMO_FEE", description: "", amount: "" },
                ])
              }
              className="text-[11px] font-medium text-brand-700 hover:underline"
            >
              + Add adjustment
            </button>
          </div>
          {adjustments.length === 0 ? (
            <p className="text-[11px] text-slate-400">
              A negative amount deducts (a fee Vinted kept back); a positive amount adds.
            </p>
          ) : (
            <ul className="space-y-1">
              {adjustments.map((draft, index) => (
                <li key={index} className="flex flex-wrap items-center gap-1.5">
                  <select
                    value={draft.adjustment_type}
                    onChange={(event) =>
                      patchAdjustment(index, {
                        adjustment_type: event.target.value as VintedAdjustmentType,
                      })
                    }
                    className="rounded border border-slate-300 px-1.5 py-1 text-[11px] text-slate-700"
                  >
                    {ADJUSTMENT_OPTIONS.map((option) => (
                      <option key={option} value={option}>
                        {option}
                      </option>
                    ))}
                  </select>
                  <input
                    type="text"
                    value={draft.description}
                    maxLength={255}
                    onChange={(event) =>
                      patchAdjustment(index, { description: event.target.value })
                    }
                    placeholder="Description"
                    className="min-w-0 flex-1 rounded border border-slate-300 px-1.5 py-1 text-[11px] text-slate-700"
                  />
                  <input
                    type="text"
                    inputMode="decimal"
                    value={draft.amount}
                    onChange={(event) => patchAdjustment(index, { amount: event.target.value })}
                    placeholder="-0.00"
                    className="w-24 rounded border border-slate-300 px-1.5 py-1 text-right text-[11px] tabular-nums text-slate-700"
                  />
                  <button
                    type="button"
                    onClick={() =>
                      setAdjustments((current) =>
                        current.filter((_item, position) => position !== index),
                      )
                    }
                    className="text-[11px] text-slate-400 hover:text-rose-600"
                    aria-label="Remove adjustment"
                  >
                    ✕
                  </button>
                </li>
              ))}
            </ul>
          )}
        </div>

        {error ? (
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
            onClick={() => void submit()}
            disabled={!canRecord}
            title={
              differenceCents === 0
                ? "Write the payout and stamp the tax points (0 Dotb calls)"
                : "The difference must be zero before recording"
            }
            className="rounded-lg bg-brand-600 px-4 py-1.5 text-xs font-semibold text-white hover:bg-brand-700 disabled:opacity-50"
          >
            {busy ? "Recording…" : "Record withdrawal"}
          </button>
        </div>
      </div>
    </div>
  );
}
