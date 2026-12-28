/**
 * The **selling-account lock**: which Dotb account a Vinted draft is created on.
 *
 * A sync never opts an account in — the only writer of `is_selling` / `is_default_selling` is
 * `PUT /vinted/selling-account`, so a draft can never land on a wardrobe nobody chose. Both
 * calls below are local reads/writes of SQLite (0 Dotb calls); with no account locked every
 * "Prepare Dotb draft" answers `409 VINTED_SELLING_ACCOUNT_MISSING`.
 */

import { useEffect, useState } from "react";

import { ApiError } from "../../api/client";
import { vintedApi } from "../../api/endpoints";
import type { VintedSellingAccountListResponse } from "../../api/types";

interface SellingAccountLockProps {
  /** Called after a successful PUT so the host page can refresh its own copy (the pill). */
  onChanged?: (next: VintedSellingAccountListResponse) => void;
  /** Drop the panel's own card chrome when it is rendered inside a Settings `Card`. */
  bare?: boolean;
}

/** The panel chrome: a card of its own on `/vinted`, plain text inside a Settings card. */
function panelClass(bare: boolean): string {
  return bare
    ? "text-xs text-slate-600"
    : "rounded-xl border border-slate-200 bg-white p-4 text-xs text-slate-600 shadow-sm";
}

function errorMessage(error: unknown): string {
  if (error instanceof ApiError) return error.message;
  return error instanceof Error ? error.message : "Request failed";
}

function accountLabel(login: string | null, dotbAccountId: string): string {
  return login ? `${login} (${dotbAccountId})` : dotbAccountId;
}

/** The locked account's login, or its id when the mirror has no login for it. */
function lockedLabel(state: VintedSellingAccountListResponse): string | null {
  const locked =
    state.items.find((account) => account.dotb_account_id === state.selling_account_id) ??
    state.items.find((account) => account.is_default_selling) ??
    state.items.find((account) => account.is_selling);
  if (locked) return locked.login ?? locked.dotb_account_id;
  return state.selling_account_id;
}

/**
 * The compact form for the status strip. Purely presentational: the page fetches the state
 * once and drops the pill in next to the other gate pills.
 */
export function SellingAccountPill({
  state,
}: {
  state: VintedSellingAccountListResponse | null;
}) {
  if (state === null) {
    return (
      <span
        className="rounded-full bg-slate-50 px-2 py-0.5 text-[11px] font-semibold text-slate-400"
        title="Loading the selling-account lock"
      >
        selling account ?
      </span>
    );
  }
  if (!state.configured) {
    return (
      <span
        className="rounded-full bg-amber-50 px-2 py-0.5 text-[11px] font-semibold text-amber-800"
        title="No account is locked: every draft push answers 409 VINTED_SELLING_ACCOUNT_MISSING. Lock one in Settings → Vinted selling account."
      >
        selling account not set
      </span>
    );
  }
  const label = lockedLabel(state);
  return (
    <span
      className="rounded-full bg-emerald-50 px-2 py-0.5 text-[11px] font-semibold text-emerald-700"
      title="Drafts are created on this account only (PUT /vinted/selling-account)"
    >
      selling · {label ?? "locked"}
    </span>
  );
}

export function SellingAccountLock({ onChanged, bare = false }: SellingAccountLockProps) {
  const [state, setState] = useState<VintedSellingAccountListResponse | null>(null);
  const [selected, setSelected] = useState("");
  const [loading, setLoading] = useState(true);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [message, setMessage] = useState<string | null>(null);
  const [reloadToken, setReloadToken] = useState(0);

  useEffect(() => {
    const controller = new AbortController();
    let active = true;
    setLoading(true);
    vintedApi
      .sellingAccount(controller.signal)
      .then((next) => {
        if (!active) return;
        setState(next);
        const locked =
          next.selling_account_id ??
          next.items.find((account) => account.is_default_selling)?.dotb_account_id ??
          next.items[0]?.dotb_account_id ??
          "";
        setSelected(locked);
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
  }, [reloadToken]);

  const apply = async (dotbAccountId: string, isSelling: boolean, okText: string) => {
    setBusy(true);
    setError(null);
    setMessage(null);
    try {
      const next = await vintedApi.setSellingAccount({
        dotb_account_id: dotbAccountId,
        is_selling: isSelling,
        is_default: isSelling,
      });
      setState(next);
      onChanged?.(next);
      setMessage(okText);
    } catch (failure) {
      setError(errorMessage(failure));
    } finally {
      setBusy(false);
    }
  };

  if (error !== null && state === null) {
    return (
      <div className={panelClass(bare)}>
        <div className="flex items-center justify-between gap-2">
          <span className="text-rose-700">{error}</span>
          <button
            type="button"
            onClick={() => setReloadToken((token) => token + 1)}
            className="rounded-lg border border-slate-300 bg-white px-3 py-1 text-xs font-medium text-slate-700 hover:bg-slate-50"
          >
            Retry
          </button>
        </div>
      </div>
    );
  }

  const accounts = state?.items ?? [];
  const configured = state?.configured ?? false;
  const locked = state && configured ? lockedLabel(state) : null;
  const lockedId =
    state?.selling_account_id ??
    state?.items.find((account) => account.is_default_selling)?.dotb_account_id ??
    "";

  return (
    <div className={panelClass(bare)}>
      <div className="flex flex-wrap items-center justify-between gap-2">
        <div className="flex flex-wrap items-center gap-2">
          <h3 className="text-sm font-semibold text-slate-800">Vinted selling account</h3>
          <SellingAccountPill state={state} />
        </div>
        {configured && lockedId ? (
          <button
            type="button"
            onClick={() => void apply(lockedId, false, "The lock is cleared.")}
            disabled={busy}
            title="Clear the lock — no draft can be prepared until an account is locked again (0 Dotb calls)"
            className="rounded-lg border border-slate-300 bg-white px-3 py-1 text-xs font-medium text-slate-700 hover:bg-slate-50 disabled:opacity-50"
          >
            Clear lock
          </button>
        ) : null}
      </div>

      <p className="mt-1 text-[11px] text-slate-500">
        {configured && locked
          ? `Drafts are created on ${locked} only — the lock below can move them to another account.`
          : "No account is locked, so “Prepare Dotb draft” answers 409 VINTED_SELLING_ACCOUNT_MISSING."}{" "}
        A sync never opts an account in; locking one is a local write (0 Dotb calls). Country{" "}
        <span className="font-semibold text-slate-700">{state?.country ?? "GB"}</span> · currency{" "}
        <span className="font-semibold text-slate-700">{state?.currency ?? "GBP"}</span>.
      </p>

      {loading && state === null ? (
        <p className="mt-3 text-[11px] text-slate-500">Loading the mirrored accounts…</p>
      ) : accounts.length === 0 ? (
        <p className="mt-3 rounded-lg bg-amber-50 px-3 py-2 text-[11px] text-amber-800">
          No Vinted account is mirrored yet — press Sync Vinted first (read-only, 0 writes).
        </p>
      ) : (
        <div className="mt-3 flex flex-wrap items-center gap-2">
          <label className="flex items-center gap-2 text-[11px] text-slate-600">
            Account
            <select
              value={selected}
              onChange={(event) => setSelected(event.target.value)}
              disabled={busy}
              className="rounded-lg border border-slate-300 bg-white px-2 py-1 text-xs text-slate-700 focus:border-brand-500 focus:outline-none"
            >
              {accounts.map((account) => (
                <option key={account.dotb_account_id} value={account.dotb_account_id}>
                  {accountLabel(account.login, account.dotb_account_id)}
                  {account.country ? ` · ${account.country}` : ""}
                  {account.is_default_selling ? " · default" : ""}
                </option>
              ))}
            </select>
          </label>
          <button
            type="button"
            onClick={() =>
              void apply(selected, true, "Drafts will be created on this account only.")
            }
            disabled={busy || selected === ""}
            title="PUT /vinted/selling-account — opts this account in as the only selling account (0 Dotb calls)"
            className="rounded-lg bg-brand-600 px-3 py-1 text-xs font-semibold text-white hover:bg-brand-700 disabled:opacity-50"
          >
            {busy ? "Saving…" : "Lock drafts to this account"}
          </button>
          {!configured ? (
            <span className="text-[11px] text-amber-700">
              Nothing is locked yet: “Prepare Dotb draft” would answer 409.
            </span>
          ) : null}
        </div>
      )}

      {message ? (
        <p className="mt-2 rounded-lg bg-emerald-50 px-3 py-2 text-[11px] text-emerald-700">
          {message}
        </p>
      ) : null}
      {error ? (
        <p className="mt-2 rounded-lg border border-rose-200 bg-rose-50 px-3 py-2 text-[11px] text-rose-700">
          {error}
        </p>
      ) : null}
    </div>
  );
}

