/**
 * The live margin preview — one debounced `POST /pricing/quote`, **0 eBay calls**.
 *
 * Every keystroke in the price/cost fields changes the estimate, but the request is debounced
 * and the previous one aborted, so typing "24.50" never fires five quotes. The endpoint is pure
 * arithmetic over one settings row, which is why this can run on every edit while the rest of
 * the app carefully counts eBay calls.
 */

import { useEffect, useState } from "react";

import { pricingApi } from "../../api/endpoints";
import type { MarginBreakdown } from "../../api/types";

const DEBOUNCE_MS = 250;

export interface MarginQuoteState {
  quote: MarginBreakdown | null;
  loading: boolean;
  error: string | null;
}

export function useMarginQuote({
  priceCents,
  costCents,
  postageCostCents,
  postagePreset,
  adRatePct = null,
}: {
  priceCents: number | null;
  costCents: number | null;
  postageCostCents: number | null;
  postagePreset: string;
  /** The item's Promoted Listings override: `null` = account default, `0` = opt out. */
  adRatePct?: number | null;
}): MarginQuoteState {
  const [state, setState] = useState<MarginQuoteState>({
    quote: null,
    loading: true,
    error: null,
  });

  useEffect(() => {
    const controller = new AbortController();
    let active = true;
    setState((current) => ({ ...current, loading: true, error: null }));

    const timer = window.setTimeout(() => {
      void (async () => {
        try {
          const quote = await pricingApi.quote(
            {
              price_cents: priceCents,
              cost_cents: costCents,
              postage_cost_cents: postageCostCents,
              postage_preset: postagePreset.trim() || null,
              ad_rate_pct: adRatePct,
            },
            controller.signal,
          );
          if (active) setState({ quote, loading: false, error: null });
        } catch (caught) {
          if (!active) return;
          if (caught instanceof DOMException && caught.name === "AbortError") return;
          setState({
            quote: null,
            loading: false,
            error: caught instanceof Error ? caught.message : "Could not price this item.",
          });
        }
      })();
    }, DEBOUNCE_MS);

    return () => {
      active = false;
      controller.abort();
      window.clearTimeout(timer);
    };
  }, [priceCents, costCents, postageCostCents, postagePreset, adRatePct]);

  return state;
}
