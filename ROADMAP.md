# Pre-Live Roadmap — What Ships Before Real Inventory

> **Status:** P1 and P2 are implemented; P3–P5 are still planning only. The *Completed Baseline*
> plus P1 and P2 describe what the code does today, and this file records the remaining priorities
> in order.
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
- [x] Category-required item specifics validation & AI auto-fill (P1): `ebay_category_aspects`
      cache + `GET /ebay/categories/{id}/aspects?refresh=true`, required/`SELECTION_ONLY` badges
      and dropdowns in `/review` and `/inventory`, `approval_service.check_item_specifics`
      (empty cache skips), aspect hints in the vision prompt, and canonicalised values on every
      payload the mapper builds
- [x] Warehouse pick list (P2): `dispatch_units` (one row per `(eBay order, SKU)`, written by the
      same `sync_inventory()` pass that counts `quantity_sold` — 0 extra calls),
      `GET /inventory/dispatch` + `POST /inventory/dispatch/{unit_id}/pick` (idempotent stamp),
      the dispatch table under `/inventory` with `Available` joined from the product's current
      quantity, and the opt-in `EBAY_BACKGROUND_SYNC_MINUTES` poller (0 = off, the default)

## Prioritized Pre-Live Roadmap

Order matters: P1 changes what the AI writes, P2 changes when the app looks at eBay, P3–P5
are additive. Each priority is independently shippable and independently testable.

- [x] **P1 — Category-Required Item Specifics Validation & AI Auto-Fill:** Fetch UK leaf
      category aspects via eBay Taxonomy API (`getItemAspectsForCategory`, tree `3`), pass
      required and `SELECTION_ONLY` aspects into AI ingestion, and surface/validate them in
      `/review` and `/inventory`.
- [x] **P2 — Background Order Polling & Warehouse Pick-List Filter:** Add periodic background
      `sync_inventory()` polling with an overlap lock, plus a Sold / Needs Dispatch view on
      `/inventory` highlighting `SKU`, `storage_bin`, and sold quantity. — shipped as the
      `dispatch_units` pick list (`/inventory/dispatch`, `.../{id}/pick`) written by the existing
      sync, rendered as the **Dispatch pick list** table with the pull, the bin and `Available`,
      plus `app/workers/ebay_sync.py` (`EBAY_BACKGROUND_SYNC_MINUTES`, off by default).
- [x] **P3 — Postage Policy Presets & Default Assignment:** Configure a default UK fulfillment
      policy (confirm default policy name before building) and quick parcel presets
      (`Large Letter`, `Small Parcel`, `Medium Parcel`, `Tracked`) mapped to synced UK policy
      IDs. — shipped as the `ebay.postage_presets` document (`app/services/ebay/postage.py`,
      seeded by migration `0007_postage_presets`) served to both editors by one local route
      (`GET /api/v1/ebay/postage-presets`, 0 eBay calls), with per-product `postage_preset` /
      `fulfillment_policy_id` overrides resolved in `mapper.product_policy_override`, pickers in
      `/review` and `/inventory`, and an editable card on `/settings`. A blank policy id still
      inherits `ebay.default_policies['fulfillment']`, so a fresh install publishes exactly as it
      did before P3; the document's `default` class is what an item that names none ships under
      once its id is filled in.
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
- [ ] **Postage presets:** open `/settings` → *Postage presets* and paste the synced live UK
      fulfillment policy id into each class the shop actually uses (Large Letter, Small Parcel,
      Medium Parcel, Tracked, plus any class added with *Add class*). A blank id is not an error
      — it inherits `ebay.default_policies['fulfillment']` — but until the ids are filled in,
      choosing a class changes nothing: every listing ships under the account default.
