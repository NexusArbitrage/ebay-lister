/**
 * Confirmation before parked orphans are deleted.
 *
 * Deleting an orphan removes its row and its local files (archive copy, thumbnail, vision copy)
 * for good, so it asks first, states how many photos go and what exactly disappears.
 */

interface OrphanDeleteDialogProps {
  count: number;
  clearAll: boolean;
  busy: boolean;
  error: string | null;
  onCancel: () => void;
  onConfirm: () => void;
}

export function OrphanDeleteDialog({
  count,
  clearAll,
  busy,
  error,
  onCancel,
  onConfirm,
}: OrphanDeleteDialogProps) {
  const photos = count === 1 ? "photo" : "photos";
  const title = clearAll
    ? `Delete all ${count} parked ${photos}?`
    : count === 1
      ? "Delete this parked photo?"
      : `Delete these ${count} parked photos?`;

  return (
    <div
      className="fixed inset-0 z-50 flex items-center justify-center bg-slate-900/40 p-4"
      role="dialog"
      aria-modal="true"
      aria-labelledby="orphan-delete-title"
    >
      <div className="w-full max-w-md rounded-xl bg-white p-5 shadow-xl">
        <h2 id="orphan-delete-title" className="text-base font-semibold text-slate-900">
          {title}
        </h2>
        <p className="mt-1 text-sm text-slate-600">
          {clearAll
            ? "Every photo in the orphan tray is removed, including any beyond the ones shown."
            : "The selected photos leave the orphan tray permanently."}
        </p>
        <dl className="mt-3 grid gap-1 rounded-lg bg-slate-50 px-3 py-2 text-xs text-slate-600">
          <div className="flex justify-between gap-3">
            <dt className="text-slate-500">Orphans deleted</dt>
            <dd className="tabular-nums">{count}</dd>
          </div>
          <div className="flex justify-between gap-3">
            <dt className="text-slate-500">Scope</dt>
            <dd>{clearAll ? "Entire tray" : "Selected only"}</dd>
          </div>
        </dl>
        <p className="mt-3 text-xs text-slate-500">
          The photo row is deleted along with its archive copy, thumbnail and vision copy on
          disk. Product photos are never touched, and this cannot be undone — dropping the same
          file into the inbox again creates a new orphan.
        </p>

        {error ? (
          <p className="mt-3 rounded-lg bg-rose-50 px-3 py-2 text-xs text-rose-700">{error}</p>
        ) : null}

        <div className="mt-4 flex justify-end gap-2">
          <button
            type="button"
            onClick={onCancel}
            disabled={busy}
            className="rounded-lg border border-slate-300 bg-white px-3 py-2 text-sm font-medium text-slate-700 hover:bg-slate-50 disabled:opacity-50"
          >
            Keep {photos}
          </button>
          <button
            type="button"
            onClick={onConfirm}
            disabled={busy}
            className="rounded-lg bg-rose-600 px-3 py-2 text-sm font-semibold text-white hover:bg-rose-700 disabled:opacity-50"
          >
            {busy ? "Deleting…" : clearAll ? `Delete all ${count}` : `Delete ${count} ${photos}`}
          </button>
        </div>
      </div>
    </div>
  );
}
