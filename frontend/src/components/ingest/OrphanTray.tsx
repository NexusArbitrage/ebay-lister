import { useState } from "react";

import { ingestApi } from "../../api/endpoints";
import type { Photo } from "../../api/types";

interface OrphanTrayProps {
  photos: Photo[];
  total: number;
  busy: boolean;
  onAssign: (photoId: number, skuCode: string) => void;
}

const BUTTON_CLASS =
  "rounded-md bg-brand-600 px-2.5 py-1 text-xs font-medium text-white transition-colors " +
  "hover:bg-brand-700 disabled:cursor-not-allowed disabled:opacity-40";
const INPUT_CLASS =
  "w-32 rounded-lg border border-slate-300 px-2.5 py-1 font-mono text-xs outline-none " +
  "focus:border-brand-500 focus:ring-2 focus:ring-brand-100";

function formatTimestamp(value: string | null): string {
  if (!value) return "unknown capture time";
  const parsed = new Date(value);
  return Number.isNaN(parsed.getTime()) ? value : parsed.toLocaleString();
}

function OrphanRow({
  photo,
  busy,
  onAssign,
}: {
  photo: Photo;
  busy: boolean;
  onAssign: (photoId: number, skuCode: string) => void;
}) {
  const [code, setCode] = useState("");
  const trimmed = code.trim();

  return (
    <tr className="align-middle">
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
    </tr>
  );
}

export function OrphanTray({ photos, total, busy, onAssign }: OrphanTrayProps) {
  return (
    <section className="rounded-xl border border-slate-200 bg-white shadow-sm">
      <div className="flex flex-wrap items-end justify-between gap-3 border-b border-slate-100 p-4">
        <div>
          <h3 className="text-sm font-semibold text-slate-900">Orphan tray</h3>
          <p className="mt-0.5 max-w-xl text-xs text-slate-500">
            Photos that arrived before any valid QR label. Assign one to the SKU it belongs to —
            an unused (GENERATED) code gets a new DRAFT product automatically.
          </p>
        </div>
        <span className="rounded-full bg-slate-100 px-2.5 py-1 text-xs font-medium text-slate-600">
          {total} waiting
        </span>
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
                <th className="px-4 py-2 font-medium">Photo</th>
                <th className="px-4 py-2 font-medium">File</th>
                <th className="px-4 py-2 font-medium">Stored as</th>
                <th className="px-4 py-2 text-right font-medium">Assign to SKU</th>
              </tr>
            </thead>
            <tbody className="divide-y divide-slate-100">
              {photos.map((photo) => (
                <OrphanRow key={photo.id} photo={photo} busy={busy} onAssign={onAssign} />
              ))}
            </tbody>
          </table>
        </div>
      )}
    </section>
  );
}
