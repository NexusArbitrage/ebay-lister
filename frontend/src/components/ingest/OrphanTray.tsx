import { useEffect, useRef, useState } from "react";

import { ingestApi } from "../../api/endpoints";
import type { Photo } from "../../api/types";

interface OrphanTrayProps {
  photos: Photo[];
  total: number;
  busy: boolean;
  onAssign: (photoId: number, skuCode: string) => void;
  /** `clearAll` asks to wipe the whole tray server-side; otherwise only `photoIds` go. */
  onRequestDelete: (photoIds: number[], clearAll: boolean) => void;
}

const BUTTON_CLASS =
  "rounded-md bg-brand-600 px-2.5 py-1 text-xs font-medium text-white transition-colors " +
  "hover:bg-brand-700 disabled:cursor-not-allowed disabled:opacity-40";
const INPUT_CLASS =
  "w-32 rounded-lg border border-slate-300 px-2.5 py-1 font-mono text-xs outline-none " +
  "focus:border-brand-500 focus:ring-2 focus:ring-brand-100";
const DANGER_BUTTON_CLASS =
  "rounded-md border border-rose-200 bg-white px-2.5 py-1 text-xs font-medium text-rose-600 " +
  "transition-colors hover:bg-rose-50 disabled:cursor-not-allowed disabled:opacity-40";
const ROW_DELETE_CLASS =
  "rounded-md px-2 py-1 text-xs font-medium text-rose-600 transition-colors " +
  "hover:bg-rose-50 disabled:cursor-not-allowed disabled:opacity-40";
const CHECKBOX_CLASS =
  "h-4 w-4 rounded border-slate-300 text-brand-600 focus:ring-brand-500 " +
  "disabled:cursor-not-allowed disabled:opacity-40";

function formatTimestamp(value: string | null): string {
  if (!value) return "unknown capture time";
  const parsed = new Date(value);
  return Number.isNaN(parsed.getTime()) ? value : parsed.toLocaleString();
}

function OrphanRow({
  photo,
  busy,
  selected,
  onToggleSelect,
  onAssign,
  onDelete,
}: {
  photo: Photo;
  busy: boolean;
  selected: boolean;
  onToggleSelect: (photoId: number, selected: boolean) => void;
  onAssign: (photoId: number, skuCode: string) => void;
  onDelete: (photoId: number) => void;
}) {
  const [code, setCode] = useState("");
  const trimmed = code.trim();

  return (
    <tr className={selected ? "align-middle bg-rose-50/40" : "align-middle"}>
      <td className="py-3 pl-4">
        <input
          type="checkbox"
          className={CHECKBOX_CLASS}
          aria-label={`Select ${photo.filename}`}
          checked={selected}
          onChange={(event) => onToggleSelect(photo.id, event.target.checked)}
          disabled={busy}
        />
      </td>
      <td className="px-4 py-3">
        <a href={ingestApi.photoUrl(photo, "full")} target="_blank" rel="noreferrer">
          <img
            src={ingestApi.photoUrl(photo, "thumb")}
            alt={photo.filename}
            className="h-14 w-14 rounded-lg border border-slate-200 object-cover"
            loading="lazy"
          />
        </a>
      </td>
      <td className="px-4 py-3">
        <p className="font-mono text-xs text-slate-700">{photo.filename}</p>
        <p className="text-xs text-slate-400">
          {formatTimestamp(photo.captured_at)}
          {photo.captured_at_source ? ` · ${photo.captured_at_source}` : ""}
        </p>
      </td>
      <td className="px-4 py-3 text-xs text-slate-500">{photo.stored_path}</td>
      <td className="px-4 py-3">
        <form
          className="flex items-center justify-end gap-1.5"
          onSubmit={(event) => {
            event.preventDefault();
            if (trimmed === "") return;
            onAssign(photo.id, trimmed);
            setCode("");
          }}
        >
          <input
            type="text"
            className={INPUT_CLASS}
            placeholder="SKU-0001"
            aria-label={`SKU code for ${photo.filename}`}
            value={code}
            onChange={(event) => setCode(event.target.value)}
          />
          <button type="submit" className={BUTTON_CLASS} disabled={busy || trimmed === ""}>
            Assign
          </button>
        </form>
      </td>
      <td className="px-4 py-3 text-right">
        <button
          type="button"
          className={ROW_DELETE_CLASS}
          onClick={() => onDelete(photo.id)}
          disabled={busy}
          aria-label={`Delete ${photo.filename}`}
        >
          Delete
        </button>
      </td>
    </tr>
  );
}

export function OrphanTray({
  photos,
  total,
  busy,
  onAssign,
  onRequestDelete,
}: OrphanTrayProps) {
  const [selected, setSelected] = useState<Set<number>>(new Set());
  const selectAllRef = useRef<HTMLInputElement>(null);

  // The tray reloads after every scan, assign or delete: drop ids that are no longer parked.
  useEffect(() => {
    setSelected((previous) => {
      const visible = new Set(photos.map((photo) => photo.id));
      const next = new Set([...previous].filter((id) => visible.has(id)));
      return next.size === previous.size ? previous : next;
    });
  }, [photos]);

  const allSelected = photos.length > 0 && selected.size === photos.length;
  const someSelected = selected.size > 0 && !allSelected;

  useEffect(() => {
    if (selectAllRef.current) selectAllRef.current.indeterminate = someSelected;
  }, [someSelected]);

  const toggleAll = () => {
    setSelected(allSelected ? new Set() : new Set(photos.map((photo) => photo.id)));
  };

  const toggleOne = (photoId: number, checked: boolean) => {
    setSelected((previous) => {
      const next = new Set(previous);
      if (checked) next.add(photoId);
      else next.delete(photoId);
      return next;
    });
  };

  return (
    <section className="rounded-xl border border-slate-200 bg-white shadow-sm">
      <div className="flex flex-wrap items-end justify-between gap-3 border-b border-slate-100 p-4">
        <div>
          <h3 className="text-sm font-semibold text-slate-900">Orphan tray</h3>
          <p className="mt-0.5 max-w-xl text-xs text-slate-500">
            Photos that arrived before any valid QR label. Assign one to the SKU it belongs to —
            an unused (GENERATED) code gets a new DRAFT product automatically — or delete the
            ones you do not need.
          </p>
        </div>
        <div className="flex items-center gap-2">
          {selected.size > 0 ? (
            <button
              type="button"
              className={DANGER_BUTTON_CLASS}
              disabled={busy}
              onClick={() => onRequestDelete([...selected], false)}
            >
              Delete selected ({selected.size})
            </button>
          ) : null}
          {total > 0 ? (
            <button
              type="button"
              className={DANGER_BUTTON_CLASS}
              disabled={busy}
              onClick={() => onRequestDelete([], true)}
            >
              Clear all
            </button>
          ) : null}
          <span className="rounded-full bg-slate-100 px-2.5 py-1 text-xs font-medium text-slate-600">
            {total} waiting
          </span>
        </div>
      </div>

      {photos.length === 0 ? (
        <p className="px-4 py-8 text-center text-sm text-slate-500">
          Nothing parked — every ingested photo is attached to a product.
        </p>
      ) : (
        <div className="overflow-x-auto">
          <table className="min-w-full divide-y divide-slate-200 text-sm">
            <thead className="bg-slate-50 text-left text-xs uppercase tracking-wide text-slate-500">
              <tr>
                <th className="w-8 py-2 pl-4 font-medium">
                  <input
                    ref={selectAllRef}
                    type="checkbox"
                    className={CHECKBOX_CLASS}
                    aria-label="Select every parked orphan on this page"
                    checked={allSelected}
                    onChange={toggleAll}
                    disabled={busy}
                  />
                </th>
                <th className="px-4 py-2 font-medium">Photo</th>
                <th className="px-4 py-2 font-medium">File</th>
                <th className="px-4 py-2 font-medium">Stored as</th>
                <th className="px-4 py-2 text-right font-medium">Assign to SKU</th>
                <th className="px-4 py-2 text-right font-medium">Delete</th>
              </tr>
            </thead>
            <tbody className="divide-y divide-slate-100">
              {photos.map((photo) => (
                <OrphanRow
                  key={photo.id}
                  photo={photo}
                  busy={busy}
                  selected={selected.has(photo.id)}
                  onToggleSelect={toggleOne}
                  onAssign={onAssign}
                  onDelete={(photoId) => onRequestDelete([photoId], false)}
                />
              ))}
            </tbody>
          </table>
        </div>
      )}
    </section>
  );
}
