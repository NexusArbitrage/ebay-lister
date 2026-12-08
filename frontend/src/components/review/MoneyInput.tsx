/**
 * A price input that works in dollars but speaks cents.
 *
 * The API stores integer `price_cents`; humans type `24.50`. This component owns the text
 * the operator is typing (so `24.` stays `24.` mid-keystroke) and reports integer cents up.
 * Keystrokes that could never form a two-decimal amount are refused instead of being
 * rounded behind the operator's back, which keeps `price_cents` honest all the way to eBay.
 */

import { useEffect, useRef, useState } from "react";

import { centsToInput, parseMoneyToCents } from "./reviewOptions";

interface MoneyInputProps {
  value: number | null;
  currency: string;
  onChange: (cents: number | null) => void;
  invalid?: boolean;
  disabled?: boolean;
  id?: string;
}

/** Digits with at most two decimals; everything else is rejected as a keystroke. */
const MONEY_PATTERN = /^\d*(\.\d{0,2})?$/;

export function MoneyInput({
  value,
  currency,
  onChange,
  invalid = false,
  disabled = false,
  id,
}: MoneyInputProps) {
  const [text, setText] = useState(() => centsToInput(value));
  const emitted = useRef<number | null>(value ?? null);

  // Follow outside changes (AI regeneration, a different product) without clobbering typing.
  useEffect(() => {
    const next = value ?? null;
    if (next !== emitted.current) {
      emitted.current = next;
      setText(centsToInput(next));
    }
  }, [value]);

  return (
    <div
      className={[
        "flex items-stretch overflow-hidden rounded-lg border bg-white focus-within:ring-2",
        invalid
          ? "border-rose-300 focus-within:border-rose-400 focus-within:ring-rose-100"
          : "border-slate-300 focus-within:border-brand-500 focus-within:ring-brand-100",
      ].join(" ")}
    >
      <input
        id={id}
        type="text"
        inputMode="decimal"
        autoComplete="off"
        disabled={disabled}
        value={text}
        placeholder="0.00"
        aria-invalid={invalid}
        onChange={(event) => {
          const typed = event.target.value;
          const cleaned = typed.replace(/[^0-9.]/g, "");
          if (!MONEY_PATTERN.test(cleaned)) return; // reject, keep what was there
          const cents = parseMoneyToCents(cleaned);
          setText(cleaned);
          emitted.current = cents;
          onChange(cents);
        }}
        onBlur={() => {
          const cents = parseMoneyToCents(text);
          setText(centsToInput(cents));
        }}
        className="w-full px-3 py-2 text-sm tabular-nums text-slate-900 outline-none disabled:bg-slate-50"
      />
      <span className="grid place-items-center border-l border-slate-200 bg-slate-50 px-3 text-xs font-medium text-slate-500">
        {currency}
      </span>
    </div>
  );
}
