/**
 * The storage-bin autocomplete list, shared by the review sidebar/editor, the inventory
 * table and the drawer.
 *
 * `GET /api/v1/products/bins` is one local read — 0 eBay calls, no credentials — so asking on
 * mount is safe. A failure leaves the list empty: autocomplete is a convenience, and the bin
 * inputs stay usable as free text while the list is unavailable.
 */

import { useCallback, useEffect, useState } from "react";

import { productApi } from "../api/endpoints";

export interface StorageBinsState {
  /** Distinct bins in natural shelf order (`"A-2"` before `"A-10"`), uppercase. */
  bins: string[];
  loading: boolean;
  /** Re-read after a bin write so a brand-new label shows up in the suggestions. */
  refresh: () => void;
}

export function useStorageBins(): StorageBinsState {
  const [bins, setBins] = useState<string[]>([]);
  const [loading, setLoading] = useState(true);
  const [token, setToken] = useState(0);
  const refresh = useCallback(() => setToken((value) => value + 1), []);

  useEffect(() => {
    let active = true;
    setLoading(true);
    void productApi
      .bins()
      .then((result) => {
        if (active) setBins(result);
      })
      .catch(() => {
        // The input is still free text; an empty suggestion list is not an error state.
      })
      .finally(() => {
        if (active) setLoading(false);
      });
    return () => {
      active = false;
    };
  }, [token]);

  return { bins, loading, refresh };
}
