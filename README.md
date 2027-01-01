# eBay Lister

A local-first tool for turning a pile of photographed second-hand items into reviewed,
AI-drafted eBay listings. **One user, one machine, no auth, no external calls until you
configure them.**

The workflow is *label first*: print a sheet of QR labels, stick one on each item,
photograph the label before the item's detail photos, and let the backend group the
photos deterministically by SKU.

> **Current status: Phase 1 · Step 6 complete — the whole pipeline is live.**
> Schema, migrations, system endpoints, the UI shell, the label module (code issuance → QR
> → PDF sheets), label-first photo ingestion (inbox watcher, QR slicing, orphan tray,
> thumbnails, `/media` serving), the Vision AI listing engine, the local review queue, and
> the Cloudflare R2 + call-efficient eBay publisher (estimate → dry run → three chunked bulk
> stages → per-item ledger → retry-failed). Startup performs **zero network I/O**; the only
> code that talks to eBay or R2 runs when you press a sync/publish button.

## Stack

| Layer | Choice |
|---|---|
| Backend | Python 3.11+, FastAPI, SQLAlchemy 2.0, Alembic, Pydantic v2 / pydantic-settings |
| Database | SQLite in WAL mode, `PRAGMA foreign_keys=ON` on every connection |
| Frontend | Vite + React 18 + TypeScript + Tailwind CSS, React Router |
| Quality gates | pytest, ruff, mypy, `tsc --noEmit`, `vite build` |

## Requirements

- Python **3.11+** (`python3 --version`)
- Node.js **20+** with npm
- macOS or Linux (Windows is untested)

No API keys are needed for Steps 1–3 — the app boots with every key blank.

## Quickstart

```bash
make install                      # backend/.venv + deps, then npm install in frontend/
cp .env.example backend/.env      # optional: the built-in defaults also work
make migrate                      # creates data/db/app.db with all 19 tables + seed rows
make api                          # FastAPI on http://127.0.0.1:8000
make web                          # Vite dev server on http://127.0.0.1:5173 (second terminal)
```

Then open <http://127.0.0.1:5173> — the app redirects to `/review` and the header pill
turns **green** once it can reach the backend. Photo ingestion lives on `/ingest`: drop
JPEGs into `data/inbox/` and either press **Scan inbox now** or start the watcher.

Useful URLs and checks:

```bash
curl -s http://127.0.0.1:8000/api/v1/health        # {"status":"ok", ...}
curl -s -X POST http://127.0.0.1:8000/api/v1/ingest/scan -H 'content-type: application/json' -d '{}'
open  http://127.0.0.1:8000/docs                    # OpenAPI
```

Make targets:

| Target | What it does |
|---|---|
| `make install` | `install-backend` + `install-frontend` |
| `make migrate` | `alembic upgrade head` (idempotent) |
| `make api` | uvicorn with `--reload` on `127.0.0.1:8000` |
| `make web` | Vite dev server on `127.0.0.1:5173` |
| `make test` | backend pytest suite |
| `make lint` / `make typecheck` | ruff + mypy, and `tsc --noEmit` |
| `make build-web` | production frontend build |

## Repository layout

```
backend/            FastAPI app, SQLAlchemy models, Alembic migrations, pytest suite
  app/core/         config, paths, logging, exceptions
  app/db/           engine + pragmas, enums, model registry
  app/models/       all 19 tables (including the Phase 2 ones)
  app/services/     sku_service, qr_service (encode/decode), label_service (PDF),
                    image_service (EXIF/thumbs/sha256), ingest_service (label-first slicing),
                    listing_rules (deterministic copy guardrails)
  app/workers/      watcher (watchdog + debounce, single-flight scan)
  app/schemas/      Pydantic v2 request/response models
  app/api/v1/       health / config / stats, SKU labels, ingestion, media, Phase 2 webhook stubs
  alembic/versions/0001_initial.py, 0002_ingest_vocabulary.py
  tests/            isolated temp SQLite DB, schema + service + API contract tests
frontend/           Vite + React + TS + Tailwind shell
  src/api/          client.ts (fetch wrapper), endpoints.ts (per-module calls), types.ts
  src/components/   Layout, SideNav, StatusPill, PageHeader, EmptyState, labels/*, ingest/*
  src/pages/        ReviewQueue, SkuLabels, Ingestion, Publish, Settings
data/               gitignored runtime data (created on boot / by migrations)
PLAN.md             the agreed build plan (source of truth)
```

## Data directory

Created automatically on startup and by `make migrate` — never commit it:

```
data/
├── inbox/            Syncthing target from the phone (watched in Step 3)
├── processed/        SKU-0001/01.jpg … (+ _unassigned/ for orphans)
├── derived/thumbs/   400px previews for the review UI
├── derived/ai/       1024px copies sent to the vision model (prunable)
├── labels/           generated label sheet PDFs
├── db/app.db         SQLite (+ -wal / -shm)
└── logs/app.log
```

## API surface

**System (Step 1)**

| Method | Path | Purpose |
|---|---|---|
| GET | `/api/v1/health` | liveness + SQLite + data-dir health (`200` healthy, `503` degraded) |
| GET | `/api/v1/config` | non-secret config snapshot (marketplace, defaults, feature flags) |
| GET | `/api/v1/stats` | dashboard counters: every product status (zeroed when empty) + `orphan_photos` |
| POST | `/api/v1/ebay/notifications` | **Phase 2 stub** → `501 NOT_IMPLEMENTED` |
| GET | `/api/v1/listings` | **Phase 2 stub** → `501 NOT_IMPLEMENTED` |

**SKU labels (Step 2)**

| Method | Path | Purpose |
|---|---|---|
| GET | `/api/v1/skus/layouts` | layout presets + which one `LABEL_LAYOUT` selects |
| POST | `/api/v1/skus/batches` | `{count, prefix?, separator?, padding?, layout?, qr_size_mm?, include_text?, label?}` → batch + codes |
| GET | `/api/v1/skus/batches` | paginated batch list (`?page=&page_size=`) |
| GET | `/api/v1/skus/batches/{batch_id}` | batch detail with every SKU |
| GET | `/api/v1/skus/batches/{batch_id}/label-sheet.pdf` | the PNG-free, print-ready PDF (cached on `pdf_path`) |
| POST | `/api/v1/skus/batches/{batch_id}/regenerate` | force a PDF rebuild |
| POST | `/api/v1/skus/batches/{batch_id}/void-unassigned` | void the remaining unused codes of a batch |
| GET | `/api/v1/skus` | SKU directory (`?status=&q=&batch_id=&page=&page_size=`) |
| GET | `/api/v1/skus/{code}` | one SKU + its linked product summary |
| GET | `/api/v1/skus/{code}/label.pdf` | single-label PDF (`?qr_size_mm=20`) |
| POST | `/api/v1/skus/{code}/void` | void an unused code (`409` once assigned) |

**Ingestion (Step 3)**

| Method | Path | Purpose |
|---|---|---|
| POST | `/api/v1/ingest/scan` | ingest the inbox now (`{"dry_run": true}` plans without writing) → run + counts |
| GET | `/api/v1/ingest/status` | inbox depth, orphan count, scan flag, watcher snapshot, latest run |
| POST | `/api/v1/ingest/watcher/start` \| `/stop` | control the filesystem watcher at runtime |
| GET | `/api/v1/ingest/runs` | paginated run history (`?page=&page_size=`) |
| GET | `/api/v1/ingest/runs/{run_id}` | one run plus its per-file detail rows |
| GET | `/api/v1/ingest/orphans` | photos parked in `processed/_unassigned/` (`?limit=`) |
| POST | `/api/v1/ingest/orphans/{photo_id}/assign` | `{sku_code}` or `{product_id}` → creates the product when needed |
| DELETE | `/api/v1/ingest/orphans/{photo_id}` | delete one parked orphan: row + archive copy, thumbnail and vision copy |
| POST | `/api/v1/ingest/orphans/bulk-delete` | `{photo_ids}` → all-or-nothing delete of the selected orphans |
| DELETE | `/api/v1/ingest/orphans` | delete every parked orphan (the whole tray, not just the loaded page) |
| GET | `/api/v1/media/photos/{photo_id}` | image bytes, `?size=thumb` (400 px) or `?size=full` |

**Vision AI listing engine (Step 4)**

| Method | Path | Purpose |
|---|---|---|
| POST | `/api/v1/products/{product_id}/generate` | draft a listing (`{"force": true}` or `?force=true` rerolls the copy; `refresh_facts` re-reads the label and re-verifies the facts, two extra calls; body optional) → generation + updated product + `warnings` (grounded category, aspect fill; non-fatal) |
| GET | `/api/v1/products/{product_id}/generations` | every draft for the product, newest first |
| POST | `/api/v1/products/{product_id}/generations/{generation_id}/apply` | re-apply an older draft to the product |
| POST | `/api/v1/ai/jobs` | `{product_ids, force?}` → `202` + job id; generation runs in the background |
| GET | `/api/v1/ai/jobs` \| `/api/v1/ai/jobs/{job_id}` | job tray / per-product progress |
| POST | `/api/v1/ai/preview-prompt` | render the prompt for one product without calling the model |
| GET | `/api/v1/ai/rules`, PUT | read / replace `listing.seo_rules` (unknown keys → `422`) |
| GET | `/api/v1/ai/prompt-templates`, PUT | list versioned prompts, activate one by id |

**Review queue (Step 5)**

| Method | Path | Purpose |
|---|---|---|
| GET | `/api/v1/products` | filter `status`, `q`, `storage_bin` (exact, trimmed/upper-cased), `has_bin` (`false` = unassigned), `has_ai`, `sort`, paginate (archived hidden unless asked for) |
| GET | `/api/v1/products/{product_id}` | full draft: every column + ordered photos + excluded photos + latest AI attempt |
| PATCH | `/api/v1/products/{product_id}` | partial edit (`title`, `description`, `brand`, `product_code`, taxonomy, `item_specifics`, price, condition, `storage_bin`, `ad_rate_pct`, `notes`); `notes` (Notes for AI) is editable on DRAFT/APPROVED/PUBLISH_FAILED only, a real change after that is `409 PRODUCT_NOTES_LOCKED`; sending `category_id` marks `category_source="manual"`; `ad_rate_pct` is validated locally (blank / `0` / `2.0–100.0`, one decimal) → `422 AD_RATE_OUT_OF_RANGE` with `details.fields`; a metadata-only patch is not a copy edit, so a draft with no description yet still accepts it (the description is required only when a patch writes it — see the copy guardrails below) |
| POST | `/api/v1/products/{product_id}/category` | chip swap / manual leaf set: `{category_id, category_name?, category_path?}` → marks the category `manual`, filters specifics to the new leaf + Brand/MPN, warms aspects/conditions (≤ 1 call each, non-fatal `warnings`), maps the condition; `409 PRODUCT_CATEGORY_LOCKED` (publishing/published/sold/ended/archived), `422 CATEGORY_NOT_LEAF` |
| GET | `/api/v1/products/missing-ai/ids` | every DRAFT product with no AI copy, across all pages and ignoring search/bin filters → `{product_ids, total, sku_by_id}` (the backlog button's selection) |
| GET | `/api/v1/products/bins` | distinct storage bins, canonicalised (`UPPER(TRIM(storage_bin))`) and in natural shelf order (`A-2` before `A-10`) |
| POST | `/api/v1/products/bins/assign` | `{product_ids (1–500), storage_bin}` (`null` clears) → bulk put-away/relocation; all-or-nothing (`404` with `details.missing_ids`), 0 eBay calls, any status |
| POST | `/api/v1/products/postage-preset/assign` | `{product_ids (1–500), postage_preset}` (`null` clears) → batch parcel class; returns a per-SKU ledger (`SUCCEEDED`/`SKIPPED`/`FAILED` + code/message); skips locked statuses and pinned `fulfillment_policy_id` (`POLICY_PINNED`), 0 eBay calls |
| POST | `/api/v1/products/ad-rate/assign` | `{product_ids (1–500), ad_rate_pct}` (`null` clears to the account default, `0` opts out, `2.0–100.0`) → per-SKU ledger; invalid rate is `422 AD_RATE_OUT_OF_RANGE`, locked statuses are `SKIPPED`, 0 eBay calls (a live ad changes only via Apply/Remove) |
| POST | `/api/v1/products/approve-batch` | `{product_ids (1–500)}` → validates and approves every DRAFT item; per-SKU ledger, approval failures carry their field map, non-drafts are `SKIPPED` (`NOT_DRAFT`) |
| PUT | `/api/v1/products/{product_id}/photos/order` | `{photo_ids}` → new `sort_index`; index 0 becomes primary |
| POST | `/api/v1/products/{product_id}/photos/{photo_id}/exclude` | drop a photo, promoting the next one when the primary goes |
| POST | `/api/v1/products/{product_id}/photos/{photo_id}/restore` | put it back at the end (the QR label photo is refused) |
| POST | `/api/v1/products/{product_id}/approve` | validate §4.4 rules → `APPROVED` (`422` with `details.fields`) |
| POST | `/api/v1/products/{product_id}/unapprove` | `APPROVED` → `DRAFT` |
| POST | `/api/v1/products/{product_id}/archive` | soft delete + `archived_at` |
| DELETE | `/api/v1/products/{product_id}` | hard delete a **DRAFT** only: the product row (photos, AI generations, status history and dispatch rows cascade), the local archive copy + thumbnail + vision copy of every photo, and the SKU back to `GENERATED` with `assigned_at` cleared so the printed label can be scanned again; purely local `vinted_listings` rows (nothing in Dotb, nothing on Vinted) are deleted with it. `409 INVALID_STATUS_TRANSITION` for any other status (unapprove or archive instead), `409 DRAFT_HAS_EBAY_PRESENCE` (offer/listing id, `product_listings` or `publish_items` row), `409 DRAFT_HAS_VINTED_PRESENCE` (row with `dotb_item_id`/`vinted_id`/`schedule_id`); returns `{product_id, sku_code, sku_freed, deleted_photos, photos_cleaned, vinted_listings_deleted}` |
| GET | `/api/v1/products/{product_id}/history` | `product_status_history`, oldest first |
| GET | `/api/v1/review-queue` | FIFO drafts + badge counts (`draft_count`, `draft_missing_ai_count`, `approved_count`) |

**Publishing (Step 6)**

| Method | Path | Purpose | eBay calls |
|---|---|---|---|
| POST | `/api/v1/publish/estimate` | `{product_ids?, all_approved?}` → `{items, image_uploads, inventory_calls, offer_calls, publish_calls, ad_calls, total_ebay_calls, chunk_size, skipped}`; `ad_calls` is `0` unless a campaign is linked, auto-advertise is on and at least one item resolves to a 2%+ rate | 0 |
| POST | `/api/v1/publish/run` | `{product_ids?, all_approved?, dry_run?, wait?, trigger?}` (`trigger` = `UI` or `REVIEW_BATCH`, stored in `request_filter`) → `202` + run; `wait=true` blocks until finished; items already queued in an active run are skipped and `409 PUBLISH_RUN_IN_PROGRESS` is returned only when nothing eligible remains; after a live publish the non-fatal Promoted Listings stage records its verdict on `ad_summary` and never fails the run | `3·⌈N/25⌉` (+ `⌈promoted/25⌉` ad calls when configured; 0 when `dry_run`) |
| GET | `/api/v1/publish/runs` \| `/runs/{run_id}` | run history / one run with per-item ledger | 0 |
| GET | `/api/v1/publish/runs/{run_id}/items` | per-product stage results + eBay `errors[]` | 0 |
| POST | `/api/v1/publish/runs/{run_id}/retry-failed` | new run covering only the failed items (`409` when there are none) | varies |
| POST | `/api/v1/products/{product_id}/publish` | single-item convenience path (`?dry_run=&wait=`) | ≤ 3 |

**eBay cache & auth (Step 6)**

| Method | Path | Purpose | eBay calls |
|---|---|---|---|
| GET | `/api/v1/ebay/auth/status` | environment, marketplace, token lifetime, cache freshness, `marketing_scope` (`true`/`false`/`null` until a token exchange ran) and `marketing_reauth_required` (**never** refreshes) | 0 |
| POST | `/api/v1/ebay/auth/refresh` | force a new access token (the token itself is never returned); reports the granted `marketing_scope` | 1 |
| POST | `/api/v1/ebay/sync/policies` | fulfillment/payment/return policies → `ebay_policies` | 3 |
| POST | `/api/v1/ebay/sync/location` | find/create the inventory location an offer points at (`merchantLocationKey`) and store its key | 1–2 |
| POST | `/api/v1/ebay/sync/categories` | full category tree → `ebay_categories` (`{tree_id?}`) | 1–2 |
| POST | `/api/v1/ebay/sync/aspects` | `{category_ids}` (≤ 10) → `ebay_category_aspects` | n |
| GET | `/api/v1/ebay/policies` | cached policies + the ids the publisher would use | 0 |
| GET | `/api/v1/ebay/categories?q=&leaf_only=` | cached category search for the review picker | 0 |
| GET | `/api/v1/ebay/categories/{category_id}/aspects` | cached aspects (auto-syncs once when missing and credentials exist) | 0–1 |
| GET | `/api/v1/ebay/categories/{category_id}/conditions` | Sell Metadata's allowed condition grades + eBay's labels (cached per marketplace/category) | 0–1 |
| GET | `/api/v1/ebay/postage-presets` | the parcel classes from `ebay.postage_presets` (built-ins merged in) for both Postage dropdowns, plus the `default` class an item that names none ships under | 0 |
| GET | `/api/v1/ebay/comps/link` | `?product_id=&q=` → eBay UK's sold/completed search for that item (a URL; sold prices are partner-only, so this is the zero-quota answer). `q` is an optional own-phrase override | 0 |
| POST | `/api/v1/ebay/comps` | `?product_id=&limit=` (+ optional `{"query": "…"}` body) → up to 50 fixed-price **asking** prices from Browse, with median/low/high; a refused call degrades to `available: false` (the sold link still works) | 1 |

**Pricing & margin (ROADMAP P5)** — arithmetic over one `app_settings` row: 0 eBay calls.

| Method | Path | Purpose | eBay calls |
|---|---|---|---|
| GET | `/api/v1/pricing/defaults` | the normalised UK assumptions: final value fee %, fixed fee, account default ad rate, and each parcel class's cost/buyer-paid postage | 0 |
| PUT | `/api/v1/pricing/defaults` | save those assumptions (percentages clamped 0–100, pence non-negative); returns the normalised document | 0 |
| POST | `/api/v1/pricing/quote` | `{price_cents?, cost_cents?, postage_cost_cents?, postage_preset?, ad_rate_pct?}` → the full fee/profit breakdown (`ad_rate_source` = `product` or `default`), or `null` profit when the COGS is unknown; `ad_rate_pct` is validated (`422 AD_RATE_OUT_OF_RANGE`) | 0 |

**Promoted Listings Standard (ROADMAP P6)** — the campaign link is local; only verify/ensure and the ad actions spend calls.

| Method | Path | Purpose | eBay calls |
|---|---|---|---|
| GET | `/api/v1/marketing/campaign` | the stored campaign link and `auto_advertise` switch (`ebay.promoted_listings`, normalised) | 0 |
| PUT | `/api/v1/marketing/campaign` | save `campaign_id`, `campaign_name` and/or `auto_advertise` locally; changing the id clears its verification stamp; malformed id → `422 INVALID_CAMPAIGN_ID` | 0 |
| POST | `/api/v1/marketing/campaign/ensure` | `{create?, campaign_name?}` → verify stored id → find by name → create a manual CPS campaign (no `campaignCriterion`); `create: false` never creates (`409 AD_CAMPAIGN_NOT_CONFIGURED`) | 1–3 |
| POST | `/api/v1/marketing/campaign/verify` | `{campaign_id?}` → confirm the campaign exists at eBay and store its status (`409 AD_CAMPAIGN_NOT_FOUND`) | 1 |
| POST | `/api/v1/marketing/ads/sync` | `{product_ids}` → read ads back (`GET …/ad?listing_ids=…`) and mirror `ad_id` / `ad_rate_pct` / `ad_status`; listings with no ad are cleared | ⌈N/25⌉ |
| POST | `/api/v1/marketing/ads` | `{product_ids, action}` with `action` = `APPLY` (create/re-rate by inventory reference) or `REMOVE` (`bulk_delete_ads_by_inventory_reference`); per-SKU ledger like the batch routes; `409 AD_CAMPAIGN_NOT_CONFIGURED` / `MARKETING_SCOPE_MISSING` before any call | ⌈N/25⌉ |

**eBay Finances (ROADMAP P9)** — the report is a 0-call local read; only a sync talks to eBay.

| Method | Path | Purpose | eBay calls |
|---|---|---|---|
| POST | `/api/v1/finances/sync/estimate` | `{days?}` → window, minimum cost (`estimated_calls` ≥ 3), cached `local_payouts`/`local_transactions`, `last_synced_at`, `finances_scope`; prices the sync before anything is spent | 0 |
| POST | `/api/v1/finances/sync` | `{days?, force?}` → fetch payouts, transactions (+ fee lines) and the funds summary over the window; upsert by `payout_id` / `(transaction_id, transaction_type, booking_entry)`, replace fee lines, reconcile each payout (`reconciled_payouts`/`unreconciled_payouts`/`unmatched_transactions`); a repeat within 5 minutes is skipped (`skipped=true`, 0 calls) unless `force=true`; `409 FINANCES_SCOPE_MISSING`, `422 FINANCES_MARKETPLACE_UNSUPPORTED`, `422 INVALID_SYNC_WINDOW` | 3+ (1 payouts page + 1 transactions page + 1 funds summary, +1 per extra page) |
| GET | `/api/v1/finances/summary` | `?days=` → portfolio totals (gross sales, refunds, shipping labels, other charges, selling/ad/other fees, eBay-collected tax), reconciliation counts, matched COGS, VAT (`vat_scheme`, `seller_output_vat_cents`, `fee_input_vat_cents`), `realized_net_profit_cents` (`null` until every sale order has a COGS) and cached Available/Processing/On Hold funds | 0 |
| GET | `/api/v1/finances/payouts` | `?days=&limit=&offset=` → payouts with their full breakdown (the table) | 0 |
| GET | `/api/v1/finances/payouts/{payout_id}` | `?refresh=false` → payout + breakdown + every transaction with its fee lines; `refresh=true` re-reads one payout from eBay (bank metadata) and re-parses that payout's stored raw transaction payloads locally | 0, or 1 with `refresh=true` |
| GET | `/api/v1/finances/payouts/{payout_id}/export.csv` | the payout's transactions as `text/csv` (signed `amount` + pence, `order_id`, fee total and `FEE_TYPE=pence` list, `reconciled_payout`) | 0 |

**Inventory management (Step 7)**

| Method | Path | Purpose | eBay calls |
|---|---|---|---|
| GET | `/api/v1/inventory` | `?q=&state=&storage_bin=&has_bin=&stale_days=&has_drift=&sort=&page=&page_size=` → rows + KPI counts for every derived state (`sort=bin` = natural shelf order, unassigned last; `sort=stale` = stalest first; `stale_days=` keeps only `LIVE` listings at least that old; `has_drift=true` keeps Seller Hub content drift only; rows carry `drift_fields`, `drift_detected_at`, `missing_on_ebay_at`, `has_drift`, `missing_on_ebay`) | 0 |
| GET | `/api/v1/inventory/{product_id}` | one row plus its listing photos (the drawer) | 0 |
| PATCH | `/api/v1/inventory/{product_id}` | price/quantity only → `bulkUpdatePriceQuantity` (a quantity edit sends **both** `shipToLocationAvailability.quantity` and `offers[].availableQuantity`); copy (title, description, condition, category, brand/MPN, item specifics) → inventory item + offer; `storage_bin`/`cost_cents`/`postage_cost_cents`/`ad_rate_pct` are local data → nothing sent | 1, 2 or 0 |
| POST | `/api/v1/inventory/{product_id}/end` | withdraw the offer; product → `ENDED` with an audit row (`409` when already ended/sold) | 1 |
| POST | `/api/v1/inventory/refresh/estimate` | `{product_ids? (≤ 25), stale_days?, markdown_pct?, min_margin_pct?}` → per-item plan (`needs_withdraw`, `needs_update`, `price_cents`, `floor_price_cents`, `below_floor`, skip `code`) plus `withdraw_calls`/`update_calls`/`publish_calls`/`ad_calls`/`ebay_calls`; the plan the execute call runs, priced **before** anything is spent | 0 |
| POST | `/api/v1/inventory/refresh` | end & recreate stale stock: withdraw each offer → `PUT` the (optionally marked-down) price → `bulk_publish_offer` the same offers, committing after every stage; `422 NO_REFRESH_TARGETS` / `TOO_MANY_REFRESH_ITEMS` | `N_withdraw + N_reprice + ⌈N/25⌉` (+ `⌈promoted/25⌉` ads) |
| POST | `/api/v1/inventory/{product_id}/ad` | apply the resolved Promoted Listings rate to a live listing → `{item, ad, outcome, code, message, ebay_calls}`; skips/refusals are typed `409` (`NO_RATE`, `RATE_ZERO`, `NO_LISTING_ID`, `STATUS_LOCKED`, `AD_CAMPAIGN_NOT_CONFIGURED`, `MARKETING_SCOPE_MISSING`) | 1 (0 on a skip) |
| DELETE | `/api/v1/inventory/{product_id}/ad` | remove the listing's ad by inventory reference (`product_listings.ad_status` → `REMOVED`); `409 NO_AD` when nothing is on record | 1 (0 on a skip) |
| POST | `/api/v1/inventory/{product_id}/ads/sync` | read `adId` / bid % / status back from eBay and mirror them locally | 1 |
| POST | `/api/v1/inventory/sync/estimate` | `{product_ids? (≤ 25), include_untracked?, include_orders?}` → per-row eligible/skip plan + `inventory_calls`/`offer_lookups`/`orders_calls`/`label_calls`/`ebay_calls`; **0 calls**, the sync dialog quotes with it | 0 |
| GET | `/api/v1/inventory/sync/runs` | newest-first `inventory_sync_runs` audit rows (scope, trigger, status, counts, calls) | 0 |
| GET | `/api/v1/inventory/sync/runs/{run_id}` | one run plus the `listing_sync_changes` rows it wrote (`404` when unknown) | 0 |
| POST | `/api/v1/inventory/sync` | `{product_ids? (≤ 25), include_untracked?, include_orders?}` → catalogue (item pages + offer lookups only for app-linked SKUs unless `include_untracked`, + orders unless `include_orders: false`) or selected batch; 3-way merge, drift flags, missing-listing grace, `skipped[]`/`conflicts`/`drift_detected`/`missing_listings`/`dispatch_units`/`label_calls` in the response | catalogue `item pages + linked SKUs + orders (+ label lookups)`; selected `2 × rows (+1 orders)` |
| POST | `/api/v1/inventory/{product_id}/sync` | reconcile one listing (2 calls without the orders feed); a protected row returns `skipped[]` with **0 calls** instead of `409` | 2, or 3 with orders |
| GET | `/api/v1/inventory/{product_id}/changes` | the product's change ledger, oldest first, plus `open_count` (resolution `CONFLICT`) | 0 |
| POST | `/api/v1/inventory/changes/{change_id}/resolve` | `{action}` = `ACKNOWLEDGE` / `PULL_LOCALLY` / `PUSH_LOCAL` / `MARK_ENDED` → updated change + refreshed item + calls spent; `409 SYNC_CHANGE_NOT_OPEN` when already resolved | 0 (pull/ack/end), 1 (price/qty push), 2 (copy push) |

**Unified dispatch queue (Phase 2B + overhaul Phase 1) — eBay + Vinted, 0 outbound calls, no money fields**

The legacy `/inventory/dispatch` routes are **gone** (dispatch overhaul Phase 1): `GET
/inventory/dispatch` now falls through to `/inventory/{product_id}` and is refused as an
unparseable id, and the pick routes do not exist. This queue is the only pick list.

| Method | Path | Purpose | Calls |
|---|---|---|---|
| GET | `/api/v1/dispatch` | one shelf-walk list across `EBAY` + `VINTED` (`channel`, `stage` = `OPEN`/`PICKED`/`PACKED`/`DISPATCHED`/`ALL` — blank means every parcel not yet dispatched, `limit` ≤ 500): `total`/`open_total`/`units`/`orders`/`short`/`picked`/`packed`/`labels_pending`/`by_channel`/`truncated`, each row with `order_ref`, `storage_bin`, `to_pick`, `available`, `picked_at`/`packed_at`/`dispatched_at`/`label_purchased_at`/`stage` and the locally-joined fulfillment basics (`thumbnail_url`, `buyer_name`, `buyer_postcode`, `account_login`, `shipping_deadline_date`, `carrier_name`, `tracking_code`, `shipping_label_url`, `label_ready`), plus `unlinked_vinted_count`/`unlinked_vinted_items` (pickable Vinted lines with no catalogue SKU, capped at 50) | 0 |
| POST | `/api/v1/dispatch/vinted/refresh` | re-derive the `VINTED` rows from the **local mirror** → `{written, open_total, unlinked_vinted_count, unlinked_vinted_items}`; never calls Dotb (the mirror sync stays `POST /vinted/sync`) | 0 |
| POST | `/api/v1/dispatch/packed/dispatch` | "Dispatch all packed": stamp `dispatched_at` on every `PACKED` parcel (optional `channel`) → `{dispatched, already, skipped, without_label, remaining}`; unpacked rows are counted in `skipped` and never advanced, and a parcel with no label is dispatched anyway and reported in `without_label` | 0 |
| POST | `/api/v1/dispatch/{unit_id}/pick` | stamp `picked_at` on either channel; idempotent (`already_picked`), reports `remaining`; never touches stock | 0 |
| POST | `/api/v1/dispatch/{unit_id}/unpick` | clear `picked_at` — and the pack/dispatch stamps it implied; idempotent (`already_open`), reports `remaining` | 0 |
| POST | `/api/v1/dispatch/{unit_id}/pack` | stamp `packed_at` (backfills `picked_at`); → `{item, already, stage, remaining}` | 0 |
| POST | `/api/v1/dispatch/{unit_id}/unpack` | clear `packed_at` (and a `dispatched_at` it implied); back to `PICKED` | 0 |
| POST | `/api/v1/dispatch/{unit_id}/dispatch` | stamp `dispatched_at` (backfills `picked_at`/`packed_at`); the parcel leaves the work list | 0 |
| POST | `/api/v1/dispatch/{unit_id}/undispatch` | clear `dispatched_at` only; back to `PACKED` | 0 |

**Settings (Step 6)**

| Method | Path | Purpose |
|---|---|---|
| GET | `/api/v1/settings` | every `app_settings` row, ordered by key |
| PUT | `/api/v1/settings/{key}` | edit a whitelisted key (`listing.defaults`, `listing.seo_rules`, `ebay.default_policies`, `ebay.marketplace`, `ebay.postage_presets`, `pricing.margin_defaults`, `ebay.promoted_listings`, `ebay.sync_policy`); anything else is `422 SETTING_NOT_EDITABLE` |
| POST | `/api/v1/settings/storage/test` | `put` → `head` → `delete` on `_healthcheck/ping.txt`; reports `{ok, backend, url, error, latency_ms}` |

**Database backups (ROADMAP P2-11)**

| Method | Path | Purpose |
|---|---|---|
| GET | `/api/v1/backups/status` | configuration, schedule, `due_now`/`next_due_at`, `latest`/`last_success` and the last 10 `backup_runs` rows; **0 network calls** |
| POST | `/api/v1/backups/run` | snapshot → integrity check → gzip → upload to the private backup bucket → prune; returns `{run, pruned}`; `409 BACKUP_IN_PROGRESS` while another backup runs, `422 BACKUP_NOT_CONFIGURED` when `R2_BACKUP_*` is blank, `502` when the upload fails. Works even when `R2_BACKUP_ENABLED=false` |

All errors share one envelope:

```json
{ "error": { "code": "NOT_FOUND", "message": "Not Found", "details": {} } }
```

## SKU labels (Step 2)

Codes are issued from the `sku_sequences` counter with a single
`UPDATE … RETURNING` (never `MAX(code)+1`), so two simultaneous batches can never
collide. A prefix that has no counter yet is created on the fly
(`BAG-0001`, `BAG-0002`, …). Voiding a code sets `VOID` and **never** rewinds the
counter — a burnt number is never reissued on a physical item.

| Preset | Page | Grid | Labels/page |
|---|---|---|---|
| `avery_5160` (default) | US Letter | 3 × 10 | 30 |
| `avery_5163` | US Letter | 2 × 5 | 10 |
| `a4_3x8` | A4 | 3 × 8 | 24 |
| `thermal_50x25` | 50 × 25 mm roll | 1 × 1 | 1 |

Each label carries a QR code (error-correction level **H**, 4-module quiet zone) and the
human-readable code unless `include_text` is off. Cell sizes are clamped to the page, so
a preset can never draw outside the sheet. PDFs land in `data/labels/` and the path is
cached on the batch, so a second download streams the same file; `regenerate` rebuilds it
after a layout or QR-size change.

Everything on this screen is offline: no eBay, Gemini or R2 call is made.

## Photo ingestion (Step 3)

A scan is **two-phase**: first every file in `data/inbox` is inspected and a plan is built,
then the plan is applied in one transaction. `POST /ingest/scan {"dry_run": true}` runs only
the first phase, so you can see what *would* happen without moving a byte — and without
leaving a run behind. A real scan (manual or watcher-triggered) is recorded in
`ingestion_runs` with per-file detail rows (`/ingest/runs/{id}`), and a process-wide lock
makes scans single-flight so the watcher and a manual click can never race.

Per file the pipeline is:

1. **Read EXIF** — `DateTimeOriginal` (+ UTC offset) wins, otherwise the file's mtime is used
   and `captured_at_source` records which one it was. Photos are processed in `captured_at`
   order, which is what makes label-first grouping deterministic.
2. **SHA-256 dedupe** — a file whose hash already exists in `photos` is skipped as a
   duplicate (re-dropping the same photo into the inbox is harmless).
3. **Decode the QR symbol** — `zxing-cpp` first, `pyzbar` as fallback, then a preprocess pass
   (upscale + grayscale) for marginal label shots. A decodable code must resolve to an
   assignable `SKUs` row: an unknown code is parked as an orphan, and a `VOID` label parks
   itself *and* the photos that follow it instead of opening a product.
4. **Group label-first** — a QR-label photo *closes* the open product, *opens* a new DRAFT
   product for that SKU (`is_qr_boundary = true`, status `EXCLUDED`, so it never ends up in a
   listing's images) and every following non-QR photo is attached to it with `sort_index`
   1…n until the next label photo. Photos seen before the first valid label become
   `ORPHAN`.
5. **Normalise and file away** — the original is moved to `processed/{sku}/01.jpg…`
   (longest edge ≤ `PHOTO_MAX_DIMENSION`, EXIF orientation applied), a 400 px grid thumbnail
   goes to `derived/thumbs/{id}.jpg` and a 1024 px vision copy to `derived/ai/{id}.jpg`.
   Orphans are parked in `processed/_unassigned/` under
   `YYYYmmdd-HHMMSS-<sha8>.jpg` so the tray sorts chronologically.
6. **Assign orphans** — `POST /ingest/orphans/{id}/assign` with `{sku_code}` (or
   `{product_id}`) moves the photo into the product folder. A `GENERATED` code gets a new
   DRAFT product automatically; the first photo of a product becomes its `is_primary` image.
   Orphans you do not need can be deleted instead: `DELETE /ingest/orphans/{id}`,
   `POST /ingest/orphans/bulk-delete` with `{photo_ids}`, or `DELETE /ingest/orphans` for the
   whole tray. Each returns `{deleted_ids, deleted_count, remaining_count}`.
7. **Delete orphans safely** — the guard is strict: a photo must be in `ORPHAN` status with no
   product and not be a QR label shot, otherwise the request fails with
   `409 PHOTO_NOT_AN_ORPHAN` (bulk delete is all-or-nothing, so one bad id rejects the batch;
   an unknown id is `404 PHOTO_NOT_FOUND` with `missing_ids`). The transaction commits before
   any file is unlinked; only then are `processed/_unassigned/…`, `derived/thumbs/{id}.jpg` and
   `derived/ai/{id}.jpg` removed, and the empty `_unassigned/` folder is dropped with the last
   orphan. The inbox is never touched (a same-named file may have arrived there since) and
   nothing re-scans `_unassigned/`, so a deleted orphan cannot come back — re-dropping the
   same photo into the inbox simply ingests a new orphan with a new id. There is no undo or
   trash: deletion is permanent.

`GET /media/photos/{id}?size=thumb|full` streams the derived thumbnail or the stored
original, so the browser never needs access to `data/`.

The watcher (`watchdog`, `WATCHER_ENABLED=true` by default) debounces a burst of synced files
for `WATCHER_DEBOUNCE_SECONDS` and then runs the same scan, so a photo that lands while it is
running is ingested within a few seconds. It can be started and stopped from `/ingest`
without a restart, and its counters (`scans_completed`, `last_scan_at`, `last_error`) are part
of `/ingest/status`.

The `/ingest` page shows the watcher snapshot, manual scan / dry-run buttons, the documented
shooting order, paginated run history with expandable per-file detail, and the orphan tray
where each parked photo can be assigned to a SKU.

## Vision AI listing (Step 4)

`POST /products/{id}/generate` turns a product's photos into a draft title, description,
brand, category suggestion and item specifics. The call is **optional and copy-on-demand**:
the draft lands in `ai_generations` and the product row is updated from it, so nothing is
written twice and the model's raw JSON is always kept for auditing (`raw_response`).

* **Prompt = data, not code.** `prompt_templates` holds versioned system/user prompts and
  the response schema; `GET/PUT /ai/prompt-templates` swaps the active one without a deploy.
  Bumping `PROMPT_VERSION` seeds the new row as the active one and leaves the previous
  version in place, inactive, so rolling back is one `PUT` (an already-seeded row is never
  overwritten, so a hand-edited template survives a deploy). Seeding is idempotent: startup,
  `scripts/seed_prompt.py` and the tests can all run it.
  `listing.seo_rules` is rendered into the prompt *and* enforced afterwards by
  `enforce_listing_rules` (`app/services/listing_rules.py`): the title is clamped to
  `title_max_chars`, banned words are removed as whole words (the hard floor `rep`, `reps`,
  `replica`, `replicas` cannot be configured away), condition claims and packaging promises
  (`box`, `boxes`, `boxed`, `unboxed`, `packaging`, `bnib`, `bnwt`, …) are stripped, and the
  bare `product_code` is kept as exactly one final line. A Condition/Flaw section survives
  only when `product.notes` names a real flaw (negations such as “no flaws” do not count).
  The same rules are re-applied on the cached-generation path, on “apply an older draft”, and
  at approval/publish time. Manual edits are never silently rewritten: `PATCH /products/{id}`,
  `PATCH /inventory/{id}` and approval return a field-mapped `422 LISTING_COPY_INVALID` naming
  the offending term, while the product-code footer is auto-synced because it is derived data.
  The one rule that is scoped to the write is the empty description: “A description is
  required.” fires only when the patch itself sets or clears `description` (approval and
  publishing keep it unconditionally), so a notes or bin edit on a draft that has no copy yet
  still saves.
* **v2 copy contract (UK, plain text).** The active prompt (`v2`) asks for titles of 72–80
  characters (hard cap 80) in a UK slot order, British English throughout, no ALL CAPS or
  symbols, and descriptions of 120–220 words as plain text with 4–7 `- ` bullets. Model output
  is then tidied deterministically by `tidy_listing_copy` — light markdown and emoji stripped,
  `*`/`+`/`•` bullets turned into `- `, US spellings mapped to UK (`color` → `colour`,
  `center` → `centre`, case kept) — *before* the banned-word, condition and product-code
  passes, so the bare code footer stays the last line and no markdown hides a banned term.
  The tidy only touches AI output; manual edits are still validated, never rewritten.
* **Notes for AI are facts, not copy.** `products.notes` is the free-text field the seller
  uses for things the camera cannot see (measurements, material, colourway, flaws, code).
  It is rendered into the prompt as “Seller's notes — treat as fact”, fed to the input hash
  (so editing it invalidates the cache), and never published verbatim. It is the only thing
  that can justify a Condition/Flaw section.
* **Cache on the input hash.** Photos (`id` + hash, in order), notes, product code, prompt
  version and the SEO rules all feed the hash. Re-generating an unchanged product returns the
  stored draft with `cached: true` and costs no call; `{"force": true}` always rerolls, and
  editing a rule invalidates the cache because the rules are part of the hash.
* **Printed codes become verified facts (prompt `v5`, counted packs in `v6`).** Before the
  draft is written, a two-stage pre-pass runs (`gemini_model_lookup_enabled`, on by default):
  1. **identify** — a vision call transcribes the model / part / FCC / IC codes printed on the
     photos, character by character, and never interprets them; it also counts the physical
     units (`items`: two black PG-545XL cartridges and one colour CL-546XL is `2` + `1`);
  2. **resolve** — a grounded (`google_search`) call verifies what that code identifies, with
     the FCC/IC ID used as the fallback when a model number was misread (an OCR slip such as
     `M3N6RA` for `M3N5RA`). When the photos show a pack, the prompt says so and the answer
     verifies every unit with its own count and the pack's own MPN — a single unit's part
     number is never the pack size.

  Both answers are cached: `ai_identifications` per `(product, photo digest, identify prompt)`
  and `ai_model_lookups` per brand + code set + **pack signature** + lookup prompt version
  (`lookup_key`, e.g. `2xPG545XL+1xCL546XL`), so a 2-pack and a 3-pack of the same cartridges
  are two rows rather than one. A positive lookup never expires, a negative one expires after
  `GEMINI_LOOKUP_NO_MATCH_TTL_DAYS` (30), and a later unit whose label shows only part of the
  code set (no FCC ID in frame) still reuses the facts verified for the full set — but only
  when the cached row was verified for *at least* every code the new label shows, so a row
  verified for `PG-545` can never answer a label reading `PG-545XL`, `CL-546XL` and `PG-545`.
  Facts enter the prompt only through `model_lookup.validate_facts` — a matched candidate
  code, at least `GEMINI_LOOKUP_MIN_CONFIDENCE` (0.6), a real source URL and a brand/name
  overlap, and for a counted pack a multipack answer that covers every code and the same
  number of units — so a plausible-looking name can never be smuggled into the copy. The
  verified name, generation, MPN, pack contents and specs are woven into the prompt (and the
  aspect-fill prompt) as “Verified product facts…”, while included items and the type of any
  remote stay a photo question. The facts are kept on `ai_generations.resolved_facts` and
  shown in the review editor's **Verified facts** card with their sources.
* **Facts cached but wrong have an escape hatch.** `force` only re-rolls the prose from the
  facts already cached; `refresh_facts=true` (the card's **Re-read label & re-verify facts**
  button) ignores both caches and re-runs the two pre-pass calls, replacing the row in place.
  Cached hits are re-checked against the guardrail on read, so a row written before these rules
  existed is ignored rather than replayed.
* **Every pre-pass failure is a warning, never a failed draft.** No label photo, no printed
  code, no published match, a rejected match, an ungrounded model or an exhausted budget all
  degrade to the photo-and-notes draft with a message the reviewer sees — for example
  *“No printed model number found — photograph the label for verified specifics.”* The
  identify and lookup calls count against `GEMINI_DAILY_CALL_BUDGET` (recorded on
  `ai_generations.aux_provider_calls`, never a second generation row), and the pre-pass gives
  way before the draft: with a budget of one call per day, nothing is identified and the draft
  still runs.
* **Failures are data.** A provider error or a non-JSON reply is retried with exponential
  backoff and jitter (`GEMINI_MAX_RETRIES`, `GEMINI_RETRY_BACKOFF_SECONDS`,
  `GEMINI_RETRY_MAX_BACKOFF_SECONDS`, `GEMINI_RETRY_JITTER`), honouring a `Retry-After` hint;
  a permanent HTTP status (`400`/`401`/`403`) is not retried. `GEMINI_FALLBACK_MODEL`
  optionally names a second model tried only when the primary is still `503`/`429` after its
  retries (`GEMINI_FALLBACK_MAX_RETRIES`). Either way the failure is recorded as a
  `status=ERROR` generation with an `error_code` (`VISION_PROVIDER_ERROR` /
  `VISION_SCHEMA_INVALID`) — it never becomes an HTTP error, and a failed draft is never
  cached or applied.
* **Budget guard.** `GEMINI_DAILY_CALL_BUDGET` counts real attempts for the day; once it is
  spent, generation refuses with `429 AI_BUDGET_EXCEEDED` instead of silently billing.
* **Bulk jobs.** `POST /ai/jobs` returns `202` immediately and works through the batch in the
  background: one session and one try/except per product, so a product with no usable photos
  is marked `NO_PHOTOS` while the rest succeed. Only DRAFT products are regenerated — an
  approved/published item comes back as `ERROR` with `INVALID_STATUS` and costs no model
  call. An exhausted budget stops the job (remaining items stay `PENDING`) rather than
  half-failing it. The registry is in memory and pruned, so a restart forgets the job list
  while the generations survive.
* `POST /ai/preview-prompt` renders the exact system/user prompt and rule bullets for a
  product (with optional rule/notes overrides) without spending a call — the fastest way to
  see what a rule change actually does.

`VISION_PROVIDER=fake` runs the whole pipeline offline against a deterministic provider, and
`python scripts/seed_prompt.py` seeds the rules row and the active template without booting
the API (the app also does it on startup — both are idempotent).

## Local review queue (Step 5)

The review page (`/review`) is the human gate: it lists `DRAFT` products oldest-first, edits
one fully, and approves it for Step 6 to publish. Every call it makes is local.

* **Approval is a validation pass, not a button.** `approval_service` enforces the §4.4
  rules — title 1–80 chars, `price_cents > 0`, a condition, a category, at least one active
  photo — and returns `422 APPROVAL_VALIDATION_FAILED` with
  `details.fields = {"price_cents": "…"}` so the form can highlight exactly those inputs.
  A product that is already `APPROVED` is a `409`, not a `422` (it is a state conflict).
* **`storage_bin` and `product_code` never block approval** (plan decision A3). They stay
  editable in *any* status, including after `PUBLISHED`: the shelf position changes without
  the listing changing. A draft with no bin approves cleanly.
* **One photo is primary, always.** `PUT .../photos/order` replaces the whole order (the
  list must name every active photo exactly once), and `exclude`/`restore` are the only other
  writers of `sort_index` / `is_primary`. Excluding the primary promotes the next photo, and
  the QR label shot can never be restored into a listing.
* **Categories are verified twice.** When `ebay_categories` has rows for
  `EBAY_MARKETPLACE_ID` (after Step 6 syncs the taxonomy) the id must exist there *and* be a
  leaf — eBay creates an offer in a parent category but refuses to publish it, and that failure
  lands after the offer exists; while the cache is empty — Step 5 standalone — any non-empty id
  is accepted. Set `EBAY_CATEGORY_TREE_ID` to the tree of that marketplace (`3` for `EBAY_GB`,
  `0` for `EBAY_US`): the review picker only searches the cached tree.
* **The picker never ellipsises a path.** Long breadcrumbs wrap over two lines — the leaf name
  in bold, the full `full_path` underneath in small grey text, with the whole path in a `title`.
  Parent rows are rendered muted and inert, so only `is_leaf === true` categories can be clicked
  (eBay creates the offer and only then refuses to publish it). The chosen leaf's breadcrumb is
  echoed under the input and saved to `products.category_path` via `PATCH /products/{id}`, so it
  survives a reload; typing an id in the manual field clears it, because a typed id has no
  cached path to show.
* **History is append-only.** Approve, unapprove and archive each write one
  `product_status_history` row with `actor=USER`, which `/products/{id}/history` returns in
  chronological order.
* **Notes for AI save on their own.** The *Notes for AI* box sits at the top of the editor
  (the same `products.notes` column the prompt reads). It saves on blur via a notes-only
  `PATCH /products/{id}` that merges just `notes` (and `updated_at`) into the open detail, so
  flushing a note never discards a half-typed title or price, and a small "Saved" hint
  confirms it. Editable on `DRAFT`, `APPROVED` and `PUBLISH_FAILED`; read-only after that
  (the API answers `409 PRODUCT_NOTES_LOCKED`). List rows carry a `has_notes` flag so the
  queue can show a `notes` pill without fetching each detail.
* **A metadata edit never demands a description.** A freshly ingested draft has no title and
  no description until the AI pass writes them, and both `PATCH {notes}` (the on-blur save
  above) and `PATCH {storage_bin}` (the inventory put-away) have to work on it. The API
  therefore raises "A description is required." only when the patch itself writes or clears
  `description`. *Save draft*, the pre-AI flush, approve and the state transitions all send
  **only the fields the operator actually changed** (`dirtyPayloadFromForm`), so a blank draft
  takes its bin, quantity, notes and price before *Generate AI* writes the copy: the
  description is never sent unless the operator edited it — and an explicit clear of existing
  copy is still a field-mapped `422`. A save with nothing to send never leaves the browser. The
  rest of the copy guardrails (banned terms, Condition section, packaging promises, condition
  wording) run on every write, so clearing a note that justified a Condition/Flaw section is
  still a `422`. Approval and publishing keep the unconditional rule.
* **AI from the queue.** The editor's *Generate AI / Regenerate* calls
  `POST /products/{id}/generate` (saving unsaved edits first) and the history picker
  re-applies an older draft. That pre-AI flush sends only the changed fields — the same
  `dirtyPayloadFromForm` rule as *Save draft* — so the button can complete a draft whose
  description is still empty instead of tripping the rule above. The sidebar's four
  quick-filter chips ("No AI draft", "Drafts",
  "Ready to publish", "Everything") narrow the list, and each row has a checkbox feeding the
  sticky **batch action bar**: generate/regenerate AI, apply one postage preset, approve
  drafts, and a dry-run or live publish. Batch postage and approve call the routes above and
  render the per-SKU ledger (click a SKU to open it); AI runs as sequential ≤20-item
  `POST /ai/jobs` slices with a "Stop after current batch" control; publishing calls
  `POST /publish/run` with the selected ids and `trigger="REVIEW_BATCH"` and polls the run.
* **Generate all missing drafts.** Under the sidebar counters, *Generate AI for all missing
  drafts (n)* works the whole backlog: it reads `GET /products/missing-ai/ids` (every DRAFT
  without AI copy, ignoring the current search/bin filter and page), asks for confirmation
  when more than 20 items are queued, flushes any open draft notes first, and then runs the
  same sequential job slices and per-SKU result panel as the batch bar.
* **Keyboard:** `j` / `k` step through the queue, `a` approves — all ignored while a text
  field has focus, so typing a title never triggers them.
* `/stats` reports the live per-status counters plus `orphan_photos`, so the dashboard and
  the queue always agree.

## Category-required item specifics (ROADMAP P1)

eBay publishes, per leaf category, which item specifics ("aspects") a listing must carry and
which of them accept only a fixed set of values. That list is cached in
`ebay_category_aspects` and used in four places, all **local**: the review form, the approval
gate, the AI prompt and the published payload.

* **One cache, refreshed on demand.** `GET /api/v1/ebay/categories/{id}/aspects` answers from
  the cache and syncs once when it is empty (`?refresh=true` always re-fetches). The review and
  inventory forms call it as soon as a leaf category is picked, so the call budget is one per
  category, not one per listing. Both editors show a **Refresh** link next to the section
  heading: it is the escape hatch for a `SELECTION_ONLY` list eBay changed after it was cached.
* **The form teaches the rules.** Required aspects carry a `req` badge and a
  `SELECTION_ONLY` aspect becomes a dropdown of eBay's own values (a value the list no longer
  contains is kept selectable, so an older draft still shows what it says). A hint above the
  table names the required aspects that are still empty, and the picker beside *Add specific*
  offers the category's own aspect names (required first) so a required one is added with
  eBay's spelling — a custom name can still be typed.
* **Approval blocks what eBay would block.** `approval_service.check_item_specifics` adds an
  `item_specifics` entry to the same `422 details.fields` map: a required aspect with no value,
  or a `SELECTION_ONLY` value that is not on eBay's list. Three deliberate leniencies:
  `Brand` / `MPN` count as answered by `products.brand` / `products.product_code` (the publisher
  mirrors those columns into the aspects anyway), either spelling in `taxonomy.ASPECT_ALIASES`
  answers the other (`MPN` ≡ `Manufacturer Part Number`, which eBay varies by leaf and which
  the aspect-fill merge and the payload builder resolve the same way), and an **empty cache
  skips the check** — a draft stays approvable before anyone has looked the category up,
  exactly like the category check before the taxonomy sync.
* **Selection values are sent in eBay's spelling.** The mapper rewrites a case/padding-only
  mismatch (`nike` → `Nike`) in every payload it builds — publish, retry and the inventory
  editor — but never raises: an off-list value is left as written so eBay's own error stays
  legible, while the approval gate is what refuses it.
* **The inventory drawer inherits all of it.** `PATCH /api/v1/inventory/{id}` validates the
  edited aspects *before* the row is touched or an eBay call is spent, returning
  `422 ASPECTS_INVALID` with `details.fields.item_specifics`; the drawer shows that field
  message instead of the envelope's generic sentence.
* **The AI is told the vocabulary.** When a product has a category whose aspects are cached,
  the prompt gains a bounded block (≤ 25 aspects, ≤ 15 values each) listing required aspects and
  selection-only values, so a draft arrives with the right aspect names and on-list values. The
  aspects are part of `input_hash`, so picking a category — or refreshing its list — invalidates
  the cached draft instead of silently reusing one written blind.
* **Known limitation:** the first ingest of a photo set has no category, so that first draft has
  no aspect hints. Picking a leaf category in the review form warms the cache at no extra eBay
  cost, and *Regenerate* then produces the category-aware draft.

## Grounded category allocation (Session B)

The first AI draft no longer trusts the model's guessed category: a fresh generation asks eBay
Taxonomy **`getCategorySuggestions`** for the draft's title (eBay UK tree `3` when
`EBAY_MARKETPLACE_ID=EBAY_GB` / `EBAY_CATEGORY_TREE_ID=3`) and picks the top-ranked
**selectable leaf** against the cached `ebay_categories` tree.

* **One metered call per title, cached 30 days.** Answers live in `ebay_category_suggestions`
  keyed by `(category_tree_id, query_key)` (`EBAY_CATEGORY_SUGGESTION_TTL_DAYS`, default 30;
  `0` disables the cache). When the full 72–80 character title returns nothing, one shorter
  fallback query (first 6 significant words) is tried before giving up. A cache hit costs 0
  Taxonomy, Metadata or Gemini-aux calls.
* **Manual wins.** `products.category_source` records `"ai"` or `"manual"`; `NULL` on
  pre-0010 rows is treated as manual. Grounding only writes into an empty category, or
  re-rolls an `"ai"` category when `force=true`. A `PATCH` that sends `category_id` (and the
  chip endpoint below) marks the category manual.
* **Runner-up chips.** The 3–5 suggestions are stored on `products.category_candidates`
  (`{category_id, category_name, category_path, relevancy, selectable, source}`) and rendered
  as chips in `CategoryPicker`: leaf name + breadcrumb/relevancy tooltip, `AI pick` / `Manual`
  badge, non-leaf parents disabled. Clicking a chip calls `POST /products/{id}/category` and
  merges only category, condition and item specifics into the open form — unsaved
  title/description/notes edits survive the swap. Locked statuses
  (publishing/published/sold/ended/archived) return `409 PRODUCT_CATEGORY_LOCKED`; a cached
  parent category returns `422 CATEGORY_NOT_LEAF`.
* **Same-run specifics and condition.** On a grounded category change the draft's item
  specifics are filtered to the new leaf's cached aspects plus `Brand`/`MPN`; the leaf's
  aspects are fetched once on demand (`get_item_aspects_for_category`, 1 call, non-fatal) and
  the model's condition is mapped onto the leaf's Sell Metadata grades (e.g. `USED_GOOD` →
  `USED_EXCELLENT` when the category only publishes `3000`, with a warning).
* **One lightweight text-only aspect-fill call.** If a required aspect is still unanswered,
  one small Gemini call with no photos asks only for the missing aspects (bounded, required
  first, allowed values printed) and the answers are merged back with selection-only values
  canonicalised. The call is recorded on `ai_generations.aux_provider_calls`, which
  `calls_today` adds to the generation-row count so `GEMINI_DAILY_CALL_BUDGET` stays honest.
  Budget exhaustion or a provider error degrades to deterministic canonicalisation with a
  warning — the generation still succeeds.
* **Warnings, not failures.** eBay unconfigured / HTTP errors / zero suggestions / an empty
  local category tree (sync it in Settings) / failed aspect fill all come back in
  `GenerateResponse.warnings` and render as a non-blocking banner on `/review`.
* **Cache key.** `compute_input_hash` includes `category_id`, so changing category invalidates
  a cached draft.

## R2 hosting + eBay publishing (Step 6)

`/publish` is the only page that can spend money, so it is built around one number:
**`3 × ⌈N/25⌉` eBay calls per run** — `bulkCreateOrReplaceInventoryItem` →
`bulkCreateOffer` → `bulkPublishOffer`, one call per stage per chunk of 25. Images are
hosted on Cloudflare R2 and sent to eBay as **public CDN URLs**, so the Trading API's
image-upload endpoints are never used (`D8`), and a photo is uploaded exactly once.

### Setup once

```bash
cp .env.example backend/.env      # fill the R2_* and EBAY_* blocks
cd backend
python scripts/ebay_oauth_bootstrap.py     # prints the consent URL, exchanges the pasted code
# → paste the refresh token it prints into backend/.env, restart the API
python scripts/seed_ebay_cache.py --all    # policies (3 calls) + category tree (1–2 calls)
python scripts/seed_ebay_cache.py --aspects --category-ids 15687   # aspects, on demand
```

The consent URL asks for `https://api.ebay.com/oauth/api_scope` (Commerce Taxonomy: category
tree + item aspects) plus `sell.inventory`, `sell.account` and `sell.fulfillment`. **eBay cannot
widen a refresh token's grant**, so a token minted before the Commerce scope was added must be
re-minted with the script above. Until it is, the API falls back to the three `sell.*` scopes —
publishing keeps working, while category/aspect sync reports the missing `api_scope` and the
command that fixes it.

Everything above is also a button on `/settings`: **Test R2 Storage**, **Refresh Token**,
**Sync Policies**, **Sync Categories**. Policy ids resolve `app_settings['ebay.default_policies']`
→ `ebay_policies` cache → `EBAY_*_POLICY_ID`, so a run never touches the account API (`D10`).

### What a run does

1. **Validate** every `APPROVED` product again (cheap, local, no network).
2. **Upload** each active photo whose `r2_url` is still empty → `photos.r2_url` + status `UPLOADED`.
3. **Inventory items** in chunks of 25 → per-item `statusCode`/`errors[]` recorded.
4. **Offers** in chunks of 25 → `offerId` saved on the product + `product_listings` **and
   flushed immediately**, because eBay keeps the offer even when the next stage fails. A
   product that already carries an `ebay_offer_id` is refreshed with `PUT /offer/{offerId}`
   instead of being created twice.
5. **Publish** in chunks of 25 → `listingId`, `published_at`, `status = PUBLISHED`, history row.
6. **Reconcile** the meter: `publish_runs.actual_ebay_calls` vs `estimated_ebay_calls`; a
   mismatch is logged and written to `error_summary` rather than hidden.

* **A retry never trips over `25002` ("Offer entity already exists")**. eBay creates the offer
  in stage 4, so any failure in stage 5 leaves an offer behind that our ledger may not know the
  id of. Two guards fix that: the stored `ebay_offer_id` is refreshed with a `PUT` *before* any
  create call is spent, and a `bulkCreateOffer` that still answers `25002` with that message
  falls back to `GET /sell/inventory/v1/offer?sku=…` (matching `marketplaceId`), updates the
  offer it finds, saves the id and publishes it. Any other `25002` (eBay also uses that id for
  "invalid data") stays a per-item failure with eBay's own wording — a recovery never hides a
  genuinely broken payload. A recovered retry spends two extra calls (`GET` + `PUT`) instead of
  one `bulkCreateOffer`, and step 6 says so.
* **`brand` and `mpn` travel together** (eBay's `BrandMPN` rule). Both are resolved from the
  product's own columns *and* from `item_specifics` (case-insensitively, trimmed); a brand with
  no part number is paired with `Does not apply` and both are mirrored into `aspects`, so a
  listing never fails on a missing or unpairable Brand/MPN. A product with neither sends neither
  key. The mirror uses the **category's own aspect name**: a leaf that publishes
  `Manufacturer Part Number` and no `MPN` receives the value there (a stored `MPN` row is moved,
  never duplicated), because an aspect key the leaf does not list leaves its requirement
  unanswered.
* **The condition must be one the leaf category publishes.** Many categories offer only
  `New (1000)` and a single `Used (3000)`; sending `USED_GOOD` there is eBay's `25002` ("invalid
  condition") on the *whole* batch. `GET /api/v1/ebay/categories/{id}/conditions` reads Sell
  Metadata's `get_item_condition_policies` once per category (and feeds the Condition dropdown in
  both editors), and the mapper then collapses a granular used grade (`USED_VERY_GOOD`,
  `USED_GOOD`, `USED_ACCEPTABLE`) to `USED_EXCELLENT` when `3000` is allowed. Anything else is a
  local `422` that lists the permitted grades — before a single call is spent.
* **Dry run** walks steps 1–5 in memory — validation, policy resolution, both payloads, the
  chunk plan — and finishes with `actual == estimated` and **zero** HTTP requests.
* **Per-item isolation (`D12`)**: one rejected item becomes `PUBLISH_FAILED` with eBay's own
  `errors[]` on its `publish_items` row; the rest of the batch publishes, and *Retry failed*
  re-runs just those items.
* **Re-runs are safe**: `createOrReplace` is idempotent, cached `r2_url`s mean 0 new uploads,
  and already-`PUBLISHED` products are recorded as `SKIPPED`. A retry of a `PUBLISH_FAILED`
  product reuses the offer its first attempt created instead of asking eBay for a second one.
* **One active run per product**: `plan_run` skips any product already queued in a `PENDING`
  or `RUNNING` run (its item is not `SKIPPED`) and records the reason on a new `SKIPPED` row;
  only when no eligible product remains is the request itself a `409 PUBLISH_RUN_IN_PROGRESS`.
* `storage_bin` is never sent to eBay and never required to publish.

### Smoke checklist

| Check | Expected |
|---|---|
| `POST /publish/estimate` with 30 approved products | `total_ebay_calls = 6` (`3 × ⌈30/25⌉`) |
| `POST /publish/run {dry_run: true, wait: true}` | `status=COMPLETED`, `estimated == actual = 6`, 0 requests |
| `POST /publish/run {wait: true}` on 3 products | 3 `SUCCESS` items, `PUBLISHED` products, `ebay_offer_id`/`ebay_listing_id`/`published_at` set |
| Same run again | items `SKIPPED`, 0 eBay calls, 0 R2 uploads |
| One invalid item | only that product `PUBLISH_FAILED`, error JSON preserved, others `PUBLISHED` |
| `POST /publish/runs/{id}/retry-failed` | new run with exactly the failed items; a clean run returns `409` |
| Retry after a `bulkPublishOffer` failure | the stored offer is `PUT`, no second offer / no `25002`, `PUBLISHED` |

## Inventory management (Step 7)

`/inventory` is the other half of the eBay relationship: publishing pushes local state out, the
inventory tab pulls eBay's state back and lets you edit a live listing without leaving the page.

**Reads are free.** The table, the KPI bar and the drawer are one scan of `products` +
`product_listings` — 0 eBay calls, so search, filter and re-open as often as you like.

**Bins are local, free and editable in every status.** `storage_bin` is normalised on every
write (`" bin-a3 "` → `"BIN-A3"`, blank/whitespace clears it to `NULL`), and the same rule
drives the exact-bin and `has_bin=false` ("Unassigned") filters. The table has an inline bin
cell, a page-scoped checkbox column with a bulk **Put away / Clear bin** bar (one
`POST /products/bins/assign` call), a bin filter, and `Bin (shelf order)` sorting: natural
order (`A-2` before `A-10`, mixed numeric/alpha schemes compared by tagged tokens) with
unassigned last. Every bin write is 0 eBay calls and never changes status or writes history.
The review queue's sidebar has the same bin autocomplete plus an **Unassigned only** filter.

**Writes are priced, and the response says so.**

| Action | eBay calls | What happens |
|---|---|---|
| Inline price and/or quantity cell | **1** | `bulkUpdatePriceQuantity` for that one offer — a quantity edit writes the inventory item's `shipToLocationAvailability.quantity` *and* the offer's `availableQuantity` in the same request |
| Drawer save that changes copy | **2** | `createOrReplaceInventoryItem`, then `updateOffer` (with `listingDescription`, because `updateOffer` is a full replace) |
| Drawer save that changes both | **2** | the same two calls — the offer replace already carries the new price/quantity |
| Drawer save on an unlisted product | **0** | stored locally, with a warning |
| Saving a purchase cost / postage estimate | **0** | local money: stored, never sent, and no "saved locally only" warning |
| End listing | **1** | `withdraw` the offer, product becomes `ENDED` with an audit row |
| Sync from eBay | `1 + ⌈items/100⌉ + N_skus + ⌈orders/100⌉` | item pages + **one offer lookup per SKU** + order pages (eBay cannot page the offer feed) |
| Open the dispatch pick list | **0** | a local read of `dispatch_units`, written by the last sync |
| Mark a pick as pulled | **0** | stamps `picked_at`; the row stays for the pack history |

**The dispatch pick list answers a different question.** `quantity_sold` says *that* units sold;
`dispatch_units` says *which parcel is still on the shelf*. One row per `(eBay order, SKU)` — eBay
sometimes splits the same SKU across two line items, and the picker still walks to the bin once, so
they are summed. `GET /api/v1/dispatch` returns the rows in shelf-walk order — natural bin order,
unassigned (including whitespace-only labels) last, oldest parcel first inside a bin — with the
SKU, the title, `storage_bin`, `to_pick` and `available`; the table adds a heading each time the
bin changes; `POST .../pick` stamps the row and is idempotent (a double tap on a phone with no
signal keeps the first moment). `picked_at` is a stamp, not a delete, so a later sync can never put
a pulled unit back on the list, and `available` is read from the product's current quantity at
request time — never stored — so this table and the stock table can never disagree. A red
`available` means the shelf cannot cover the pick.

### Unified dispatch queue — eBay + Vinted (Phase 2B)

`/api/v1/dispatch` is the warehouse's one pick list across both channels (route `/dispatch`,
"Dispatch" in the side nav). `dispatch_units` keeps one table, keyed `(channel, order_ref, sku_code)`.
The legacy `/inventory/dispatch` routes were retired in the dispatch overhaul (Phase 1); `/inventory`
now carries a one-line link to `/dispatch` instead of a second table.

- **0 outbound calls.** `GET /dispatch`, the six stage routes (`pick`/`unpick`, `pack`/`unpack`,
  `dispatch`/`undispatch`) and `POST /dispatch/vinted/refresh` only read/write SQLite. Vinted rows
  are derived from the local mirror — by `POST /vinted/sync` (reported as
  `dispatch_units_recorded`) and, on demand, by `POST /dispatch/vinted/refresh` — and the Dotb sync
  remains the only route that calls Dotb.
- **Every stage is a stamp (migration 0023).** `picked_at` → `packed_at` → `dispatched_at`, each
  set once, idempotent, never overwriting an earlier stamp, and always read as
  `picked_at <= packed_at <= dispatched_at` (a stage tapped out of order backfills the ones it
  implies). `stage` is derived from them — `OPEN` / `PICKED` / `PACKED` / `DISPATCHED` — never a
  stored column. The queue's default list is **every parcel not yet dispatched**, so ticking
  *Picked* keeps the row on screen with its *Packed* action; the page's stage tabs (`Active`,
  `To pick`, `Picked`, `Packed`, `Dispatched`, `All`) replace the old "Show picked (last 7 days)"
  checkbox. `unpick` / `unpack` / `undispatch` clear only what they name (plus any later stamp
  that implied it), and `open_total` still counts unpicked rows only.
- **A bought label is not a dispatch (migration 0025, overhaul Phase 1).** When eBay reports the
  order or a line `FULFILLED`, the same `getOrders` page already carries the shipment
  (`shippingCarrierCode`, `shipmentTrackingNumber`, `shippedDate`) and the buyer
  (`fulfillmentStartInstructions[].shippingStep.shipTo.fullName` / `.postalCode`), so the inventory
  sync stamps `label_purchased_at` and stores `carrier_name` / `tracking_code` / `buyer_name` /
  `buyer_postcode` — 0 extra calls, no `fulfillmentHrefs` follow-up. It **never** writes
  `picked_at` / `packed_at` / `dispatched_at`: those are the operator's, so a parcel with a label
  is *label ready* and still on the queue until somebody taps *Dispatched*. A
  `PARTIALLY_FULFILLED` order only labels the line whose `lineItemFulfillmentStatus` says
  `FULFILLED`; anything unknown or missing degrades to `None` and leaves the row open. Historical
  rows were backfilled: an `EBAY` row already dispatched was dispatched *because* the feed said
  `FULFILLED`, so `label_purchased_at = dispatched_at`; a hand-tapped `VINTED` dispatch proves
  nothing about postage and stays `NULL`. `label_purchased_at` is orthogonal to `stage`, and none
  of `unpick` / `unpack` / `undispatch` clears it. The buyer details fill and refresh but are never
  overwritten with a blank.
- **One capped follow-up call when the feed is silent.** An order whose payload carried no inline
  `shipments[]` can still be followed up with `GET /sell/fulfillment/v1/order/{orderId}/shipping_fulfillment`
  (one metered call per order) so its carrier, tracking number and label date are captured. It is
  switched by `EBAY_LABEL_DETAIL_ENABLED` (default `true`) and capped per sync by
  `EBAY_LABEL_DETAIL_MAX_CALLS` (default `10`); the estimate prices it in `label_calls` (the open
  untracked eBay rows, capped) and the sync reports what it actually spent. An order whose tracking
  number is already stored is **skipped**, so a second sync inside the lookback window spends
  nothing on parcels it already knows, and a refused lookup degrades the run instead of failing it.
  The inline `shipments[]` always wins: the paid answer is only ever a fallback.
- **"Dispatch all packed" closes a packing session.** `POST /api/v1/dispatch/packed/dispatch` stamps
  `dispatched_at` on every `PACKED` row and counts the rest: `already` for parcels that had left,
  `skipped` for rows that were not packed (never advanced), and `without_label` for parcels with no
  label on record — a warning, never a block, because posting with the shop's own postage is
  legitimate. Idempotent and 0 calls.
- **Selling out is read from whichever eBay count answers (0023 sync fix).** `GET /inventory_item`
  is the documented source of `availability.shipToLocationAvailability.quantity`, but the paged
  collection has been seen without that block. The same run's per-SKU offer lookup carries
  `availableQuantity` and `listing.soldQuantity`, so a published offer at 0 units with a sale —
  `listing.listingStatus: "OUT_OF_STOCK"`, `soldQuantity: 1` — is marked `SOLD` instead of staying
  live, and `quantity_sold` survives a sale older than `EBAY_SALES_LOOKBACK_DAYS`. An out-of-stock
  listing with **no** sale is never marked sold.
- **Vinted eligibility is an exclude-list.** A Vinted order is pickable when it is `IN_TRANSIT`
  **and** its `normalized_status` is not `shipped`; `packed`, an unknown status and a missing one all
  stay pickable, so a new Dotb status can never silently hide work. One Vinted item row is one unit
  (the mirror has no quantity column); two lines of the same SKU on one order are two units of one
  row. The shelf position is always `products.storage_bin` — never the Vinted item's own `location`.
- **Unlinked Vinted lines are surfaced.** A pickable Vinted item whose SKU resolves to no catalogue
  product cannot become a pick row (there is no bin to walk to). It is reported instead as
  `unlinked_vinted_count` / `unlinked_vinted_items` (capped at 50, non-financial) and shown in a
  collapsible warning panel on the page. A product linked by id whose mirror row carried a blank SKU
  falls back to `products.sku_code` before a line counts as unlinked.
- **The staff boundary is strict.** No dispatch response carries a money field — the tests assert
  the exact key set of every row and recurse through every payload refusing any key that names
  money — and the dispatch surface imports no `finances`, `xero`, `invoicing`, payout or invoice
  module (`tests/test_dispatch_api.py` guards both). Fulfillment details (`thumbnail_url`,
  `buyer_name`, `buyer_postcode`, `account_login`, `shipping_deadline_date`, `carrier_name`,
  `tracking_code`, `shipping_label_url`, `label_purchased_at`, `label_ready`) are a read-only local
  join: the product's primary photo (falling back to the Vinted item thumbnail), the Vinted mirror's
  own columns, and — on eBay — the `shipTo` and shipment the orders feed reported when it marked
  the parcel `FULFILLED` (migration 0025). There is still no eBay buyer mirror, so `account_login`
  and the label URL stay `null` on that channel, and reading a label link never orders one.
- **Print — the Pick & Pack sheet.** The page has a Print button and `@media print` hides the app
  chrome, the toolbar, the row actions and the page's own header, so what comes out is the rows
  currently on screen (the Active tab prints the active queue, never the dispatched history) in
  **bin order**, under a print-only heading with the date, the row/unit/parcel counts and the
  label-ready vs no-label split. Each row keeps its **product thumbnail**, shows **Bin** as a
  prominent chip, **highlights `Qty > 1`** (amber `2×`), and carries the SKU, title, order id,
  buyer name + postcode, carrier + tracking (monospace, easy to match at a glance) and the
  **Label ready / No label** chip. A print-only `☐ Picked / ☐ Packed` column replaces the action
  buttons, `thead { display: table-header-group }` repeats the headings on every sheet, `tr {
  break-inside: avoid }` keeps a row whole and `@page { margin: 12mm }` sets the paper margin. The
  screen sorts by bin too, so the paper and the screen never disagree.

**Polling is opt-in.** `EBAY_BACKGROUND_SYNC_MINUTES=0` (the default) starts nothing: eBay is read
when the operator asks, so an idle app makes **zero** metered calls. Any positive value starts one
daemon thread in `app/workers/ebay_sync.py` that runs the same `sync_inventory()` every N minutes —
one run at a time (an overlap is counted in `skipped_overlaps`, never stacked against the same rate
limit), the first run one interval after startup, and a refused order feed or dead token is
recorded on the worker's status instead of killing the thread.

**States are derived, never stored:** `LIVE` (published, in stock), `OUT_OF_STOCK` (published at
0 — eBay keeps the offer live), `SOLD` (sold out / eBay says sold), `ENDED` (withdrawn), and
`NOT_LISTED` (no offer yet).

**Sync properties worth knowing**

* The item and order collections are paged (`EBAY_SYNC_PAGE_SIZE`) and capped
  (`EBAY_SYNC_MAX_PAGES`). The offer collection **cannot** be paged — eBay requires a `sku` and
  answers `25707` without one — so a run is `1 + ⌈items/100⌉ + N_skus + ⌈orders/100⌉` calls (the
  leading `1` is the token exchange) and the response reports the metered count it spent.
* A `404` on a SKU's offers is a state, not an error: the inventory item simply has no offer yet
  (`NOT_LISTED`). A SKU eBay *refuses*, on the other hand, is reported in `errors` and on that
  row's `last_sync_error` — one malformed SKU never aborts the run.
* `quantity_sold` comes from the Sell Fulfillment orders feed (`EBAY_SALES_LOOKBACK_DAYS`), the
  only place eBay says how many units left the shelf; refunded orders do not count. The larger of
  that count and the offer's own `listing.soldQuantity` is kept, so a sale older than the window
  is still a sale.
* Label details are the one optional extra spend: `EBAY_LABEL_DETAIL_ENABLED` (default `true`)
  allows a capped per-order `GET /sell/fulfillment/v1/order/{orderId}/shipping_fulfillment` for
  parcels whose feed payload carried no inline `shipments[]`, and `EBAY_LABEL_DETAIL_MAX_CALLS`
  (default `10`) bounds it per sync. `POST /inventory/sync/estimate` prices it in `label_calls`
  and the sync reports the calls it actually spent; orders already tracked locally are skipped.
* The quantity comes from `availability.shipToLocationAvailability.quantity` when the inventory
  item carries it, else from the offer's `availableQuantity` — the paged collection has been seen
  without the availability block, and a missing count is not a zero. When eBay reports **both**
  the smaller one wins (`min(item, offer)`), so a stale count on either resource cannot inflate
  stock — which is why a quantity edit writes both halves in one `bulkUpdatePriceQuantity`
  request (writing only the offer left the item at its old count and the next sync reverted the
  edit).
* A `403` on the orders feed (a refresh token minted before `sell.fulfillment`) degrades rather
  than fails: quantity and status still sync and the response carries `orders_error`.
* An omitted eBay quantity means "unknown", never `0`, so a partial response cannot mark your
  catalogue sold out.
* Status changes that come from eBay (`SOLD`, `ENDED`, a listing that turns out to be live) are
  appended to `product_status_history` with `actor=EBAY`.

### Stale stock end & recreate (search refresh, P7)

eBay sorts search results by "newly listed", so a tee that has sat unsold for weeks drifts down
the results pages. The refresh that keeps every photo, aspect and offer id intact is to
**withdraw the offer and publish it again**: same `offerId`, same SKU, same inventory item, a new
`listingId` and a fresh "listed" timestamp. `app/services/inventory_refresh.py` is the whole
feature; the `/inventory` page reaches it through `POST /inventory/refresh/estimate` (0 calls)
and `POST /inventory/refresh`.

| Stage | Call | When it is spent |
|---|---|---|
| 1 | `POST /offer/{offerId}/withdraw` | always — **except** when resuming a row that already withdrew |
| 2 | `PUT /offer/{offerId}` | only when the price changes (markdown applied, or the price differs) |
| 3 | `POST /bulk_publish_offer` | `⌈N/25⌉` for the batch |
| 4 | `POST /ad_campaign/{id}/bulk_create_ads_by_inventory_reference` | only when a campaign is linked, auto-advertise is on and an item resolves to a 2%+ rate; **never fatal** |

So one item costs `1 (+1) + ⌈N/25⌉` calls — **25 items with a markdown cost 51 calls**, not 75.
The estimate is the *same* plan the executor runs (`plan_refresh` is the only definition of the
maths), and it spends **0** calls, so the dialog re-quotes on every keystroke.

**Withdraw comes first because eBay requires it.** `PUT /offer/{offerId}` is refused while the
offer is published (a live listing's price moves through `bulkUpdatePriceQuantity`), and
`bulk_publish_offer` needs an unpublished offer. The refresh is repricing a listing that is
about to be relisted, so stage 1 is not a nicety. The test fake enforces the same rule
(`enforce_withdraw_before_repricing`: a price-changing `PUT` on a live offer answers `25109`), so
"withdraw < PUT < publish" is proven in `fake.call_log` rather than assumed.

**Optional markdown, optional floor — and a floor only exists to clamp a markdown.**
`markdown_pct` (0–90) cuts the price with `pricing.discounted_price_cents` (Decimal,
`ROUND_HALF_UP`, never below 1p). `min_margin_pct` is optional: `null` means "no floor", `0` means
"never below break-even", and it is read **only** when `markdown_pct > 0` — so recreating a
listing at today's price is one click with no COGS, and neither is a floor-less markdown. When
both are set the floor is priced with `pricing.minimum_price_for_margin` — a binary search over
whole pence on the same arithmetic `compute_margin` reports (so a 30% floor really shows ≥ 30.0%
in the table) — and the markdown stops there. Worked example, seeded assumptions (12.8% + 30p,
`small_parcel` postage cost 295p, no ad): cost 800p, price 3000p, markdown 60%, minimum margin
45% → 60% off is 1200p, but the 45% floor is 2371p, so the listing is republished at **2371p**
(31.00 → 23.71). A price that is *already* below the floor is **never raised**: no markdown is
applied, no `PUT` is sent, the row is flagged `BELOW_FLOOR` and the listing is still relisted at
today's price. In the dialog the minimum-margin field starts blank and is disabled until a
markdown is typed, and it is sent as `min_margin_pct: null` while it stays blank or unused.
(`target_margin_pct` is still accepted as an alias of `min_margin_pct` on the request.)

**Stale clock and targeting.** `products.refreshed_at` (migration `0012_stock_refresh`) is Day-0
of the stale clock: the age shown in the table and filtered on is
`COALESCE(refreshed_at, published_at)`. `GET /inventory?stale_days=30` keeps **`LIVE` listings
only** (an out-of-stock or ended row is not stock a refresh would act on), and the chips
(Any age / 30d+ / 60d+ / 90d+) plus `sort=stale` are server-side because the table is paginated.
`POST /inventory/refresh {"stale_days": 30}` auto-targets those rows, stalest first, capped at
25 per run (`overflow` reports the rest). Explicit `product_ids` are capped at 25 as well.

**Guardrails (0 calls, checked in this order):** `NOT_FOUND`, `STATUS_LOCKED` (a non-live,
non-resumable status), `PUBLISH_IN_FLIGHT` (queued in an active publish run),
`NO_OFFER`, `SOLD`, `ALREADY_ENDED`, `OUT_OF_STOCK` (quantity 0), `OPEN_ORDER` (an unpicked
`dispatch_units` row — never end a parcel still owed to a buyer), `NO_PRICE` (no price = nothing
to relist), `NO_COST` (**only** for `cost_cents = NULL` *with* `markdown_pct > 0` *and* a
`min_margin_pct` set — NULL is not zero, so that one floor cannot be priced; clear the floor or
add the cost). A listing without a cost therefore recreates cleanly at its current price, and a
markdown without a floor does too. Skipped rows are reported per item and cost nothing.

**Crash safety and resume.** Each stage commits before the next starts: after stage 1 the listing
row is `CREATED` with the dead `ebay_listing_id` cleared (it moves to
`products.previous_listing_id`) and the old ad state cleared (`ad_id = NULL`, `ad_status = ENDED`);
stage 2 stores the new price only after eBay accepted the `PUT`; stage 3 writes the new
`listing_id`, `refreshed_at` and `refresh_count`. A failure **after** the withdraw is recorded as
`ENDED` with the offer id kept, so the inventory row shows `refresh_pending` and the next refresh
resumes at stage 2 with **no second withdraw call** — whether the product status is `PUBLISHED`
(a crash between stages) or `ENDED` (a failed republish).

### Two-way Seller Hub sync (P8)

Manual eBay-side edits now reconcile back into `products` + `product_listings` without silently
overwriting the operator's work. Migration `0013_seller_hub_sync` adds `inventory_sync_runs`,
`listing_sync_changes`, `product_listings.drift_fields` / `drift_detected_at` /
`missing_on_ebay_at` and seeds `app_settings['ebay.sync_policy']`.

**Scopes and calls.** A catalogue run walks the item collection once and looks offers up only
for app-linked SKUs (`include_untracked=true` opts into eBay-only SKUs); an orders page is read
unless `include_orders=false`. A selected run (`product_ids`, ≤25) and a single-row run are
targeted: one item GET + one offer lookup per listing (2 calls; +1 only with the orders feed).
`POST /inventory/sync/estimate` is local and costs **0 calls**, so the `/inventory` dialog quotes
the exact count before it runs. The UI passes `include_orders: false` for row and selected sync;
the catalogue dialog defaults it on (it also refreshes the pick list).

**Skip codes (checked first, 0 calls):** `STATUS_LOCKED` (DRAFT/APPROVED/ARCHIVED),
`PUBLISH_IN_FLIGHT` (queued in an active publish run), `REFRESH_PENDING` (a refresh withdrew and
never republished), `NOT_LISTED` (no offer), `NO_SKU`. `PUBLISHING`/`PUBLISH_FAILED` without an
active run stay in scope. A skipped row is reported in `skipped[]` — a single-row sync of a
protected product returns `skipped[]` with 0 calls rather than `409`.

**3-way merge for price and quantity.** `product_listings.price_cents` / `quantity` is the
common ancestor, so local-only changes are a no-op, eBay-only changes are applied (+ an
`APPLIED_FROM_EBAY` change row) and a both-sides change is a `CONFLICT` that keeps the local
value and opens one row (refreshed, never duplicated, on later syncs). Legacy rows with
`last_synced_at IS NULL` adopt eBay's values as the baseline. Anything else local-only —
`cost_cents`, `postage_cost_cents`, `storage_bin`, `notes`, `postage_preset`, `ad_rate_pct`,
`product_code`, category names, photos, `fulfillment_policy_id` — is never written by sync.

**Content drift is flag-only by default.** Title, description, item specifics (Brand/MPN are
excluded — they mirror `brand`/`product_code`), condition and category are compared with eBay's
answer. By default each drifted field is flagged on the listing (`drift_fields`) and as an open
`CONTENT` row in the change ledger; nothing is overwritten. Setting
`ebay.sync_policy.auto_pull_content = true` (Settings → Seller Hub sync policy) applies the eBay
value locally instead. Reverting the listing on eBay self-heals the flag: open rows close as
`AUTO_RESOLVED` and `drift_fields` clears.

**Externally ended offers.** A PUBLISHED listing that comes back `UNPUBLISHED` (or with
`listingStatus` `ENDED`/`INACTIVE`) is treated as ended on eBay: product `ENDED` (audited,
`actor=EBAY`), listing `offer_status = ENDED`, the dead listing id archived into
`previous_listing_id`, `ebay_listing_id` cleared, and any Promoted Listings ad cleared
(`ad_id = NULL`, `ad_status = ENDED`). It never lights up `refresh_pending`.

**Missing listings and grace.** When eBay returns neither an item nor an offer for a still
`PUBLISHED` listing it is flagged `missing_on_ebay_at` with an open `LISTING_MISSING` row
(already `ENDED`/`SOLD` items are never re-flagged). If it reappears, the flag clears and the
row auto-resolves. After the grace window (`ebay.sync_policy.missing_grace_minutes`, default 60,
falling back to `EBAY_SYNC_MISSING_GRACE_MINUTES`; 0 ends on the first miss) the sync marks it
`ENDED` with the same cleanup; `auto_end_missing = false` keeps it flagged instead. The policy is
read at runtime, so a Settings edit applies on the next sync without a restart.

**Resolving changes.** Open rows (`resolution == CONFLICT`) are listed in the expandable
**Seller Hub changes** panel and in the drawer's **Seller Hub changes** section. **Use eBay**
(`PULL_LOCALLY`, 0 calls) updates product + listing ancestor without running copy/aspect
validators and recomputes `drift_fields`; **Keep mine** (`PUSH_LOCAL`) writes eBay first (1 call
price/quantity, 2 calls copy), marks `PUSHED_TO_EBAY` and recomputes drift; **Ignore**
(`ACKNOWLEDGE`, 0 calls) closes the row and keeps the local value; **Mark ended** (`MARK_ENDED`)
ends a missing listing with the id/ad cleanup.

### Smoke checklist

| Check | Expected |
|---|---|
| `GET /inventory` after publishing 3 items | `total=3`, `counts.live=3`, 0 eBay requests |
| Edit a price cell on a live row | `ebay_calls=1`, one `bulkUpdatePriceQuantity` request, no inventory-item PUT |
| Edit a quantity cell on a live row | the same single call, carrying **both** `shipToLocationAvailability.quantity` and `offers[0].availableQuantity` |
| Sync right after a quantity edit | `products_updated=0`, no `QUANTITY` change row, the local count stands (eBay's item and offer agree) |
| Save a title/description change in the drawer | `ebay_calls=2`, one inventory-item PUT + one offer PUT carrying `listingDescription` |
| Set quantity to `0` | row stays `LIVE`-ish as `OUT_OF_STOCK`, `counts.out_of_stock` = 1 |
| `POST /inventory/{id}/end` | `ebay_calls=1`, product `ENDED`, history row `actor=USER`; ending twice → `409` |
| `POST /inventory/sync` with a `403` orders feed | `200` with `orders_error`, quantities still updated |
| `POST /inventory/sync` call count | 1 item page + one offer lookup per SKU + 1 order page; **no** `GET /offer` without a `sku` |
| `GET /api/v1/dispatch` after a sync that saw an order | one row per order and SKU, `to_pick` summed, 0 eBay requests |
| `POST /api/v1/dispatch/{id}/pick` twice | second call is `200 already_picked=true` with the same `picked_at`, `remaining` drops once |
| A `FULFILLED` eBay order on the orders feed | `label_purchased_at`, `carrier_name`, `tracking_code` and `buyer_name`/`buyer_postcode` stored, row still `OPEN`, 0 extra eBay calls |
| `POST /api/v1/dispatch/packed/dispatch` | only `PACKED` rows stamped (`dispatched`, `already`, `skipped`, `without_label`), `GET /dispatch?stage=DISPATCHED` shows them |
| A row whose product has less stock than `to_pick` | `available` < `to_pick`, counted in `short`, shown red in the table |
| `POST /inventory/refresh/estimate` on a live row | `200` with `eligible=1`, `ebay_calls=3` (with markdown) and **0** eBay requests recorded by the fake |
| Refresh a live row that has no `cost_cents`, markdown `0` | one click: `eligible=1`, `ebay_calls=2`, price unchanged, no `NO_COST` — the margin field is disabled and sent as `null` |
| `POST /inventory/refresh` with a markdown | `ebay_calls=3`, fake call log shows `withdraw → PUT → bulk_publish_offer`, the listing id becomes `…-2`, `refresh_count=1`, `previous_listing_id` is the old id |
| Refresh whose republish is refused | row `FAILED PUBLISH_FAILED`, product `ENDED`, `refresh_pending=true`, offer id kept; the next refresh spends **1** call (publish only) and returns it to `LIVE` |
| `GET /inventory?stale_days=30` | only `LIVE` rows at least 30 days old (an out-of-stock or ended row is excluded), 0 eBay requests |
| `POST /inventory/sync/estimate` | 0 eBay requests; `eligible`/`skipped` per row and pooled `inventory_calls`/`offer_lookups`/`orders_calls` |
| `POST /inventory/{id}/sync` with `include_orders:false` | `ebay_calls=2`, no orders request, `run_id` recorded and visible in `GET /inventory/sync/runs` |
| Sync a row with a local-only price change | local price kept, `products_updated=0`, no `PRICE` change row |
| Sync a row where both sides changed the price | local price kept, `conflicts=1`, one open `PRICE` `CONFLICT` row (not duplicated on the next sync) |
| Sync a row whose eBay title/description changed | product copy unchanged, `drift_fields` lists the fields, `GET /inventory?has_drift=true` returns it; reverting on eBay clears the flag |
| Sync a PUBLISHED row whose offer comes back `UNPUBLISHED` | product `ENDED`, listing `ENDED`, no `refresh_pending`, listing id archived, ad cleared |
| Sync a missing PUBLISHED row, then restore it on eBay | flagged + open `LISTING_MISSING`; on reappearance `missing_on_ebay_at` clears and the row is `AUTO_RESOLVED` |
| Missing row with `missing_grace_minutes=0` (policy) | auto-`ENDED` with id/ad cleanup, `LISTING_MISSING` → `MARKED_ENDED`, `STATUS` row recorded |
| Resolve a `PRICE` conflict with `PULL_LOCALLY` / `PUSH_LOCAL` | pull: product + listing ancestor updated (0 calls); push: 1 `bulkUpdatePriceQuantity` call, `PUSHED_TO_EBAY` |
| Single sync of a DRAFT/refresh-pending row | `200` with `skipped[]` and `ebay_calls=0`, no eBay requests |

## Vinted via Dotb (ROADMAP P2-12) — mirror, invoicing, payouts

Vinted is read through the **Dotb Public REST API v1** and never written to: every row below is a
local mirror or a local accounting record, and the only route that talks to Dotb is
`POST /api/v1/vinted/sync`. The whole feature is **dormant until `DOTB_API_TOKEN` is set** (a blank
token means `GET /vinted/sync/status` reports `configured=false` and no Dotb call is ever made) and
every write method on the provider raises `VintedWriteDisabledError` **before the socket** while
`VINTED_WRITE_ENABLED=false` / `VINTED_DIRECT_PUBLISH_ENABLED=false`. Three migrations carry it:
`0018_vinted_orders_and_invoicing`, `0019_vinted_invoicing_and_vat_treatments` and
`0020_vinted_payouts_and_dispatch_channel`.

**The mirror (Phase 1A)** — `vinted_accounts`, `vinted_orders`, `vinted_order_items`,
`vinted_events`, `vinted_sync_runs`:

* **`POST /vinted/sync` is the one sync path** (`app/services/vinted/sync.py`): accounts, then
  orders over the `VINTED_SYNC_LOOKBACK_DAYS` window (re-reading `VINTED_SYNC_OVERLAP_DAYS` before
  its start, so a late status change at the boundary is never missed), one `GET /orders/{id}`
  refresh per new or changed order (capped by `VINTED_MAX_ORDER_REFRESHES`, which keeps a 60-day
  backfill inside Dotb's 60 requests/minute budget), then events. It reports `dotb_calls`,
  `accounts_synced`, `orders_fetched`/`created`/`upserted`, `items_upserted`/`removed`,
  `products_linked`, `events_fetched`/`processed`/`ignored`/`failed`, `orders_cleared`,
  `invoices_issued`, `credit_notes_issued` and `dispatch_units_recorded`, and stores its run row.
  A body of `{"lookback_days": N}` overrides the window. `409` when the token lacks a read scope,
  `422` when the token is blank or the lookback is out of range, `502` when Dotb errors.
* **Lifecycle** is derived locally (`VintedOrderLifecycle`): `IN_TRANSIT` → `DELIVERED_HOLD`
  (inside `VINTED_CLEAR_HOLD_DAYS`, with `estimated_clear_at` stamped) → `CLEARED_AVAILABLE` →
  `WITHDRAWN` once a payout batches the order, with `RETURNED_REFUNDED` and `CANCELLED` beside it.
* **Events** arrive two ways and dedupe on one key: the poller's `GET /events` and the dormant
  Standard Webhooks receiver `POST /vinted/webhooks/dotb` (signature verified against
  `DOTB_WEBHOOK_SECRET`, `event_id` from the body's `id` with the `webhook-id` header as fallback,
  `401` on a bad signature, `422` while the secret is blank). The receiver stores and acknowledges;
  the next sync processes what it stored.
* **Pull-only by default:** `VINTED_BACKGROUND_SYNC_MINUTES=0` means no timer
  (`app/workers/vinted_sync.py`) — Dotb is read when the operator presses **Sync** on `/vinted`.

**VAT invoicing (Phase 1B)** — `vinted_invoices`, driven by `app_settings['accounting.seller_identity']`
and `app_settings['accounting.vinted_invoicing']` (both editable on `/settings`):

* **Numbering and PDFs:** `VIN-…` invoices and `VCN-…` credit notes from independent counters, the
  seller block frozen into `seller_snapshot`, and the stored snapshot rendered by
  `GET /vinted/invoices/{invoice_number}/pdf` — so a reprint is identical even after the settings
  change. `uq_vinted_invoices_order_doc` makes an order invoice once and credit at most once.
* **VAT resolution, failing safe to `STANDARD`:** the order-item override
  (`PATCH /vinted/orders/{dotb_order_id}/items/{dotb_order_item_id}`, refused `409` once the order
  has an invoice) → `products.vat_treatment` → `accounting.vinted_invoicing.zero_rated_catalog_ids`
  → the default. A VAT-registered seller left at `vat_rate_pct` 0 falls back to the UK 20% standard
  rate; an unregistered seller charges none. A line whose SKU resolves to no catalogue product puts
  the order on a VAT-review hold (`hold_unlinked_for_vat_review`) rather than guessing.
* **Generation:** `POST /vinted/invoices/generate` issues every due invoice (or just the named
  `dotb_order_ids`), reports its `skipped[]` reasons and, in the same run, the one linked credit
  note owed for any invoiced order since refunded or cancelled;
  `POST /vinted/invoices/{invoice_number}/credit-note` does one by hand. The tax point is the
  clearing date (cash basis), not the order date.

**Payout ledger (Phase 2A)** — `vinted_payouts`, `vinted_payout_adjustments`,
`vinted_orders.vinted_payout_id` / `withdrawn_at`:

* **No payout is ever pulled from Dotb.** A withdrawal is recorded either **by hand**
  (`POST /vinted/payouts`) or from **the bank's own CSV** (`POST /vinted/payouts/import/preview`
  then `POST /vinted/payouts/import`), and the cleared orders it batches are proposed by `EXACT`,
  then `FIFO`, then `SUBSET_SUM` matching (`POST /vinted/payouts/match-preview` proposes without
  writing). A withdrawal that does not reconcile is refused (`409`), a duplicate bank line is caught
  by `row_hash`, and the CSV export (`GET /vinted/payouts/{payout_id}/export.csv`) carries the
  `RECONCILIATION` trailer.
* **Balance and VAT views** are 0-call reads: `GET /vinted/balance` (per currency: in transit,
  delivered hold, unbatched cleared, withdrawn) and `GET /vinted/vat-summary` (tax-point VAT by rate
  and treatment, with `pending_tax_point` and `uninvoiced_cleared`; `409` when the window spans
  several currencies unless `currency` is given).

**The 22 routes** (all under `/api/v1`; **only** `POST /vinted/sync` reads Dotb):

| Method | Path | Purpose |
|---|---|---|
| GET | `/vinted/accounts` | mirrored Vinted accounts |
| GET | `/vinted/sync/status` | configuration flags, mirror counts, last run, invoice counts |
| POST | `/vinted/sync` | the one Dotb read (accounts, orders, per-order refreshes, events) |
| GET | `/vinted/orders` | `?lifecycle_state=&status=&account_id=&from=&to=&q=&limit=&offset=`, newest first |
| GET | `/vinted/orders/{dotb_order_id}` | order + items (with the resolved VAT treatment) + events + invoice/credit note + `vat_review_hold` |
| GET | `/vinted/events` | `?status=&event_type=&limit=&offset=` |
| POST | `/vinted/webhooks/dotb` | dormant Standard Webhooks receiver (`401` bad signature, `422` while the secret is blank) |
| GET | `/vinted/invoices` | `?doc_type=&dotb_order_id=&limit=&offset=` |
| GET | `/vinted/invoices/{invoice_number}` | one document with its frozen lines |
| GET | `/vinted/invoices/{invoice_number}/pdf` | `application/pdf` rendered from the stored snapshot |
| POST | `/vinted/invoices/generate` | issue due invoices + owed credit notes → `{issued, credit_notes, skipped}` (`409` while invoicing is off) |
| POST | `/vinted/invoices/{invoice_number}/credit-note` | issue one credit note (`409` if already credited, or the document is not an invoice) |
| PATCH | `/vinted/orders/{dotb_order_id}/items/{dotb_order_item_id}` | set or clear the VAT treatment override (`409` once invoiced) |
| GET | `/vinted/balance` | per-currency in-transit / delivered-hold / unbatched-cleared / withdrawn buckets |
| GET | `/vinted/vat-summary` | `?from=&to=&currency=` tax-point VAT by rate |
| GET | `/vinted/payouts` | recorded withdrawals, newest first |
| POST | `/vinted/payouts` | record a manual withdrawal (`404` unknown order, `409` unreconciled / already batched) |
| GET | `/vinted/payouts/{payout_id}` | one withdrawal with its orders and adjustments |
| GET | `/vinted/payouts/{payout_id}/export.csv` | the withdrawal as `text/csv` + `RECONCILIATION` trailer |
| POST | `/vinted/payouts/match-preview` | propose the orders a withdrawal would batch (0 writes) |
| POST | `/vinted/payouts/import/preview` | preview a bank CSV against the cleared orders (0 writes, `422` unparseable) |
| POST | `/vinted/payouts/import` | record the confirmed CSV lines (`404`/`409`/`422`) |

**Dispatch side (Phase 2B).** Vinted parcels share the one queue with eBay: `dispatch_units.channel`
is `EBAY` or `VINTED`, `POST /api/v1/dispatch/vinted/refresh` re-derives the `VINTED` rows from the
local mirror (**0 Dotb calls**), and a pickable line whose SKU has no catalogue product is listed in
the `unlinked_vinted_items` panel on `/dispatch` with a count. The dispatch payloads stay money-free
by contract (`app/schemas/dispatch.py`, asserted by `tests/test_dispatch_api.py`).

**Frontend.** `/vinted` (`VintedOrdersPage`) has three tabs — orders, payouts, VAT — with the
`VintedSyncBar`, `VintedKpiBar`, the order drawer (items, VAT override, invoice, credit note, PDF
link) and the `ImportBankCsvDialog` / `RecordWithdrawalDialog`; `/dispatch` adds the
`UnlinkedVintedPanel` above the queue.

**Configuration** (`backend/.env`; every key has a safe default, a blank token keeps the feature
dormant):

| Variable | Default | Meaning |
|---|---|---|
| `DOTB_API_TOKEN` | *(blank)* | Dotb API token (dashboard → Settings → API tokens); blank = unconfigured, no Dotb call is ever made |
| `DOTB_API_BASE_URL` | `https://dotb.io/api/public/v1` | the Dotb Public REST API v1 base URL |
| `DOTB_WEBHOOK_SECRET` | *(blank)* | Standard Webhooks signing secret (`whsec_…`) for `POST /vinted/webhooks/dotb`; blank refuses every delivery |
| `DOTB_API_SCOPES` | `accounts_read orders_read items_read` | informational — the scopes the token holds, shown on `/vinted` |
| `VINTED_WRITE_ENABLED` | `false` | master gate for any write back to Vinted; every write raises before the socket |
| `VINTED_DIRECT_PUBLISH_ENABLED` | `false` | the second gate, for direct publishing — also off |
| `VINTED_REQUEST_TIMEOUT_SECONDS` | `30` | seconds per HTTP phase for Dotb calls |
| `VINTED_SYNC_LOOKBACK_DAYS` | `60` | how far back a sync walks `/orders` |
| `VINTED_SYNC_OVERLAP_DAYS` | `2` | extra days re-read before the window start |
| `VINTED_CLEAR_HOLD_DAYS` | `14` | days a delivered order stays `DELIVERED_HOLD` |
| `VINTED_MAX_ORDER_REFRESHES` | `50` | cap on per-order `GET /orders/{id}` refreshes in one sync |
| `VINTED_BACKGROUND_SYNC_MINUTES` | `0` | minutes between background syncs; `0` = pull-only |

The seller identity, the invoicing switches and counters, the VAT rate, the zero-rated catalogue
ids and the invoice prefixes live in `app_settings` (`accounting.seller_identity`,
`accounting.vinted_invoicing`, editable on `/settings`), not in env.

**Tests** (all offline — no Dotb call is ever made): `tests/vinted_factory.py` and
`test_vinted_{client,mapper,signing,sync,api,invoicing,payouts,dispatch}.py`, 165 tests in total.
**Nothing here has been exercised against live Dotb yet**, there is no Vinted listing mirror
(`GET /items`) so a Vinted sale never decrements `products.quantity`, and Vinted payouts have no
Xero path — see `ROADMAP.md`, P2-12.

## eBay Finances — payouts and fee breakdown (ROADMAP P9)

The Finances page (`/finances`) answers "what did each eBay payout actually earn?" without
spending a call to read it. Migration `0014_ebay_finances` adds four local mirror tables and the
UK VAT seed:

* **`ebay_payouts`** — one row per payout (`payout_id` unique) with the bank-matching metadata
  the Xero export needs: `bank_reference`, `instrument_type`, `instrument_last4`,
  `transaction_count`, status, date, amount and the raw payload. The Xero link shipped as
  **P2-9** in migration `0016_xero_integration` (`xero_connections`, `xero_documents` — keyed by
  `payout_id`, never columns on the payout), documented in its own section below.
* **`ebay_finance_transactions`** — every money movement. eBay reports a **positive**
  `amount.value` plus `bookingEntry` (`CREDIT`/`DEBIT`), so the store writes canonical **signed**
  pence (`CREDIT` → `+abs`, `DEBIT` → `-abs`) and `SUM(amount_cents) == payout.amount_cents` is
  the reconciliation. `payout_id` is nullable + indexed (eBay lists transactions before their
  payout exists) and `order_id` is indexed for COGS matching. `transaction_id` alone is **not
  unique**: buying a shipping label emits a `SHIPPING_LABEL` `DEBIT` and a same-amount
  `TRANSFER` `CREDIT` (`transactionMemo: "TRANSFER_FROM"`) sharing one `transactionId`
  (`01-15395-60158`, `09-15391-63368` on real payouts), so migration
  `0017_finance_tx_composite_key` replaced `UNIQUE(transaction_id)` with a unique index on the
  natural key `(transaction_id, transaction_type, COALESCE(booking_entry, ''))` (and kept a plain
  `transaction_id` index for lookups). Both rows are stored and the sync upserts by that natural
  key, so the label cost reconciles and a re-sync never duplicates a row.
* **`ebay_transaction_fees`** — the fee lines (`FINAL_VALUE_FEE`, `FINAL_VALUE_FEE_FIXED_PER_ORDER`,
  `AD_FEE`, `SHIPPING_LABEL`, …) as positive magnitudes with a nullable `line_item_id` and a
  `booking_entry` that distinguishes a charge (`DEBIT`/`None`) from a fee **credit** (`CREDIT`:
  a `REFUND`'s `marketplaceFees[]` or a fee-typed `NON_SALE_CHARGE` credit). A line comes from
  `orderLineItems[].marketplaceFees[]` (where eBay UK really sends selling fees), then a
  top-level `marketplaceFees[]`, then a legacy top-level `fees[]`; a payload with none of those
  yields a derived line instead (`NON_SALE_CHARGE` with a top-level `feeType` in *either*
  direction → that fee, e.g. `AD_FEE`; otherwise a `totalFeeAmount` → one `TOTAL_FEES` line,
  marked `CREDIT` when the parent is a `REFUND` but never inheriting a `SALE`'s `CREDIT`).
  Replaced wholesale on every sync — and re-parsed from the stored `raw` payload on a payout
  refresh — so a re-run never leaves stale lines.
* **`ebay_finance_sync_runs`** — one audit row per sync (window, counts, reconciliation,
  `ebay_calls`, errors) and the cached `getSellerFundsSummary` JSON, which is what keeps
  Available / Processing / On Hold at strictly 0 calls.
* **`app_settings['accounting.uk_vat']`** — `{vat_scheme: NONE, vat_rate_pct: 20, flat_rate_pct: 10,
  ebay_fees_include_vat: true}`, editable on `/settings` → *Accounting & UK VAT* (and via
  `PUT /api/v1/settings/accounting.uk_vat`).

**Host and scope.** Sell Finances lives on `apiz.ebay.com` / `apiz.sandbox.ebay.com`, not
`api.*` — `Settings.ebay_finances_api_base_url` feeds `EbayClient.get_json(..., base=...)`, and the
meter key strips scheme/host so the endpoint still counts as `sell/finances/v1/payout`. The scope
tiers are now `(OAUTH_SCOPES, MARKETING_SCOPES, CORE_SCOPES, SELL_SCOPES)`: a refresh token with
`sell.marketing` but no `sell.finances` falls back to the Marketing tier — never past it — so
Promoted Listings keeps working while `/finances` returns a typed `409 FINANCES_SCOPE_MISSING`
before spending a call. `/ebay/auth/status` exposes `finances_scope` and
`finances_reauth_required` with 0 calls.

**Call model.** `POST /finances/sync/estimate` is local (3 calls minimum). `POST /finances/sync`
spends 1 payouts page + 1 transactions page + 1 funds summary (+1 per extra page), records the
exact `ebay_calls` and is fully re-runnable: payouts and transactions upsert by their natural
keys (`payout_id`; `(transaction_id, transaction_type, booking_entry)` — eBay reuses one
`transactionId` for the shipping-label `SHIPPING_LABEL`/`DEBIT` + `TRANSFER`/`CREDIT` pair), fee
lines are replaced, and a repeat inside 5 minutes is skipped unless `force=true`. Every other
route — summary, payouts list, detail, CSV — is a local read (**0 calls**); `GET
/finances/payouts/{id}?refresh=true` is the one 1-call read.

**The breakdown** (`app/services/finance_breakdown.py`, pure integer pence) buckets a payout:

| Bucket | Source |
|---|---|
| Gross sales | `SALE` transactions at **buyer-paid** value: eBay's `amount` is net of the sale's fees, so the fee lines are added back (`amount + Σ fees`, which equals `totalFeeBasisAmount` on UK domestic sales) |
| Refunds / Shipping labels / Other charges | `REFUND`, `SHIPPING_LABEL`, everything else (`DISPUTE`, non-fee `NON_SALE_CHARGE`, `CREDIT`, `TRANSFER`, unknown types) — also at `amount + Σ signed fees`. Dispute holds/releases and transfer top-ups stay here, never in a fee bucket |
| Selling fees / Ad fees / Other fees | **signed** fee lines: charges positive, credits negative (`booking_entry == "CREDIT"`, or `None` on a `REFUND` parent). `FINAL_VALUE_FEE*`, regulatory operating/payment/international fees and the `TOTAL_FEES` aggregate; `AD_FEE` plus any `PROMOTED_*`; every other or unknown `feeType` lands in **Other fees**, never an error. A fee-typed `NON_SALE_CHARGE` in *either* direction contributes 0 to Other charges — a fee-typed `CREDIT` reduces its fee bucket instead of double-counting; a non-fee `CREDIT` stays in Other charges |
| eBay-collected tax | `ebayCollectedTax` — informational, kept apart from the seller's output VAT |

Reconciliation is `gross_sales + refunds − total_fees + shipping_labels + other_charges ==
transaction_total == payout.amount_cents` (flagged, with the penny difference, when it does not
hold). `GET /finances/payouts/{id}/export.csv` repeats the proof as a `RECONCILIATION,…` trailer
under the movement rows; `fee_total` and every `fees` entry (`FINAL_VALUE_FEE=-580`) are signed
to match the breakdown and the UI tooltip, so a refund row reads `-6.58`. COGS comes from
`order_id → dispatch_units → product.cost_cents × quantity`; an order that is absent or has no
cost makes `profit_cogs_complete=false` and `realized_net_profit_cents=null` — never £0.00.

**VAT and profit.** `NONE` (default) leaves VAT at 0. `STANDARD` treats the buyer-paid gross as
VAT-inclusive (`gross × rate / (100 + rate)`), `FLAT_RATE` uses `gross × flat_rate_pct`, `MARGIN`
computes VAT on `net sales − matched COGS`. `seller_output_vat_cents` is summed per payout
(`Decimal`, `ROUND_HALF_UP`); `fee_input_vat_cents` reports the VAT inside eBay's fees for
information. Both preserve sign: a refund-only payout (`net sales < 0`) or net fee credits
(`total_fees < 0`) yields negative VAT (a reversal), never clamped to 0, so per-payout VAT is
additive across a period. Realized net profit = `net_payout_after_shipping − seller_output_vat − matched_cogs`
— the banked payout already has eBay's shipping labels deducted, so shopping labels are never
subtracted twice.

**Worked sanity check (the UK fixture).** `tests/ebay_factory.py` returns the five movements of
payout `PAYOUT-UK-1` (`29.29 GBP`): `24.99 + 18.50 − 10.00 − 2.70 − 1.50 = 29.29`, with the
fees (`3.20 + 0.30 + 0.50` and `2.37 + 0.30` = `6.67`) attached to the two sales. Buyer-paid
gross is `(24.99 + 4.00) + (18.50 + 2.67) = 50.16`, so the breakdown is gross `50.16`, refunds
`-10.00`, eBay fees `-6.67`, shipping labels `-2.70`, other charges `-1.50` = transactions
`29.29` = payout `29.29` → **reconciled**; matched COGS `700 + 2 × 200 = 11.00`; realized profit
(scheme NONE) `29.29 − 11.00 = 18.29`. Switching the card to `STANDARD` adds output VAT
`(50.16 − 10.00) × 20/120 = 6.69` and lowers realized profit to `29.29 − 6.69 − 11.00 = 11.60`
(and reports `1.11` VAT inside the eBay fees).

**Production shape (payout `7901262943`, anonymized in `uk_production_payout_transactions`).**
Two net sale credits (`49.73` + fees `5.26`, `58.72` + fees `11.27`, fee lines on
`orderLineItems[].marketplaceFees[]`), two Promoted Listings `NON_SALE_CHARGE` debits (`1.32`,
`4.20`, `feeType: AD_FEE`, order linked via `references[].referenceType == "ORDER_ID"`) and one
shipping label (`5.38`) sum to `97.55`. Breakdown: gross `124.98`, selling fees `16.53`, ad
fees `5.52`, total fees `22.05`, labels `-5.38`, other charges `0` → transactions `97.55` =
payout `97.55`; under `STANDARD` output VAT is `124.98 × 20/120 = 20.83` and the VAT inside
fees `22.05 × 20/120 = 3.68`.

**Production return fixture (`uk_return_payout_transactions`, payout `7876379503`, return
`5335088752`).** Seven movements sum to `60.29`: a refund `-63.42` whose `marketplaceFees[]`
(`0.48 + 5.80 + 0.30 = 6.58`) are returned as **fee credits** (movement `-70.00`), a dispute hold
`-70.00` and its release `+70.00`, a Promoted Listings `NON_SALE_CHARGE`/`CREDIT` ad-fee refund
`+0.72` (`feeType: AD_FEE`, order `17-15290-78187` via `references`), a `TRANSFER` top-up
`+14.54`, plus the two production sales (`49.73` + `5.26` fees, `58.72` + `11.27` fees). The
breakdown is gross `124.98`, refunds `-70.00`, selling fees `9.95` (`16.53 − 6.58`), ad fees
`-0.72`, total fees `9.23`, other charges `14.54` (`−70.00 + 70.00 + 14.54`) → transactions
`60.29` = payout `60.29` → **reconciled**; under `STANDARD`, output VAT is
`(124.98 − 70.00) × 20/120 = 9.16` and fee input VAT `9.23 × 20/120 = 1.54`.

### Smoke checklist

| Check | Expected |
|---|---|
| `POST /finances/sync/estimate` | 0 eBay requests; `estimated_calls=3`, `finances_scope` from the last exchange |
| `POST /finances/sync` on the UK fixture | `ebay_calls=3`, `payouts_upserted=1`, `transactions_upserted=5`, `fees_recorded=5`, `reconciled_payouts=1`, `funds_summary_fetched=true` |
| `POST /finances/sync` on the return fixture | `transactions_upserted=7`, `fees_recorded=10`; refund fees carry `booking_entry=CREDIT`, ad credit derives `AD_FEE` with `CREDIT`; `total_fees_cents=923`, `reconciled_payouts=1` |
| `POST /finances/sync` again immediately | `skipped=true`, `ebay_calls=0`; with `force=true` → `ebay_calls=3`, still one payout and five fee rows |
| `GET /finances/summary` / `/payouts` / `/payouts/{id}` / `export.csv` | 0 eBay requests, identical totals |
| `GET /finances/payouts/{id}?refresh=true` | `ebay_calls=1`, payout request on `apiz.*` (bank metadata); the payout's stored raw transaction payloads are then re-parsed locally (0 extra calls) |
| `POST /finances/sync` with `force=true` after a parser change | same payout/transaction row counts; fee lines and order links overwritten in place, no duplicates |
| Payout whose shipping-label pair shares one `transactionId` (`SHIPPING_LABEL` `DEBIT` + `TRANSFER` `CREDIT`) | both rows stored; `difference_cents=0` (payouts `7818939487` → `667p` / 9 rows, `7824082255` → `12987p` / 8 rows); Xero plan keeps the label line and the clearing line separate and balances to the payout |
| Refresh token without `sell.finances` | `/ebay/auth/status` → `finances_scope=false`; `POST /finances/sync` → `409 FINANCES_SCOPE_MISSING` with 0 finances calls; Marketing still granted |
| Payout whose transactions do not sum to its amount | `reconciled=false`, `difference_cents` shown; summary warns |
| Sale order with no `cost_cents` (or no dispatch unit) | `realized_net_profit_cents=null`, order listed in `missing_cogs_orders` |
| Transaction in another currency | counted in `foreign_currency_transactions`, flagged `currency_mismatch`, never added to the GBP totals |

## Xero — direct, manual-only (ROADMAP P2-9)

Replaces LinkMyBooks with a **direct, dormant-by-default** Xero link: a payout is previewed and
staged locally (0 Xero calls), then pushed on one click — an `ACCREC` invoice for a positive
payout, an `ACCPAY` bill for a negative one — with the reconciled CSV attached. Migration
`0016_xero_integration` adds two tables and the LMB40-LMB49 mapping seed:

* **`xero_connections`** — the one linked organisation: `tenant_id` (sent as `Xero-tenant-id`),
  name/type, the rotating OAuth `access_token`/`refresh_token`, token expiry and the granted
  granular scopes (`offline_access accounting.invoices accounting.manualjournals
  accounting.attachments accounting.contacts accounting.settings.read` — no
  `accounting.journals.read`, and nothing ever calls `GET /Journals`). Refreshes are serialised
  by a process-wide `threading.Lock` (`_REFRESH_LOCK`) so concurrent requests cannot spend a
  rotating refresh token twice.
* **`xero_documents`** — one row per planned/pushed document, unique on
  `(payout_id, doc_type, part)`. `doc_type` is `ACCREC`, `ACCPAY` or `MANUAL_JOURNAL`; `part`
  is `single`, or `rollover_prev` + `payout` for the split-month pair. It keeps the exact
  `payload`, its SHA-256, the deterministic `Idempotency-Key` (UUIDv5), Xero's document
  id/number, the CSV attachment state and the last error.
* **`app_settings['accounting.xero_mapping']`** — the LMB40-LMB49 chart of accounts with tax
  types (editable on `/settings`, `PUT /settings/accounting.xero_mapping`), plus the export
  tax type, `zero_rated_orders`, the `verified` flag and the two opt-in COGS accounts.

**The mapping** (from a real LinkMyBooks chart of accounts):

| slot | code | tax type | used for |
| --- | --- | --- | --- |
| sales | LMB40 eBay Sales | OUTPUT2 | buyer-paid gross (`SALE`) — `ZERORATEDOUTPUT` line override for export orders |
| refunds | LMB41 eBay Refunds | OUTPUT2 | gross `REFUND` rows (negative) — same export override |
| shipping / shipping_refunds | LMB42 / LMB43 | OUTPUT2 | reserved (eBay's payload has no buyer-paid shipping field) |
| fees | LMB44 eBay Fees | INPUT2 | every itemized fee line **and** balance-deducted shipping labels |
| clearing | LMB45 eBay Dispute Reserved Balances | NONE | dispute holds, hold releases and `TRANSFER` top-ups |
| rollover | LMB46 eBay Split Month Rollovers | NONE | the split-month balancing line only |
| sales_tax | LMB47 eBay Sales Tax | NONE | reserved (eBay-collected tax is informational) |
| loans / purchases | LMB48 / LMB49 | NONE | never used; never COGS |

**The documents.** `LineAmountTypes: "Inclusive"`, `Date = DueDate = payout_date`,
`Status = XERO_PUSH_STATUS` (`AUTHORISED` by default, `DRAFT` optional), identifier
`(£97.55) eBay-7901262943` (`(-£14.00) eBay-{id}` for an `ACCPAY` bill). On an `ACCREC`
invoice `InvoiceNumber` is omitted so Xero auto-numbers `INV-xxxx`; an `ACCPAY` bill sends the
identifier as **both** `Reference` and `InvoiceNumber`, because `Reference` only applies to
`ACCREC` and Xero's bill Reference field *is* `InvoiceNumber`. Fee lines are itemized (Final
Value Fee, Final Value Fee Fixed Per Order, Regulatory Operating Fee, Advertisement Fee,
Shipping labels, Other Fees) and `signed_fee_cents` nets fee credits down their own line, so
the lines sum to the bank deposit: payout `7901262943` is
`124.98 − 0.52 − 0.96 − 5.52 − 5.38 − 15.05 == 97.55`; the return fixture `7876379503` is
`124.98 − 70.00 − 9.95 + 0.72 + 14.54 == 60.29`.

**Split-month rollovers** (LinkMyBooks-style, Europe/London calendar months, every
transaction type): a payout paid on 2 Dec whose dispute hold is dated 30 Nov produces
`rollover_prev` dated 30 Nov (`(£0.00) eBay-{id}-M1`: the real November lines + the balancing
LMB46 line so the total is £0.00) and `payout` dated 2 Dec (the December lines + the opposite
LMB46 line so LMB46 nets to zero and the total is the bank deposit). A span of three or more
months is flagged and blocked for manual review.

**Push gates and duplicate protection.** `POST /finances/payouts/{id}/xero/push` is refused
with a typed 409/422 while `XERO_PUSH_ENABLED=false` (`XERO_PUSH_DISABLED`), no organisation is
connected (`XERO_NOT_CONNECTED`), the mapping is unverified (`XERO_MAPPING_NOT_VERIFIED`), the
payout does not reconcile (`XERO_PAYOUT_NOT_RECONCILED`), the plan is blocked, a local
document is already `PUSHED` (`XERO_DOCUMENT_ALREADY_PUSHED`) or Xero already has a live
invoice/bill whose reference or number carries `eBay-{payout_id}` — ours or LinkMyBooks'
`LMB-eBay-{id}-1` (`XERO_REMOTE_DUPLICATE`; `VOIDED`/`DELETED` documents are ignored). The
remote check is a single `GET /Invoices?SearchTerm={payout_id}` call: `GET /Invoices` has no
`Type` query parameter, so invoices and bills come back together, are narrowed locally by
`Type`, and an `ACCPAY` bill is matched on `InvoiceNumber`. One invoice push costs 4 calls
(search, contact lookup/create, `POST /Invoices`, attachment), sends
the deterministic `Idempotency-Key` header, sanitises the attachment name (`< > : " / \ | ? * \0 +`
removed) and reports `xero_calls`. An attachment failure leaves the row `FAILED` with the invoice
id kept, so `POST .../xero/attach-csv` (or a retry push) uploads only the CSV; a split-month
retry only sends the part that is not yet pushed.

**Endpoints** (under `/api/v1`): `GET /xero/status` (0 calls), `GET /xero/authorize` (0),
`GET /xero/callback` (OAuth redirect; single-use `state`), `DELETE /xero/connection` (local
only), `GET /xero/accounts` (2 calls: Accounts + TaxRates — the explicit "Load chart of
accounts" button that checks every LMB slot), `POST /finances/payouts/{id}/xero/preview` and
`.../stage` (0 calls), `.../xero/push` and `.../xero/attach-csv`. The payout detail embeds a
`xero` block (flags + stored documents) for the drawer panel; Settings → *Xero* holds
Connect/Unlink, the COA check and the mapping editor. `GET /config` reports
`features.xero_configured`.

**Dormant COGS path.** `cogs_expense_account` and `inventory_asset_account` are blank by
default; once set, `{"kind": "cogs"}` previews/stages/pushes a `POST /ManualJournals` body
(`Dr cogs_expense` / `Cr inventory_asset`, `LineAmountTypes: "NoTax"`, status `POSTED` or
`DRAFT`) for the payout's matched COGS, blocked until every SALE order has a cost. Nothing
schedules it — no worker, no auto-push and no `GET /Journals`. Tests live in
`tests/test_xero_client.py`, `test_xero_payload.py`, `test_xero_service.py` and
`test_xero_api.py` (all offline against `tests/xero_factory.py`).

## Database backups (ROADMAP P2-11)

A gzipped copy of the live SQLite database lands in a **private** Cloudflare R2 bucket once a
day, and `scripts/restore_db_from_r2.py` brings it back. Nothing here talks to eBay: a backup
spends **0 metered calls**, and the whole feature is off (with one log line) until
`R2_BACKUP_BUCKET` is set.

**Configuration** (root `.env`, same account/keys as the image host — the bucket is separate
because `R2_BUCKET` is public for listing images and a database snapshot must never be):

| Variable | Default | Meaning |
|---|---|---|
| `R2_BACKUP_ENABLED` | `true` | `false` pauses the **automatic daily timer** only; **Back up now** / `POST /backups/run` still work |
| `R2_BACKUP_BUCKET` | *(blank)* | private bucket for the archives; blank = backups unconfigured |
| `R2_BACKUP_KEY_PREFIX` | `db/` | key prefix inside the bucket |
| `R2_BACKUP_INTERVAL_HOURS` | `24` | hours between automatic backups (`0` disables the timer) |
| `R2_BACKUP_RETENTION_DAYS` | `30` | archives older than this are pruned after each successful upload; the newest archive is never deleted |

`R2_ACCOUNT_ID`, `R2_ACCESS_KEY_ID` and `R2_SECRET_ACCESS_KEY` are reused from the image-host
block; `R2_PUBLIC_BASE_URL` is **not** required because nothing links to a backup over HTTP.

**What one backup does** (`app/services/backup_service.py`):

1. **Online snapshot** — `sqlite3.Connection.backup()` copies the database through SQLite's own
   pager, so it is consistent in WAL mode while the app keeps writing (never `shutil.copy`).
2. **Integrity check** — `PRAGMA integrity_check` on the snapshot.
3. **Gzip + SHA-256** — a deterministic archive (`mtime=0`); the digest is stored both on the
   `backup_runs` row and in the R2 object's `sha256` metadata, alongside `tables`, `size_bytes`,
   `compressed_bytes`, `created_at` and `trigger`.
4. **Upload** — key `db/ebay-lister-YYYYMMDD-HHMMSS.sqlite3.gz`, written into `R2_BACKUP_BUCKET`.
5. **Retention** — archives older than `R2_BACKUP_RETENTION_DAYS` are deleted; the archive just
   uploaded and the newest object in the bucket are always kept, so a long outage can never
   empty the bucket.

Every attempt is a `backup_runs` row (`0015_backup_runs`: `trigger` `SCHEDULED`/`MANUAL`,
`status` `RUNNING` → `SUCCEEDED`/`FAILED`, bucket, key, sizes, sha256, table count, duration,
error). The `RUNNING` row is committed **before** the snapshot and the terminal state in a
separate short transaction afterwards, so no SQLite write lock is held across gzip and network
I/O. A process-wide non-reentrant lock allows one backup at a time (`409 BACKUP_IN_PROGRESS`).

**Schedule** — `app/workers/db_backup.py` (wired into the FastAPI lifespan) checks every five
minutes whether a backup is due (`backup_runs` has no success inside
`R2_BACKUP_INTERVAL_HOURS`) and runs one tagged `SCHEDULED`. It does not start when
`R2_BACKUP_ENABLED=false`, when `R2_BACKUP_BUCKET` is blank, or under pytest.

**Settings → Database Backups card** — shows the configured bucket/prefix, interval, retention,
`Next backup` (or `due now`), the last archive's key/size, an amber banner for a failed attempt,
and a **Back up now** button (`POST /api/v1/backups/run`, disabled while a backup runs or when
unconfigured). The card reads only `GET /api/v1/backups/status` — a 0-call local query.

**Restoring** — stop the backend first, then:

```bash
cd backend
.venv/bin/python scripts/restore_db_from_r2.py --list
.venv/bin/python scripts/restore_db_from_r2.py --download latest --out data/db/app.db
.venv/bin/python scripts/restore_db_from_r2.py --download db/ebay-lister-20261219-031500.sqlite3.gz \
    --out data/db/app.db --force
```

The script downloads into a temp file **in `--out`'s directory** (so `--out` can be on another
mount), verifies the archive's SHA-256 against the object's `sha256` metadata when present,
gunzips to a second temp file, runs `PRAGMA integrity_check`, then `shutil.move`s the verified
file over `--out` (`--force` is required to overwrite an existing file) and removes stale
`-wal`/`-shm`/`-journal` sidecars. Exit codes: `0` ok, `1` restore failed, `2` backups not
configured. Restart the API after a restore.

### Smoke checklist

| Check | Expected |
|---|---|
| `GET /backups/status` with `R2_BACKUP_BUCKET` blank | `configured=false`, `due_now=false`, 0 calls; card explains which variables to set |
| `POST /backups/run` with `R2_BACKUP_BUCKET` blank | `422 BACKUP_NOT_CONFIGURED` |
| Set `R2_BACKUP_BUCKET`, press **Back up now** | `200`, `run.status=SUCCEEDED`, `run.object_key=db/ebay-lister-….sqlite3.gz`, `run.table_count=26`, `sha256` 64 hex chars; the object appears in the private bucket with `sha256` metadata |
| Press **Back up now** twice quickly | first `200`; concurrent second call `409 BACKUP_IN_PROGRESS` |
| `R2_BACKUP_ENABLED=false`, restart, press **Back up now** | card shows `Daily schedule paused`; the manual backup still returns `200` |
| Bucket credentials without write access | `502 BACKUP_UPLOAD_FAILED`; card shows the failed attempt and the error; the next tick retries |
| `restore_db_from_r2.py --download latest --out …` | verifies SHA-256, prints the table count, writes a readable SQLite file; `--out` that exists without `--force` is refused |

## Local nightly backup → Google Drive

The R2 backup above covers the **database only**: photos under `data/processed/` reach the public
image host only when a listing is *published*, so drafts, `_unassigned/` shots and every
re-processed file exist on this Mac and nowhere else. `backend/scripts/backup_all.py` closes that
gap — one run writes a WAL-safe dated snapshot of `app.db` **and** incrementally mirrors
`data/processed/` into a folder a sync client (Google Drive, iCloud, an external drive) carries
off the machine. It is stdlib-only, makes no network calls, reads no secret, and is the same
subsystem `make backup` and the launchd template below run.

**Configuration** — CLI-only (the API never reads these):

| Variable | Default | Meaning |
|---|---|---|
| `EB_LISTER_BACKUP_DEST` | *(blank)* | the backup folder — required (or `--dest`); the script never guesses a path |
| `EB_LISTER_BACKUP_DAILY` | `14` | dated DB archives kept |
| `EB_LISTER_BACKUP_WEEKLY` | `8` | one extra keeper per ISO week for the last N weeks |

On macOS point it **inside** the provider domain, e.g.
`~/Library/CloudStorage/GoogleDrive-<you>/My Drive/ebay-lister-backups`: the domain root itself is
read-only (the script says so if you aim at it). If no sync-client process is running the run
prints a `WARNING:` — with `--strict` that is a failure, so a scheduled job cannot quietly pile up
local-only "backups".

**Layout**

```
<dest>/db/ebay-lister-2027-01-01.sqlite3.gz          # one per day, WAL-safe snapshot
<dest>/db/ebay-lister-2027-01-01.sqlite3.gz.sha256   # sha256sum -c compatible digest
<dest>/processed/<same tree as data/processed/>
```

**What one run does**

1. **DB step** — `sqlite3.Connection.backup()` (the helper the R2 backup already uses) into a temp
   snapshot, `PRAGMA integrity_check`, deterministic gzip, SHA-256 — then the file is **re-read
   from the destination** and its digest compared, so a truncated sync fails here rather than on
   restore day. Writes land on a `.part` name and are renamed into place. Re-running the same day
   skips the archive while its sidecar still matches (`--force` rebuilds it).
2. **Retention** — keep the newest `--daily` archives plus the newest archive of each of the last
   `--weekly` ISO weeks. The archive just written is never deleted, and only files named
   `ebay-lister-<date>.sqlite3.gz` are candidates, so a hand-copied archive in the same folder
   stays.
3. **Photo step** — an incremental mirror of `data/processed/`: a file is copied when its size
   changed or its mtime moved by **more than 2 seconds** (CloudStorage truncates sub-second
   timestamps; an exact comparison would re-copy every photo every night). Copy-only: an orphan in
   the mirror stays until `--delete-remote`. `--verify-photos` re-hashes same-size files instead of
   re-copying them and stamps the source mtime onto the mirror.

**Running it**

```bash
make backup BACKUP_DEST="/path/to/My Drive/ebay-lister-backups"   # or export EB_LISTER_BACKUP_DEST
make backup-verify                                                # sidecar + gzip + integrity_check
cd backend && .venv/bin/python scripts/backup_all.py --dest "…" --dry-run
```

Idempotent: a second run in the same day prints `database: skipped …` and
`photos: copied 0 file(s)`. Exit codes: `0` ok, `1` a step failed, `2` misconfigured (no
destination, or a `--strict` warning).

**Nightly schedule** — `scripts/launchd/com.ebay-lister.backup.plist.example` is the template:
03:30 local time, `WorkingDirectory` = `backend/` (because `DATABASE_URL` and `DATA_DIR` are
relative), output appended to `backend/data/logs/backup.log`. It is **not** installed by anything
in the repo and carries no personal paths — substitute `__REPO_ROOT__` and `__BACKUP_DEST__`, copy
it to `~/Library/LaunchAgents/`, then
`launchctl bootstrap gui/$(id -u) ~/Library/LaunchAgents/com.ebay-lister.backup.plist`; the file's
header has the exact `sed`/`kickstart`/`bootout` commands. Start the sync client first.

**Restoring the database from it** — stop the backend first (SQLite must not have `app.db` open
while it is replaced):

```bash
make restore-db                 # prints the reminder; refuses to overwrite app.db
make restore-db FORCE=1         # --force, only with the API stopped
cd backend && .venv/bin/python scripts/backup_all.py --dest "…" --restore-db --out /tmp/app.db
```

The newest archive is gunzipped to a temp file beside `--out`, `PRAGMA integrity_check` runs, the
sidecar digest is compared when present, then the verified file is moved into place and stale
`-wal`/`-shm`/`-journal` sidecars are removed. A bad archive leaves the existing database exactly
as it was. `make restore-db` deliberately does **not** pass `--force`.

| Check | Expected |
|---|---|
| `make backup BACKUP_DEST=/tmp/eb-lister-backup-check`, twice | run 1: `database: wrote ebay-lister-<today>.sqlite3.gz … re-read verified` and `photos: copied N file(s)`; run 2: `database: skipped … already present and verified` and `photos: copied 0 file(s) (0 B), unchanged N` |
| `ls <dest>/db` | `ebay-lister-<date>.sqlite3.gz` + `.sha256`, no `.part` files |
| `make backup-verify` | `… integrity_check passed` |
| `make backup` with no destination anywhere | exit 2, `No backup destination: pass --dest PATH or set EB_LISTER_BACKUP_DEST` |
| `--strict` into `~/Library/CloudStorage/…` with Google Drive quit | `WARNING:` then exit 2 |

## Database
## COGS, margin and eBay UK comps (ROADMAP P5)

Two optional pence fields on `products` — `cost_cents` (what the item cost to acquire) and
`postage_cost_cents` (what the parcel costs to send) — turn the app from a lister into a pricing
helper: every listing now shows what a sale would actually leave behind.

**The maths is one pure function.** `app/services/pricing.py` prices an item from stored pence
using `Decimal` with `ROUND_HALF_UP` — never a float, so a margin cannot drift by a cent:

| Line | Source |
|---|---|
| Gross | `price_cents` + the parcel class's `charged_cents` (buyer-paid postage) |
| Final value fee | gross × `final_value_fee_percent` |
| Fixed fee | `fixed_fee_cents`, once per sale |
| Ad fee | gross × the resolved Promoted Listings rate (`product.ad_rate_pct` when set, else the account default `ad_rate_percent`) — eBay UK charges ad fees on the total sale amount, item price + buyer postage |
| Postage cost | `postage_cost_cents` when typed, else the parcel class's `cost_cents` |
| COGS | `cost_cents` |
| Net profit | gross − fees − postage cost − COGS |

Worked example with the seeded assumptions (£20.00 item, £2.95 postage charged and spent, £4.00
COGS): gross £22.95, final value fee £2.94, fixed fee £0.30, net **£12.76**, margin **55.6%**,
ROI **319%**, break-even **£5.36**.

**`NULL` is not zero.** An item with no `cost_cents` has an *unknown* margin, so the API returns
`net_profit_cents: null`, `margin_percent: null` and `cost_known: false`, and the UI says "add a
purchase cost" instead of showing a confident £0.00. The catalogue totals follow the same rule:
they sum only the rows that can be priced and report `net_profit_items` (how many) and
`cost_missing` (how many still need one).

**Assumptions live in Settings.** `pricing.margin_defaults` (seeded by migration `0008`, edited on
`/settings` → *Margin assumptions*) holds the fee percentages, the fixed fee and each parcel
class's cost / buyer-paid postage. These are starting points, not eBay's live rates — the UK final
value fee depends on category, seller type and promotions — so the owner tunes them once and every
panel follows.

**Comps: a sold link, plus opt-in asking prices.** eBay's sold/completed data lives in Marketplace
Insights (and the retired Finding API), both partner-only "Limited Release" programmes this app's
key cannot read. So:

* **Sold comps** are a generated link. `GET /ebay/comps/link` builds
  `https://www.ebay.co.uk/sch/i.html?_nkw=…&LH_Sold=1&LH_Complete=1` (plus `_sacat` when the
  category is known), and the panel opens it in a browser — **0 calls**, always current, no
  approval needed. The default phrase (`comp_query`) is the brand plus the first ~8 meaningful
  title words, de-duplicated: an 80-character SEO title's tail (size, condition, postage) and the
  internal `product_code` only narrow the result set, so neither is searched. A generic brand
  placeholder (`Unbranded`, `Does not apply`) counts as no brand.
* **The phrase is editable.** `GET /ebay/comps/link?q=…` and `POST /ebay/comps` with a
  `{"query": "…"}` body take an owner-typed override (`normalise_query`: same tidy-up, up to 15
  words); a blank or punctuation-only override falls back to the generated phrase. The panel
  prefills its search box with `default_query`, debounces the 0-call link rebuild as you type,
  offers **Reset**, and sends the typed phrase to both the sold URL and the Browse search —
  without touching the listing's title. That is how an MPN gets used when it helps.
* **Asking prices** are an on-demand Browse snapshot. `POST /ebay/comps` spends exactly one call
  (fixed-price listings only) and is labelled *asking prices, not sold prices* everywhere it
  appears. Without Browse approval it returns `available: false` with eBay's reason instead of an
  error, because the sold link still answers the question.

**Ad-rate override semantics (P6).** `products.ad_rate_pct` is nullable on purpose: `NULL`
inherits the account default (`pricing.margin_defaults.ad_rate_percent`, seeded `0.0` = no ads, so
the worked example above is unchanged), `0` is an explicit opt-out (no ad and no ad fee) and
`2.0–100.0` (one decimal) promotes at that rate. The breakdown reports `ad_rate_source` =
`product` or `default`; `POST /pricing/quote` accepts `ad_rate_pct` so the panel previews an
override before it is saved.

Where it shows up: the review page and the inventory drawer edit the two cost fields and show the
live **Margin estimate** (a debounced `POST /pricing/quote`, so typing never spams) plus the
**Comps** panel; the inventory table gains a **Margin** column (an em dash while the cost is
unknown) and the KPI bar a **Net profit** line; `/settings` edits the assumptions.

### Smoke checklist

| Check | Expected |
|---|---|
| `PATCH /inventory/{id}` with only `cost_cents` | `200`, `ebay_calls=0`, no eBay request, no "saved locally only" warning |
| The same on a draft | `200`, `ebay_calls=0`, no warning — a COGS was never going to eBay |
| `POST /pricing/quote` £20.00 / £4.00 COGS / small parcel | `net_profit_cents=1276`, `margin_percent=55.6`, `break_even_price_cents=536` |
| The same without `cost_cents` | `net_profit_cents=null`, `cost_known=false`, the fees still filled in |
| `GET /inventory` after typing one cost | `counts.margin.net_profit_items=1`, `cost_missing` counts the rest, 0 eBay requests |
| `GET /ebay/comps/link?product_id=` | an `ebay.co.uk/sch/i.html` URL with `LH_Sold=1&LH_Complete=1`, 0 eBay requests; `query` is brand + the opening title words (no `product_code`) and `default_query` matches it |
| `GET /ebay/comps/link?product_id=&q=Makita+DHP482` | `query="makita dhp482"`, `_nkw=makita+dhp482`, `default_query` unchanged, 0 eBay requests |
| `POST /ebay/comps?product_id=` | one Browse request, `ebay_calls=1`, `notice` says "asking prices" |
| The same with `{"query": "…"}` | the Browse request's `q` and `link.query` both carry the normalised override; a blank override falls back to the default |
| `POST /ebay/comps` with Browse refused (`403`) | `200`, `available=false`, `error` set, sold link still present |



## Promoted Listings Standard (ROADMAP P6)

Promoted Listings Standard is eBay's cost-per-sale ad programme: the seller sets a bid percentage
per listing and pays it on the sale amount (item price + buyer postage) only when the item sells
through the ad. The integration is deliberately **opt-in by data**: the seeded account default ad
rate is `0.0` and no campaign is linked, so an upgraded install spends **0 extra calls** and
publishes byte-identically to before until the owner turns it on.

**Campaign lifecycle.** `app_settings['ebay.promoted_listings']` (seeded by migration `0011`)
holds `marketplace_id`, `campaign_id`, `campaign_name`, `auto_advertise`, `verified_at` and
`campaign_status`. On `/settings` → *Promoted Listings* the owner can paste a campaign id, press
**Verify** (1 call) or **Find or create** (1–3 calls: verify stored → find by name → create a
manual `COST_PER_SALE` campaign with `fundingStrategy.fundingModel = COST_PER_SALE` and **no**
`campaignCriterion`, because a criterion makes the campaign rule-based and refuses manual ad
calls). A stored id is only usable on the marketplace it was verified on.

**Rates.** `NULL` = account default; `0` = opt out; `2.0–100.0` (one decimal) = promote at that
rate. Validation is local and field-mapped: every entry point (draft edit, inventory drawer,
batch assign, margin quote) returns `422 AD_RATE_OUT_OF_RANGE` with `details.fields.ad_rate_pct`
for anything else — before a call can be spent on eBay refusing a `bidPercentage`. Saving the
rate is local (0 calls); a live ad changes only through the counted **Apply ad** / **Remove ad** /
**Refresh ads** actions, and `PUBLISHING` / `SOLD` / `ENDED` / `ARCHIVED` listings are refused.

**Sell Marketing API v1 endpoints used** (`app/services/ebay/marketing.py`):

| Call | Endpoint | Notes |
|---|---|---|
| list / create campaign | `GET`/`POST /sell/marketing/v1/ad_campaign` | `campaign_name` filter only; manual CPS body |
| verify campaign | `GET /sell/marketing/v1/ad_campaign/{campaign_id}` | 404 → `409 AD_CAMPAIGN_NOT_FOUND` |
| create ads | `POST .../ad_campaign/{campaign_id}/bulk_create_ads_by_inventory_reference` | `inventoryReferenceId` (SKU) + `INVENTORY_ITEM` + 1-decimal `bidPercentage` string (`"5.0"`) |
| remove ads | `POST .../ad_campaign/{campaign_id}/bulk_delete_ads_by_inventory_reference` | same inventory reference |
| read ads | `GET .../ad_campaign/{campaign_id}/ad?listing_ids=<csv>` | the plural filter is the batch read |
| change one bid | `POST .../ad_campaign/{campaign_id}/ad/{ad_id}/update_bid` | `{"bidPercentage": "7.5"}` |

**Publish hook — never fatal.** After `_stage_publish` returns the listings that went live, a
post-publish ad stage creates ads for those whose resolved rate is ≥ 2% when `auto_advertise` is
on, a campaign is linked for the marketplace and the token grants `sell.marketing`. The stage is
wrapped so **no ad failure can fail the run or any item**: its verdict lives in
`publish_runs.ad_summary` (`status` = `COMPLETED`/`PARTIAL`/`FAILED`/`SKIPPED`/`DRY_RUN`/`ERROR`,
`reason` = `DISABLED`/`NOT_LINKED`/`SCOPE_MISSING`, `campaign_id`, `promoted`/`failed`, each SKU's
`adId` or `errors[]`). `POST /publish/estimate` counts the ad chunks in `ad_calls` and
`total_ebay_calls`; a dry run simulates them and touches nothing.

**OAuth: three scope tiers.** `OAUTH_SCOPES` now carries `sell.marketing` as well. The refresh
exchange tries the widest set first, then the pre-P6 core set (Commerce + Inventory + Account +
Fulfillment), then the publisher-only set — eBay never widens an existing grant. The tier that
worked is remembered on the auth manager; `GET /ebay/auth/status` reports `marketing_scope`
(`null` until an exchange has run) and `marketing_reauth_required`, and any Marketing route that
hits a missing scope raises a typed `409 MARKETING_SCOPE_MISSING` (never a bare 502) telling the
owner to re-run `scripts/ebay_oauth_bootstrap.py` and replace `EBAY_REFRESH_TOKEN`.

**Where it shows up.** The Settings page has a Promoted Listings card (campaign id/name,
auto-advertise switch, Verify / Find or create, scope warning) and relabels the margin card's
field to *Account default ad rate %*. The review editor and the inventory drawer each have a
per-item *Promoted Listings ad rate %* field (saved locally) feeding the margin panel; the review
batch bar has *Apply ad rate*; the inventory drawer has a *Promoted Listing* block (status,
effective/live rate, ad id) with counted **Apply ad / Remove ad / Refresh ads** buttons; the
Publish page shows `ad_calls` in the estimate and the `ad_summary` line on each run.

### Smoke checklist

| Check | Expected |
|---|---|
| `GET /marketing/campaign` on a fresh install | seeded document, `campaign_id=""`, `auto_advertise=true`, 0 eBay requests |
| `PUT /marketing/campaign` with `{"campaign_id": "CAMPAIGN-1"}` | `200`, stored locally, 0 eBay requests |
| `POST /marketing/campaign/verify` with no campaign at eBay | `409 AD_CAMPAIGN_NOT_FOUND`, `ebay_calls=1` |
| `POST /marketing/campaign/ensure` on an empty account | `created=true`, `ebay_calls=2`, campaign card shows `RUNNING` |
| `PATCH /products/{id}` `{"ad_rate_pct": 1.5}` | `422 AD_RATE_OUT_OF_RANGE`, `details.fields.ad_rate_pct` names the 2% floor |
| `PATCH /inventory/{id}` `{"ad_rate_pct": 6.5}` | `200`, `ebay_calls=0`, inventory `ad.ad_rate_pct=6.5`, `effective_ad_rate_pct=6.5` |
| `POST /inventory/{id}/ad` on a live listing with a linked campaign | `200`, `ebay_calls=1`, `ad.ad_id="AD-…"`, `ad.ad_status="ACTIVE"`, `live_ad_rate_pct` set |
| `DELETE /inventory/{id}/ad` twice | first `200` (`REMOVED`, 1 call), second `409 NO_AD` (0 calls) |
| `POST /publish/estimate` with seeded settings | `ad_calls=0`, `total_ebay_calls = 3 × ⌈N/25⌉` |
| `POST /publish/estimate` with a 5% default + linked campaign | `ad_calls = ⌈N/25⌉`, `total_ebay_calls` includes it; the live run's `actual == estimated` |
| A publish run whose ad call is rejected (`35002`) | run `COMPLETED`, every item `SUCCESS`, `ad_summary.status="PARTIAL"` |
| `/ebay/auth/status` after a token without `sell.marketing` | `marketing_scope=false`, `marketing_reauth_required=true`; Marketing routes `409 MARKETING_SCOPE_MISSING` |

The migrations create all 26 tables — including the Phase 2 ones (`product_listings`,
`ebay_notifications`, `product_status_history`), the warehouse pick list (`dispatch_units`,
revision `0006`), the P5 cost columns (`products.cost_cents`,
`products.postage_cost_cents`, revision `0008`), the Seller Hub sync audit tables (revision
`0013`), the eBay Finances mirror (revision `0014`) and the backup audit trail
(`backup_runs`, revision `0015`) — and seed the locked defaults into
`app_settings` plus the `SKU` counter row (`prefix='SKU'`, `next_number=1`). Seeding uses
`INSERT OR IGNORE`, so re-running is safe; the documents added by revisions `0007`, `0008` and
`0011` (`ebay.postage_presets`, `pricing.margin_defaults`, `ebay.promoted_listings`) instead
insert only when the row is missing, so a deploy never wipes ids or rates the owner has already
filled in. Revision `0011` also adds `products.ad_rate_pct`, the ad columns on `product_listings`
(`ad_id`, `ad_rate_pct`, `ad_status`) and `publish_runs.ad_summary`.

```bash
make migrate                                  # apply migrations
make migration m='add widget table'           # autogenerate a new revision
cd backend && .venv/bin/alembic downgrade base   # drop everything (careful)
cd backend && .venv/bin/alembic current          # show the applied revision
```

## Tests and checks

```bash
make test        # pytest -q  (isolated temp SQLite DB, built by the real migration)
make lint        # ruff
make typecheck   # mypy + tsc --noEmit
make build-web   # production build of the frontend
```

The test suite never touches `data/`: `tests/conftest.py` points `DATABASE_URL` and
`DATA_DIR` at a temporary directory before the app is imported, and applies the Alembic
migration to it. An autouse fixture restores the seeded state after every test, because
SKU numbers are global.

Step 2 coverage:

- **allocation** — two threads creating 25-code batches simultaneously yield 50 unique,
  contiguous codes; custom prefixes auto-initialise their own counter;
- **QR** — encode → PNG → `zxing-cpp` decode returns the exact code, including a rotated
  label, at error-correction level H;
- **PDF** — `%PDF` output, page count math (35 labels on `avery_5160` → 2 pages), cached
  reuse, forced regeneration, single-label PDFs, and no printed text when
  `include_text=False`;
- **void rules** — `GENERATED` → `VOID` succeeds and numbers never rewind, `ASSIGNED` →
  `409 SKU_ASSIGNED`, batch void skips assigned codes.

Step 3 coverage (**629 tests in total**, 38 of them for ingestion):

- **scan pipeline** — the 8-photo fixture set (`label-1, 3 photos, label-2, 3 photos`) yields
  two products with three photos each, `sort_index` 1…3, files renamed `01.jpg…` in
  `processed/{sku}/`, label shots flagged `is_qr_boundary` and `EXCLUDED`;
- **idempotency** — a second scan finds nothing, and a re-dropped file is skipped by
  `sha256`; a pre-label photo lands in `processed/_unassigned/` and shows up as `ORPHAN`;
- **dry run** — counts are reported but nothing is moved and no run row is written;
- **orphans** — assigning to a `GENERATED` code creates the DRAFT product, the first photo
  becomes `is_primary`, assigning to an existing product appends the next `sort_index`;
- **orphan deletion** — single, bulk and clear-all all drop the row and the archive copy,
  thumbnail and vision copy, leaving product photos and their files alone; the last orphan
  takes `_unassigned/` with it; attached photos and label shots get `409 PHOTO_NOT_AN_ORPHAN`
  and an unknown id `404`; bulk delete is all-or-nothing, clear-all is idempotent, and a
  failed commit leaves every file in place;
- **watcher** — a file dropped after `start` is ingested by the debounced scan and the run is
  tagged `WATCH`, while Syncthing's `*.tmp` partials are ignored;
- **API contract** — every ingest/media endpoint's status codes and envelope, including
  `404` for an unknown photo, `409` for a reassignment or a `VOID` SKU, and the archive-copy
  fallback when a thumbnail is missing.

## Phone → inbox setup (Syncthing)

1. Install Syncthing on the machine and on the Pixel; pair the two devices.
2. Share a phone folder → machine folder `data/inbox`, with **Send & Receive on both
   sides**. The ingestion scan deletes each inbox file once its copy is archived in
   `data/processed/`, and that delete has to propagate back to the phone: with **Send
   Only** on the phone and **Receive Only** on the machine, deletes travel in neither
   direction, the phone keeps advertising the file, and Syncthing re-downloads the full
   original after every scan — a duplicate that gets skipped and re-flagged on each pass,
   forever.
3. Point the phone camera/sync folder at that shared folder, so label + item photos land
   in `data/inbox`.
4. Recommended for a dedicated phone staging folder: turn on **Simple File Versioning**
   on the phone side, so a propagated delete leaves a recoverable copy for a while
   (Syncthing's `.stversions/` folder lives outside the shared files and is ignored by
   the scanner).

The watcher that consumes `data/inbox` is built (Step 3): it starts with the app when
`WATCHER_ENABLED=true` (the default) and can be toggled on `/ingest` or through
`POST /api/v1/ingest/watcher/start|stop`.

How the inbox is drained:

- the scan **copies from** the inbox, and the original is unlinked only *after* the
  database transaction commits, so a failed or rolled-back scan leaves every file in
  place;
- a file whose `sha256` already has a row is removed from the inbox too, but only when
  that row's archive copy is verified on disk — a row without its file never costs you
  the last copy of a photo, and corrupted/unreadable files are left untouched;
- set `INGEST_REMOVE_CONSUMED_INBOX_FILES=false` to switch the whole drain off and let
  Syncthing (or you) empty `data/inbox` by hand;
- each file's audit entry in the run details carries `inbox_removed`, so `/ingest` shows
  whether the inbox copy went.

## Shooting workflow — **QR LABEL FIRST**

> **Rule: photograph the QR label FIRST for each product.** A QR-label photo *closes* the
> previous product and *opens* a new one for that SKU; every photo after it belongs to
> that new product until the next QR-label photo appears.

1. Print a label sheet (`/labels`) and stick one QR label on each item **before**
   photographing anything.
2. Put the item with its label on the table and **photograph the QR label first** — it is
   frame #1 of that product.
3. Photograph that item's detail photos (front, back, tags, flaws, measurements…).
4. Move to the **next** item, place it down, and **photograph its QR label first** again,
   then its details.
5. Never start an item's detail photos before its QR label — they would be grouped with
   the previous product.

**If you slip up:** exclude the stray photo in the review UI
(`POST /products/{id}/photos/{photo_id}/exclude`), or re-assign photos that arrived
before the first label from the orphan tray on `/ingest`.

## Limits worth remembering

- ≤ **25** items per eBay bulk call (chunking is automatic).
- ≤ **12** images per listing.
- Listings are **fixed-price, quantity 1** (unique physical items).
- Category comes from the cached category tree; item aspects and the category's allowed
  condition grades are fetched on demand (once per category).
- `storage_bin` is optional and **local only** — it is never sent to eBay. It is normalised to
  uppercase (whitespace-only counts as unassigned), capped at 64 characters, editable in every
  status (including sold/archived), and ordered naturally (`A-2` before `A-10`) with unassigned
  last. The same is true of `cost_cents` and `postage_cost_cents`: they price a sale and never
  reach a listing.
- Comps are free for sold data (a browser link to eBay UK's completed search) and one Browse call
  for active asking prices — Browse is Limited Release, so it may simply be unavailable.

## Roadmap

| Step | Scope | Status |
|---|---|---|
| 1 | Foundation: schema, migrations, system endpoints, UI shell | **done** |
| 2 | QR SKU label generator (codes → PDF sheets) | **done** |
| 3 | Inbox watcher, ingestion pipeline, thumbnail derivatives | **done** |
| 4 | Gemini vision drafting | **done** |
| 5 | Review queue: edit, photo curation, approve/archive | **done** |
| 6 | R2 image upload + eBay inventory/offer publish (dry-run + live) | **done** |
| 7 | Inventory management: sync, inline price/quantity edits, drawer copy edits, end listing, dispatch pick list | **done** |

The pre-live priorities that landed on top of those steps (`ROADMAP.md` carries the detail, and
every one of them is documented in a section above):

| Item | Scope | Status |
|---|---|---|
| P1 | Category-required item specifics validation + AI auto-fill | **done** |
| P5 | COGS, net margin calculator and eBay UK sold comps | **done** |
| P6 | Promoted Listings Standard (campaign link, ad rate, non-fatal publish hook) | **done** |
| P7 | Stale stock end & recreate (search refresh) | **done** |
| P8 | Two-way Seller Hub sync (manual eBay edits reconcile back) | **done** |
| P9 | eBay Finances: payouts and fee breakdown | **done** |
| P2-9 | Direct, manual-only Xero integration (replaces LinkMyBooks) | **done** |
| P2-11 | Automated daily SQLite backups to a private R2 bucket | **done** |
| P2-12 | Vinted via Dotb: read-only mirror, VAT invoicing, payout ledger, unified dispatch | **done** through Phase 2B — the live Dotb smoke sync, the listing mirror and payouts → Xero are open |
| — | Dispatch overhaul: label ≠ dispatch, bulk packed dispatch, Pick & Pack sheet | **Phase 1 done**; Phase 2 (bulk label PDF) deferred; Phase 3 (hand-over reconciliation) not scoped |
| — | Staff Roles & Accounts: auth, owner/staff roles, route gating, parcel audit trail | **not started** (scoped in `ROADMAP.md`) |

Phase 2 (webhooks, per-marketplace listing state) is scaffolded in the schema only. The one-user,
no-auth assumption still holds until *Staff Roles & Accounts* is built.

