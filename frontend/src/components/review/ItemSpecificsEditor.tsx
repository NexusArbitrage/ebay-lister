/**
 * eBay item specifics ("aspects") as a key/value table.
 *
 * Drafts come back from the vision model already keyed by aspect name, and the operator
 * routinely needs to add one (`Model`), fix a value (`Size: L`) or delete a wrong guess.
 *
 * The editor keeps its own row list (stable React keys, a blank line you can type into)
 * and only pushes the *non-blank* pairs up, so an empty row never reaches the API. A change
 * coming from outside — an AI regeneration, or switching products — replaces the rows; one
 * coming from this editor does not, because that would reset the caret on every keystroke.
 *
 * `aspects` carries the picked category's rules: a required aspect gets a badge, and a
 * `SELECTION_ONLY` aspect becomes a dropdown of eBay's own values — that list is the difference
 * between an approvable listing and a 422, so it must not be typed freehand. The "add" picker
 * offers the category's own aspect names (required first) so a required one is never typed with
 * the wrong spelling; a custom name is still allowed, because eBay lists more optional aspects
 * than the cache describes.
 */

import { useEffect, useRef, useState } from "react";

import {
  addableAspectOptions,
  aspectForName,
  aspectValuesWithSelection,
  type AspectOption,
} from "./reviewOptions";

interface ItemSpecificsEditorProps {
  value: Record<string, string>;
  onChange: (next: Record<string, string>) => void;
  /** The picked category's aspect rules; empty until a category's aspects are cached. */
  aspects?: AspectOption[];
  disabled?: boolean;
  error?: string;
}

interface Row {
  id: number;
  key: string;
  value: string;
}

let nextRowId = 1;

function toRows(specifics: Record<string, string>): Row[] {
  return Object.entries(specifics).map(([key, value]) => ({
    id: nextRowId++,
    key,
    value,
  }));
}

function toRecord(rows: Row[]): Record<string, string> {
  const record: Record<string, string> = {};
  for (const row of rows) {
    const key = row.key.trim();
    if (key) record[key] = row.value;
  }
  return record;
}

export function ItemSpecificsEditor({
  value,
  onChange,
  aspects = [],
  disabled = false,
  error,
}: ItemSpecificsEditorProps) {
  const [rows, setRows] = useState<Row[]>(() => toRows(value));
  const lastPushed = useRef(JSON.stringify(value));

  useEffect(() => {
    const incoming = JSON.stringify(value);
    if (incoming === lastPushed.current) return;
    lastPushed.current = incoming;
    setRows(toRows(value));
  }, [value]);

  const push = (nextRows: Row[]) => {
    setRows(nextRows);
    const record = toRecord(nextRows);
    lastPushed.current = JSON.stringify(record);
    onChange(record);
  };

  const addable = addableAspectOptions(aspects, toRecord(rows));
  const addRow = (key: string) => push([...rows, { id: nextRowId++, key, value: "" }]);

  return (
    <div>
      <div className="overflow-hidden rounded-lg border border-slate-200">
        <table className="w-full text-sm">
          <thead className="bg-slate-50 text-left text-xs uppercase tracking-wide text-slate-500">
            <tr>
              <th className="px-3 py-2 font-medium">Aspect</th>
              <th className="px-3 py-2 font-medium">Value</th>
              <th className="w-10 px-2 py-2" />
            </tr>
          </thead>
          <tbody className="divide-y divide-slate-100">
            {rows.length === 0 ? (
              <tr>
                <td colSpan={3} className="px-3 py-3 text-xs text-slate-400">
                  No item specifics yet — generate the listing or add a row below.
                </td>
              </tr>
            ) : null}
            {rows.map((row) => {
              const aspect = aspectForName(aspects, row.key);
              const options =
                aspect && aspect.selectionOnly && aspect.allowedValues.length > 0
                  ? aspectValuesWithSelection(aspect, row.value)
                  : null;
              return (
                <tr key={row.id}>
                  <td className="px-2 py-1">
                    <div className="flex items-center gap-1">
                      <input
                        aria-label="Aspect name"
                        value={row.key}
                        disabled={disabled}
                        placeholder="Size"
                        onChange={(event) =>
                          push(
                            rows.map((item) =>
                              item.id === row.id ? { ...item, key: event.target.value } : item,
                            ),
                          )
                        }
                        className="w-full rounded-md border border-transparent bg-transparent px-2 py-1 text-sm text-slate-800 outline-none focus:border-slate-300 focus:bg-white"
                      />
                      {aspect?.isRequired ? (
                        <span
                          title="eBay requires this aspect for the selected category"
                          className="shrink-0 rounded bg-amber-50 px-1.5 py-0.5 text-[10px] font-semibold uppercase text-amber-700"
                        >
                          req
                        </span>
                      ) : null}
                    </div>
                  </td>
                  <td className="px-2 py-1">
                    {options ? (
                      <select
                        aria-label="Aspect value"
                        value={row.value}
                        disabled={disabled}
                        onChange={(event) =>
                          push(
                            rows.map((item) =>
                              item.id === row.id ? { ...item, value: event.target.value } : item,
                            ),
                          )
                        }
                        className="w-full rounded-md border border-transparent bg-transparent px-2 py-1 text-sm text-slate-800 outline-none focus:border-slate-300 focus:bg-white"
                      >
                        <option value="">Choose…</option>
                        {options.map((option) => (
                          <option key={option} value={option}>
                            {option}
                          </option>
                        ))}
                      </select>
                    ) : (
                      <input
                        aria-label="Aspect value"
                        value={row.value}
                        disabled={disabled}
                        placeholder="Large"
                        onChange={(event) =>
                          push(
                            rows.map((item) =>
                              item.id === row.id ? { ...item, value: event.target.value } : item,
                            ),
                          )
                        }
                        className="w-full rounded-md border border-transparent bg-transparent px-2 py-1 text-sm text-slate-800 outline-none focus:border-slate-300 focus:bg-white"
                      />
                    )}
                  </td>
                  <td className="px-1 py-1 text-center">
                    <button
                      type="button"
                      aria-label={`Remove ${row.key || "aspect"}`}
                      disabled={disabled}
                      onClick={() => push(rows.filter((item) => item.id !== row.id))}
                      className="rounded-md px-2 py-1 text-slate-400 transition-colors hover:bg-rose-50 hover:text-rose-600 disabled:opacity-40"
                    >
                      ×
                    </button>
                  </td>
                </tr>
              );
            })}
          </tbody>
        </table>
      </div>
      <div className="mt-2 flex flex-wrap items-center justify-between gap-2">
        <div className="flex flex-wrap items-center gap-2">
          <button
            type="button"
            disabled={disabled}
            onClick={() => addRow("")}
            className="rounded-md border border-slate-300 px-2 py-1 text-xs font-medium text-slate-600 transition-colors hover:bg-slate-50 disabled:opacity-40"
          >
            + Add specific
          </button>
          {aspects.length > 0 ? (
            <select
              aria-label="Add a category aspect"
              value=""
              disabled={disabled || addable.length === 0}
              onChange={(event) => {
                const name = event.target.value;
                if (name) addRow(name);
              }}
              title="Add one of the item specifics eBay publishes for this category"
              className="rounded-md border border-slate-300 px-2 py-1 text-xs font-medium text-slate-600 disabled:opacity-40"
            >
              <option value="">
                {addable.length === 0
                  ? "Every listed aspect is filled in"
                  : "Add a category aspect…"}
              </option>
              {addable.map((option) => (
                <option key={option.name} value={option.name}>
                  {option.isRequired ? `${option.name} (required)` : option.name}
                </option>
              ))}
            </select>
          ) : null}
        </div>
        <span className="text-xs text-slate-400">
          {Object.keys(toRecord(rows)).length} aspect(s)
        </span>
      </div>
      {error ? <p className="mt-1 text-xs text-rose-600">{error}</p> : null}
    </div>
  );
}
