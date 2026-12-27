/**
 * The verified facts a grounded web lookup produced for this draft's printed code.
 *
 * Read-only on purpose: the facts come from a source the reviewer can open (the links are
 * rendered as-is), and they are what the draft was told to treat as fact for the hardware.
 * When there are none the card stays hidden — the generation's warnings already explain why
 * (no label photo, no published match, no grounded search).
 */

import type { ResolvedFacts } from "../../api/types";

interface VerifiedFactsProps {
  facts: ResolvedFacts | null | undefined;
}

export function VerifiedFacts({ facts }: VerifiedFactsProps) {
  if (!facts || !facts.matched) return null;
  const specs = Object.entries(facts.specs ?? {});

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
    </section>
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
