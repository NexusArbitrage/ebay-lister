/**
 * The Condition dropdown's contents for one leaf category.
 *
 * eBay only accepts the grades the leaf category publishes, so the list is read from
 * `GET /api/v1/ebay/categories/{id}/conditions` (Sell Metadata, cached server-side after the
 * first call) instead of being hard-coded. Picking a category is therefore also what warms the
 * backend's publish-time check, which turns a `25002` ("invalid condition") into a 422 the
 * reviewer sees before anything is sent.
 *
 * Every failure mode — no category yet, a manual non-numeric id, eBay not configured, a 502
 * from a token without the inventory scope — falls back to the preset `CONDITION_OPTIONS` with
 * a short message: a listing must stay editable while eBay is unreachable.
 */

import { useEffect, useState } from "react";

import { ApiError } from "../../api/client";
import { ebayApi } from "../../api/endpoints";
import {
  CONDITION_OPTIONS,
  conditionOptionsFromEbay,
  type ConditionOption,
} from "./reviewOptions";

export interface ConditionOptionsState {
  options: ConditionOption[];
  loading: boolean;
  /** Where the list came from — `ebay` is the real per-category list, `presets` the fallback. */
  source: "ebay" | "presets";
  /** Why the presets are shown, when they are (never set when eBay answered). */
  message: string | null;
}

const PRESETS: ConditionOptionsState = {
  options: CONDITION_OPTIONS,
  loading: false,
  source: "presets",
  message: null,
};

const NUMERIC_ID = /^\d+$/;

//: Wait for the id to settle before asking: the manual category field fires per keystroke, and
//: every distinct id is a potential eBay call on the server.
const DEBOUNCE_MS = 400;

export function useConditionOptions(categoryId: string): ConditionOptionsState {
  const [state, setState] = useState<ConditionOptionsState>(PRESETS);

  useEffect(() => {
    const id = categoryId.trim();
    if (!NUMERIC_ID.test(id)) {
      setState(PRESETS);
      return;
    }

    const controller = new AbortController();
    setState((current) => ({ ...current, loading: true, message: null }));

    const timer = window.setTimeout(() => {
      void ebayApi
        .conditions(id, { signal: controller.signal })
        .then((response) => {
          const options = conditionOptionsFromEbay(response.items);
          setState(
            options.length > 0
              ? { options, loading: false, source: "ebay", message: null }
              : {
                  options: CONDITION_OPTIONS,
                  loading: false,
                  source: "presets",
                  message:
                    "eBay publishes no conditions for this category — showing the standard grades.",
                },
          );
        })
        .catch((error: unknown) => {
          if (error instanceof DOMException && error.name === "AbortError") return;
          setState({
            options: CONDITION_OPTIONS,
            loading: false,
            source: "presets",
            message:
              error instanceof ApiError
                ? `eBay's condition list is unavailable (${error.message}) — showing the standard grades.`
                : "eBay's condition list is unavailable — showing the standard grades.",
          });
        });
    }, DEBOUNCE_MS);

    return () => {
      window.clearTimeout(timer);
      controller.abort();
    };
  }, [categoryId]);

  return state;
}
