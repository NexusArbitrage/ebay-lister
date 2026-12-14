/**
 * eBay UK comps for one product: a free sold-search link, plus opt-in asking prices.
 *
 * The two halves are deliberately different sizes. The **sold** search costs nothing — it is a
 * URL into eBay's own completed-listings archive, which is the number the operator wants, and
 * it works without any API approval. The **asking prices** snapshot is one Browse call, only
 * when the button is pressed, and is labelled as asking prices everywhere it appears: Browse
 * cannot return sold prices (Marketplace Insights is partner-only), and a panel that blurred
 * that line would misprice stock.
 *
 * The search phrase is editable. The default is the server's generated phrase (brand + the
 * opening title words — never the internal product code or the SEO tail), prefilled from
 * `GET /ebay/comps/link`. Typing an override (a model number, say) rebuilds the sold link and
 * is what "Fetch asking prices" sends; it never touches the listing's own title.
 */

import { useEffect, useState } from "react";

import { ebayApi } from "../../api/endpoints";
import type { EbayCompsLink, EbayCompsSnapshot } from "../../api/types";

import { formatMoney } from "../review/reviewOptions";

/** Pause before the 0-call sold link is rebuilt — the same debounce the margin quote uses. */
const QUERY_DEBOUNCE_MS = 250;

interface CompsPanelProps {
  productId: number;
  /** Tighter spacing for the inventory drawer. */
  compact?: boolean;
}

export function CompsPanel({ productId, compact = false }: CompsPanelProps) {
  const [link, setLink] = useState<EbayCompsLink | null>(null);
  const [linkError, setLinkError] = useState<string | null>(null);
  const [snapshot, setSnapshot] = useState<EbayCompsSnapshot | null>(null);
  const [loading, setLoading] = useState(false);
  const [error, setError] = useState<string | null>(null);
  /** `null` = use the generated phrase; a string = the owner's own search phrase. */
  const [queryDraft, setQueryDraft] = useState<string | null>(null);

  // A different product starts from its own generated phrase, with nothing left over.
  useEffect(() => {
    setLink(null);
    setSnapshot(null);
    setError(null);
    setLinkError(null);
    setQueryDraft(null);
  }, [productId]);

  const typed = (queryDraft ?? "").trim();
  const search = typed || undefined;

  // The link is local string work (0 eBay calls), so it loads with the panel and is rebuilt as
  // the owner types. A typed phrase waits for a pause in typing; the generated one is fetched at
  // once because nothing is being typed. The earlier snapshot is dropped with the old phrase.
  useEffect(() => {
    const controller = new AbortController();
    let active = true;
    setSnapshot(null);
    const run = async () => {
      try {
        const result = await ebayApi.compsLink(productId, {
          query: search,
          signal: controller.signal,
        });
        if (!active) return;
        setLink(result);
        setLinkError(null);
      } catch (caught) {
        if (!active) return;
        if (caught instanceof DOMException && caught.name === "AbortError") return;
        setLinkError(caught instanceof Error ? caught.message : "Could not build the sold link.");
      }
    };
    const timer = window.setTimeout(() => void run(), search === undefined ? 0 : QUERY_DEBOUNCE_MS);
    return () => {
      active = false;
      window.clearTimeout(timer);
      controller.abort();
    };
  }, [productId, search]);

  const fetchAskingPrices = async () => {
    setLoading(true);
    setError(null);
    try {
      const result = await ebayApi.comps(productId, { limit: 12, query: search });
      setSnapshot(result);
      // The response carries the phrase eBay was actually asked for, so the link follows it.
      setLink(result.link);
    } catch (caught) {
      setError(caught instanceof Error ? caught.message : "eBay did not answer.");
    } finally {
      setLoading(false);
    }
  };

  const shownQuery = queryDraft ?? link?.default_query ?? "";
  const overridden = queryDraft !== null && queryDraft !== (link?.default_query ?? "");
  const searchable = search ?? link?.query ?? "";
  const currency = snapshot?.items[0]?.currency || "GBP";

  return (
    <section className={`rounded-xl border border-slate-200 bg-white ${compact ? "p-3" : "p-4"}`}>
      <div className="mb-2 flex flex-wrap items-start justify-between gap-2">
        <div>
          <h3 className="text-sm font-semibold text-slate-900">Comps (eBay UK)</h3>
          <p className="mt-0.5 text-xs text-slate-500">
            Sold prices are a partner-only API, so the sold search opens in your browser; asking
            prices are fetched on demand for one eBay call.
          </p>
        </div>
        <span className="rounded-full bg-slate-100 px-2 py-0.5 text-[10px] font-medium text-slate-500">
          sold link: 0 calls
        </span>
      </div>

      {linkError ? <p className="text-xs text-rose-600">{linkError}</p> : null}

      <div className="flex flex-wrap items-center gap-2">
        <label className="flex min-w-0 flex-1 items-center gap-2">
          <span className="shrink-0 text-[11px] font-medium text-slate-500">Search</span>
          <input
            type="text"
            value={shownQuery}
            onChange={(event) => setQueryDraft(event.target.value)}
            placeholder="brand and a few words, or a model number"
            aria-label="Comps search phrase"
            spellCheck={false}
            className="w-full min-w-[10rem] rounded-lg border border-slate-300 px-2 py-1 font-mono text-xs text-slate-800 focus:border-brand-500 focus:outline-none"
          />
        </label>
        {overridden ? (
          <button
            type="button"
            onClick={() => setQueryDraft(null)}
            title="Back to the generated phrase"
            className="rounded-lg border border-slate-300 bg-white px-2 py-1 text-[11px] font-medium text-slate-600 hover:bg-slate-50"
          >
            Reset
          </button>
        ) : null}
      </div>
      <p className="mt-1 text-[11px] text-slate-400">
        {queryDraft !== null && typed === ""
          ? "Blank falls back to the generated phrase."
          : "Changes the comps search only — the listing's title is untouched."}
      </p>

      <div className="mt-2 flex flex-wrap items-center gap-2">
        {link?.url ? (
          <a
            href={link.url}
            target="_blank"
            rel="noreferrer"
            className="rounded-lg border border-slate-300 bg-white px-3 py-1.5 text-xs font-semibold text-slate-700 hover:bg-slate-50"
          >
            Sold &amp; completed on eBay UK ↗
          </a>
        ) : (
          <span className="text-xs text-slate-400">
            {link
              ? "Add a title (or type a search phrase) to search sold listings."
              : "Building the link…"}
          </span>
        )}
        <button
          type="button"
          onClick={() => void fetchAskingPrices()}
          disabled={loading || !searchable}
          className="rounded-lg bg-brand-600 px-3 py-1.5 text-xs font-semibold text-white transition-colors hover:bg-brand-700 disabled:opacity-40"
        >
          {loading ? "Fetching…" : "Fetch asking prices (1 call)"}
        </button>
        {link?.query && link.query !== shownQuery.trim() ? (
          <span className="font-mono text-[11px] text-slate-400">searching: {link.query}</span>
        ) : null}
      </div>

      {error ? <p className="mt-2 text-xs text-rose-600">{error}</p> : null}

      {snapshot ? <SnapshotBody snapshot={snapshot} currency={currency} /> : null}
    </section>
  );

/** The snapshot itself: the asking-price label, the statistics and the listings. */
function SnapshotBody({
  snapshot,
  currency,
}: {
  snapshot: EbayCompsSnapshot;
  currency: string;
}) {
  const money = (cents: number | null) => formatMoney(cents, currency);

  return (
    <div className="mt-3 grid gap-2">
      <p className="rounded-lg bg-amber-50 px-2 py-1.5 text-[11px] text-amber-800">
        {snapshot.notice}
      </p>

      {!snapshot.available ? (
        <p className="text-xs text-rose-600">
          eBay did not answer ({snapshot.error ?? "no reason given"}) — the sold link above still
          answers the question for free.
        </p>
      ) : null}

      {snapshot.available ? (
        <>
          <div className="flex flex-wrap gap-x-6 gap-y-1 text-xs text-slate-600">
            <span>
              Median <span className="font-semibold tabular-nums">{money(snapshot.median_price_cents)}</span>
            </span>
            <span>
              Low <span className="tabular-nums">{money(snapshot.low_price_cents)}</span>
            </span>
            <span>
              High <span className="tabular-nums">{money(snapshot.high_price_cents)}</span>
            </span>
            <span className="text-slate-400">
              {snapshot.items.length} of {snapshot.total} · {snapshot.ebay_calls} eBay call
              {snapshot.ebay_calls === 1 ? "" : "s"}
            </span>
          </div>

          {snapshot.items.length === 0 ? (
            <p className="text-xs text-slate-500">No fixed-price listings came back for that search.</p>
          ) : (
            <ul className="grid gap-1">
              {snapshot.items.map((item, index) => (
                <li
                  key={`${item.url ?? item.title}-${index}`}
                  className="flex items-baseline justify-between gap-3 border-b border-slate-100 py-1 text-xs last:border-b-0"
                >
                  <span className="min-w-0 truncate text-slate-700">
                    {item.url ? (
                      <a
                        href={item.url}
                        target="_blank"
                        rel="noreferrer"
                        className="underline-offset-2 hover:underline"
                      >
                        {item.title || "Untitled listing"}
                      </a>
                    ) : (
                      item.title || "Untitled listing"
                    )}
                    {item.condition ? (
                      <span className="ml-2 text-[11px] text-slate-400">{item.condition}</span>
                    ) : null}
                  </span>
                  <span className="tabular-nums font-medium text-slate-800">
                    {money(item.price_cents)}
                  </span>
                </li>
              ))}
            </ul>
          )}
        </>
      ) : null}
    </div>
  );
}

}