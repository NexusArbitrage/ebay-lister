/**
 * The item-specific rules of one leaf category, for the review and inventory editors.
 *
 * eBay publishes the aspects (and, for `SELECTION_ONLY` ones, the accepted values) per leaf
 * category. The backend caches them in `ebay_category_aspects` and `GET
 * /api/v1/ebay/categories/{id}/aspects` serves that cache, syncing once when it is empty — so a
 * picked category is what both warms the publish-time validation and gives the AI prompt its
 * aspect hints.
 *
 * Three behaviours matter here:
 *
 * * the fetch is debounced, because the category id is also typed by hand and every distinct id
 *   is a potential eBay call on the server;
 * * `refresh()` re-fetches with `?refresh=true` — the only way to pick up a `SELECTION_ONLY` list
 *   eBay changed after it was cached;
 * * every failure leaves `options` empty rather than breaking the form: no hints and no dropdowns
 *   is exactly how the editor behaved before, and the backend still validates locally when the
 *   cache does hold an answer.
 */

import { useCallback, useEffect, useRef, useState } from "react";

import { ApiError } from "../../api/client";
import { ebayApi } from "../../api/endpoints";
import { aspectOptionsFromEbay, type AspectOption } from "./reviewOptions";

export interface CategoryAspectsState {
  options: AspectOption[];
  loading: boolean;
  /** Why no rules are shown, when eBay could not be asked. */
  message: string | null;
  /** A numeric category is set, so a refresh has something to ask for. */
  active: boolean;
  /** Re-fetch from eBay, bypassing the cache. */
  refresh: () => void;
}

const EMPTY: Omit<CategoryAspectsState, "refresh" | "active"> = {
  options: [],
  loading: false,
  message: null,
};

const NUMERIC_ID = /^\d+$/;

//: Wait for the id to settle before asking (the manual category field fires per keystroke).
const DEBOUNCE_MS = 400;

export function useCategoryAspects(categoryId: string): CategoryAspectsState {
  const [state, setState] = useState<Omit<CategoryAspectsState, "refresh" | "active">>(EMPTY);
  const [refreshTick, setRefreshTick] = useState(0);
  //: The tick already turned into a request, so a category change never carries `refresh=true`.
  const appliedTick = useRef(0);

  useEffect(() => {
    const id = categoryId.trim();
    if (!NUMERIC_ID.test(id)) {
      appliedTick.current = refreshTick;
      setState(EMPTY);
      return;
    }

    const refresh = refreshTick !== appliedTick.current;
    appliedTick.current = refreshTick;
    const controller = new AbortController();
    setState((current) => ({ ...current, loading: true, message: null }));

    const timer = window.setTimeout(
      () => {
        void ebayApi
          .aspects(id, { refresh, signal: controller.signal })
          .then((response) =>
            setState({
              options: aspectOptionsFromEbay(response.items),
              loading: false,
              message: null,
            }),
          )
          .catch((error: unknown) => {
            if (error instanceof DOMException && error.name === "AbortError") return;
            setState({
              options: [],
              loading: false,
              message:
                error instanceof ApiError
                  ? `eBay's item specifics are unavailable (${error.message}).`
                  : "eBay's item specifics are unavailable.",
            });
          });
      },
      refresh ? 0 : DEBOUNCE_MS,
    );

    return () => {
      window.clearTimeout(timer);
      controller.abort();
    };
  }, [categoryId, refreshTick]);

  const refresh = useCallback(() => setRefreshTick((tick) => tick + 1), []);

  return { ...state, active: NUMERIC_ID.test(categoryId.trim()), refresh };
}
