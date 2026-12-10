# Pre-Live Roadmap — What Ships Before Real Inventory

> **Status:** planning only. **None of P1–P5 is implemented** — this file records the agreed
> priorities so the work can be picked up in order; the code that exists today is exactly what
> the *Completed Baseline* below describes.
> **Companion docs:** `PLAN.md` is the Phase 1 build plan (source of truth for what was built),
> `README.md` documents the shipped behaviour, endpoint by endpoint.

A box means: **done** when the feature is in `main`, `make lint && make typecheck && make test
&& make build-web` are green, and the behaviour is written up in `README.md`. Identifiers in
`backticks` are real code, endpoints or eBay fields — they are the ones the work will touch.

## Completed Baseline

- [x] End-to-end eBay UK Sandbox listing pipeline, existing-offer recovery (`25002`), and
      `Brand`/`MPN` pairing
- [x] Native Inventory Management tab (`/inventory`) with per-SKU sync, inline price/quantity
      updates, full detail drawer edits, and offer withdrawal
- [x] Category-aware eBay condition detection & fallback mapping (`25021`)

## Prioritized Pre-Live Roadmap

Order matters: P1 changes what the AI writes, P2 changes when the app looks at eBay, P3–P5
are additive. Each priority is independently shippable and independently testable.

- [ ] **P1 — Category-Required Item Specifics Validation & AI Auto-Fill:** Fetch UK leaf
      category aspects via eBay Taxonomy API (`getItemAspectsForCategory`, tree `3`), pass
      required and `SELECTION_ONLY` aspects into AI ingestion, and surface/validate them in
      `/review` and `/inventory`.
- [ ] **P2 — Background Order Polling & Warehouse Pick-List Filter:** Add periodic background
      `sync_inventory()` polling with an overlap lock, plus a Sold / Needs Dispatch view on
      `/inventory` highlighting `SKU`, `storage_bin`, and sold quantity.
- [ ] **P3 — Postage Policy Presets & Default Assignment:** Configure a default UK fulfillment
      policy (confirm default policy name before building) and quick parcel presets
      (`Large Letter`, `Small Parcel`, `Medium Parcel`, `Tracked`) mapped to synced UK policy
      IDs.
- [ ] **P4 — AI Copy Guardrails & SEO Formatting Rules:** Enforce UK buyer-intent SEO
      optimization, strip box/packaging mentions and condition words (`brand new`, `used`,
      etc.), ban `rep`, omit flaw/condition sections unless flaw notes are provided, and append
      only the raw product code at the bottom when present.
- [ ] **P5 — COGS Tracking, Net Margin Calculator & UK Sold Comps:** Add optional purchase cost
      (`cost_cents`) and estimated postage fields for net profit calculation plus a one-click
      eBay UK completed/sold comps search link on `/review`.

## Production Cutover Checklist

Run this **once**, after every priority above is either done or explicitly deferred, and
before the first real listing is published.

- [ ] Rotate Cloudflare R2 API keys, switch `backend/.env` to `EBAY_ENV=production`, mint a live
      OAuth refresh token, and sync live UK policies and warehouse location before publishing
      real inventory.
