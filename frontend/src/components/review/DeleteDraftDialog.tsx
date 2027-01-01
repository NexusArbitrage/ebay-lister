/**
 * Confirmation before a draft is deleted for good.
 *
 * Deleting a draft removes the product, its photo rows and their local files, and hands the SKU
 * back to `GENERATED` so the printed label can be scanned again — none of which can be undone.
 * Archiving is the reversible option and stays available on every status, so it is named here
 * as the alternative rather than hidden behind "Cancel".
 */

interface DeleteDraftDialogProps {
  skuCode: string;
  /** Every photo row that goes: the listing shots plus the excluded QR label. */
  photoCount: number;
  /** The shots that were actually part of the listing. */
  listingPhotoCount: number;
  busy: boolean;
  error: string | null;
  onCancel: () => void;
  onConfirm: () => void;
}

export function DeleteDraftDialog({
  skuCode,
  photoCount,
  listingPhotoCount,
  busy,
  error,
  onCancel,
  onConfirm,
}: DeleteDraftDialogProps) {
  return (
    <div
      className="fixed inset-0 z-50 flex items-center justify-center bg-slate-900/40 p-4"
      role="dialog"
      aria-modal="true"
      aria-labelledby="draft-delete-title"
    >
      <div className="w-full max-w-md rounded-xl bg-white p-5 shadow-xl">
        <h2 id="draft-delete-title" className="text-base font-semibold text-slate-900">
          Delete draft {skuCode}?
        </h2>
        <p className="mt-1 text-sm text-slate-600">
          The draft leaves the review queue permanently and its SKU {skuCode} goes back to
          GENERATED, so the printed label can be scanned again.
        </p>
        <dl className="mt-3 grid gap-1 rounded-lg bg-slate-50 px-3 py-2 text-xs text-slate-600">
          <div className="flex justify-between gap-3">
            <dt className="text-slate-500">Listing photos removed</dt>
            <dd className="tabular-nums">{listingPhotoCount}</dd>
          </div>
          <div className="flex justify-between gap-3">
            <dt className="text-slate-500">Photo rows deleted (label shot included)</dt>
            <dd className="tabular-nums">{photoCount}</dd>
          </div>
          <div className="flex justify-between gap-3">
            <dt className="text-slate-500">SKU</dt>
            <dd>Free to reuse</dd>
          </div>
        </dl>
        <p className="mt-3 text-xs text-slate-500">
          Every photo row is deleted along with its archive copy, thumbnail and vision copy on
          disk. The AI generations, notes and status history of this draft go with it, and this
          cannot be undone — archive the draft instead if you only want it out of the queue.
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
            Keep draft
          </button>
          <button
            type="button"
            onClick={onConfirm}
            disabled={busy}
            className="rounded-lg bg-rose-600 px-3 py-2 text-sm font-semibold text-white hover:bg-rose-700 disabled:opacity-50"
          >
            {busy ? "Deleting…" : "Delete draft"}
          </button>
        </div>
      </div>
    </div>
  );
}
