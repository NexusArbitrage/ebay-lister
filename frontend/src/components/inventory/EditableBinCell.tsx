/**
 * An inline, commit-on-blur cell for the inventory table's storage-bin column.
 *
 * A bin edit is local data — 0 eBay calls — and is legal in every status (sold stock still
 * sits on a shelf), so this cell is never disabled by state: only while another save for the
 * row is in flight. Commit normalises the same way the API does (trim → upper-case → blank
 * clears), and the page's `<datalist>` offers the bins already in use.
 */

import { useEffect, useRef, useState } from "react";

interface EditableBinCellProps {
  value: string | null;
  /** Called with the canonical bin (or `null` to clear) only when it actually changed. */
  onCommit: (value: string | null) => void;
  disabled?: boolean;
  /** Accessible name, e.g. `"Storage bin for SKU-0001"`. */
  label: string;
  /** Id of the page's `<datalist>` so every row shares one option list. */
  listId?: string;
}

function normaliseBin(text: string): string | null {
  const cleaned = text.trim().toUpperCase();
  return cleaned === "" ? null : cleaned;
}

export function EditableBinCell({
  value,
  onCommit,
  disabled = false,
  label,
  listId,
}: EditableBinCellProps) {
  const [editing, setEditing] = useState(false);
  const [text, setText] = useState(value ?? "");
  const inputRef = useRef<HTMLInputElement>(null);

  // Follow outside changes (a drawer save, a bulk put-away, the filter reload) while idle.
  useEffect(() => {
    if (!editing) setText(value ?? "");
  }, [value, editing]);

  useEffect(() => {
    if (editing) inputRef.current?.select();
  }, [editing]);

  if (disabled || !editing) {
    return (
      <button
        type="button"
        aria-label={`${label} — click to edit`}
        disabled={disabled}
        onClick={() => {
          setText(value ?? "");
          setEditing(true);
        }}
        className="w-full rounded-md px-2 py-1 text-left font-mono text-[11px] text-slate-700 transition-colors hover:bg-slate-50 disabled:cursor-not-allowed disabled:text-slate-400 disabled:hover:bg-transparent"
      >
        {value ?? <span className="text-slate-300">—</span>}
      </button>
    );
  }

  const commit = () => {
    setEditing(false);
    const next = normaliseBin(text);
    if (next === (value ?? null)) return;
    onCommit(next);
  };

  return (
    <input
      ref={inputRef}
      aria-label={label}
      list={listId}
      value={text}
      maxLength={64}
      onChange={(event) => setText(event.target.value)}
      onBlur={commit}
      onKeyDown={(event) => {
        if (event.key === "Enter") {
          event.preventDefault();
          commit();
        } else if (event.key === "Escape") {
          event.preventDefault();
          setText(value ?? "");
          setEditing(false);
        }
      }}
      className="w-24 rounded-md border border-brand-300 bg-white px-2 py-1 font-mono text-[11px] uppercase text-slate-900 outline-none ring-2 ring-brand-100"
    />
  );
}
