/**
 * The verified facts a grounded web lookup produced for this draft's printed code.
 *
 * Read-only on purpose: the facts come from a source the reviewer can open (the links are
 * rendered as-is), and they are what the draft was told to treat as fact for the hardware.
 * When there are none the card stays hidden — the generation's warnings already explain why
 * (no label photo, no published match, no grounded search).
 *
 * The one action it offers is the billed escape hatch: **Re-read label & re-verify facts**.
 * Plain *Regenerate* re-rolls the prose from the facts already cached, so when the card itself
 * is wrong (a multipack collapsed into the single cartridge its MPN names) that button is the
 * only way to replace them — it re-reads the label and re-runs the grounded lookup (identify +
 * lookup, two extra AI calls).
 */

import type { ResolvedFactItem, ResolvedFacts } from "../../api/types";

interface VerifiedFactsProps {
  facts: ResolvedFacts | null | undefined;
  /** Re-read the label and re-verify the facts (`POST .../generate?refresh_facts=true`). */
  onRefreshFacts?: () => void;
  /** `true` while that refresh is in flight (the page owns the request). */
  refreshing?: boolean;
  /** `true` while any other save/generate is in flight, so the button cannot fire twice. */
  disabled?: boolean;
}

export function VerifiedFacts({
  facts,
  onRefreshFacts,
  refreshing = false,
  disabled = false,
}: VerifiedFactsProps) {
  if (!facts || !facts.matched) return null;
  const specs = Object.entries(facts.specs ?? {});
  const items = facts.items ?? [];
  const packTotal = facts.pack_quantity ?? items.reduce((total, item) => total + item.quantity, 0);

  return (
    <section className="rounded-xl border border-sky-200 bg-sky-50/60 p-3">
      <div className="flex flex-wrap items-baseline justify-between gap-2">
        <span className="text-xs font-semibold uppercase tracking-wide text-sky-800">
          Verified facts
        </span>
        <span className="text-[11px] text-sky-700">
          matched on <span className="font-mono">{facts.matched_code ?? "—"}</span>
          {facts.confidence ? ` · ${Math.round(facts.confidence * 100)}% confidence` : ""}
        </span>
      </div>
      {items.length > 0 ? (
        <div className="mt-2 rounded-lg border border-sky-200 bg-white/70 px-2.5 py-2">
          <p className="text-[11px] font-semibold uppercase tracking-wide text-sky-800">
            {packTotal > 1 || facts.is_multipack ? `Pack of ${packTotal || "?"}` : "Unit"}
          </p>
          <ul className="mt-1 space-y-0.5 text-sm text-slate-900">
            {items.map((item) => (
              <ItemRow key={`${item.code}-${item.quantity}`} item={item} />
            ))}
          </ul>
        </div>
      ) : null}
      <dl className="mt-2 grid gap-x-4 gap-y-1 text-sm sm:grid-cols-2">
        {facts.product_name ? (
          <Row label="Product" value={facts.product_name} />
        ) : null}
        {facts.brand ? <Row label="Brand" value={facts.brand} /> : null}
        {facts.generation ? <Row label="Generation" value={facts.generation} /> : null}
        {facts.mpn ? <Row label="MPN" value={facts.mpn} /> : null}
        {specs.map(([name, value]) => (
          <Row key={name} label={name} value={value} />
        ))}
      </dl>
      {facts.sources && facts.sources.length > 0 ? (
        <p className="mt-2 text-[11px] text-sky-800">
          Sources:{" "}
          {facts.sources.map((source, index) => (
            <span key={source}>
              {index > 0 ? " · " : ""}
              <a
                href={source}
                target="_blank"
                rel="noreferrer"
                className="underline decoration-sky-400 hover:text-sky-900"
              >
                {shortSource(source)}
              </a>
            </span>
          ))}
        </p>
      ) : null}
      <p className="mt-1 text-[11px] text-sky-700/80">
        The draft uses these for the model, generation, MPN and specs. What is included and the
        type of any remote still comes from the photos only.
      </p>
      {onRefreshFacts ? (
        <div className="mt-2 flex flex-wrap items-center gap-2">
          <button
            type="button"
            onClick={onRefreshFacts}
            disabled={refreshing || disabled}
            title="Re-read the label photo and verify the product facts again — two extra AI calls (label read + web lookup). Plain Regenerate only re-rolls the copy from the facts already cached."
            className="rounded-lg border border-sky-300 bg-white px-2.5 py-1 text-[11px] font-medium text-sky-800 transition-colors hover:bg-sky-100 disabled:opacity-50"
          >
            {refreshing ? "Re-verifying facts…" : "Re-read label & re-verify facts (2 AI calls)"}
          </button>
          <span className="text-[11px] text-sky-700/80">
            Use this when the facts above are wrong (wrong product, wrong pack size).
          </span>
        </div>
      ) : null}
    </section>
  );
}

function ItemRow({ item }: { item: ResolvedFactItem }) {
  const detail = [item.product_name, item.mpn, item.variant, item.colour]
    .filter((part): part is string => Boolean(part))
    .join(" · ");
  return (
    <li className="flex flex-wrap gap-1.5">
      <span className="font-medium">
        {item.quantity} × <span className="font-mono">{item.code}</span>
      </span>
      {detail ? <span className="min-w-0 break-words text-slate-500">{detail}</span> : null}
    </li>
  );
}

function Row({ label, value }: { label: string; value: string }) {
  return (
    <div className="flex gap-1.5">
      <dt className="shrink-0 text-slate-500">{label}:</dt>
      <dd className="min-w-0 break-words font-medium text-slate-900">{value}</dd>
    </div>
  );
}

/** Host + path, so a long tracking URL does not blow the card out of the column. */
function shortSource(source: string): string {
  try {
    const url = new URL(source);
    const path = url.pathname.length > 24 ? `${url.pathname.slice(0, 24)}…` : url.pathname;
    return `${url.hostname}${path === "/" ? "" : path}`;
  } catch {
    return source;
  }
}
