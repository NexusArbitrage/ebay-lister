# Pre-Live Roadmap — What Ships Before Real Inventory

> **Status:** P1–P9, P2-9, P2-11 and P2-12 are implemented (P2-12 through Phase 2B, with its first
> live Dotb smoke sync verified; the listing mirror and the Vinted → Xero push are still open
> below). The *Completed Baseline* plus those priorities describe what the code does today, and
> this file records what remains before live inventory.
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
      quantity, and the opt-in `EBAY_BACKGROUND_SYNC_MINUTES` poller (0 = off, the default).
      **Superseded (dispatch overhaul Phase 1):** the `/inventory/dispatch` routes, their schemas,
      their tests and the `DispatchPickList` component were deleted outright — `GET /dispatch` is
      the only pick list, and `/inventory` links to it.
- [x] Dispatch stages & sold-out detection (migration `0023_dispatch_stages`): `packed_at` /
      `dispatched_at` / `carrier_name` / `tracking_code` on `dispatch_units` with a derived
      `stage` (`OPEN`/`PICKED`/`PACKED`/`DISPATCHED`), `POST /api/v1/dispatch/{id}/pack`,
      `/unpack`, `/dispatch`, `/undispatch` (all 0 calls, idempotent, one `stage` filter on
      `GET /dispatch` replacing `include_picked`), auto-dispatch + tracking from eBay's own
      `getOrders` fulfillment fields (0 extra calls), and sold-out detection falling back to the
      offer's `availableQuantity` / `listing.soldQuantity` so a sold-out test sale is marked
      `SOLD` instead of staying live. **Superseded in part (dispatch overhaul Phase 1):** the
      feed no longer stamps `dispatched_at` — an eBay `FULFILLED` now stamps
      `label_purchased_at` (a label is bought, the parcel has not left), and only an operator
      dispatch tap says it left.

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
      plus `app/workers/ebay_sync.py` (`EBAY_BACKGROUND_SYNC_MINUTES`, off by default). The
      `/inventory/dispatch` routes named here were retired by the *Dispatch Overhaul* below.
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
- [x] **P4 — AI Copy Guardrails & SEO Formatting Rules:** Enforce UK buyer-intent SEO
      optimization, strip box/packaging mentions and condition words (`brand new`, `used`,
      etc.), ban `rep`, omit flaw/condition sections unless flaw notes are provided, and append
      only the raw product code at the bottom when present. Deterministic rules live in
      `app/services/listing_rules.py` and run on fresh, cached and re-applied generations; manual
      edits and approval return field-mapped `422 LISTING_COPY_INVALID` errors, while the bare
      `product_code` footer is auto-synced.
- [x] **P5 — COGS Tracking, Net Margin Calculator & UK Sold Comps:** Add optional purchase cost
      (`cost_cents`) and estimated postage fields for net profit calculation plus a one-click
      eBay UK completed/sold comps search link on `/review`. — shipped as
      `products.cost_cents` / `products.postage_cost_cents` (migration `0008`, local-only, so a
      cost edit spends **0** eBay calls), the pure UK calculator in `app/services/pricing.py`
      (Decimal pence, `ROUND_HALF_UP`, `NULL` COGS ⇒ `null` profit — never £0.00) behind
      `GET/PUT /api/v1/pricing/defaults` and `POST /api/v1/pricing/quote`, per-row margins and a
      catalogue profit total on `/inventory`, a live **Margin estimate** and **Comps** panel on
      `/review` and in the inventory drawer, editable fee/postage assumptions on `/settings`
      (`pricing.margin_defaults`), and `GET /api/v1/ebay/comps/link` (0 calls) +
      `POST /api/v1/ebay/comps` (1 Browse call, active asking prices only).
      **Recorded deviation:** sold prices are *not* fetched. Marketplace Insights (and the
      retired Finding API) are partner-only "Limited Release" programmes this app cannot call, so
      the sold half is a generated `ebay.co.uk/sch/i.html?...&LH_Sold=1&LH_Complete=1` link that
      opens eBay's own archive in the browser; the Browse snapshot is labelled asking prices
      everywhere it appears and degrades to an explanatory `available: false` when the account
      lacks Browse approval. The default comps phrase (`comp_query`) is the brand plus the opening
      ~8 title words — no SEO tail, no internal `product_code` — and the panel's search box (or
      `q` / `{"query": …}` on the routes) lets the owner override it without editing the title.

- [x] **P6 — Promoted Listings Standard (campaign link, per-listing ad rate, publish hook):**
      Sell Marketing API v1 behind the same estimate-first discipline: an opt-in campaign link, a
      per-listing bid percentage (`NULL` = account default, `0` = opt out, `2.0–100.0`), and a
      **non-fatal** ad stage after publishing. — shipped as migration `0011_promoted_listings`
      (`products.ad_rate_pct` with `ck_products_ad_rate_pct_range`, `product_listings.ad_id` /
      `ad_rate_pct` / `ad_status`, `publish_runs.ad_summary`, and
      `app_settings['ebay.promoted_listings']` seeded with a `0.0` account default, no campaign
      and `auto_advertise=false`), `app/services/ebay/marketing.py` (`plan_ads`,
      `create_ads`/`remove_ads`/`read_ads`/`update_ad_rate`, `apply_ads`,
      `remove_ads_for_products`, `sync_ads` on
      `bulk_create_ads_by_inventory_reference` / `bulk_delete_ads_by_inventory_reference`, the
      `AD_CAMPAIGN_NOT_CONFIGURED` / `MARKETING_SCOPE_MISSING` guards), the `sell.marketing`
      OAuth tier (widest set, then the pre-P6 core set, then the publisher-only set),
      `GET`/`PUT /api/v1/marketing/campaign` + `POST /api/v1/marketing/campaign/{verify,ensure}`
      + `POST /api/v1/marketing/ads[/sync]`, `POST`/`DELETE /api/v1/inventory/{product_id}/ad`
      and `POST /api/v1/inventory/{product_id}/ads/sync` (1 counted call each), `ad_calls` priced
      into `POST /publish/estimate`, the ad-rate field in `/review`, the inventory drawer, the
      margin quote and batch assign, the Settings → *Promoted Listings* card, and
      `tests/test_marketing_service.py` / `test_marketing_api.py` / `test_publish_ads.py`.
      An upgraded install spends **0** extra calls until a campaign is linked and advertised.

- [x] **P7 — Stale Stock End & Recreate (Search Refresh):** Withdraw a live offer and republish
      the same offer (new `listingId`, fresh "listed" timestamp) for stock that has gone stale in
      search, with a 0-call estimate, optional markdown clamped to a margin floor, and resumable
      post-withdraw failures. — shipped as `app/services/inventory_refresh.py` (`plan_refresh` /
      `refresh_listings`) behind `POST /api/v1/inventory/refresh[/estimate]`,
      `products.refreshed_at` / `refresh_count` / `previous_listing_id` (migration
      `0012_stock_refresh`), server-side `?stale_days=` (LIVE only) and `sort=stale` on
      `GET /inventory`, `pricing.discounted_price_cents` / `pricing.minimum_price_for_margin`,
      and the `/inventory` stale chips + `RefreshListingsDialog` (markdown %, margin floor, live
      call count). A failure after the withdraw is recorded as `ENDED` with the offer id kept
      (`refresh_pending`), so the next run resumes at stage 2 with no second withdraw call; the
      test fake enforces withdraw-before-repricing (`25109`) and republish listing ids (`-2`).

- [x] **P8 — Two-way Seller Hub sync (manual eBay edits reconcile back):** Reconcile price,
      quantity, externally ended offers, content drift and missing listings back into
      `products` + `product_listings` with conflict safety and an audit trail. — shipped as
      migration `0013_seller_hub_sync` (`inventory_sync_runs`, `listing_sync_changes`,
      `product_listings.drift_fields`/`drift_detected_at`/`missing_on_ebay_at`,
      `app_settings['ebay.sync_policy']`), the two-way `sync_inventory()` in
      `app/services/inventory_sync.py` (catalogue / selected ≤25 / single scopes, app-linked
      offer lookups with `include_untracked` opt-in, `include_orders` toggle, 0-call
      `skipped[]` codes, 3-way price/quantity merge, flag-only content drift with optional
      `auto_pull_content`, external-end id/ad cleanup, missing-listing grace + self-heal),
      `app/services/sync_changes.py` (change ledger + `ACKNOWLEDGE`/`PULL_LOCALLY`/`PUSH_LOCAL`/
      `MARK_ENDED` resolver), `POST /inventory/sync/estimate`, `GET /inventory/sync/runs[/{id}]`,
      `GET /inventory/{id}/changes`, `POST /inventory/changes/{id}/resolve`, `?has_drift=` on
      `GET /inventory`, the `SyncDialog` + `SellerHubChangesPanel` + drawer change section +
      Settings → Seller Hub sync policy card, and `tests/test_inventory_sync_drift.py` (including
      `EBAY_GB`/`GBP` currency and call-count assertions).

- [x] **P9 — eBay Finances (payouts + fee breakdown):** Mirror the Sell Finances API so the
      payout report, the fee breakdown, the reconciliation proof and realized profit are
      **0-call** local reads, with the foundation the Xero replacement builds on. — shipped as
      migration `0014_ebay_finances` (`ebay_payouts`, `ebay_finance_transactions`,
      `ebay_transaction_fees`, `ebay_finance_sync_runs`, `app_settings['accounting.uk_vat']`),
      `app/services/ebay/finances.py` (`GET /sell/finances/v1/payout`, `payout/{id}`,
      `transaction`, `seller_funds_summary` on the `apiz` host, paged, metered, 403 → 409),
      signed `amount_cents` derived from `bookingEntry` (plain
      `SUM(amount_cents) == payout.amount_cents` reconciliation), `app/services/finance_breakdown.py`
      (pure integer-pence buckets, VAT schemes NONE/STANDARD/FLAT_RATE/MARGIN,
      `realized net profit = net payout after shipping − output VAT − matched COGS`, `null`
      profit until every sale order has a COGS), `app/services/finances_service.py` (0-call
      `estimate_sync`, re-runnable `run_sync(force=)` with a 5-minute skip guard, cached funds
      summary, CSV export), `POST/GET /api/v1/finances/*`, the 4-tier OAuth fallback
      `(OAUTH_SCOPES, MARKETING_SCOPES, CORE_SCOPES, SELL_SCOPES)` plus `finances_scope` on
      `/ebay/auth/status`, the `/finances` page (KPI strip, estimate-first sync dialog, payouts
      table, breakdown drawer, CSV link) and the Settings → *Accounting & UK VAT* card, and
      `tests/test_ebay_finances.py` / `test_finances_service.py` / `test_finances_api.py`.
      **Deferred by design:** splitting buyer-paid postage out of gross sales (the orders feed is
      not persisted); and
      real eBay payloads are validated against the fixture shape only until the first live sync.

- [x] **P2-11 — Automated daily SQLite backups to a private R2 bucket:** snapshot the live
      SQLite database online (WAL-safe), verify it, gzip it, upload it to a **private** R2
      bucket with rolling age-based retention, show the state on `/settings`, and provide a
      one-command restore. — shipped as migration `0015_backup_runs` (`backup_runs`: trigger,
      status, bucket, object key, sizes, sha256, table count, duration, error),
      `app/services/backup_service.py` (`create_snapshot` via `sqlite3.Connection.backup()`,
      `PRAGMA integrity_check`, deterministic gzip + SHA-256 stored as `sha256` object metadata,
      `run_backup` committing the `RUNNING` row before any file/network I/O and the terminal
      state in a second short transaction, a process-wide non-reentrant lock → `409
      BACKUP_IN_PROGRESS`, age-based `prune_old_archives` that never deletes the newest
      archive), `app/services/storage/r2_backup.py` (`BackupStore` protocol + `R2BackupStore`
      on the private `R2_BACKUP_BUCKET`, no public URLs), `app/workers/db_backup.py` (five-minute
      due-check loop, `R2_BACKUP_ENABLED=false` pauses the timer only, never starts under
      pytest), `GET /api/v1/backups/status` (0 calls) + `POST /api/v1/backups/run` (gated on
      `r2_backup_configured` only), the Settings → *Database Backups* card, and
      `scripts/restore_db_from_r2.py` (`--list`, `--download latest|<key> --out … [--force]`,
      SHA-256 metadata verification, gunzip + integrity check, temp files in `--out.parent`,
      stale `-wal`/`-shm`/`-journal` cleanup), with
      `tests/test_backup_service.py` / `test_backup_api.py` / `test_backup_worker.py` /
      `test_restore_script.py`. Manual **Back up now** still works when the automatic schedule
      is paused (`R2_BACKUP_ENABLED=false`); retention defaults to 30 days.

- [x] **P2-9 — Direct Xero integration (replaces LinkMyBooks):** a dormant-by-default,
      manual-only Xero link — preview and stage a payout's document locally (0 Xero calls),
      then push it on one click (`ACCREC` invoice for a positive payout, `ACCPAY` bill for a
      negative one) with the reconciled CSV attached, a LinkMyBooks-style LMB40-LMB49 account
      mapping, duplicate protection against our own documents and LinkMyBooks' invoices, and an
      opt-in dormant COGS manual journal. — shipped as migration `0016_xero_integration`
      (`xero_connections`, `xero_documents` unique on `(payout_id, doc_type, part)`,
      `app_settings['accounting.xero_mapping']` seeded with LMB40-LMB49), `app/services/xero/`
      (`payload.py` pure builder with itemized fee lines, split-month `LMB46` rollover pair and
      deterministic UUIDv5 `Idempotency-Key`; `auth.py` granular-scope OAuth with a process-wide
      `threading.Lock` around the rotating refresh token; `client.py` with `Xero-tenant-id`,
      `GET /Invoices?SearchTerm=`, `POST /Invoices`, sanitised attachments, `POST /ManualJournals`,
      `GET /Accounts` + `GET /TaxRates` and **no** `GET /Journals`), `app/services/xero_service.py`
      (0-call preview/stage, gated push with local + remote duplicate checks and VOIDED/DELETED
      suppression, fallback `FAILED` state so an attachment retry never re-posts an invoice,
      partial split-month retry, opt-in COGS journal), `GET /api/v1/xero/*` +
      `POST /api/v1/finances/payouts/{id}/xero/{preview,stage,push,attach-csv}`, the drawer Xero
      panel, the Settings → *Xero* card (Connect/Unlink, COA verify button, mapping editor) and
      `tests/xero_factory.py` + `test_xero_{client,payload,service,api}.py`. Dormant by default:
      `XERO_PUSH_ENABLED=false`, blank credentials and an unverified mapping refuse every push.

- [x] **P2-12 — Vinted via Dotb (read-only mirror, VAT invoicing, cash-basis payout ledger,
      unified dispatch):** mirror Vinted accounts, orders, items and events from the Dotb Public
      REST API v1, issue the VAT invoices and credit notes locally, reconcile withdrawals against
      cleared orders, and pick Vinted parcels beside eBay ones on the one shelf walk. — shipped as
      migrations `0018_vinted_orders_and_invoicing` (`vinted_accounts`, `vinted_orders`,
      `vinted_order_items`, `vinted_events`, `vinted_sync_runs`, plus the
      `accounting.seller_identity` / `accounting.vinted_invoicing` seeds),
      `0019_vinted_invoicing_and_vat_treatments` (`vinted_invoices` with its frozen line snapshot
      and the per-item `STANDARD` / `ZERO` VAT treatment), and
      `0020_vinted_payouts_and_dispatch_channel` (`vinted_payouts`,
      `vinted_payout_adjustments`, `vinted_orders.vinted_payout_id` / `withdrawn_at` and
      `dispatch_units.channel`), `app/services/vinted/` (`dotb.py` client on
      `DOTB_API_BASE_URL` with metering, `transport.py`, `signing.py` Standard Webhooks verify,
      `mapper.py` payload → mirror, `errors.py` typed codes, `sync.py` the one sync path,
      `dispatch.py` the local Vinted pick rows, `invoicing.py` + `invoice_pdf.py` the VAT ledger
      and PDFs, `payouts.py` + `bank_csv.py` the cash-basis ledger and bank-CSV import,
      `vat_summary.py`), `app/services/vinted_service.py` (0-call reads),
      `app/workers/vinted_sync.py` (`VINTED_BACKGROUND_SYNC_MINUTES=0` — pull-only by default),
      the 22 `/api/v1/vinted/*` routes (only `POST /vinted/sync` reads Dotb) plus the unified
      `/api/v1/dispatch*` queue, the `/vinted` page (orders | payouts | VAT tabs, KPI bar, sync
      bar, order drawer, bank-CSV import and manual-withdrawal dialogs) and the
      `UnlinkedVintedPanel` on `/dispatch`, and `tests/vinted_factory.py` +
      `test_vinted_{client,mapper,signing,sync,api,invoicing,payouts,dispatch}.py` (165 tests, all
      offline). **Dormant for writes, live-verified for reads:** the read path was exercised
      against the live Dotb API on 2026-12-27 (see the smoke-sync item below), while every write
      method on the provider still raises `VintedWriteDisabledError` before the socket
      (`VINTED_WRITE_ENABLED=false`, `VINTED_DIRECT_PUBLISH_ENABLED=false`) and the webhook
      receiver refuses every delivery until `DOTB_WEBHOOK_SECRET` is set.

## Vinted via Dotb (ROADMAP P2-12) — what is shipped and what is not

The Vinted read path is **fixture-tested and now live-tested**: the mapper, the sync, the
invoicing and the payout ledger are covered by 165 offline tests against
`tests/vinted_factory.py`, and one real Dotb sync on 2026-12-27 mirrored 5 orders, 5 items and
3 events through the same code without a single mapper change. Invoicing, credit notes and the
payout ledger are still unexercised against real money (that run issued 0 invoices —
`accounting.vinted_invoicing.enabled` and `auto_issue_on_sync` are both off by default). Phases
1A–2B are in `main`; what follows is the honest list of what is left.

- [x] **Phase 1A — read-only mirror:** accounts, orders, order items and events, one sync path
      (`POST /vinted/sync`), the local `IN_TRANSIT` / `DELIVERED_HOLD` / `CLEARED_AVAILABLE` /
      `RETURNED_REFUNDED` / `CANCELLED` lifecycle with `VINTED_CLEAR_HOLD_DAYS`, the dormant
      Standard Webhooks receiver (`POST /vinted/webhooks/dotb`, deduped on the same Dotb event id
      the poller sees) and the `/vinted` orders tab.
- [x] **Phase 1B — local VAT invoicing:** invoice and credit-note numbering
      (`VIN`/`VCN` prefixes), the `accounting.seller_identity` seller block frozen into
      `seller_snapshot`, three-tier VAT resolution failing safe to `STANDARD`, the per-item
      override (`409` once invoiced), the hold for VAT review on unlinked lines, and the
      stored-snapshot PDF reprint (`GET /vinted/invoices/{invoice_number}/pdf`, 0 Dotb calls).
- [x] **Phase 2A — cash-basis payout ledger:** manual withdrawals and confirmed bank-CSV imports
      (`EXACT` / `FIFO` / `SUBSET_SUM` matching, `RECONCILIATION` CSV trailer, duplicate `row_hash`
      protection), the tax point stamped on the clearing date, and the `GET /vinted/vat-summary`
      rate table plus the `GET /vinted/balance` buckets.
- [x] **Phase 2B — Vinted on the unified dispatch queue:** `dispatch_units.channel = VINTED` rows
      derived from the local mirror (`POST /dispatch/vinted/refresh`, 0 Dotb calls), a catalogue
      SKU join, and the unlinked-items panel for pickable Vinted lines with no shelf position.

The live-smoke gate is closed; what remains:

- [x] **First live Dotb smoke sync — verified 2026-12-27.** `DOTB_API_TOKEN` set in
      `backend/.env`, API restarted, then `POST /api/v1/vinted/sync` (60-day window: accounts →
      orders → per-order refresh → events); `POST /api/v1/dispatch/vinted/refresh` is the 0-call
      follow-up and has nothing to write until a SKU links (finding (b) below).
      `vinted_sync_runs.id = 6` is `MANUAL` / `COMPLETED` with `errors NULL`, 0.5 s and 10 Dotb
      calls (1 `/accounts`, 1 `/orders`, 5 order refreshes, 1 `/events`, 2 event-driven
      refreshes): 3 accounts, **5 real orders** (5 created), **5 order items** (7 upserts — the 2
      `order.created` events re-refresh orders 1 and 2 onto the same rows), **3 events** (2
      `order.created` + 1 `order.flow` `label_ordered`, all `PROCESSED`, 0 failed),
      `products_linked = 0`. Mapper fidelity checked field by field against the stored `raw`
      payloads: every key `map_order` / `map_order_item` reads is present, GBP and VAT land as
      exact pence (`subtotal "19.00"` → 1900, `subtotal_vat "3.17"` → 317, `shipping "2.29"` →
      229, `vat_rate "0.2000"`), `item_count` matches the item rows, and the lifecycle is right
      (`payment_received` / `shipped` → `IN_TRANSIT`; the delivered order → `CLEARED_AVAILABLE`
      with `estimated_clear_at = delivered_at + 14d`). Every `NULL` column the run left behind
      (`shipping_label_url`, `dotb_invoice_id`, `note`, `ready_for_pickup_at`, `gross_profit`,
      `total_cost`, `sku`, `purchase_price`, `supplier_link`) is `null` in Dotb's own payload, so
      the mapper passed clean and needed no fix.
      **Two live-payload findings, recorded for the phases below (neither is a mapper bug):**
      (a) Dotb's `/orders` payload leaves `shipping_label_url` `null` on all 5 orders — even the
      one whose `flow_events` already carry `label_ordered` at 2026-12-27T23:17:04Z — so a label
      URL has to come from a dedicated Dotb call, not from the order mapper;
      (b) existing Vinted listings arrive with `sku: null` on every item, so `products_linked = 0`
      is correct and **no `VINTED` `dispatch_units` rows can exist yet** — `dispatch._plan` over
      this data yields 0 pickable units and 2 unlinked lines (the two `payment_received` orders).
      One of those, the TomTom GO 620, does match catalogue `SKU-0032`, but nothing can set that
      link: `PATCH /vinted/orders/{order}/items/{item}` only sets `vat_treatment_override`, so a
      manual **Link to SKU** action is needed before existing listings generate `/dispatch` pick
      rows.
      `buyer.email`, `buyer.vinted_id` and `account.has_company` are the only Dotb fields left
      unmapped; they stay in `raw`.
- [ ] **Vinted listing mirror (`GET /items`) + cross-channel stock sync / cross-listing:** there is
      no Vinted inventory mirror today — a Vinted sale never decrements `products.quantity`, and
      there is no price/quantity write path back to Dotb. Scope the item mirror, the SKU ↔ `items`
      join, stock decrement on a mirrored sale, and only then un-stub the ten write methods
      (guarded by `VINTED_WRITE_ENABLED` / `VINTED_DIRECT_PUBLISH_ENABLED`, which stay `false`
      until live reads are verified).
- [ ] **Vinted payouts → Xero push:** Vinted appears nowhere in `xero_service.py`,
      `app/services/xero/` or `app/api/v1/xero.py`. A Vinted withdrawal is a local ledger row with
      a CSV export only; pushing it needs the same gates the eBay payout push has (disabled flag,
      connected organisation, verified mapping, reconciled payout, local + remote duplicate
      checks) plus a Vinted-specific mapping decision (marketplace fee / postage / VAT lines).

### Listing Creation & Publishing — Stage 2A/2B (publishing invariants)

> **Two tracks, two words.** The **Phase 1A–2B** items above are the *read / money* track:
> mirror → VAT invoices → **Phase 2A** payout ledger → **Phase 2B** dispatch queue. The *listing
> write* track built on top of them is **Stage 2A** (local draft bridge on Dotb pending items:
> `listings.py`, `listing_mapper.py`, `taxonomy.py`, multipart photo upload) and **Stage 2B**
> (gated paced scheduling: `pacing.py`, `scheduling.py`). "Phase" is the read/money side,
> "Stage" is the listing/publishing side — the numbers coincide, the tracks do not.

These three rules are not suggestions: a change that breaks one of them is a defect, not a
trade-off.

1. **Draft-first — creating a listing never puts it live.** `POST /items` plus
   `POST /items/{id}/photos` (gated by `VINTED_WRITE_ENABLED`) creates a **Dotb-side pending
   item** (`vinted_id: null`) with zero Vinted footprint and needs no browser extension.
   Putting a **Vinted-side draft** on Vinted uses `POST /items/{id}/schedule` with
   `publish: false` (gated by `VINTED_DIRECT_PUBLISH_ENABLED`); once `vinted_id` is set that
   draft is **one-way through the API** (no photo delete, no un-draft) and is published by hand
   from Vinted's Drafts folder. Live publishing (`publish: true`) is always an **explicit
   operator action** — never a side effect of saving, pushing or batching.
2. **Strict Vinted-first order for dual publishing.** A future single-click "Publish to Vinted
   & eBay" orchestrator (`app/services/listing_orchestrator.py` — `publish_everywhere`) MUST
   finish and **confirm** the Vinted step (`vinted_listings.vinted_id IS NOT NULL`) before the
   eBay publish starts, and abort with **`409 VINTED_NOT_CONFIRMED`** and **zero eBay calls**
   when the Vinted step fails, so identical photos are never live on eBay ahead of Vinted.
   `409 VINTED_NOT_CONFIRMED` is scoped **strictly** to `publish_everywhere`: standalone
   eBay-only publishing is never blocked by it, and no Stage 2A/2B route raises it.
3. **Anti-ban pacing is the backend's job; the extension is never assumed online.** Dotb's
   `POST /items/schedule` applies **no server-side spacing**, so the backend owns the
   randomised `scheduled_at` jitter (8–25 minute gaps inside a UK daytime window, a per-day cap,
   ISO 8601 **with a UTC offset**) and never emits a rapid burst. On scheduling calls, rely on
   Dotb's own **`409 extension_offline`** answer instead of pre-blocking on the cached
   `vinted_accounts.bridge_connected` boolean — that column stayed `0` through the verified
   2026-12-27 live sync, so it is not a reliable liveness signal. Dotb's refusal surfaces as
   `502 VINTED_API_ERROR` carrying Dotb's own message, which is written to the listing's
   `last_error` (committed before the re-raise — the request session rolls back on the
   exception path) so the operator sees exactly why the item did not queue.

## Dispatch Overhaul — Three Phases

The warehouse surface is being rebuilt in three shippable phases. Phase 1 is done; Phase 2 is
**deferred** (eBay's API does not expose Seller Hub / Simple Delivery label PDFs for automatic
download); Phase 3 is deliberately unscoped until Phase 1 has been used for a real week.

- [x] **Phase 1 — a label is not a dispatch, and the sheet is the shelf walk.** Decouples eBay's
      label purchase from the physical hand-over, captures the buyer and prints a Pick & Pack
      sheet: migration `0025_dispatch_label_and_buyer` (`dispatch_units.label_purchased_at` /
      `buyer_name` / `buyer_postcode`, backfilling `label_purchased_at = dispatched_at` for
      already-dispatched `EBAY` rows, plain `ADD COLUMN` so `0020`'s CHECKs survive),
      `dispatch_service._apply_fulfillment` stamping only the label and the buyer (never
      `picked_at`/`packed_at`/`dispatched_at`; no undo clears a label),
      `dispatch_service.dispatch_packed` + `POST /api/v1/dispatch/packed/dispatch`
      (`{dispatched, already, skipped, without_label, remaining}`, warn-never-block),
      `DispatchItemRead.buyer_postcode` / `label_purchased_at` / `label_ready` plus
      `DispatchListResponse.packed` / `labels_pending`, `shipTo` parsed from
      `fulfillmentStartInstructions[]` and a capped per-order
      `GET /sell/fulfillment/v1/order/{orderId}/shipping_fulfillment` follow-up
      (`EBAY_LABEL_DETAIL_ENABLED=true`, `EBAY_LABEL_DETAIL_MAX_CALLS=10`, priced in
      `plan_sync.label_calls`, skipped for orders already tracked), the print-ready Pick & Pack
      sheet (bin order, thumbnails, prominent bin, `Qty > 1` highlight, buyer + postcode,
      carrier + tracking, Label ready / No label chip, print-only date/count header and
      `☐ Picked / ☐ Packed` column, `thead` repeat + `tr` break-inside rules, `@page` margin), and
      the legacy `/inventory/dispatch` routes, schemas, tests and `DispatchPickList` deleted.
- [ ] **Phase 2 — Bulk Label PDF Drop — DEFERRED, not being built.** eBay's Sell APIs do not
      expose Seller Hub / Simple Delivery label PDFs for automatic download: the combined label
      file only exists inside Seller Hub's own UI, so there is no API surface to build on and the
      feature would rest on a browser session the API does not grant. What was scoped: upload the
      combined label PDF downloaded from Seller Hub and have the app split it into single-page
      labels **locally** with `pypdf` (no network call, no eBay purchase route), match each page to
      a `dispatch_units` row by its tracking number with a postcode + buyer-surname fallback and a
      SKU fallback for pages whose tracking text was clipped, store the split PDFs locally under
      the app's labels directory (never R2 — labels are not backups), and give every queue row
      **Print label** / **Download label** actions. Unmatched pages are reported, never guessed,
      and a matched page marks the parcel *label ready* exactly as the eBay `FULFILLED` stamp
      does. A prototype was built and then reverted (migration `0026` rolled back to `0025`): with
      no API to reach the file, labels stay label-ready on the Phase 1 `FULFILLED` stamp and are
      still printed from Seller Hub by hand.
- [ ] **Phase 3 — hand-over reconciliation (not yet scoped):** confirm each dispatched parcel
      against the marketplace and the carrier once Phase 1 has run for a real week — a bulk
      hand-over manifest, an "unmatched label" report and returns/refund linkage. This phase gets
      its own scope before it is built; Phase 1 is what this roadmap commits to today.

## Staff Roles & Accounts (not yet scoped)

The app is still **one user, one machine, no auth**: `app/api/deps.py` exposes only `DbSession`,
`SettingsDep`, `StorageDep`, `EbayClientDep`, `BackupStoreDep`, `XeroClientDep` and
`VintedClientDep` — no identity dependency, no `users` / `roles` / `sessions` table, no login
screen, and `app/core/exceptions.py` maps `403 → FORBIDDEN` without a single route raising it.
Everything here is greenfield (nothing half-built to finish, and nothing to salvage); it is
written down now so the dispatch-only role is designed against the boundary that **already
exists** rather than against a new one. Separate from Dispatch Overhaul Phase 3, which is
hand-over reconciliation, not access control.

- [ ] **Authentication + `users` / `roles` schema:** a `users` table (email, password hash,
      `role` = `OWNER` | `STAFF`, `is_active`, `created_at`, `last_login_at`) and a session table
      (opaque id, expiry, revocable) behind one FastAPI dependency — `current_user` — that every
      gated router depends on, with a local-only `POST /auth/login` / `POST /auth/logout` /
      `GET /auth/me`. One `OWNER` row seeded by migration with a forced first-login password
      change; no public sign-up route and no third-party identity provider.
- [ ] **Two roles, one boundary that already holds:** `owner` keeps every surface (`/review`,
      `/labels`, `/ingest`, `/publish`, `/inventory`, `/vinted`, `/finances`, `/settings`, and
      every eBay, Xero and backup route); `staff` is restricted **strictly** to the unified
      dispatch queue. The contract is already in the code: `app/schemas/dispatch.py` carries **no
      money field on purpose**, and `tests/test_dispatch_api.py` asserts the exact response key
      sets, walks every payload with `_assert_no_money_keys` and forbids the dispatch surface from
      importing `finances`, `xero`, `invoicing` or `payouts` — so a dispatch-only role can be
      enforced by route gating alone, with **no change to any dispatch payload**.
- [ ] **Route gating across the API and the UI:** a role dependency on every router except
      `/health`, `/config` (the non-secret snapshot) and the nine dispatch routes (`GET /dispatch`,
      `POST /dispatch/vinted/refresh`, `POST /dispatch/packed/dispatch`, and the
      pick/unpick/pack/unpack/dispatch/undispatch stamps); a `staff` session that reaches anything
      else gets a typed `403 FORBIDDEN` in the existing error envelope. Read-only `/media`
      thumbnails stay reachable to both roles because dispatch rows carry `thumbnail_url`. The
      frontend renders the nav from one `GET /auth/me` read: the staff shell shows `/dispatch`
      only, and every other route redirects rather than merely hiding the link.
- [ ] **Audit trail of who stamped each parcel:** `dispatch_units.picked_by` / `packed_by` /
      `dispatched_by` (nullable FK to `users.id`, `NULL` for the eBay `FULFILLED` sync stamp and
      for pre-auth rows) written by every stamp route, shown as an actor column on the queue and
      the Pick & Pack sheet, plus a read-only "who moved what today" list for the owner. Stamps
      stay idempotent: a repeated pick keeps the original actor and timestamp.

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
