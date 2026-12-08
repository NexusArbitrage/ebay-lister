import { Link } from "react-router-dom";

/**
 * The label-first shooting contract, surfaced inline on `/ingest` (PLAN.md §11.2).
 *
 * Grouping is decided by the QR labels alone: a label photo closes the previous product
 * and opens the next one, so the label has to be the first frame of every item.
 */
const STEPS = [
  "Print a label sheet on /labels and stick one QR label on each item before you shoot anything.",
  "Put the item down and photograph its QR label first — that label photo is frame #1.",
  "Photograph the rest of that item (front, back, tags, flaws, measurements…).",
  "Move to the next item and start again with its QR label.",
];

export function ShootingOrderCard() {
  return (
    <section className="rounded-xl border border-brand-100 bg-brand-50/40 p-4">
      <div className="flex flex-wrap items-start justify-between gap-2">
        <div>
          <h3 className="text-sm font-semibold text-slate-900">Shooting order: QR label FIRST</h3>
          <p className="mt-0.5 max-w-2xl text-xs text-slate-600">
            A QR-label photo <em>closes</em> the previous product and <em>opens</em> the next one
            for that SKU; every photo after it belongs to the new product until the next label.
          </p>
        </div>
        <Link
          to="/labels"
          className="rounded-md bg-brand-600 px-2.5 py-1 text-xs font-medium text-white transition-colors hover:bg-brand-700"
        >
          Print labels
        </Link>
      </div>

      <ol className="mt-3 grid gap-1.5 text-sm text-slate-600">
        {STEPS.map((step, index) => (
          <li key={step} className="flex items-start gap-2">
            <span
              aria-hidden="true"
              className="mt-0.5 grid h-5 w-5 shrink-0 place-items-center rounded-full bg-white text-xs font-semibold text-brand-700 ring-1 ring-brand-100"
            >
              {index + 1}
            </span>
            <span>{step}</span>
          </li>
        ))}
      </ol>

      <p className="mt-3 rounded-lg border border-white/60 bg-white/70 px-3 py-2 text-xs text-slate-600">
        <span className="font-medium text-slate-800">If you slip up:</span> detail photos taken
        before an item&apos;s label get grouped with the previous product. Park them in the orphan
        tray below and assign them to the right SKU — nothing is lost.
      </p>
    </section>
  );
}
