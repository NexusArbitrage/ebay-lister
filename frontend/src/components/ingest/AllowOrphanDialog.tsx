/**
 * Confirmation before a duplicate's photo is moved into the orphan tray.
 *
 * The file itself was skipped — it is the *existing* photo that gets re-homed, detached from
 * the product it currently sits on. So the dialog states exactly which SKU, in which state, the
 * photo leaves, whether it held a listing slot (an EXCLUDED photo never did) and calls out an
 * ARCHIVED product, which the server only accepts with an explicit confirmation.
 */

import type { IngestionRunFile } from "../../api/types";

interface AllowOrphanDialogProps {
  file: IngestionRunFile;
  busy: boolean;
  error: string | null;
  onCancel: () => void;
  onConfirm: () => void;
}

function slotText(file: IngestionRunFile): string {
  if (file.matched_slot) return file.matched_slot;
  if (file.matched_photo_status === "EXCLUDED") return "none — the photo is excluded";
  return "none";
}

export function AllowOrphanDialog({
  file,
  busy,
  error,
  onCancel,
  onConfirm,
}: AllowOrphanDialogProps) {
  const sku = file.matched_sku_code ?? `product #${file.matched_product_id ?? "?"}`;
  const archived = file.requires_archive_confirmation;

  return (
    <div
      className="fixed inset-0 z-50 flex items-center justify-center bg-slate-900/40 p-4"
      role="dialog"
      aria-modal="true"
      aria-labelledby="allow-orphan-title"
    >
      <div className="w-full max-w-md rounded-xl bg-white p-5 shadow-xl">
        <h2 id="allow-orphan-title" className="text-base font-semibold text-slate-900">
          Move this photo to the Orphan Tray?
        </h2>
        <p className="mt-1 text-sm text-slate-600">
          <span className="font-mono text-xs text-slate-700">{file.file}</span> was only skipped
          as a duplicate — those bytes are already ingested. Allowing it parks that existing photo
          in the tray, where you can attach it to another SKU later.
        </p>
        <dl className="mt-3 grid gap-1 rounded-lg bg-slate-50 px-3 py-2 text-xs text-slate-600">
          <div className="flex justify-between gap-3">
            <dt className="text-slate-500">Photo</dt>
            <dd className="tabular-nums">#{file.matched_photo_id ?? "—"}</dd>
          </div>
          <div className="flex justify-between gap-3">
            <dt className="text-slate-500">Leaves</dt>
            <dd>{file.matched_label ?? sku}</dd>
          </div>
          <div className="flex justify-between gap-3">
            <dt className="text-slate-500">Listing slot</dt>
            <dd>{slotText(file)}</dd>
          </div>
        </dl>
        <p className="mt-3 text-xs text-slate-500">
          {archived ? (
            <>
              {sku} is <span className="font-medium text-slate-700">ARCHIVED</span>. Confirming
              also detaches the photo from that archived product; the product itself stays.
            </>
          ) : (
            <>
              The photo is detached from {sku}, the remaining photos are re-sequenced and a new
              primary is chosen if needed. The archive JPEG moves to{" "}
              <span className="font-mono">processed/_unassigned</span>; its thumbnail, vision copy
              and SHA-256 stay, so dropping the same file again still dedupes.
            </>
          )}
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
            Keep it on {file.matched_sku_code ?? "the product"}
          </button>
          <button
            type="button"
            onClick={onConfirm}
            disabled={busy}
            className="rounded-lg bg-brand-600 px-3 py-2 text-sm font-semibold text-white hover:bg-brand-700 disabled:opacity-50"
          >
            {busy ? "Moving…" : "Allow to orphans"}
          </button>
        </div>
      </div>
    </div>
  );
}
