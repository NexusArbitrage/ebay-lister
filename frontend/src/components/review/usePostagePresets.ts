/**
 * The Postage dropdown's contents, for both editors (review form and inventory drawer).
 *
 * `GET /api/v1/ebay/postage-presets` reads one local `app_settings` row — no eBay call, no
 * credentials — so it is safe to ask for on mount. The server has already merged the four
 * built-ins over whatever the owner stored, which is why this hook never parses the document:
 * it only maps the rows to options and remembers which preset a blank choice means.
 *
 * A failure still leaves the dropdown usable: the seeded classes are shown with a short
 * message, because a listing must stay editable while the API is down (`useConditionOptions`
 * follows the same rule).
 */

import { useEffect, useState } from "react";

import { ApiError } from "../../api/client";
import { ebayApi } from "../../api/endpoints";
import {
  DEFAULT_POSTAGE_PRESET,
  POSTAGE_PRESET_OPTIONS,
  type PostagePresetOption,
  postagePresetOptionsFromEbay,
} from "./reviewOptions";

export interface PostagePresetsState {
  options: PostagePresetOption[];
  /** Where the list came from — `configured` is the stored document, `presets` the fallback. */
  source: "configured" | "presets";
  /**
   * The class `ebay.postage_presets` marks as default — the one the Settings radio edits.
   *
   * A product that names no class keeps `postage_preset = NULL`, and the mapper ships it under
   * this class; when the class has no policy id of its own (the seeded state) the account's
   * default postage decides, which is the pre-P3 rule. Both pickers therefore render a blank
   * choice as "Account default postage" rather than pre-selecting a name the row never stores.
   */
  defaultName: string;
  loading: boolean;
  /** Why the built-ins are shown, when they are (never set when the route answered). */
  message: string | null;
}

const FALLBACK: PostagePresetsState = {
  options: POSTAGE_PRESET_OPTIONS,
  source: "presets",
  defaultName: DEFAULT_POSTAGE_PRESET,
  loading: false,
  message: null,
};

export function usePostagePresets(): PostagePresetsState {
  const [state, setState] = useState<PostagePresetsState>(FALLBACK);

  useEffect(() => {
    const controller = new AbortController();
    setState((current) => ({ ...current, loading: true, message: null }));

    void ebayApi
      .postagePresets(controller.signal)
      .then((response) => {
        const options = postagePresetOptionsFromEbay(response.items);
        setState(
          options.length > 0
            ? {
                options,
                source: "configured",
                defaultName: response.default || DEFAULT_POSTAGE_PRESET,
                loading: false,
                message: null,
              }
            : {
                ...FALLBACK,
                loading: false,
                message:
                  "No postage presets are configured — showing the standard parcel classes.",
              },
        );
      })
      .catch((error: unknown) => {
        if (error instanceof DOMException && error.name === "AbortError") return;
        setState({
          ...FALLBACK,
          loading: false,
          message:
            error instanceof ApiError
              ? `Postage presets are unavailable (${error.message}) — showing the standard parcel classes.`
              : "Postage presets are unavailable — showing the standard parcel classes.",
        });
      });

    return () => controller.abort();
  }, []);

  return state;
}
