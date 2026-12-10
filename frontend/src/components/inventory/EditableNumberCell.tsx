/**
 * An inline, commit-on-blur cell for the inventory table.
 *
 * The table has two editable columns — price and quantity — and both must feel like a
 * spreadsheet cell, not a form: one click to edit, Enter/blur to commit, Escape to abandon.
 * Committing sends exactly one field, which is what keeps the backend on its **one eBay call**
 * path (`bulkUpdatePriceQuantity`) instead of the two-call copy path.
 *
 * Money is parsed with the same helpers the review form uses, so `24.5` and `$24.50` both mean
 * 2450 cents and a blank money cell is refused (eBay requires a price) rather than sent as zero.
 */

import { useEffect, useRef, useState } from "react";

import {
  centsToInput,
  formatMoney,
  parseMoneyToCents,
} from "../review/reviewOptions";

interface EditableNumberCellProps {
  value: number | null;
  /** Called with the parsed value only when it actually changed. */
  onCommit: (value: number | null) => void;
  mode: "money" | "integer";
  currency?: string;
  disabled?: boolean;
  /** Accessible name, e.g. `"Price for SKU-0001"`. */
  label: string;
}

/** Digits only; anything else is refused as a keystroke. */
const INTEGER_PATTERN = /^\d*$/;
const MONEY_PATTERN = /^\d*(\.\d{0,2})?$/;

function initialText(value: number | null, mode: "money" | "integer"): string {
  if (mode === "money") return centsToInput(value);
  return value === null || value === undefined ? "" : String(value);
}

function parse(text: string, mode: "money" | "integer"): number | null {
  if (mode === "money") return parseMoneyToCents(text);
  const trimmed = text.trim();
  if (trimmed === "") return null;
  const parsed = Number.parseInt(trimmed, 10);
  return Number.isFinite(parsed) ? parsed : null;
}

export function EditableNumberCell({
  value,
  onCommit,
  mode,
  currency = "USD",
  disabled = false,
  label,
}: EditableNumberCellProps) {
  const [editing, setEditing] = useState(false);
  const [text, setText] = useState<string>(() => initialText(value, mode));
  const inputRef = useRef<HTMLInputElement>(null);

  // Follow outside changes (a sync, a drawer save) without clobbering what is being typed.
  useEffect(() => {
    if (!editing) setText(initialText(value, mode));
  }, [value, mode, editing]);

  useEffect(() => {
    if (editing) inputRef.current?.select();
  }, [editing]);

  const display =
    mode === "money" ? formatMoney(value, currency) : String(value ?? 0);

  if (disabled || !editing) {
    return (
      <button
        type="button"
        aria-label={`${label} — click to edit`}
        disabled={disabled}
        onClick={() => {
          setText(initialText(value, mode));
          setEditing(true);
        }}
        className="w-full rounded-md px-2 py-1 text-right tabular-nums text-slate-800 transition-colors hover:bg-slate-50 disabled:cursor-not-allowed disabled:text-slate-400 disabled:hover:bg-transparent"
      >
        {display}
      </button>
    );
  }

  const commit = () => {
    setEditing(false);
    const next = parse(text, mode);
    if (next === value) return;
    if (next === null && mode === "money") {
      // A blank price cannot be sent to eBay: restore the stored one instead.
      setText(initialText(value, mode));
      return;
    }
    onCommit(next);
  };

  return (
    <input
      ref={inputRef}
      aria-label={label}
      inputMode={mode === "money" ? "decimal" : "numeric"}
      value={text}
      onChange={(event) => {
        const typed = event.target.value.replace(/[^0-9.]/g, "");
        const pattern = mode === "money" ? MONEY_PATTERN : INTEGER_PATTERN;
        if (!pattern.test(typed)) return; // reject, keep what was there
        setText(typed);
      }}
      onBlur={commit}
      onKeyDown={(event) => {
        if (event.key === "Enter") {
          event.preventDefault();
          commit();
        } else if (event.key === "Escape") {
          event.preventDefault();
          setText(initialText(value, mode));
          setEditing(false);
        }
      }}
      className="w-20 rounded-md border border-brand-300 bg-white px-2 py-1 text-right text-sm tabular-nums text-slate-900 outline-none ring-2 ring-brand-100"
    />
  );
}
